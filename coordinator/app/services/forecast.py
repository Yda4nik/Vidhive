"""Disk-fill forecast from the agent metrics history.

A plain least-squares line over "used space" samples of the last hour. The answer
is shown only when the trend is real enough (enough samples, decent R², a slope
that actually fills the disk) — otherwise the UI shows nothing rather than a
nonsense "disk full in 3 minutes" from noise.
"""

from __future__ import annotations

import math


MIN_SAMPLES = 10          # fewer points than that: no verdict
MIN_SPAN_S = 300          # shorter window than 5 minutes: too noisy
MIN_R2 = 0.5              # below this the line explains nothing
MAX_ETA_S = 30 * 24 * 3600  # "in 40 days" is not a useful warning


def disk_forecast(samples: list[tuple[float, float]], total_gb: float) -> dict | None:
    """samples: (t_monotonic_seconds, used_gb), oldest first. Returns None or
    {"rate_gb_h": ..., "eta_s": ...} — when the disk fills (used reaches total)."""
    if len(samples) < MIN_SAMPLES or total_gb <= 0:
        return None
    (t0, _), (_, t_end) = samples[0], samples[-1]
    span = t_end - t0
    if span < MIN_SPAN_S:
        return None

    n = len(samples)
    xs = [t - t0 for t, _ in samples]
    ys = [u for _, u in samples]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx                    # GB per second
    intercept = my - slope * mx

    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    if r2 < MIN_R2 or slope <= 0:
        return None

    remaining = total_gb - (slope * (t_end - t0) + intercept)
    if remaining <= 0:                   # already full (or over): say it now
        return {"rate_gb_h": round(slope * 3600, 1), "eta_s": 0}
    eta = remaining / slope
    if not math.isfinite(eta) or eta > MAX_ETA_S:
        return None
    return {"rate_gb_h": round(slope * 3600, 1), "eta_s": int(eta)}
