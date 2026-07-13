"""Adaptive concurrency — computed from real system resources (psutil), and
kept SEPARATE per engine (HTTP vs. browser) rather than one fixed number
shared by both.

This directly targets a bug found and reported (not fixed) in sprint 2:
siemens.com and industrybuying.com needed the browser for 11/11 discovered
candidates, and the *same* 10-way concurrency pool tuned for cheap HTTP
fetches was reused for browser navigation — 10 concurrent Chromium tabs
competing for 4 CPU cores, measured live at 70.5s and 50.0s respectively
(both 2.5-3.5x over the 20s JS-heavy target). HTTP work is I/O-bound and
scales fine to a high fixed concurrency; a Chromium tab rendering a real page
is CPU-bound and does not.
"""
import os

import psutil

# A rendering Chromium tab realistically costs ~150-300MB resident and real
# CPU during layout/paint/script execution — verified against this machine's
# actual behavior isn't done per-tab here (that needs a live multi-tab
# profiling run, out of scope for this sprint), so the RAM-based bound below
# is a conservative published-range estimate, not a measured constant; the
# CPU-based bound is the one with real measurement behind it (sprint-2's
# 70.5s/50.0s data on a 4-core box).
_EST_MB_PER_BROWSER_TAB = 250
_MAX_BROWSER_CONCURRENCY_HARD_CAP = 8


def recommended_http_concurrency(default: int = 10) -> int:
    """HTTP fetches are I/O-bound — concurrency is limited by the remote
    server and our own connection pool (utils/http_client.py caps at 50
    connections), not by local CPU. No strong reason to deviate from the
    sprint-2-benchmarked default (measured: 6/10/16 workers -> 10 was the
    fastest of the three) purely from local system state.
    """
    return default


def recommended_browser_concurrency() -> int:
    """CPU-bound (real rendering work per tab) -> scale with actual cores,
    not a fixed number tuned for HTTP. Also respects available RAM so a
    memory-constrained box doesn't get told to open 8 tabs it can't hold.
    """
    cpu_count = psutil.cpu_count(logical=True) or os.cpu_count() or 4
    # Leave one core for the event loop / parse pool / OS — matches how
    # _PARSE_POOL already reasons about this machine's core budget.
    cpu_based = max(1, cpu_count - 1)

    available_mb = psutil.virtual_memory().available / (1024 * 1024)
    ram_based = max(1, int(available_mb / _EST_MB_PER_BROWSER_TAB))

    return max(1, min(cpu_based, ram_based, _MAX_BROWSER_CONCURRENCY_HARD_CAP))


def system_snapshot() -> dict:
    """For observability — attach to per-request metrics so "why did the
    engine pick concurrency=N" is answerable from the logs, not a mystery."""
    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "cpu_count": psutil.cpu_count(logical=True) or os.cpu_count() or 0,
        "ram_available_mb": round(psutil.virtual_memory().available / (1024 * 1024), 1),
        "ram_percent_used": psutil.virtual_memory().percent,
    }
