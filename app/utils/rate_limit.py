"""Lightweight in-memory sliding-window rate limiter for public endpoints."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding-window request limiter."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class GlobalCooldown:
    """Thread-safe global cooldown gate for expensive pipeline triggers."""

    def __init__(self, cooldown_seconds: int) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._last_trigger: float | None = None
        self._lock = threading.Lock()

    def check_and_mark(self) -> tuple[bool, int]:
        if self.cooldown_seconds <= 0:
            return True, 0
        now = time.monotonic()
        with self._lock:
            if self._last_trigger is not None:
                elapsed = now - self._last_trigger
                if elapsed < self.cooldown_seconds:
                    return False, max(1, int(self.cooldown_seconds - elapsed) + 1)
            self._last_trigger = now
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._last_trigger = None
