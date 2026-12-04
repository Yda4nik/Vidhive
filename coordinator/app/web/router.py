"""Server-rendered web UI, served by the coordinator itself.

The dashboard reads the database directly. Video streaming is proxied: the
coordinator looks up which agent holds a file (item.worker_id -> worker.agent_url)
and streams the bytes from that agent to the browser, forwarding Range requests
so seeking works.
"""

from __future__ import annotations

import asyncio
import json
import posixpath
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import asyncssh
import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.bus import bus

from app.api.jobs import (
    pause_job,
    resume_job,
    retry_failed,
    start_job,
    stop_job,
)
from app.api.library import get_or_create_favorites
from app.api.workers import delete_worker
from app.db.models import AgentDeployment, Invite, RoleModel, User, UserRole
from app.services import deployer, deployments, drain, forecast, netinfo, ssh_vault, supervisor, youtube
from app.services.agent_client import agent_headers, file_url, thumb_url
from app.services.auth import ROLE_RANK, AccessError, _owner_id as _auth_owner_id, load_current_user, require_role, role_of, seed_roles
from app.services.ratelimit import login_limiter
from app.services.security import DUMMY_HASH, ahash_password, averify_password
from app.core.config import get_settings

INVITE_TTL = timedelta(minutes=15)

# Fixed remote layout the bootstrap/teardown scripts use (1 server = 1 agent).
_INSTALL_DIR = "/opt/vidhive"
_SERVICE_NAME = "vidhive-agent"
_DEFAULT_STORAGE = "/var/lib/vidhive/videos"
_WORKER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,150}$")
# Safe characters only: no spaces, quotes, newlines or shell/env metacharacters.
_STORAGE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_AGENT_URL_RE = re.compile(r"^https?://[A-Za-z0-9._:\[\]-]+(/[A-Za-z0-9._~/%-]*)?$")


def _storage_path_error(path: str) -> str | None:
    """Reject paths that teardown (`rm -rf` as root) must never be pointed at.

    The path has to be a clean absolute path that contains a ``vidhive*``
    directory, so deleting it can only ever remove a Vidhive-owned tree — never
    ``/``, ``/home``, ``/var`` etc.
    """
    p = path.strip()
    if not _STORAGE_PATH_RE.match(p):
        return "путь хранилища: только латиница, цифры и . _ - /, без пробелов"
    if posixpath.normpath(p) != p.rstrip("/") or ".." in p.split("/"):
        return "путь хранилища не должен содержать .. или лишние слэши"
    if not any(seg.startswith("vidhive") for seg in p.split("/") if seg):
        return "путь хранилища должен содержать каталог vidhive (например /var/lib/vidhive/videos)"
    return None
from app.core.sources import NUMERIC_SOURCES, SUPPORTED_MODES, source_from_url
from app.db.models import (
    FileRecord,
    Group,
    Item,
    ItemGroup,
    Job,
    JobTarget,
    MediaMetadata,
    RangeChunk,
    Worker,
    WorkerMetric,
)
from app.db.session import get_session, get_sessionmaker
from vidhive_common.enums import ChunkStatus, ItemStatus, WorkerState

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _human_size(num: int | None) -> str:
    """Readable size in binary units — a 256 KB file must not read as '0 МБ'."""
    if not num:
        return "—"
    value = float(num)
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ")
    for index, unit in enumerate(units):
        if value < 1024 or index == len(units) - 1:
            return f"{value:.0f} {unit}" if index == 0 else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ТБ"


def _exact_bytes(num: int | None) -> str:
    """Exact byte count with thousands separators, shown next to the rounded size."""
    if not num:
        return ""
    return f"{num:,}".replace(",", " ") + " Б"


def _human_bps(bps: float | None) -> str:
    """Readable transfer rate in binary units per second."""
    if bps is None:
        return "—"
    if bps < 1:
        return "0 Б/с"
    return f"{_human_size(int(bps))}/с"


def _human_ago(dt: datetime | None) -> str:
    """Short relative time in Russian (e.g. '4 с назад', '2 ч 10 м назад')."""
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    sec = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if sec < 60:
        return f"{sec} с назад"
    mins, s = divmod(sec, 60)
    if mins < 60:
        return f"{mins} м {s} с назад" if mins < 10 else f"{mins} м назад"
    hours, m = divmod(mins, 60)
    if hours < 24:
        return f"{hours} ч {m} м назад"
    days, h = divmod(hours, 24)
    return f"{days} д {h} ч назад"


def _human_uptime(sec: int | None) -> str:
    """Readable uptime from seconds."""
    if sec is None or sec < 0:
        return "—"
    if sec < 60:
        return f"{sec} с"
    mins, _ = divmod(sec, 60)
    if mins < 60:
        return f"{mins} м"
    hours, m = divmod(mins, 60)
    if hours < 24:
        return f"{hours} ч {m} м"
    days, h = divmod(hours, 24)
    return f"{days} д {h} ч"


def _human_eta(sec: int | None) -> str:
    """Readable disk-fill ETA."""
    if sec is None:
        return ""
    if sec <= 60:
        return "< 1 м"
    mins = sec // 60
    if mins < 60:
        return f"~{mins} м"
    hours = mins // 60
    if hours < 24:
        return f"~{hours} ч"
    return f"~{hours // 24} д"


templates.env.filters["hsize"] = _human_size
templates.env.filters["bexact"] = _exact_bytes
templates.env.filters["hbps"] = _human_bps
templates.env.filters["hago"] = _human_ago
templates.env.filters["huptime"] = _human_uptime
templates.env.filters["heta"] = _human_eta

router = APIRouter(tags=["web"])

_KINESCOPE_ID = re.compile(r"(\d+)")

# Actions the jobs page can trigger, mapped to the reused API handlers.
_JOB_ACTIONS = {
    "start": start_job,
    "pause": pause_job,
    "resume": resume_job,
    "stop": stop_job,
    "retry": retry_failed,
}


_BARE_PAGES = {"login.html", "register.html", "setup.html"}


def _page(request: Request, name: str, ctx: dict, status_code: int = 200) -> HTMLResponse:
    if name in _BARE_PAGES:
        ctx = {**ctx, "bare": True}      # sign-in / registration / first-run: logo and theme only
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def _client_ip(request: Request) -> str:
    # Behind a tunnel the TCP peer is the tunnel itself, so key the login throttle on
    # the visitor address the tunnel forwards (see services/netinfo).
    return netinfo.client_ip(request)


def _deny_public_setup(request: Request) -> None:
    """The first-run wizard makes whoever finishes it an administrator, so it must
    never be completable by a stranger arriving through a public link."""
    if get_settings().restrict_public and netinfo.is_public(request):
        raise AccessError(
            403, authenticated=False,
            detail="Первоначальная настройка доступна только из домашней сети.",
        )


_SPEED_WINDOW_SECONDS = 60
_DONE_STATUSES = (ItemStatus.COMPLETED.value,)
_OPEN_STATUSES = (ItemStatus.PENDING.value, ItemStatus.CHECKING.value)


async def _dashboard_context(session: AsyncSession) -> dict:
    """Progress, speed, active downloads and totals (acceptance criterion 10)."""
    jobs = (await session.execute(select(Job).order_by(Job.id.desc()))).scalars().all()
    workers = (await session.execute(select(Worker).order_by(Worker.name))).scalars().all()

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=_SPEED_WINDOW_SECONDS)
    rows = []
    for job in jobs:
        processed = (
            await session.execute(
                select(func.count())
                .select_from(Item)
                .where(Item.job_id == job.id)
                .where(Item.status.not_in(_OPEN_STATUSES))
            )
        ).scalar_one()
        downloaded = (
            await session.execute(
                select(func.count())
                .select_from(Item)
                .where(Item.job_id == job.id)
                .where(Item.status.in_(_DONE_STATUSES))
            )
        ).scalar_one()
        recent = (
            await session.execute(
                select(func.count())
                .select_from(Item)
                .where(Item.job_id == job.id)
                .where(Item.checked_at.is_not(None))
                .where(Item.checked_at >= cutoff)
            )
        ).scalar_one()

        total = None
        if job.range_end is not None and job.range_start is not None:
            total = job.range_end - job.range_start + 1
        rows.append(
            {
                "job": job,
                "total": total,
                "processed": processed,
                "downloaded": downloaded,
                "percent": round(processed * 100 / total, 1) if total else None,
                "speed": round(recent / _SPEED_WINDOW_SECONDS, 2),
                # Remaining time only means something for a finite range.
                "eta": (
                    round((total - processed) / (recent / _SPEED_WINDOW_SECONDS))
                    if total and recent and processed < total
                    else None
                ),
            }
        )

    # Latest metric sample per worker, for live load figures.
    metrics: dict[int, WorkerMetric | None] = {}
    for w in workers:
        metrics[w.id] = (
            await session.execute(
                select(WorkerMetric)
                .where(WorkerMetric.worker_id == w.id)
                .order_by(WorkerMetric.captured_at.desc())
                .limit(1)
            )
        ).scalars().first()

    active_downloads = sum((m.active_downloads or 0) for m in metrics.values() if m)
    active_checks = sum((m.active_checks or 0) for m in metrics.values() if m)
    total_bytes = (
        await session.execute(select(func.coalesce(func.sum(FileRecord.size_bytes), 0)))
    ).scalar_one()

    return {
        "rows": rows,
        "workers": list(workers),
        "metrics": metrics,
        "active_downloads": active_downloads,
        "active_checks": active_checks,
        "total_bytes": total_bytes,
        "online": sum(1 for w in workers if w.state == "online"),
    }


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_role("viewer"))])
async def dashboard(request: Request, session: AsyncSession = Depends(get_session)):
    return _page(request, "index.html", await _dashboard_context(session))


