"""Timing helpers: monotonic clock, backoff, and frame hashing."""

from __future__ import annotations

import hashlib
import time


class Clock:
    """Injectable clock so schedulers/tests can control time."""

    def __init__(self, now_fn=time.monotonic):
        self._now = now_fn

    def now(self) -> float:
        return self._now()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class RateLimiter:
    """Allow at most `max_calls` per `period` seconds."""

    def __init__(self, max_calls: int = 1, period: float = 1.0, clock: Clock | None = None):
        self.max_calls = max(1, int(max_calls))
        self.period = float(period)
        self.clock = clock or Clock()
        self._calls: list[float] = []

    def allow(self) -> bool:
        t = self.clock.now()
        self._calls = [c for c in self._calls if t - c < self.period]
        if len(self._calls) >= self.max_calls:
            return False
        self._calls.append(t)
        return True

    def wait_time(self) -> float:
        if len(self._calls) < self.max_calls:
            return 0.0
        return max(0.0, self.period - (self.clock.now() - self._calls[0]))

    def reset(self) -> None:
        self._calls.clear()


def hash_bytes(data: bytes) -> str:
    return hashlib.blake2b(data, digest_size=8).hexdigest()


def backoff_delays(base: float, attempts: int, cap: float = 5.0) -> list[float]:
    out = []
    for i in range(attempts):
        out.append(min(cap, base * (2 ** i)))
    return out
