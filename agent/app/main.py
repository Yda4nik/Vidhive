"""Vidhive agent — backend worker that checks identifiers and downloads files.

On startup it registers with the coordinator and runs the lease loop in the
background. It also serves downloaded files from local storage so the
coordinator/web can stream them.
"""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

from app.checker import Checker, target_dir
from app.coordinator_client import CoordinatorClient
from app.core.config import get_settings
from app.ratelimit import AsyncRateLimiter
from app.worker import WorkerRunner


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)

    http = httpx.AsyncClient(timeout=settings.check_timeout)
    client = CoordinatorClient(settings.coordinator_url, agent_token=settings.agent_token)
    limiter = AsyncRateLimiter(settings.rate_limit_rps)
    checker = Checker(settings, http, limiter=limiter)
    runner = WorkerRunner(settings, client, checker)
    # Every network retry (429/5xx/timeout backoff) bumps the runner's counter,
    # which the heartbeat then reports as retries_total.
    checker.retry_hook = lambda: setattr(runner, "_retries_total", runner._retries_total + 1)
    app.state.runner = runner
    task = asyncio.create_task(runner.run())
    try:
        yield
    finally:
        runner.stop()
        task.cancel()
        await http.aclose()
        await client.aclose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Vidhive Agent", version="0.3.0", lifespan=lifespan)

    def require_token(request: Request) -> None:
        """File endpoints are reachable from the network (on a public IP for an
        SSH-deployed agent), so when a token is configured the caller — the
        coordinator — must present it. Without a configured token nothing changes."""
        token = settings.agent_token
        if not token:
            return
        given = request.headers.get("X-Agent-Token", "")
        if not hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    async def health() -> dict:
        runner: WorkerRunner | None = getattr(app.state, "runner", None)
        return {
            "status": "ok",
            "service": "agent",
            "worker_name": settings.worker_name,
            "worker_id": getattr(runner, "worker_id", None),
            "coordinator_url": settings.coordinator_url,
        }

    @app.get("/files/{external_id}", dependencies=[Depends(require_token)])
    async def get_file(external_id: int):
        """Serve the downloaded video for streaming by the coordinator/web."""
        directory = target_dir(settings.storage_path, external_id)
        for candidate in sorted(directory.glob("video.*")):
            if candidate.suffix != ".part":
                return FileResponse(candidate)
        raise HTTPException(status_code=404, detail="file not found on this agent")

    @app.get("/thumb/{external_id}", dependencies=[Depends(require_token)])
    async def get_thumb(external_id: int):
        """Serve a cached JPEG thumbnail extracted from the video via ffmpeg."""
        directory = target_dir(settings.storage_path, external_id)
        video = next(
            (c for c in sorted(directory.glob("video.*")) if c.suffix != ".part"),
            None,
        )
        if video is None:
            raise HTTPException(status_code=404, detail="file not found on this agent")

        thumb = directory / "thumb.jpg"
        if not thumb.exists() or thumb.stat().st_size == 0 or thumb.stat().st_mtime < video.stat().st_mtime:
            for seek in ("2", "0"):
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-loglevel", "error", "-ss", seek,
                    "-i", str(video), "-vframes", "1", "-vf", "scale=480:-2", "-q:v", "4", str(thumb),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
                if thumb.exists() and thumb.stat().st_size > 0:
                    break
        if thumb.exists() and thumb.stat().st_size > 0:
            return FileResponse(
                thumb,
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=86400"},
            )
        raise HTTPException(status_code=404, detail="thumbnail unavailable")

    @app.delete("/files/{external_id}", dependencies=[Depends(require_token)])
    async def delete_file(external_id: int) -> dict:
        """Delete the stored video directory for this identifier (frees disk)."""
        import shutil

        directory = target_dir(settings.storage_path, external_id)
        existed = directory.exists()
        if existed:
            shutil.rmtree(directory, ignore_errors=True)
        return {"deleted": existed, "external_id": external_id}

    return app


app = create_app()