@router.get("/fragments/dashboard", response_class=HTMLResponse,
            dependencies=[Depends(require_role("viewer"))])
async def dashboard_fragment(request: Request, session: AsyncSession = Depends(get_session)):
    """The live dashboard body, re-fetched on a real-time event."""
    return _page(request, "_dashboard.html", await _dashboard_context(session))


async def _servers_context(session: AsyncSession) -> dict:
    """Full per-server detail for the management page."""
    workers = (await session.execute(select(Worker).order_by(Worker.name))).scalars().all()
    metrics: dict[int, WorkerMetric | None] = {}
    videos: dict[int, int] = {}
    used_bytes: dict[int, int] = {}
    for w in workers:
        metrics[w.id] = (
            await session.execute(
                select(WorkerMetric)
                .where(WorkerMetric.worker_id == w.id)
                .order_by(WorkerMetric.captured_at.desc())
                .limit(1)
            )
        ).scalars().first()
        videos[w.id] = (
            await session.execute(
                select(func.count())
                .select_from(Item)
                .where(Item.worker_id == w.id)
                .where(Item.status == ItemStatus.COMPLETED.value)
            )
        ).scalar_one()
        used_bytes[w.id] = (
            await session.execute(
                select(func.coalesce(func.sum(FileRecord.size_bytes), 0)).where(
                    FileRecord.worker_name == w.name
                )
            )
        ).scalar_one()
    # SSH-deployed servers (matched by name) can be fully torn down from the host.
    deps = (await session.execute(select(AgentDeployment))).scalars().all()
    by_name = {d.worker_name: d for d in deps}
    deployed: dict[int, dict] = {}
    for w in workers:
        d = by_name.get(w.name)
        if d is not None:
            deployed[w.id] = {
                "ssh_host": d.ssh_host,
                "ssh_port": d.ssh_port,
                "ssh_user": d.ssh_user,
                "has_creds": bool(d.ssh_secret_enc),
            }

    # For a draining server: how many of its videos still have no copy elsewhere.
    draining = {
        w.id: len(await drain.unmigrated_items(session, w.id))
        for w in workers if w.state == "draining"
    }

    # Currently leased chunk per worker (shown in the "ТЕКУЩИЙ БЛОК" row).
    active_chunks: dict[int, dict] = {}
    chunk_rows = (
        await session.execute(
            select(RangeChunk, Job)
            .join(Job, Job.id == RangeChunk.job_id)
            .where(
                RangeChunk.status == ChunkStatus.LEASED.value,
                RangeChunk.leased_by.is_not(None),
            )
        )
    ).all()
    for ch, jb in chunk_rows:
        active_chunks[ch.leased_by] = {
            "job_id": jb.id,
            "job_name": jb.name or f"Задание #{jb.id}",
            "range_start": ch.range_start,
            "range_end": ch.range_end,
            "url": ch.url,
        }

    # Disk-fill forecast over the last hour of metrics per worker.
    forecasts: dict[int, dict | None] = {}
    hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    for w in workers:
        hist = (
            await session.execute(
                select(WorkerMetric)
                .where(
                    WorkerMetric.worker_id == w.id,
                    WorkerMetric.captured_at >= hour_ago,
                )
                .order_by(WorkerMetric.captured_at.asc())
            )
        ).scalars().all()
        samples = [
            (
                (m.captured_at if m.captured_at.tzinfo else m.captured_at.replace(tzinfo=timezone.utc)).timestamp(),
                m.disk_total_gb - m.disk_free_gb,
            )
            for m in hist
            if m.disk_total_gb and m.disk_total_gb > 0 and m.disk_free_gb is not None
        ]
        last_total = next((m.disk_total_gb for m in reversed(hist) if m.disk_total_gb), 0.0)
        forecasts[w.id] = forecast.disk_forecast(samples, last_total) if samples and last_total else None

    online = sum(1 for w in workers if w.state == "online")
    docker_console_ids = {
        w.id
        for w in workers
        if w.id not in deployed
        and w.name in ("agent-01", "agent-02", "agent-03")
        and bool(get_settings().supervisor_url)
    }
    active_downloads = sum(
        (metrics[w.id].active_downloads or 0)
        for w in workers
        if w.state == "online" and metrics.get(w.id) is not None
    )
    download_bps = sum(
        (metrics[w.id].net_in_bps or 0.0)
        for w in workers
        if w.state == "online" and metrics.get(w.id) is not None
    )
    summary = {
        "total": len(workers),
        "online": online,
        "offline": len(workers) - online,
        "active_downloads": active_downloads,
        "download_bps": download_bps,
    }

    return {
        "workers": list(workers),
        "metrics": metrics,
        "videos": videos,
        "used_bytes": used_bytes,
        "deployed": deployed,
        "docker_console_ids": docker_console_ids,
        "draining": draining,
        "active_chunks": active_chunks,
        "forecasts": forecasts,
        "summary": summary,
        # Redistribution needs at least one other online server to receive the work.
        "can_redistribute": online > 1,
    }


@router.get("/servers", response_class=HTMLResponse,
            dependencies=[Depends(require_role("administrator"))])
async def servers_page(
    request: Request, error: str = "", session: AsyncSession = Depends(get_session)
):
    ctx = await _servers_context(session)
    ctx["error"] = error
    return _page(request, "servers.html", ctx)


@router.get("/fragments/servers", response_class=HTMLResponse,
            dependencies=[Depends(require_role("administrator"))])
async def servers_fragment(request: Request, session: AsyncSession = Depends(get_session)):
    return _page(request, "_servers_table.html", await _servers_context(session))


async def _ws_authorize_admin(websocket: WebSocket) -> bool:
    """Apply the same administrator + public-link policy as HTTP routes."""
    await load_current_user(websocket)  # type: ignore[arg-type]
    user = getattr(websocket.state, "user", None)
    role = getattr(websocket.state, "role", None)
    if user is None or role != "administrator":
        return False
    if get_settings().restrict_public and netinfo.is_public(websocket):
        mode = (get_settings().public_admin or "none").strip().lower()
        if mode == "owner":
            return user.id == await _auth_owner_id()
        if mode != "any":
            return False
    return True


