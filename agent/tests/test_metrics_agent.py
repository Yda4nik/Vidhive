"""Extended heartbeat metrics: disk totals, rates from psutil deltas, counters."""

import sys
import time
from types import SimpleNamespace

from app.core.config import Settings
from app.worker import WorkerRunner


class _FakePsutil:
    """Stands in for the psutil module with fixed counter values."""

    recv, sent = 1000, 500
    read, write = 4000, 2000

    @staticmethod
    def cpu_percent(interval=None):
        return 7.5

    @staticmethod
    def virtual_memory():
        return SimpleNamespace(used=512 * 1048576, total=2048 * 1048576)

    @staticmethod
    def disk_usage(path):
        return SimpleNamespace(free=10 * 1073741824, total=100 * 1073741824)

    @staticmethod
    def net_io_counters():
        return SimpleNamespace(bytes_recv=_FakePsutil.recv, bytes_sent=_FakePsutil.sent)

    @staticmethod
    def disk_io_counters():
        return SimpleNamespace(read_bytes=_FakePsutil.read, write_bytes=_FakePsutil.write)


def _runner():
    settings = Settings(worker_name="agent-t", threads=2)
    return WorkerRunner(settings, client=None, checker=None)


def test_collect_metrics_first_call_reports_levels_without_rates(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", _FakePsutil)
    r = _runner()
    hb = r._collect_metrics()

    assert hb.cpu_percent == 7.5
    assert hb.ram_used_mb == 512.0 and hb.ram_total_mb == 2048.0
    assert hb.disk_free_gb == 10.0 and hb.disk_total_gb == 100.0
    assert hb.uptime_s >= 0
    assert hb.net_in_bps is None and hb.disk_read_bps is None  # no previous snapshot yet
    assert hb.errors_total == 0 and hb.retries_total == 0


def test_collect_metrics_rates_from_counter_deltas(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", _FakePsutil)
    r = _runner()
    now = time.monotonic()
    # Seed snapshots as if 5 seconds ago the counters were 500/250 and 2000/1000 lower.
    r._prev_net = (now - 5.0, _FakePsutil.recv - 500, _FakePsutil.sent - 250)
    r._prev_io = (now - 5.0, _FakePsutil.read - 2000, _FakePsutil.write - 1000)

    hb = r._collect_metrics()

    assert hb.net_in_bps == 100        # 500 B over ~5 s
    assert hb.net_out_bps == 50
    assert hb.disk_read_bps == 400
    assert hb.disk_write_bps == 200


def test_error_counter_increments_and_is_reported(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", _FakePsutil)
    r = _runner()
    r._errors_total += 3
    r._retries_total += 5

    hb = r._collect_metrics()
    assert hb.errors_total == 3 and hb.retries_total == 5
