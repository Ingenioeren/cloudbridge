"""Async token-bucket bandwidth limiter so background transfers don't saturate home internet."""

from __future__ import annotations

import asyncio
import time


class BandwidthLimiter:
    """Shared async token-bucket rate limiter across all concurrent transfer workers."""

    def __init__(self, max_mbps: float = 0.0) -> None:
        self._lock = asyncio.Lock()
        self._bytes_per_sec = (max_mbps * 1_000_000.0 / 8.0) if max_mbps > 0 else 0.0
        self._capacity = max(self._bytes_per_sec * 2.0, 256 * 1024) if self._bytes_per_sec > 0 else 0.0
        self._tokens = self._capacity
        self._last_refill = time.monotonic()

    @property
    def enabled(self) -> bool:
        return self._bytes_per_sec > 0

    def set_limit_mbps(self, max_mbps: float) -> None:
        self._bytes_per_sec = (max_mbps * 1_000_000.0 / 8.0) if max_mbps > 0 else 0.0
        self._capacity = max(self._bytes_per_sec * 2.0, 256 * 1024) if self._bytes_per_sec > 0 else 0.0
        self._tokens = min(self._tokens, self._capacity)
        self._last_refill = time.monotonic()

    async def acquire(self, num_bytes: int) -> None:
        if not self.enabled or num_bytes <= 0:
            return

        remaining = float(num_bytes)
        while remaining > 0:
            async with self._lock:
                if not self.enabled:
                    return
                now = time.monotonic()
                elapsed = max(0.0, now - self._last_refill)
                self._tokens = min(self._capacity, self._tokens + elapsed * self._bytes_per_sec)
                self._last_refill = now

                take = min(self._tokens, remaining)
                self._tokens -= take
                remaining -= take

                if remaining <= 0:
                    return

                wait_for = min(remaining, self._capacity) / self._bytes_per_sec
            await asyncio.sleep(min(wait_for, 1.0))