@router.websocket("/ws/servers/{worker_id}/ssh")
async def server_ssh_ws(websocket: WebSocket, worker_id: int):
    if not await _ws_authorize_admin(websocket):
        await websocket.close(code=4403)
        return

    await websocket.accept()
    try:
        raw_init = await websocket.receive_text()
        init = json.loads(raw_init)
    except (WebSocketDisconnect, json.JSONDecodeError, ValueError):
        await websocket.close(code=4400)
        return

    async with get_sessionmaker()() as session:
        worker = await session.get(Worker, worker_id)
        if worker is None:
            await websocket.send_json({"type": "error", "message": "Сервер не найден."})
            await websocket.close(code=4404)
            return
        dep = (
            await session.execute(
                select(AgentDeployment).where(AgentDeployment.worker_name == worker.name)
            )
        ).scalars().first()

    ssh_host = str(init.get("ssh_host") or (dep.ssh_host if dep else "") or worker.host or "").strip()
    try:
        ssh_port = int(init.get("ssh_port") or (dep.ssh_port if dep else 22) or 22)
    except (TypeError, ValueError):
        ssh_port = 22
    ssh_user = str(init.get("ssh_user") or (dep.ssh_user if dep else "") or "root").strip()
    ssh_password = str(init.get("ssh_password") or "")
    ssh_key = str(init.get("ssh_key") or "").strip()
    provided_creds = bool(ssh_password or ssh_key)
    if not provided_creds and dep and dep.ssh_secret_enc:
        ssh_password, ssh_key = ssh_vault.decrypt_ssh_secret(dep.ssh_secret_enc)
    cols = max(20, min(400, int(init.get("cols") or 80)))
    rows = max(5, min(200, int(init.get("rows") or 24)))

    if (
        not provided_creds
        and dep is None
        and worker.name in ("agent-01", "agent-02", "agent-03")
        and get_settings().supervisor_url
    ):
        try:
            exec_id, reader, writer, rest = await supervisor.open_exec_pty(worker.name, cols, rows)
            await websocket.send_json({"type": "ready"})
            if rest:
                await websocket.send_json({"type": "output", "data": rest.decode("utf-8", errors="replace")})

            async def _docker_to_ws() -> None:
                while True:
                    chunk = await reader.read(4096)
                    if not chunk:
                        break
                    await websocket.send_json({
                        "type": "output",
                        "data": chunk.decode("utf-8", errors="replace"),
                    })

            async def _ws_to_docker() -> None:
                while True:
                    msg = json.loads(await websocket.receive_text())
                    kind = msg.get("type")
                    if kind == "input":
                        data = msg.get("data", "")
                        if data:
                            writer.write(data.encode("utf-8"))
                            await writer.drain()
                    elif kind == "resize":
                        c = max(20, min(400, int(msg.get("cols") or 80)))
                        r = max(5, min(200, int(msg.get("rows") or 24)))
                        await supervisor.resize_exec_pty(exec_id, c, r)

            t1 = asyncio.create_task(_docker_to_ws())
            t2 = asyncio.create_task(_ws_to_docker())
            done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
            writer.close()
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001
            try:
                await websocket.send_json({"type": "error", "message": f"Ошибка консоли: {exc}"})
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass
        return

    if not ssh_host:
        await websocket.send_json({"type": "error", "message": "Не указан SSH-хост."})
        await websocket.close(code=4400)
        return
    if not ssh_password and not ssh_key:
        await websocket.send_json({"type": "error", "message": "Укажите пароль или SSH-ключ."})
        await websocket.close(code=4400)
        return

    connect_kwargs: dict = {
        "port": ssh_port,
        "username": ssh_user,
        "known_hosts": None,
        "connect_timeout": 15,
    }
    if ssh_password:
        connect_kwargs["password"] = ssh_password
    else:
        try:
            connect_kwargs["client_keys"] = [asyncssh.import_private_key(ssh_key)]
        except Exception as exc:  # noqa: BLE001
            await websocket.send_json({"type": "error", "message": f"Неверный SSH-ключ: {exc}"})
            await websocket.close(code=4400)
            return

    try:
        async with asyncssh.connect(ssh_host, **connect_kwargs) as conn:
            if dep and dep.host_key_fp:
                fp = deployer._host_fingerprint(conn)
                if fp and fp != dep.host_key_fp:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Отпечаток SSH-ключа сервера не совпадает с сохранённым (возможна подмена).",
                    })
                    await websocket.close(code=4403)
                    return

            if provided_creds:
                enc = ssh_vault.encrypt_ssh_secret(ssh_password, ssh_key)
                if enc:
                    async with get_sessionmaker()() as session:
                        if dep is not None:
                            await session.execute(
                                AgentDeployment.__table__.update()
                                .where(AgentDeployment.id == dep.id)
                                .values(
                                    ssh_host=ssh_host,
                                    ssh_port=ssh_port,
                                    ssh_user=ssh_user,
                                    ssh_secret_enc=enc,
                                )
                            )
                        else:
                            session.add(AgentDeployment(
                                worker_id=worker.id,
                                worker_name=worker.name,
                                ssh_host=ssh_host,
                                ssh_port=ssh_port,
                                ssh_user=ssh_user,
                                ssh_secret_enc=enc,
                                install_dir=_INSTALL_DIR,
                                service_name=_SERVICE_NAME,
                                storage_path=worker.storage_path or _DEFAULT_STORAGE,
                            ))
                        await session.commit()

            proc = await conn.create_process(
                term_type="xterm-256color",
                term_size=(cols, rows),
                encoding=None,
                stderr=asyncssh.STDOUT,
            )
            await websocket.send_json({"type": "ready"})

            async def _ssh_to_ws() -> None:
                while True:
                    chunk = await proc.stdout.read(4096)
                    if not chunk:
                        break
                    await websocket.send_json({
                        "type": "output",
                        "data": chunk.decode("utf-8", errors="replace"),
                    })

            async def _ws_to_ssh() -> None:
                while True:
                    msg = json.loads(await websocket.receive_text())
                    kind = msg.get("type")
                    if kind == "input":
                        data = msg.get("data", "")
                        if data:
                            proc.stdin.write(data.encode("utf-8"))
                    elif kind == "resize":
                        c = max(20, min(400, int(msg.get("cols") or 80)))
                        r = max(5, min(200, int(msg.get("rows") or 24)))
                        proc.change_terminal_size(c, r)

            t1 = asyncio.create_task(_ssh_to_ws())
            t2 = asyncio.create_task(_ws_to_ssh())
            done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
            try:
                proc.close()
            except Exception:  # noqa: BLE001
                pass
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        try:
            await websocket.send_json({"type": "error", "message": f"Ошибка SSH: {exc}"})
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


@router.post("/servers/{worker_id}/delete",
             dependencies=[Depends(require_role("administrator"))])
async def server_delete(
    worker_id: int,
    mode: str = Form("purge"),
    session: AsyncSession = Depends(get_session),
):
    try:
        await delete_worker(worker_id, mode, session)
    except HTTPException as exc:
        return RedirectResponse(url=f"/servers?error={quote(str(exc.detail))}", status_code=303)
    return RedirectResponse(url="/servers", status_code=303)


async def _run_job(dep_id: str, coro_factory) -> None:
    """Run a deploy/teardown coroutine, streaming its lines into the registry."""
    try:
        code = await coro_factory(lambda line: deployments.append(dep_id, line))
        deployments.finish(dep_id, code == 0)
    except Exception as exc:  # noqa: BLE001 - surface any failure to the log
        deployments.append(dep_id, f"ОШИБКА: {exc}")
        deployments.finish(dep_id, False)
    bus.publish()


_FINGERPRINT_RE = re.compile(r"^SHA256:[A-Za-z0-9+/]{20,64}={0,2}$")


async def _deploy_and_remember(params, worker_name: str, on_line) -> int:
    """Install the agent; on success remember the server's SSH key fingerprint (trust on first
    use) so a later teardown talks to the same machine."""
    code = await deployer.deploy(params, on_line)
    if code == 0 and params.seen_fingerprint:
        async with get_sessionmaker()() as session:
            await session.execute(
                AgentDeployment.__table__.update()
                .where(AgentDeployment.worker_name == worker_name)
                .values(host_key_fp=params.seen_fingerprint)
            )
            await session.commit()
    return code


def _agent_port(agent_url: str) -> int:
    try:
        return urlparse(agent_url).port or 8100
    except ValueError:
        return 8100


