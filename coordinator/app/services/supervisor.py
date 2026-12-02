"""Client for the supervisor service (public link and VPN switches).

The coordinator never touches Docker itself; it asks the supervisor, which only knows a
handful of whitelisted actions and demands the shared agent token.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse

import httpx

from app.core.config import get_settings
from app.services.agent_client import agent_headers

_OFF = {"available": False}


async def _call(method: str, path: str, payload: dict | None = None) -> dict:
    base = get_settings().supervisor_url.rstrip("/")
    if not base:
        return {**_OFF, "error": "Сторож не настроен (VIDHIVE_SUPERVISOR_URL пуст)"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=5.0)) as client:
            resp = await client.request(method, base + path, json=payload, headers=agent_headers())
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        return {**_OFF, "error": f"Сторож недоступен: {exc.__class__.__name__}"}
    if resp.status_code >= 400:
        return {**_OFF, "error": data.get("error", f"ошибка {resp.status_code}")}
    return data


async def status() -> dict:
    return await _call("GET", "/status")


async def set_tunnel(enabled: bool) -> dict:
    return await _call("POST", "/tunnel", {"enabled": enabled})


async def set_vpn(targets: list[str], enabled: bool) -> dict:
    return await _call("POST", "/vpn", {"targets": targets, "enabled": enabled})


async def open_exec_pty(
    service: str, cols: int, rows: int
) -> tuple[str, asyncio.StreamReader, asyncio.StreamWriter, bytes]:
    """Open an interactive PTY stream to a whitelisted Docker agent via supervisor."""
    base = get_settings().supervisor_url.rstrip("/")
    if not base:
        raise RuntimeError("Сторож не настроен (VIDHIVE_SUPERVISOR_URL пуст)")
    u = urlparse(base)
    host = u.hostname or "supervisor"
    port = u.port or 8200
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)
    token = get_settings().agent_token
    req = (
        f"POST /exec/{service}?cols={cols}&rows={rows} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"X-Agent-Token: {token}\r\n"
        f"Connection: Upgrade\r\n"
        f"Upgrade: vidhive-pty\r\n\r\n"
    ).encode("utf-8")
    writer.write(req)
    await writer.drain()

    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = await asyncio.wait_for(reader.read(4096), timeout=10.0)
        if not chunk:
            writer.close()
            raise RuntimeError("Сторож закрыл соединение")
        buf += chunk
        if len(buf) > 16384:
            writer.close()
            raise RuntimeError("Слишком большой заголовок ответа сторожа")
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("utf-8", errors="replace").split("\r\n")
    if " 101 " not in lines[0]:
        writer.close()
        raise RuntimeError(f"Консоль недоступна ({lines[0]})")
    exec_id = ""
    for line in lines[1:]:
        if line.lower().startswith("x-exec-id:"):
            exec_id = line.split(":", 1)[1].strip()
    return exec_id, reader, writer, rest


async def resize_exec_pty(exec_id: str, cols: int, rows: int) -> dict:
    if not exec_id:
        return {"ok": False}
    return await _call("POST", "/exec-resize", {"exec_id": exec_id, "cols": cols, "rows": rows})
