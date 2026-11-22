"""Metrics storage via heartbeat, and idempotent progress (recovery)."""


def _register(client, name="agent-01"):
    return client.post(
        "/api/workers/register", json={"name": name, "agent_url": "http://a1:8100"}
    ).json()["id"]


def test_heartbeat_stores_metrics_shown_on_dashboard(client):
    wid = _register(client)
    client.post(
        f"/api/workers/{wid}/heartbeat",
        json={
            "cpu_percent": 42.0,
            "ram_used_mb": 2048,
            "ram_total_mb": 8192,
            "disk_free_gb": 123.4,
            "active_downloads": 2,
        },
    )
    # Server metrics now live on the dashboard (the Servers page was removed).
    r = client.get("/")
    assert r.status_code == 200
    assert "42" in r.text          # cpu percent rendered
    assert "123.4" in r.text       # disk free rendered


def test_heartbeat_renews_only_the_active_chunk(client, raw_sql):
    """An abandoned chunk (not reported active) must not be kept alive by heartbeat."""
    wid = _register(client)
    client.post("/add", data={"source": "mock", "mode": "id", "value": "5", "name": "x"})
    lease = client.post(
        f"/api/workers/{wid}/lease", json={"worker_id": wid, "lease_seconds": 30}
    ).json()
    cid = lease["chunk_id"]

    def expiry():
        return raw_sql("SELECT lease_expires_at FROM range_chunks WHERE id=?", (cid,))[0][0]

    exp0 = expiry()
    # Heartbeat without naming the chunk -> its lease is NOT renewed (can expire).
    client.post(f"/api/workers/{wid}/heartbeat", params={"lease_seconds": 300}, json={})
    assert expiry() == exp0
    # Heartbeat naming the chunk as active -> lease pushed further out.
    client.post(
        f"/api/workers/{wid}/heartbeat", params={"lease_seconds": 300}, json={"active_chunk_id": cid}
    )
    assert expiry() > exp0


def test_progress_is_idempotent(client, raw_sql):
    job = client.post("/api/jobs", json={"range_start": 5, "range_end": 5, "chunk_size": 1}).json()
    client.post(f"/api/jobs/{job['id']}/start")
    wid = _register(client)
    lease = client.post(
        f"/api/workers/{wid}/lease", json={"worker_id": wid, "lease_seconds": 120}
    ).json()

    body = {
        "chunk_id": lease["chunk_id"],
        "next_id": 6,
        "items": [{"external_id": 5, "status": "completed", "title": "clip"}],
    }
    client.post(f"/api/workers/{wid}/progress", json=body)
    client.post(f"/api/workers/{wid}/progress", json=body)  # duplicate delivery

    count = raw_sql("SELECT COUNT(*) FROM items WHERE external_id = 5")[0][0]
    assert count == 1  # no duplicate row despite at-least-once delivery


def test_heartbeat_persists_extended_metrics(client, raw_sql):
    """Disk totals, IO rates, uptime and lifetime counters land in worker_metrics."""
    wid = _register(client)
    client.post(
        f"/api/workers/{wid}/heartbeat",
        json={
            "cpu_percent": 10.0,
            "disk_free_gb": 50.0,
            "disk_total_gb": 500.0,
            "load_avg": 0.42,
            "net_in_bps": 1024.0,
            "net_out_bps": 512.0,
            "disk_read_bps": 2048.0,
            "disk_write_bps": 256.0,
            "uptime_s": 3720,
            "errors_total": 3,
            "retries_total": 11,
        },
    )
    row = raw_sql(
        "SELECT disk_total_gb, load_avg, net_in_bps, net_out_bps, disk_read_bps,"
        " disk_write_bps, uptime_s, errors_total, retries_total"
        " FROM worker_metrics WHERE worker_id=?",
        (wid,),
    )[0]
    assert row == (500.0, 0.42, 1024.0, 512.0, 2048.0, 256.0, 3720, 3, 11)