@router.post("/servers/deploy", dependencies=[Depends(require_role("administrator"))])
async def server_deploy(
    request: Request,
    ssh_host: str = Form(...),
    ssh_port: int = Form(22),
    ssh_user: str = Form("root"),
    ssh_key: str = Form(""),
    ssh_password: str = Form(""),
    worker_name: str = Form(...),
    threads: int = Form(8),
    storage_path: str = Form(_DEFAULT_STORAGE),
    agent_url: str = Form(""),
    host_fingerprint: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    worker_name = worker_name.strip()
    ssh_host = ssh_host.strip()
    # The agent reaches the coordinator at VIDHIVE_PUBLIC_URL when set (a remote server
    # can't use a LAN address), else at the address the admin used to open the web UI;
    # the agent serves files at its own host:8100 by default.
    public_url = get_settings().public_url.strip().rstrip("/")
    coordinator_url = public_url or str(request.base_url).rstrip("/")
    agent_url = agent_url.strip() or f"http://{ssh_host}:8100"

    errors = []
    if not _WORKER_NAME_RE.match(worker_name):
        errors.append("имя воркера: только буквы, цифры, _ и -")
    if not (1 <= ssh_port <= 65535):
        errors.append("порт SSH вне диапазона")
    path_err = _storage_path_error(storage_path)
    if path_err:
        errors.append(path_err)
    if not _AGENT_URL_RE.match(agent_url):
        errors.append("адрес агента: ожидается http(s)://хост[:порт]")
    if not (1 <= threads <= 512):
        errors.append("потоки: от 1 до 512")
    if not ssh_host or not (ssh_key.strip() or ssh_password):
        errors.append("укажите хост и пароль или SSH-ключ")
    host_fingerprint = host_fingerprint.strip()
    if host_fingerprint and not _FINGERPRINT_RE.match(host_fingerprint):
        errors.append("отпечаток ключа сервера: ожидается вид SHA256:…")
    if errors:
        return RedirectResponse(f"/servers?error={quote('; '.join(errors))}", status_code=303)

    settings = get_settings()
    env = {
        "VIDHIVE_COORDINATOR_URL": coordinator_url.strip(),
        "VIDHIVE_WORKER_NAME": worker_name,
        "VIDHIVE_AGENT_URL": agent_url.strip(),
        "VIDHIVE_AGENT_PORT": str(_agent_port(agent_url)),
        "VIDHIVE_THREADS": str(threads),
        "VIDHIVE_STORAGE_PATH": storage_path.strip(),
        "VIDHIVE_AGENT_TOKEN": settings.agent_token,
        "INSTALL_DIR": _INSTALL_DIR,
        "SERVICE_NAME": _SERVICE_NAME,
    }
    params = deployer.DeployParams(
        ssh_host=ssh_host, ssh_port=ssh_port, ssh_user=ssh_user.strip(),
        ssh_key=ssh_key, ssh_password=ssh_password, env=env,
        expected_fingerprint=host_fingerprint,
    )
    session.add(AgentDeployment(
        worker_name=worker_name, ssh_host=ssh_host.strip(), ssh_port=ssh_port,
        ssh_user=ssh_user.strip(),
        ssh_secret_enc=ssh_vault.encrypt_ssh_secret(ssh_password, ssh_key),
        install_dir=_INSTALL_DIR, service_name=_SERVICE_NAME,
        storage_path=storage_path.strip(),
    ))
    await session.commit()

    dep = deployments.new_deployment("deploy", worker_name)
    asyncio.create_task(_run_job(dep.id, lambda on_line: _deploy_and_remember(params, worker_name, on_line)))
    return RedirectResponse(f"/servers/deploy/{dep.id}", status_code=303)


@router.get("/servers/deploy/{dep_id}", response_class=HTMLResponse,
            dependencies=[Depends(require_role("administrator"))])
async def deploy_log_page(dep_id: str, request: Request):
    dep = deployments.get(dep_id)
    if dep is None:
        return RedirectResponse("/servers", status_code=303)
    return _page(request, "deploy_log.html", {"dep": dep})


@router.get("/servers/deploy/{dep_id}/log",
            dependencies=[Depends(require_role("administrator"))])
async def deploy_log_fragment(dep_id: str):
    dep = deployments.get(dep_id)
    if dep is None:
        return JSONResponse({"status": "error", "lines": ["развёртывание не найдено"]}, status_code=404)
    return JSONResponse({"status": dep.status, "lines": dep.lines})


_COPY_POLL_SECONDS = 15


async def _wait_for_copies(dep_id: str, worker_id: int) -> None:
    """Block until every video on the server has a completed copy elsewhere."""
    last = None
    while True:
        async with get_sessionmaker()() as session:
            if await session.get(Worker, worker_id) is None:
                return
            left = len(await drain.unmigrated_items(session, worker_id))
        if left == 0:
            return
        if left != last:
            deployments.append(dep_id, f"Жду, пока видео скопируются на другие серверы: осталось {left}")
            last = left
        await asyncio.sleep(_COPY_POLL_SECONDS)


async def _run_teardown(
    dep_id: str, params, worker_id: int, worker_name: str, wait_for_copies: bool = False
) -> None:
    """Tear the agent down on the host; on success drop its DB rows (and files) too.

    With ``wait_for_copies`` the wipe starts only after the server's videos have a copy
    on other servers; if the wipe then fails the server is put back online, never lost.
    """
    try:
        if wait_for_copies:
            await _wait_for_copies(dep_id, worker_id)
            deployments.append(dep_id, "Видео скопированы. Сношу агента с машины…")
        code = await deployer.teardown(params, lambda line: deployments.append(dep_id, line))
        deployments.finish(dep_id, code == 0)
        async with get_sessionmaker()() as session:
            worker = await session.get(Worker, worker_id)
            if code == 0:
                await session.execute(
                    AgentDeployment.__table__.delete().where(
                        AgentDeployment.worker_name == worker_name
                    )
                )
                if worker is not None:
                    await drain.purge_worker(session, worker, reason="teardown")
                deployments.append(dep_id, "Сервер удалён из системы.")
            elif worker is not None and worker.state == WorkerState.DRAINING.value:
                worker.state = WorkerState.ONLINE.value  # copies exist; keep it visible
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        deployments.append(dep_id, f"ОШИБКА: {exc}")
        deployments.finish(dep_id, False)
    finally:
        drain.release(worker_id)
    bus.publish()


@router.post("/servers/{worker_id}/teardown",
             dependencies=[Depends(require_role("administrator"))])
async def server_teardown(
    worker_id: int,
    ssh_key: str = Form(""),
    ssh_password: str = Form(""),
    ssh_host: str = Form(""),
    ssh_port: int = Form(22),
    ssh_user: str = Form("root"),
    session: AsyncSession = Depends(get_session),
):
    worker = await session.get(Worker, worker_id)
    if worker is None:
        return RedirectResponse("/servers?error=сервер+не+найден", status_code=303)
    dep_row = (
        await session.execute(
            select(AgentDeployment).where(AgentDeployment.worker_name == worker.name)
        )
    ).scalars().first()
    if dep_row is None:
        return RedirectResponse("/servers?error=сервер+развёрнут+не+по+SSH", status_code=303)
    if not (ssh_key.strip() or ssh_password):
        return RedirectResponse("/servers?error=нужен+пароль+или+SSH-ключ", status_code=303)
    # Never run `rm -rf` as root on a path that isn't a Vidhive-owned tree, even if a
    # bad value is already stored from before this check existed.
    if _storage_path_error(dep_row.storage_path):
        return RedirectResponse(
            "/servers?error=" + quote("небезопасный путь хранилища в записи сервера — снос отменён"),
            status_code=303,
        )

    env = {
        "INSTALL_DIR": dep_row.install_dir,
        "SERVICE_NAME": dep_row.service_name,
        "VIDHIVE_STORAGE_PATH": dep_row.storage_path,
    }
    params = deployer.DeployParams(
        ssh_host=(ssh_host.strip() or dep_row.ssh_host),
        ssh_port=ssh_port or dep_row.ssh_port,
        ssh_user=(ssh_user.strip() or dep_row.ssh_user),
        ssh_key=ssh_key,
        ssh_password=ssh_password,
        env=env,
        expected_fingerprint=dep_row.host_key_fp or "",
    )
    dep = deployments.new_deployment("teardown", worker.name)
    asyncio.create_task(_run_teardown(dep.id, params, worker.id, worker.name))
    return RedirectResponse(f"/servers/deploy/{dep.id}", status_code=303)


@router.post("/servers/{worker_id}/remove",
             dependencies=[Depends(require_role("administrator"))])
async def server_remove(
    worker_id: int,
    videos: str = Form("transfer"),          # "transfer" to other servers | "delete" with the server
    wipe: str = Form(""),                    # "1" = also remove the agent from the machine (SSH)
    ssh_key: str = Form(""),
    ssh_password: str = Form(""),
    ssh_host: str = Form(""),
    ssh_port: int = Form(22),
    ssh_user: str = Form("root"),
    session: AsyncSession = Depends(get_session),
):
    """The one way to remove a server: pick what happens to its videos and, for servers
    installed over SSH, whether the agent is also wiped from the machine.
    """
    worker = await session.get(Worker, worker_id)
    if worker is None:
        return RedirectResponse("/servers?error=сервер+не+найден", status_code=303)
    transfer = videos == "transfer"

    if not wipe:
        # Remove from the system only (the old trash-can behaviour).
        try:
            await delete_worker(worker_id, "redistribute" if transfer else "purge", session)
        except HTTPException as exc:
            return RedirectResponse(url=f"/servers?error={quote(str(exc.detail))}", status_code=303)
        return RedirectResponse(url="/servers", status_code=303)

    dep_row = (
        await session.execute(
            select(AgentDeployment).where(AgentDeployment.worker_name == worker.name)
        )
    ).scalars().first()
    if dep_row is None:
        return RedirectResponse("/servers?error=сервер+развёрнут+не+по+SSH", status_code=303)
    if not (ssh_key.strip() or ssh_password):
        return RedirectResponse("/servers?error=нужен+пароль+или+SSH-ключ", status_code=303)
    if _storage_path_error(dep_row.storage_path):
        return RedirectResponse(
            "/servers?error=" + quote("небезопасный путь хранилища в записи сервера — снос отменён"),
            status_code=303,
        )
    if transfer:
        if worker.state == WorkerState.DRAINING.value:
            return RedirectResponse("/servers?error=" + quote("сервер уже переносит свои видео"), status_code=303)
        others = (
            await session.execute(
                select(func.count()).select_from(Worker)
                .where(Worker.id != worker.id).where(Worker.state == WorkerState.ONLINE.value)
            )
        ).scalar_one()
        if not others:
            return RedirectResponse(
                "/servers?error=" + quote("нет других серверов в сети для переноса видео"),
                status_code=303,
            )

    params = deployer.DeployParams(
        ssh_host=(ssh_host.strip() or dep_row.ssh_host),
        ssh_port=ssh_port or dep_row.ssh_port,
        ssh_user=(ssh_user.strip() or dep_row.ssh_user),
        ssh_key=ssh_key,
        ssh_password=ssh_password,
        env={
            "INSTALL_DIR": dep_row.install_dir,
            "SERVICE_NAME": dep_row.service_name,
            "VIDHIVE_STORAGE_PATH": dep_row.storage_path,
        },
        expected_fingerprint=dep_row.host_key_fp or "",
    )
    if transfer:
        drain.hold(worker.id)  # the task below wipes the machine; the sweeper must not purge first
        await drain.start_drain(session, worker)
        await session.commit()
    dep = deployments.new_deployment("teardown", worker.name)
    if transfer:
        deployments.append(dep.id, "Видео ставятся на перенос; машину снесу, когда копии будут готовы.")
    asyncio.create_task(
        _run_teardown(dep.id, params, worker.id, worker.name, wait_for_copies=transfer)
    )
    return RedirectResponse(f"/servers/deploy/{dep.id}", status_code=303)


_USERNAME_MIN, _USERNAME_MAX, _PASSWORD_MIN = 3, 32, 8


def _credentials_error(username: str, password: str, *, check_username: bool = True) -> str | None:
    """Rules for new accounts: a sane login and a password that is not trivially short."""
    if check_username:
        u = username.strip()
        if not (_USERNAME_MIN <= len(u) <= _USERNAME_MAX):
            return f"Логин: от {_USERNAME_MIN} до {_USERNAME_MAX} символов"
        if any(ord(c) < 32 for c in u):
            return "Логин содержит недопустимые символы"
    if len(password) < _PASSWORD_MIN:
        return f"Пароль: не короче {_PASSWORD_MIN} символов"
    if not password.strip():
        return "Пароль не может состоять из пробелов"
    return None


async def _user_count(session: AsyncSession) -> int:
    return (await session.execute(select(func.count()).select_from(User))).scalar_one()


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request, session: AsyncSession = Depends(get_session)):
    # First-run wizard: only available until the first user exists.
    _deny_public_setup(request)
    if await _user_count(session) > 0:
        return RedirectResponse("/login", status_code=303)
    return _page(request, "setup.html", {"error": ""})


