"""Lightweight per-request performance metrics.

One Metrics instance per incoming /scrape request, tracked via a contextvar so
agents/browser code can record into it without threading a parameter through
every function signature. Never touches the public API response — logged as
a single structured line per request. No external dependency.
"""

import time
import logging
import contextvars
from contextlib import contextmanager

logger = logging.getLogger("metrics")

_current: "contextvars.ContextVar[Metrics | None]" = contextvars.ContextVar("metrics", default=None)


class Metrics:
    __slots__ = ("_start", "timings", "counters")

    def __init__(self):
        self._start = time.perf_counter()
        self.timings: dict[str, float] = {}
        self.counters: dict[str, int] = {}

    def add_timing(self, name: str, ms: float) -> None:
        self.timings[name] = self.timings.get(name, 0.0) + ms

    def incr(self, name: str, by: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + by

    def set_first_result_time(self) -> None:
        if "time_to_first_result_ms" not in self.timings:
            self.timings["time_to_first_result_ms"] = self.total_ms

    def mark_last_result(self) -> None:
        """Overwritten on every result — whichever call happens last (by
        construction, since results only ever get appended, never re-ordered)
        ends up holding the true time-to-last-result when the request finishes."""
        self.timings["time_to_last_result_ms"] = self.total_ms

    @property
    def total_ms(self) -> float:
        return (time.perf_counter() - self._start) * 1000

    def summary(self) -> dict:
        out = {
            "request_total_ms": round(self.total_ms, 1),
            **{k: round(v, 1) for k, v in self.timings.items()},
            **self.counters,
        }
        extracted = self.counters.get("extracted_count")
        if extracted:
            out["products_per_sec"] = round(extracted / (self.total_ms / 1000), 2)
        attempted = self.counters.get("discovered_count") or self.counters.get("queued_count")
        if attempted:
            out["success_rate_pct"] = round(100 * (extracted or 0) / attempted, 1)
        try:
            from resilience.adaptive_concurrency import system_snapshot
            out["system"] = system_snapshot()
        except Exception:
            pass
        return out


def start() -> Metrics:
    """Create a fresh Metrics for the current async task and make it current."""
    m = Metrics()
    _current.set(m)
    return m


def current() -> "Metrics | None":
    return _current.get()


@contextmanager
def timer(name: str):
    """Time a block; adds to the current request's Metrics if one is active. No-ops otherwise."""
    t0 = time.perf_counter()
    try:
        yield
    finally:
        m = _current.get()
        if m is not None:
            m.add_timing(name, (time.perf_counter() - t0) * 1000)


def incr(name: str, by: int = 1) -> None:
    m = _current.get()
    if m is not None:
        m.incr(name, by)


def add_timing(name: str, ms: float) -> None:
    m = _current.get()
    if m is not None:
        m.add_timing(name, ms)


def mark_first_result() -> None:
    m = _current.get()
    if m is not None:
        m.set_first_result_time()


def mark_last_result() -> None:
    m = _current.get()
    if m is not None:
        m.mark_last_result()


def log(url: str = "") -> None:
    m = _current.get()
    if m is not None:
        logger.info(f"[METRICS] {url} {m.summary()}")
