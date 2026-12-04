"""Tests for detailed server cards, live library search, and the SSH web console."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.websockets import WebSocketDisconnect


def test_servers_page_renders_detailed_cards(client):
    w1 = client.post(
        "/api/workers/register",
        json={"name": "worker-1", "host": "10.0.0.1", "agent_url": "http://10.0.0.1:8100", "threads": 4},
    ).json()["id"]
    client.post(
        f"/api/workers/{w1}/heartbeat",
        json={
            "cpu_percent": 27.0,
            "load_avg": 0.45,
            "ram_used_mb": 1024.0,
            "ram_total_mb": 4096.0,
            "disk_free_gb": 120.5,
            "disk_total_gb": 200.0,
            "net_in_bps": 2048.0,
            "net_out_bps": 512.0,
            "disk_read_bps": 1024.0,
            "disk_write_bps": 256.0,
            "uptime_s": 7260,
            "errors_total": 1,
            "retries_total": 2,
            "active_downloads": 1,
        },
    )

    job = client.post("/api/jobs", json={"range_start": 10, "range_end": 12, "chunk_size": 3}).json()
    client.post(f"/api/jobs/{job['id']}/start")
    client.post(f"/api/workers/{w1}/lease", json={"worker_id": w1, "lease_seconds": 120})

    r = client.get("/servers")
    assert r.status_code == 200
    body = r.text
    assert "SSH-консоль" in body
    assert "worker-1" in body
    assert "ПРОЦЕССОР" in body
    assert "27%" in body
    assert "0.45" in body
    assert "ПАМЯТЬ" in body
    assert "ДИСК" in body
    assert "120.5 ГБ" in body
    assert "ЗАГРУЗКИ" in body
    assert "ТЕКУЩИЙ БЛОК" in body
    assert "10–12" in body
    assert "Подробнее" in body

    frag = client.get("/fragments/servers")
    assert frag.status_code == 200
    assert "worker-1" in frag.text


def test_library_live_search_markup_and_filtering(client):
    r = client.get("/library")
    assert r.status_code == 200
    assert "scheduleSearch(this.value)" in r.text
    assert 'id="q-reset"' in r.text

    job = client.post("/api/jobs", json={"range_start": 1, "range_end": 2, "chunk_size": 2}).json()
    client.post(f"/api/jobs/{job['id']}/start")
    wid = client.post("/api/workers/register", json={"name": "w-lib", "agent_url": "http://w:8100"}).json()["id"]
    lease = client.post(f"/api/workers/{wid}/lease", json={"worker_id": wid, "lease_seconds": 120}).json()
    client.post(
        f"/api/workers/{wid}/progress",
        json={
            "chunk_id": lease["chunk_id"],
            "next_id": 3,
            "items": [
                {"external_id": 1, "status": "completed", "title": "Python Tutorial"},
                {"external_id": 2, "status": "completed", "title": "Cooking Show"},
            ],
        },
    )

    filtered = client.get("/library", params={"q": "Python"})
    assert filtered.status_code == 200
    assert "Python Tutorial" in filtered.text
    assert "Cooking Show" not in filtered.text


def test_ssh_ws_rejects_unauthenticated(anon_client):
    with pytest.raises(WebSocketDisconnect) as exc:
        with anon_client.websocket_connect("/ws/servers/1/ssh"):
            pass
    assert exc.value.code == 4403


def test_ssh_ws_relays_pty_with_mocked_asyncssh(client):
    import asyncio

    wid = client.post(
        "/api/workers/register",
        json={"name": "ssh-box", "host": "10.0.0.99", "agent_url": "http://10.0.0.99:8100"},
    ).json()["id"]

    calls = 0

    async def fake_read(_n=4096):
        nonlocal calls
        calls += 1
        if calls == 1:
            return b"welcome$ "
        await asyncio.sleep(5)
        return b""

    fake_stdout = MagicMock()
    fake_stdout.read = fake_read

    fake_stdin = MagicMock()
    fake_proc = MagicMock()
    fake_proc.stdout = fake_stdout
    fake_proc.stdin = fake_stdin
    fake_proc.change_terminal_size = MagicMock()
    fake_proc.close = MagicMock()

    fake_conn = AsyncMock()
    fake_conn.create_process = AsyncMock(return_value=fake_proc)
    fake_conn.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_conn.__aexit__ = AsyncMock(return_value=False)

    with patch("app.web.router.asyncssh.connect", return_value=fake_conn):
        with client.websocket_connect(f"/ws/servers/{wid}/ssh") as ws:
            ws.send_text(json.dumps({
                "ssh_host": "10.0.0.99",
                "ssh_port": 22,
                "ssh_user": "root",
                "ssh_password": "secret",
                "cols": 100,
                "rows": 30,
            }))
            msg1 = ws.receive_json()
            assert msg1 == {"type": "ready"}
            msg2 = ws.receive_json()
            assert msg2 == {"type": "output", "data": "welcome$ "}
            ws.send_text(json.dumps({"type": "resize", "cols": 120, "rows": 40}))
            ws.send_text(json.dumps({"type": "input", "data": "ls\n"}))

    fake_proc.change_terminal_size.assert_called_with(120, 40)
    fake_stdin.write.assert_called_with(b"ls\n")


def test_ssh_ws_saves_and_auto_connects_without_reentering_password(client):
    import asyncio

    wid = client.post(
        "/api/workers/register",
        json={"name": "ssh-auto", "host": "10.0.0.55", "agent_url": "http://10.0.0.55:8100"},
    ).json()["id"]

    async def fake_read(_n=4096):
        await asyncio.sleep(5)
        return b""

    fake_proc = MagicMock()
    fake_proc.stdout = MagicMock(read=fake_read)
    fake_proc.stdin = MagicMock()
    fake_proc.close = MagicMock()

    fake_conn = AsyncMock()
    fake_conn.create_process = AsyncMock(return_value=fake_proc)
    fake_conn.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_conn.__aexit__ = AsyncMock(return_value=False)

    with patch("app.web.router.asyncssh.connect", return_value=fake_conn) as mock_conn:
        # First connect with password -> saved encrypted in AgentDeployment
        with client.websocket_connect(f"/ws/servers/{wid}/ssh") as ws:
            ws.send_text(json.dumps({
                "ssh_host": "10.0.0.55",
                "ssh_port": 22,
                "ssh_user": "root",
                "ssh_password": "my-secret-password",
            }))
            assert ws.receive_json() == {"type": "ready"}

        # /servers now marks the worker with data-has-creds="1"
        assert 'data-has-creds="1"' in client.get("/servers").text

        # Second connect without password/key -> uses saved encrypted credentials
        with client.websocket_connect(f"/ws/servers/{wid}/ssh") as ws:
            ws.send_text(json.dumps({"cols": 80, "rows": 24}))
            assert ws.receive_json() == {"type": "ready"}

        assert mock_conn.call_args_list[-1].kwargs["password"] == "my-secret-password"


def test_library_renders_youtube_grid_and_thumb_proxy(client):
    job = client.post("/api/jobs", json={"range_start": 10, "range_end": 10, "chunk_size": 1}).json()
    client.post(f"/api/jobs/{job['id']}/start")
    wid = client.post("/api/workers/register", json={"name": "w-grid", "agent_url": "http://w-grid:8100"}).json()["id"]
    lease = client.post(f"/api/workers/{wid}/lease", json={"worker_id": wid, "lease_seconds": 120}).json()
    client.post(
        f"/api/workers/{wid}/progress",
        json={
            "chunk_id": lease["chunk_id"],
            "next_id": 11,
            "items": [{"external_id": 10, "status": "completed", "title": "Grid Clip"}],
        },
    )

    r = client.get("/library")
    assert r.status_code == 200
    assert 'class="vid-grid"' in r.text
    assert 'src="/thumb/' in r.text
    assert "Grid Clip" in r.text

    fake_resp = MagicMock(status_code=200, content=b"\xff\xd8\xff\xe0jpeg")
    fake_http = AsyncMock()
    fake_http.get = AsyncMock(return_value=fake_resp)
    fake_http.__aenter__ = AsyncMock(return_value=fake_http)
    fake_http.__aexit__ = AsyncMock(return_value=False)

    with patch("app.web.router.httpx.AsyncClient", return_value=fake_http):
        tr = client.get("/thumb/1")
    assert tr.status_code == 200
    assert tr.headers["content-type"] == "image/jpeg"
    assert tr.content == b"\xff\xd8\xff\xe0jpeg"


def test_ssh_ws_works_over_public_link_for_owner(client, monkeypatch):
    """Regression: _ws_authorize_admin must call auth._owner_id() without shadowing."""
    import asyncio
    from app.core.config import get_settings

    monkeypatch.setenv("VIDHIVE_RESTRICT_PUBLIC", "true")
    monkeypatch.setenv("VIDHIVE_PUBLIC_ADMIN", "owner")
    monkeypatch.setenv("VIDHIVE_SUPERVISOR_URL", "http://supervisor:8200")
    get_settings.cache_clear()

    wid = client.post(
        "/api/workers/register",
        json={"name": "agent-01", "agent_url": "http://a1:8100"},
    ).json()["id"]

    async def fake_read(_n=4096):
        await asyncio.sleep(5)
        return b""

    fake_reader = MagicMock(read=fake_read)
    fake_writer = MagicMock()

    with (
        patch("app.web.router.netinfo.is_public", return_value=True),
        patch(
            "app.web.router.supervisor.open_exec_pty",
            new=AsyncMock(return_value=("exec1", fake_reader, fake_writer, b"")),
        ),
    ):
        with client.websocket_connect(f"/ws/servers/{wid}/ssh") as ws:
            ws.send_text(json.dumps({"cols": 80, "rows": 24}))
            assert ws.receive_json() == {"type": "ready"}