@router.post("/setup")
async def setup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    confirm: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    _deny_public_setup(request)
    if await _user_count(session) > 0:
        return RedirectResponse("/login", status_code=303)
    err = _credentials_error(username, password)
    if err:
        return _page(request, "setup.html", {"error": err})
    if password != confirm:
        return _page(request, "setup.html", {"error": "Пароли не совпадают"})
    await seed_roles(session)
    user = User(username=username.strip(), password_hash=await ahash_password(password))
    session.add(user)
    await session.flush()
    rid = (
        await session.execute(select(RoleModel.id).where(RoleModel.name == "administrator"))
    ).scalar_one()
    session.add(UserRole(user_id=user.id, role_id=rid))
    await session.commit()
    request.session["user_id"] = user.id  # log the new admin straight in
    return RedirectResponse("/", status_code=303)


def _safe_next(target: str | None) -> str:
    """Only same-site absolute paths are valid post-login targets.

    Rejects ``https://evil``, ``//evil`` (protocol-relative), ``/\\evil`` (browsers
    treat the backslash as a slash) and anything with control characters, so the
    login form can't be used as an open redirect for phishing.
    """
    t = (target or "").strip()
    if not t.startswith("/") or t.startswith("//") or t.startswith("/\\"):
        return "/"
    if any(ord(c) < 32 or c == "\\" for c in t):
        return "/"
    return t


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request, next: str = "/", error: str = "", session: AsyncSession = Depends(get_session)
):
    if await _user_count(session) == 0:
        return RedirectResponse("/setup", status_code=303)
    return _page(request, "login.html", {"next": _safe_next(next), "error": error})


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    session: AsyncSession = Depends(get_session),
):
    user = (
        await session.execute(select(User).where(User.username == username))
    ).scalar_one_or_none()
    next = _safe_next(next)
    ip = _client_ip(request)

    # Throttle first, so a blocked attempt costs nothing (no hashing).
    wait = login_limiter.blocked_for(ip, username)
    if wait:
        return _page(
            request, "login.html",
            {"next": next, "error": f"Слишком много неудачных попыток. Повторите через {wait} с."},
            status_code=429,
        )

    # Always verify against *a* hash — a dummy one for an unknown user — so the
    # response time doesn't reveal whether the login exists. Runs off the event loop.
    ok = await averify_password(password, user.password_hash if user else DUMMY_HASH)
    if user is None or not ok:
        login_limiter.record_failure(ip, username)
        return _page(request, "login.html", {"next": next, "error": "Неверный логин или пароль"})
    login_limiter.record_success(ip, username)
    request.session["user_id"] = user.id
    return RedirectResponse(url=next, status_code=303)


@router.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _users_context(session: AsyncSession) -> dict:
    users = (await session.execute(select(User).order_by(User.username))).scalars().all()
    rows = [{"id": u.id, "username": u.username, "role": await role_of(session, u.id)} for u in users]

    now = datetime.now(timezone.utc)
    active = (
        await session.execute(
            select(Invite).where(Invite.expires_at > now).order_by(Invite.id.desc())
        )
    ).scalars().all()
    invites = [
        {
            "id": inv.id,
            "token": inv.token,
            "mins_left": max(0, round((_aware(inv.expires_at) - now).total_seconds() / 60)),
        }
        for inv in active
    ]
    return {
        "users": rows,
        "roles": list(ROLE_RANK.keys()),
        "invites": invites,
        "owner_id": await _owner_id(session),
    }


async def _valid_invite(session: AsyncSession, token: str) -> Invite | None:
    if not token:
        return None
    now = datetime.now(timezone.utc)
    return (
        await session.execute(
            select(Invite).where(Invite.token == token).where(Invite.expires_at > now)
        )
    ).scalar_one_or_none()


async def _admin_count(session: AsyncSession) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(UserRole)
            .join(RoleModel, RoleModel.id == UserRole.role_id)
            .where(RoleModel.name == "administrator")
        )
    ).scalar_one()


async def _owner_id(session: AsyncSession) -> int | None:
    """The owner is the first-registered user (smallest id) — protected forever."""
    return (await session.execute(select(func.min(User.id)))).scalar_one_or_none()


ADMIN_ONLY_OWNER = "Администраторами управляет только владелец"


async def _acts_as_owner(request: Request, session: AsyncSession) -> bool:
    me = getattr(request.state, "user", None)
    return me is not None and me.id == await _owner_id(session)


async def _set_role(session: AsyncSession, user_id: int, role: str) -> None:
    await session.execute(UserRole.__table__.delete().where(UserRole.user_id == user_id))
    rid = (await session.execute(select(RoleModel.id).where(RoleModel.name == role))).scalar_one()
    session.add(UserRole(user_id=user_id, role_id=rid))


def _origin(request: Request) -> str:
    """The address the visitor used, with the scheme they used (https behind a proxy)."""
    scheme = "https" if netinfo.is_https(request) else request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}/"


async def _public_base() -> str:
    """The public address (with a trailing slash) while the public link is on, else ''."""
    try:
        status = await asyncio.wait_for(supervisor.status(), timeout=4)
    except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - invitations must work without it
        return ""
    t = (status or {}).get("tunnel") or {}
    url = t.get("url") if t.get("enabled") and t.get("registered") else None
    return url.rstrip("/") + "/" if url else ""


@router.get("/users", response_class=HTMLResponse,
            dependencies=[Depends(require_role("administrator"))])
async def users_page(request: Request, error: str = "", session: AsyncSession = Depends(get_session)):
    ctx = await _users_context(session)
    ctx["error"] = error
    ctx["i_am_owner"] = await _acts_as_owner(request, session)
    ctx["assignable"] = ctx["roles"] if ctx["i_am_owner"] else [r for r in ctx["roles"] if r != "administrator"]
    ctx["public_base"] = await _public_base() or _origin(request)
    return _page(request, "users.html", ctx)


