"""Worker runner — the agent's main loop.

Registers with the coordinator, then repeatedly leases a chunk and processes its
identifiers in small batches, reporting progress (a ``next_id`` checkpoint) after
each batch so a crash never loses more than one batch of work.
"""

from __future__ import annotations

import asyncio
import logging
import time

from app.checker import Checker
from app.coordinator_client import CoordinatorClient
from app.core.config import Settings
from app.egress import EgressManager
from vidhive_common.enums import ItemStatus
from vidhive_common.schemas import (
    ChunkLease,
    DownloadProgress,
    Heartbeat,
    ItemResult,
    ProgressReport,
    WorkerRegister,
)

log = logging.getLogger("vidhive.agent")


_VPN_HOSTS = ("youtube.com", "youtu.be", "googlevideo.com")


def needs_vpn(template: str | None) -> bool:
    """Does this job's source need the VPN route? (Only YouTube does.) Unknown = keep the route."""
    if not template:
        return True
    t = template.lower()
    return any(h in t for h in _VPN_HOSTS) or not t.startswith("http")


class WorkerRunner:
    def __init__(self, settings: Settings, client: CoordinatorClient, checker: Checker) -> None:
        self.settings = settings
        self.client = client
        self.checker = checker
        self.worker_id: int | None = None
        self._sem = asyncio.Semaphore(settings.threads)
        self._stop = asyncio.Event()
        self._active_checks = 0
        self._active_downloads = 0
        self._active_chunk_id: int | None = None
        # external_id -> (title, percent) for downloads in flight; shown on the dashboard.
        self._progress: dict[int, tuple[str | None, float | None]] = {}
        # Lifetime counters since agent start (reported in the heartbeat).
        self._errors_total = 0
        self._retries_total = 0
        self._started_at = time.monotonic()
        # Previous psutil counters, to turn cumulative values into per-second rates.
        self._prev_net: tuple[float, float, float] | None = None   # (t, bytes_in, bytes_out)
        self._prev_io: tuple[float, float, float] | None = None    # (t, read_bytes, write_bytes)
        # Leaves the VPN route for the direct one when the VPN cannot do the job (see egress.py).
        self.egress = EgressManager()

    # -- lifecycle ---------------------------------------------------------- #
    async def register(self) -> int:
        payload = WorkerRegister(
            name=self.settings.worker_name,
            agent_url=self.settings.advertised_url(),
            agent_version="0.3.0",
            threads=self.settings.threads,
            storage_path=self.settings.storage_path,
        )
        self.worker_id = await self.client.register(payload)
        log.info("registered as worker_id=%s (%s)", self.worker_id, self.settings.worker_name)
        return self.worker_id

    def stop(self) -> None:
        self._stop.set()

    async def _register_with_retry(self) -> None:
        """Keep trying to register until the coordinator answers (it may still be
        starting up, applying migrations)."""
        while not self._stop.is_set():
            try:
                await self.register()
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("registration failed, retrying in %ss: %s",
                            self.settings.poll_interval, exc)
                await self._sleep(self.settings.poll_interval)

    async def run(self) -> None:
        await self._register_with_retry()
        if self._stop.is_set():
            return
        hb_task = asyncio.create_task(self._heartbeat_loop())
        try:
            await self._lease_loop()
        finally:
            hb_task.cancel()

    # -- loops -------------------------------------------------------------- #
    async def _lease_loop(self) -> None:
        assert self.worker_id is not None
        wait = self.settings.poll_interval
        while not self._stop.is_set():
            try:
                chunk = await self.client.lease(self.worker_id, self.settings.lease_seconds)
            except Exception as exc:  # noqa: BLE001 - keep the agent alive on transient errors
                log.warning("lease failed: %s", exc)
                await self._sleep(self.settings.poll_interval)
                continue

            if chunk is None:
                # No work: ask less and less often (1 s, 1.6 s, 2.6 s ... up to poll_max_interval).
                await self._sleep(wait)
                wait = min(wait * 1.6, self.settings.poll_max_interval)
                continue

            wait = self.settings.poll_interval
            await self.process_chunk(chunk)

    def _collect_metrics(self) -> Heartbeat:
        hb = Heartbeat(
            active_checks=self._active_checks,
            active_downloads=self._active_downloads,
            active_chunk_id=self._active_chunk_id,
            errors_total=self._errors_total,
            retries_total=self._retries_total,
            uptime_s=int(time.monotonic() - self._started_at),
            downloads=[
                DownloadProgress(
                    external_id=i, title=title,
                    percent=round(pct, 1) if pct is not None else None,
                )
                for i, (title, pct) in list(self._progress.items())
            ],
        )
        try:
            import os

            import psutil

            hb.cpu_percent = psutil.cpu_percent(interval=None)
            vm = psutil.virtual_memory()
            hb.ram_used_mb = round(vm.used / 1048576, 1)
            hb.ram_total_mb = round(vm.total / 1048576, 1)
            path = self.settings.storage_path if os.path.isdir(self.settings.storage_path) else "/"
            usage = psutil.disk_usage(path)
            hb.disk_free_gb = round(usage.free / 1073741824, 2)
            hb.disk_total_gb = round(usage.total / 1073741824, 2)
            if hasattr(os, "getloadavg"):
                try:
                    hb.load_avg = round(os.getloadavg()[0], 2)
                except OSError:
                    pass  # e.g. a host without /proc/loadavg
            now = time.monotonic()
            try:
                n = psutil.net_io_counters()
                dt = now - self._prev_net[0] if self._prev_net else 0.0
                if self._prev_net and dt >= 1:
                    hb.net_in_bps = max(0.0, round((n.bytes_recv - self._prev_net[1]) / dt))
                    hb.net_out_bps = max(0.0, round((n.bytes_sent - self._prev_net[2]) / dt))
                self._prev_net = (now, n.bytes_recv, n.bytes_sent)
            except Exception:  # noqa: BLE001 - rates are best-effort
                pass
            try:
                io = psutil.disk_io_counters()
                dt = now - self._prev_io[0] if self._prev_io else 0.0
                if self._prev_io and dt >= 1 and io is not None:
                    hb.disk_read_bps = max(0.0, round((io.read_bytes - self._prev_io[1]) / dt))
                    hb.disk_write_bps = max(0.0, round((io.write_bytes - self._prev_io[2]) / dt))
                if io is not None:
                    self._prev_io = (now, io.read_bytes, io.write_bytes)
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001 - metrics are best-effort
            log.debug("metrics collection failed: %s", exc)
        return hb

    async def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            await self._sleep(self.settings.heartbeat_interval)
            if self.worker_id is None:
                continue
            try:
                await self.client.heartbeat(
                    self.worker_id, self._collect_metrics(), self.settings.lease_seconds
                )
            except Exception as exc:  # noqa: BLE001
                log.debug("heartbeat failed: %s", exc)

    # -- chunk processing --------------------------------------------------- #
    async def process_chunk(self, chunk: ChunkLease) -> None:
        assert self.worker_id is not None
        start = chunk.next_id
        end = chunk.range_end
        batch = self.settings.progress_batch
        log.info("chunk %s: processing %s..%s", chunk.chunk_id, start, end)
        self._active_chunk_id = chunk.chunk_id
        try:
            if not needs_vpn(chunk.target_template):
                # The VPN is only there for sites that are blocked here (YouTube). Everything else
                # is faster and more reliable on the direct route.
                await self.egress.fall_back(self.egress.generation, reason="this source does not need the VPN")
            await self._process_chunk_body(chunk, start, end, batch)
        finally:
            self._active_chunk_id = None  # released: heartbeat stops renewing it
            await self.egress.restore()    # the task is done: back to the VPN

    async def _process_chunk_body(self, chunk, start, end, batch) -> None:
        cur = start
        while cur <= end and not self._stop.is_set():
            batch_end = min(cur + batch, end + 1)  # exclusive
            tasks = [
                asyncio.ensure_future(self._safe_handle(i, chunk.target_template))
                for i in range(cur, batch_end)
            ]
            reported: set[asyncio.Future] = set()
            pending = set(tasks)
            try:
                while pending:
                    # Wait for the whole batch, but report what is finished at least every
                    # partial_report_seconds: one slow download must not hold back the rest.
                    _, pending = await asyncio.wait(
                        pending, timeout=self.settings.partial_report_seconds
                    )
                    ready = [t for t in tasks if t.done() and t not in reported]
                    if not ready:
                        continue
                    reported.update(ready)
                    # The checkpoint moves only when the whole batch is done; earlier reports
                    # just record items (the coordinator stores them idempotently).
                    next_id = batch_end if not pending else cur
                    try:
                        proceed = await self.client.progress(
                            self.worker_id,
                            ProgressReport(chunk_id=chunk.chunk_id, next_id=next_id,
                                           items=[t.result() for t in ready]),
                        )
                    except Exception as exc:  # noqa: BLE001
                        # Includes 409 (lease lost: another agent owns the chunk now) — either
                        # way stop; the chunk returns to the queue and is handled elsewhere.
                        log.warning("progress report failed: %s", exc)
                        return
                    if proceed is False:      # explicit stop signal only
                        log.info("chunk %s: job paused/stopped — stopping", chunk.chunk_id)
                        return  # the coordinator already released the chunk with its checkpoint
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
            cur = batch_end

        if not self._stop.is_set():
            try:
                await self.client.complete(self.worker_id, chunk.chunk_id)
                log.info("chunk %s: complete", chunk.chunk_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("complete failed: %s", exc)

    async def _safe_handle(self, external_id: int, template: str | None = None) -> ItemResult:
        """_handle_id that never raises: an unexpected error becomes a failed item, so one bad
        identifier cannot take the whole chunk (or the agent's loop) down."""
        try:
            return await self._handle_id(external_id, template)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("id %s failed unexpectedly: %s", external_id, exc)
            self._errors_total += 1
            return ItemResult(external_id=external_id, status=ItemStatus.FAILED, error=str(exc)[:200])

    async def _handle_id(self, external_id: int, template: str | None = None) -> ItemResult:
        async with self._sem:
            self._active_checks += 1
            try:
                gen = self.egress.generation
                result = await self.checker.check(external_id, template)
                if result.status == ItemStatus.RETRY_WAIT and await self.egress.fall_back(gen):
                    result = await self.checker.check(external_id, template)   # same check, direct route
            finally:
                self._active_checks -= 1

            if result.status == ItemStatus.FOUND and self.settings.enable_download:
                self._active_downloads += 1
                self._progress[external_id] = (result.title, None)

                def report(pct, _id=external_id, _title=result.title):
                    self._progress[_id] = (_title, pct)

                try:
                    gen = self.egress.generation
                    try:
                        file = await self.checker.download(external_id, result, on_progress=report)
                    except Exception:  # noqa: BLE001 - the VPN may be the reason; try the direct route
                        if not await self.egress.fall_back(gen):
                            raise
                        file = await self.checker.download(external_id, result, on_progress=report)
                    result.status = ItemStatus.COMPLETED
                    result.size_bytes = file.size_bytes or result.size_bytes
                    result.mime_type = file.mime_type or result.mime_type
                    result.storage_path = file.path
                except Exception as exc:  # noqa: BLE001 - a failed download is not fatal
                    result.status = ItemStatus.FAILED
                    result.error = str(exc)[:200]
                    self._errors_total += 1
                finally:
                    self._active_downloads -= 1
                    self._progress.pop(external_id, None)
            return result

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