@router.post("/users", dependencies=[Depends(require_role("administrator"))])
async def users_create(
    request: Request, username: str = Form(...), password: str = Form(...), role: str = Form("viewer"),
    session: AsyncSession = Depends(get_session),
):
    if role not in ROLE_RANK:
        return RedirectResponse("/users?error=неизвестная+роль", status_code=303)
    if role == "administrator" and not await _acts_as_owner(request, session):
        return RedirectResponse(f"/users?error={quote(ADMIN_ONLY_OWNER)}", status_code=303)
    err = _credentials_error(username, password)
    if err:
        return RedirectResponse(f"/users?error={quote(err)}", status_code=303)
    username = username.strip()
    exists = (
        await session.execute(select(User).where(User.username == username))
    ).scalar_one_or_none()
    if exists is not None:
        return RedirectResponse("/users?error=логин+занят", status_code=303)
    user = User(username=username, password_hash=await ahash_password(password))
    session.add(user)
    await session.flush()
    await _set_role(session, user.id, role)
    await session.commit()
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{user_id}/role", dependencies=[Depends(require_role("administrator"))])
async def users_set_role(
    request: Request, user_id: int, role: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    if role not in ROLE_RANK:
        return RedirectResponse("/users?error=неизвестная+роль", status_code=303)
    current = await role_of(session, user_id)
    me = request.state.user
    # Only the owner hands out or takes away the administrator role: an administrator
    # can neither promote anyone to administrator nor demote another administrator.
    if (role == "administrator" or current == "administrator") and not await _acts_as_owner(request, session):
        return RedirectResponse(f"/users?error={quote(ADMIN_ONLY_OWNER)}", status_code=303)
    # The owner (first-registered user) can never be demoted, by anyone.
    if user_id == await _owner_id(session) and role != "administrator":
        return RedirectResponse("/users?error=нельзя+понизить+владельца", status_code=303)
    # You can't strip your own admin role — another admin must, so you can never
    # accidentally lock yourself out.
    if me is not None and me.id == user_id and current == "administrator" and role != "administrator":
        return RedirectResponse(
            "/users?error=нельзя+снять+роль+администратора+с+самого+себя", status_code=303
        )
    if current == "administrator" and role != "administrator" and await _admin_count(session) <= 1:
        return RedirectResponse("/users?error=нельзя+снять+последнего+админа", status_code=303)
    await _set_role(session, user_id, role)
    await session.commit()
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{user_id}/password", dependencies=[Depends(require_role("administrator"))])
async def users_set_password(
    request: Request, user_id: int, password: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    err = _credentials_error("", password, check_username=False)
    if err:
        return RedirectResponse(f"/users?error={quote(err)}", status_code=303)
    me = request.state.user
    if (await role_of(session, user_id) == "administrator" and (me is None or me.id != user_id)
            and not await _acts_as_owner(request, session)):
        return RedirectResponse(f"/users?error={quote(ADMIN_ONLY_OWNER)}", status_code=303)
    user = await session.get(User, user_id)
    if user is not None:
        user.password_hash = await ahash_password(password)
        await session.commit()
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{user_id}/delete", dependencies=[Depends(require_role("administrator"))])
async def users_delete(
    request: Request, user_id: int, session: AsyncSession = Depends(get_session)
):
    me = request.state.user
    if user_id == await _owner_id(session):
        return RedirectResponse("/users?error=нельзя+удалить+владельца", status_code=303)
    if await role_of(session, user_id) == "administrator" and not await _acts_as_owner(request, session):
        return RedirectResponse(f"/users?error={quote(ADMIN_ONLY_OWNER)}", status_code=303)
    if me is not None and me.id == user_id:
        return RedirectResponse("/users?error=нельзя+удалить+себя", status_code=303)
    if await role_of(session, user_id) == "administrator" and await _admin_count(session) <= 1:
        return RedirectResponse("/users?error=нельзя+удалить+последнего+админа", status_code=303)
    user = await session.get(User, user_id)
    if user is not None:
        await session.delete(user)
        await session.commit()
    return RedirectResponse("/users", status_code=303)


@router.post("/users/invite", dependencies=[Depends(require_role("administrator"))])
async def invite_create(session: AsyncSession = Depends(get_session)):
    invite = Invite(
        token=secrets.token_urlsafe(24),
        expires_at=datetime.now(timezone.utc) + INVITE_TTL,
    )
    session.add(invite)
    await session.commit()
    return RedirectResponse("/users", status_code=303)


@router.post("/users/invite/{invite_id}/delete", dependencies=[Depends(require_role("administrator"))])
async def invite_delete(invite_id: int, session: AsyncSession = Depends(get_session)):
    invite = await session.get(Invite, invite_id)
    if invite is not None:
        await session.delete(invite)
        await session.commit()
    return RedirectResponse("/users", status_code=303)


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request, token: str = "", session: AsyncSession = Depends(get_session)):
    invite = await _valid_invite(session, token)
    if invite is None:
        return _page(request, "register.html", {"invalid": True, "token": "", "error": ""})
    return _page(request, "register.html", {"invalid": False, "token": token, "error": ""})


@router.post("/register")
async def register_submit(
    request: Request,
    token: str = Form(""),
    username: str = Form(...),
    password: str = Form(...),
    confirm: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    invite = await _valid_invite(session, token)
    if invite is None:
        return _page(request, "register.html", {"invalid": True, "token": "", "error": ""})
    err = _credentials_error(username, password)
    if err:
        return _page(request, "register.html", {"invalid": False, "token": token, "error": err})
    if password != confirm:
        return _page(request, "register.html",
                     {"invalid": False, "token": token, "error": "Пароли не совпадают"})
    username = username.strip()
    exists = (
        await session.execute(select(User).where(User.username == username))
    ).scalar_one_or_none()
    if exists is not None:
        return _page(request, "register.html",
                     {"invalid": False, "token": token, "error": "Такой логин уже занят"})

    # An invitation works once: consume it atomically, so two people racing with the
    # same link cannot both get in.
    used = await session.execute(Invite.__table__.delete().where(Invite.id == invite.id))
    if not used.rowcount:
        return _page(request, "register.html", {"invalid": True, "token": "", "error": ""})

    await seed_roles(session)
    user = User(username=username, password_hash=await ahash_password(password))
    session.add(user)
    await session.flush()
    rid = (await session.execute(select(RoleModel.id).where(RoleModel.name == "viewer"))).scalar_one()
    session.add(UserRole(user_id=user.id, role_id=rid))
    await session.commit()
    request.session["user_id"] = user.id  # log the newcomer straight in (as viewer)
    return RedirectResponse("/", status_code=303)


# --------------------------------------------------------------------------- #
# Administrator settings: public link and VPN (through the supervisor service)
# --------------------------------------------------------------------------- #
@router.get("/settings", response_class=HTMLResponse,
            dependencies=[Depends(require_role("administrator"))])
async def settings_page(request: Request):
    return _page(request, "settings.html", {"initial": await supervisor.status()})


@router.get("/settings/status", dependencies=[Depends(require_role("administrator"))])
async def settings_status():
    return JSONResponse(await supervisor.status())


@router.post("/settings/tunnel", dependencies=[Depends(require_role("administrator"))])
async def settings_tunnel(payload: dict):
    return JSONResponse(await supervisor.set_tunnel(bool(payload.get("enabled"))))


@router.post("/settings/vpn", dependencies=[Depends(require_role("administrator"))])
async def settings_vpn(payload: dict):
    targets = [str(t) for t in (payload.get("targets") or [])]
    return JSONResponse(await supervisor.set_vpn(targets, bool(payload.get("enabled"))))


@router.get("/events/stream", dependencies=[Depends(require_role("viewer"))])
async def events_stream(request: Request):
    """Server-Sent Events: pushes an 'update' the instant state changes."""

    async def gen():
        q = bus.register()
        idle = 0
        try:
            yield "retry: 3000\n\n"          # client reconnect backoff
            while True:
                # Poll for a client disconnect every second so a navigated-away
                # connection is released fast (it holds one of the browser's ~6
                # per-host slots — lingering ones stall the next page load).
                if await request.is_disconnected():
                    break
                try:
                    await asyncio.wait_for(q.get(), timeout=1)
                    yield "data: update\n\n"
                    idle = 0
                except asyncio.TimeoutError:
                    idle += 1
                    if idle >= 15:           # keepalive roughly every 15s
                        yield ": keepalive\n\n"
                        idle = 0
        finally:
            bus.unregister(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


_ACTIVE_JOB_STATES = ("validating", "running", "pausing", "paused", "stopping")


async def _active_job_rows(session: AsyncSession) -> list[dict]:
    """Active jobs with per-job progress (processed / total, %, speed, downloaded)."""
    jobs = (
        await session.execute(
            select(Job).where(Job.state.in_(_ACTIVE_JOB_STATES)).order_by(Job.id.desc())
        )
    ).scalars().all()
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=_SPEED_WINDOW_SECONDS)
    agent_names = {
        w.id: w.name for w in (await session.execute(select(Worker))).scalars().all()
    }
    rows = []
    for job in jobs:
        targets = (
            await session.execute(select(JobTarget).where(JobTarget.job_id == job.id))
        ).scalars().all()
        if targets:
            spans = [t for t in targets if t.range_start is not None and t.range_end is not None]
            open_ended = any(t.range_end is None for t in targets)
            total = None if open_ended else sum(t.range_end - t.range_start + 1 for t in spans) or None
        elif job.range_end is not None and job.range_start is not None:
            total = job.range_end - job.range_start + 1
        else:
            total = None
        processed = (
            await session.execute(
                select(func.count()).select_from(Item)
                .where(Item.job_id == job.id).where(Item.status.not_in(_OPEN_STATUSES))
            )
        ).scalar_one()
        downloaded = (
            await session.execute(
                select(func.count()).select_from(Item)
                .where(Item.job_id == job.id).where(Item.status == ItemStatus.COMPLETED.value)
            )
        ).scalar_one()
        recent = (
            await session.execute(
                select(func.count()).select_from(Item)
                .where(Item.job_id == job.id)
                .where(Item.checked_at.is_not(None)).where(Item.checked_at >= cutoff)
            )
        ).scalar_one()
        rows.append({
            "job": job,
            "agent": agent_names.get(job.assigned_worker_id),
            "total": total,
            "processed": processed,
            "downloaded": downloaded,
            "percent": round(processed * 100 / total, 1) if total else None,
            "speed": round(recent / _SPEED_WINDOW_SECONDS, 2),
        })
    return rows


async def _failed_item_count(session: AsyncSession) -> int:
    items = (
        await session.execute(
            select(func.count()).select_from(Item).where(
                Item.status.in_(("failed", "rate_limited", "retry_wait"))
            )
        )
    ).scalar_one()
    blocks = (
        await session.execute(
            select(func.count()).select_from(RangeChunk).where(RangeChunk.status == "failed")
        )
    ).scalar_one()
    return items + blocks


@router.get("/fragments/jobs", response_class=HTMLResponse,
            dependencies=[Depends(require_role("viewer"))])
async def jobs_fragment(request: Request, session: AsyncSession = Depends(get_session)):
    return _page(request, "_jobs_table.html", {"rows": await _active_job_rows(session)})


async def _error_jobs(session: AsyncSession) -> list[dict]:
    """Jobs that have retryable errors (failed items and failed blocks), for the retry dropdown."""
    counts: dict[int, int] = {}
    for jid, n in (
        await session.execute(
            select(Item.job_id, func.count(Item.id))
            .where(Item.status.in_(("failed", "rate_limited", "retry_wait")))
            .group_by(Item.job_id)
        )
    ).all():
        counts[jid] = counts.get(jid, 0) + n
    for jid, n in (
        await session.execute(
            select(RangeChunk.job_id, func.count(RangeChunk.id))
            .where(RangeChunk.status == "failed")
            .group_by(RangeChunk.job_id)
        )
    ).all():
        counts[jid] = counts.get(jid, 0) + n
    if not counts:
        return []
    names = {
        jid: name
        for jid, name in (await session.execute(select(Job.id, Job.name).where(Job.id.in_(counts)))).all()
    }
    return [{"id": jid, "name": names.get(jid), "count": n} for jid, n in sorted(counts.items(), reverse=True)]


async def _all_jobs_brief(session: AsyncSession) -> list[dict]:
    jobs = (await session.execute(select(Job).order_by(Job.id.desc()))).scalars().all()
    return [{"id": j.id, "name": j.name} for j in jobs]


@router.get("/jobs", response_class=HTMLResponse, dependencies=[Depends(require_role("viewer"))])
async def jobs_page(request: Request, error: str = "", session: AsyncSession = Depends(get_session)):
    groups = (
        await session.execute(select(Group).where(Group.kind == "user").order_by(Group.id))
    ).scalars().all()
    return _page(request, "jobs.html", {
        "rows": await _active_job_rows(session),
        "error_jobs": await _error_jobs(session),
        "workers": [
            {"id": w.id, "name": w.name}
            for w in (
                await session.execute(
                    select(Worker).where(Worker.state == "online").order_by(Worker.name)
                )
            ).scalars().all()
        ],
        "failed_count": await _failed_item_count(session),
        "all_jobs": await _all_jobs_brief(session),
        "groups": [{"id": g.id, "name": g.name} for g in groups],
        "error": error,
    })


@router.post("/jobs/{job_id}/{action}", dependencies=[Depends(require_role("operator"))])
async def job_action(job_id: int, action: str, session: AsyncSession = Depends(get_session)):
    handler = _JOB_ACTIONS.get(action)
    if handler is None:
        raise HTTPException(status_code=404, detail="unknown action")
    try:
        await handler(job_id, session)
    except HTTPException:
        raise
    return RedirectResponse(url="/jobs", status_code=303)


def _build_targets(source, mode, values, range_from, range_to):
    """Return (resolved_source, [(range_start, range_end, url), ...]) or raise ValueError."""
    values = [v.strip() for v in values if v.strip()]
    targets: list[tuple] = []

    if source == "youtube":
        raise ValueError("YouTube пока не поддерживается")
    if source in SUPPORTED_MODES and mode not in SUPPORTED_MODES[source]:
        raise ValueError(f"Источник «{source}» не поддерживает режим «{mode}»")

    if mode == "id":
        if source not in NUMERIC_SOURCES:
            raise ValueError("Для режима «id» выберите источник kinescope или mock")
        for v in values:
            if not v.isdigit():
                raise ValueError(f"«{v}» — это не число")
            targets.append((int(v), int(v), None))
        resolved = source

    elif mode == "range":
        if source not in NUMERIC_SOURCES:
            raise ValueError("Диапазон работает с kinescope или mock")
        pairs = list(zip(range_from, range_to))
        for f, t in pairs:
            f, t = f.strip(), t.strip()
            if not f and not t:
                continue
            a = int(f) if f.isdigit() else 0
            b = int(t) if t.isdigit() else None
            if b is not None and b < a:
                raise ValueError(f"В диапазоне {a}–{t} конец меньше начала")
            targets.append((a, b, None))
        resolved = source

    elif mode == "link":
        resolved = None
        for url in values:
            src = source if source != "auto" else (source_from_url(url) or "")
            if src == "youtube":
                raise ValueError("YouTube пока не поддерживается")
            if src != "kinescope":
                raise ValueError(f"Не удалось определить источник для «{url}»")
            match = _KINESCOPE_ID.search(url)
            if not match:
                raise ValueError(f"В ссылке «{url}» нет числового ID")
            ident = int(match.group(1))
            targets.append((ident, ident, None))
            resolved = "kinescope"
    else:
        raise ValueError(f"Неизвестный режим «{mode}»")

    if not targets:
        raise ValueError("Заполните хотя бы одно поле ввода")
    open_ended = [t for t in targets if t[1] is None]
    if open_ended and len(targets) > 1:
        raise ValueError("Бесконечный диапазон должен быть единственной целью")
    return resolved, targets


async def _youtube_targets(urls: list[str]) -> list[tuple]:
    """Expand each YouTube URL (video or playlist) into (ext_id, ext_id, url) targets.

    A single video is parsed locally (no network). Only a playlist URL needs
    yt-dlp to list its videos, which requires the coordinator to reach YouTube.
    """
    targets: list[tuple] = []
    seen: set[str] = set()
    for u in urls:
        vid = youtube.video_id_from_url(u)
        if vid:
            videos = [{"id": vid, "url": "https://www.youtube.com/watch?v=" + vid, "title": None}]
        else:
            try:
                videos = await asyncio.to_thread(youtube.expand, u)
            except Exception as exc:  # noqa: BLE001 - surface a readable error to the UI
                raise ValueError(
                    f"Не удалось разобрать плейлист YouTube (нет доступа к YouTube?): {str(exc)[:120]}"
                ) from exc
        for v in videos:
            vid = v.get("id")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            ext = youtube.yt_external_id(vid)
            targets.append((ext, ext, v.get("url") or ("https://www.youtube.com/watch?v=" + vid)))
    if not targets:
        raise ValueError("В ссылке не найдено видео")
    return targets


@router.post("/add", dependencies=[Depends(require_role("operator"))])
async def add_submit(
    source: str = Form("auto"),
    mode: str = Form("link"),
    value: list[str] = Form(default=[]),
    range_from: list[str] = Form(default=[]),
    range_to: list[str] = Form(default=[]),
    name: str = Form(""),
    group_id: str = Form(""),
    worker_id: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    assigned = int(worker_id) if worker_id.isdigit() else None
    if assigned is not None and await session.get(Worker, assigned) is None:
        return RedirectResponse(url="/jobs?error=" + quote("выбранный агент не найден"), status_code=303)
    vals = [v.strip() for v in value if v.strip()]
    is_youtube = source == "youtube" or (
        mode == "link" and any(source_from_url(v) == "youtube" for v in vals)
    )
    try:
        if is_youtube:
            if mode != "link":
                raise ValueError("YouTube скачивается только по ссылке")
            targets = await _youtube_targets(vals)
            resolved_source = "youtube"
        else:
            resolved_source, targets = _build_targets(source, mode, value, range_from, range_to)
    except ValueError as exc:
        return RedirectResponse(url=f"/jobs?error={quote(str(exc))}", status_code=303)

    job = Job(
        name=name.strip() or None,
        source=resolved_source,
        target_group_id=int(group_id) if group_id.isdigit() else None,
        assigned_worker_id=assigned,
    )
    session.add(job)
    await session.flush()
    for a, b, url in targets:
        session.add(JobTarget(job_id=job.id, range_start=a, range_end=b, url=url))
    await session.commit()
    await start_job(job.id, session)
    return RedirectResponse(url="/jobs", status_code=303)


def _fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "—"
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_SORT_COLUMNS = {
    "date": Item.updated_at,
    "name": MediaMetadata.title,
    "duration": MediaMetadata.duration_seconds,
    "size": MediaMetadata.size_bytes,
    "server": Worker.name,
}


@router.get("/library", response_class=HTMLResponse, dependencies=[Depends(require_role("viewer"))])
async def library(
    request: Request,
    q: str = "",
    group: str = "all",
    source: str = "",
    server: str = "",
    sort: str = "date",
    order: str = "desc",
    session: AsyncSession = Depends(get_session),
):
    fav = await get_or_create_favorites(session)
    await session.commit()

    # Newest completed item per external identifier (a video appears once).
    latest = (
        select(func.max(Item.id).label("item_id"))
        .where(Item.status == ItemStatus.COMPLETED.value)
        .group_by(Item.external_id)
        .subquery()
    )
    stmt = (
        select(Item, MediaMetadata, Worker)
        .join(latest, latest.c.item_id == Item.id)
        .join(MediaMetadata, MediaMetadata.item_id == Item.id, isouter=True)
        .join(Worker, Worker.id == Item.worker_id, isouter=True)
    )

    q = q.strip()
    if q:
        filters = [MediaMetadata.title.ilike(f"%{q}%")]
        if q.isdigit():
            filters.append(Item.external_id == int(q))
        stmt = stmt.where(or_(*filters))
    if source:
        stmt = stmt.where(MediaMetadata.source == source)
    if server:
        stmt = stmt.where(Worker.name == server)

    # Group filter: "all" = everything, "fav" = favourites, or a numeric group id.
    filter_group_id = None
    if group == "fav":
        filter_group_id = fav.id
    elif group.isdigit():
        filter_group_id = int(group)
    if filter_group_id is not None:
        member = select(ItemGroup.item_id).where(ItemGroup.group_id == filter_group_id).subquery()
        stmt = stmt.join(member, member.c.item_id == Item.id)

    column = _SORT_COLUMNS.get(sort, Item.updated_at)
    stmt = stmt.order_by(column.asc() if order == "asc" else column.desc())

    rows = (await session.execute(stmt)).all()

    fav_ids = set(
        (
            await session.execute(select(ItemGroup.item_id).where(ItemGroup.group_id == fav.id))
        ).scalars().all()
    )
    items = [
        {
            "id": item.id,
            "external_id": item.external_id,
            "title": (meta.title if meta else None) or f"ID {item.external_id}",
            "size_bytes": meta.size_bytes if meta else None,
            "duration": _fmt_duration(meta.duration_seconds if meta else None),
            "source": (meta.source if meta else None) or "—",
            "worker": worker.name if worker else None,
            "fav": item.id in fav_ids,
        }
        for item, meta, worker in rows
    ]

    # Tabs: groups with counts; distinct sources for the source dropdown.
    all_groups = (await session.execute(select(Group).order_by(Group.id))).scalars().all()
    groups = []
    for g in all_groups:
        cnt = (
            await session.execute(
                select(func.count()).select_from(ItemGroup).where(ItemGroup.group_id == g.id)
            )
        ).scalar_one()
        groups.append({"id": g.id, "name": g.name, "kind": g.kind, "count": cnt})
    sources = [
        s for s in (
            await session.execute(
                select(MediaMetadata.source).where(MediaMetadata.source.is_not(None)).distinct()
            )
        ).scalars().all()
    ]
    servers = (
        await session.execute(
            select(Worker.name)
            .join(Item, Item.worker_id == Worker.id)
            .where(Item.status == ItemStatus.COMPLETED.value)
            .distinct()
            .order_by(Worker.name)
        )
    ).scalars().all()
    total = (
        await session.execute(
            select(func.count(func.distinct(Item.external_id))).where(
                Item.status == ItemStatus.COMPLETED.value
            )
        )
    ).scalar_one()

    return _page(
        request,
        "library.html",
        {
            "items": items,
            "q": q,
            "group": group,
            "source": source,
            "server": server,
            "sort": sort,
            "order": order,
            "groups": groups,
            "sources": sources,
            "servers": list(servers),
            "fav_id": fav.id,
            "total_count": total,
        },
    )


async def _library_order(session: AsyncSession) -> list[int]:
    """Item ids in the library's default order (newest completed per external_id)."""
    latest = (
        select(func.max(Item.id).label("item_id"))
        .where(Item.status == ItemStatus.COMPLETED.value)
        .group_by(Item.external_id)
        .subquery()
    )
    return list(
        (
            await session.execute(
                select(Item.id)
                .join(latest, latest.c.item_id == Item.id)
                .order_by(Item.updated_at.desc(), Item.id.desc())
            )
        ).scalars().all()
    )


@router.get("/player/{item_id}", response_class=HTMLResponse,
            dependencies=[Depends(require_role("viewer"))])
async def player(
    item_id: int, request: Request, t: float = 0,
    session: AsyncSession = Depends(get_session),
):
    """A real player page; the <video> element streams from /watch/{id}."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="item not found")
    meta = (
        await session.execute(select(MediaMetadata).where(MediaMetadata.item_id == item.id))
    ).scalars().first()
    worker = await session.get(Worker, item.worker_id) if item.worker_id else None

    # Neighbours in the library order (for prev/next).
    order = await _library_order(session)
    prev_id = next_id = None
    if item.id in order:
        i = order.index(item.id)
        if i > 0:
            prev_id = order[i - 1]
        if i < len(order) - 1:
            next_id = order[i + 1]

    # Favourite status.
    fav = await get_or_create_favorites(session)
    await session.commit()
    is_fav = (
        await session.execute(
            select(ItemGroup.item_id)
            .where(ItemGroup.group_id == fav.id)
            .where(ItemGroup.item_id == item.id)
        )
    ).first() is not None

    return _page(
        request,
        "watch.html",
        {
            "item_id": item.id,
            "external_id": item.external_id,
            "title": (meta.title if meta else None) or f"ID {item.external_id}",
            "size_bytes": meta.size_bytes if meta else None,
            "duration": meta.duration_seconds if meta else None,
            "worker": worker.name if worker else None,
            "prev_id": prev_id,
            "next_id": next_id,
            "is_fav": is_fav,
            "start_t": t if t and t > 0 else 0,
        },
    )


@router.get("/thumb/{item_id}", dependencies=[Depends(require_role("viewer"))])
async def thumbnail(item_id: int, session: AsyncSession = Depends(get_session)):
    """Proxy a cached JPEG thumbnail from the owning agent."""
    item = await session.get(Item, item_id)
    if item is None or item.worker_id is None:
        raise HTTPException(status_code=404, detail="item not available")
    worker = await session.get(Worker, item.worker_id)
    if worker is None or not worker.agent_url:
        raise HTTPException(status_code=404, detail="owning agent unknown")

    url = thumb_url(worker.agent_url, item.external_id)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            resp = await client.get(url, headers=agent_headers())
    except httpx.HTTPError:
        raise HTTPException(status_code=404, detail="thumbnail unavailable")
    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="thumbnail unavailable")
    return Response(
        content=resp.content,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/download/{item_id}", dependencies=[Depends(require_role("viewer"))])
async def download(item_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Proxy the file from its agent as an attachment (a real download)."""
    item = await session.get(Item, item_id)
    if item is None or item.worker_id is None:
        raise HTTPException(status_code=404, detail="item not available")
    worker = await session.get(Worker, item.worker_id)
    if worker is None or not worker.agent_url:
        raise HTTPException(status_code=404, detail="owning agent unknown")
    meta = (
        await session.execute(select(MediaMetadata).where(MediaMetadata.item_id == item.id))
    ).scalars().first()

    base = (meta.title if meta and meta.title else f"video_{item.external_id}")
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", base)[:120].strip() or f"video_{item.external_id}"

    url = file_url(worker.agent_url, item.external_id)
    client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0))
    try:
        resp = await client.send(client.build_request("GET", url, headers=agent_headers()), stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"agent unreachable: {exc}") from exc

    async def body():
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    headers = {"Content-Disposition": f'attachment; filename="{safe}.mp4"'}
    if "content-length" in resp.headers:
        headers["content-length"] = resp.headers["content-length"]
    return StreamingResponse(body(), status_code=resp.status_code,
                             media_type="video/mp4", headers=headers)


_STREAM_HEADERS = ("content-type", "content-length", "accept-ranges", "content-range")


@router.get("/watch/{item_id}", dependencies=[Depends(require_role("viewer"))])
async def watch(item_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Proxy the video from the agent that holds it, forwarding Range requests."""
    item = await session.get(Item, item_id)
    if item is None or item.worker_id is None:
        raise HTTPException(status_code=404, detail="item not available")
    worker = await session.get(Worker, item.worker_id)
    if worker is None or not worker.agent_url:
        raise HTTPException(status_code=404, detail="owning agent unknown")

    url = file_url(worker.agent_url, item.external_id)
    fwd = agent_headers()
    if "range" in request.headers:
        fwd["Range"] = request.headers["range"]

    # No read timeout (a video streams for as long as it plays) but do bound connect.
    client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0))
    try:
        resp = await client.send(client.build_request("GET", url, headers=fwd), stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"agent unreachable: {exc}") from exc

    async def body():
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    headers = {k: resp.headers[k] for k in _STREAM_HEADERS if k in resp.headers}
    return StreamingResponse(body(), status_code=resp.status_code, headers=headers)
