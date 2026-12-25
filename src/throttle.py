from __future__ import annotations

import asyncio
import time


class BandwidthLimiter:
    """Async token-bucket bandwidth limiter with live runtime limit updates."""

    def __init__(
        self,
        rate_bps: float | int | None = None,
        *,
        burst_bytes: float | int | None = None,
    ) -> None:
        if rate_bps is not None and rate_bps < 0:
            raise ValueError("rate_bps must be non-negative")
        if burst_bytes is not None and burst_bytes <= 0:
            raise ValueError("burst_bytes must be positive")

        self._explicit_burst: float | None = float(burst_bytes) if burst_bytes is not None else None
        self._rate_bps: float | None = None if (rate_bps is None or rate_bps == 0) else float(rate_bps)
        self._burst_bytes: float = self._compute_burst(self._rate_bps)
        self._tokens: float = 0.0
        self._last_refill: float = time.monotonic()
        self._lock = asyncio.Lock()
        self._wake_event = asyncio.Event()

    def _compute_burst(self, rate: float | None) -> float:
        if rate is None:
            return 0.0
        if self._explicit_burst is not None:
            return self._explicit_burst
        return max(1.0, rate * 0.25)

    @property
    def rate_bps(self) -> float | None:
        return self._rate_bps

    @property
    def is_limited(self) -> bool:
        return self._rate_bps is not None

    @property
    def burst_bytes(self) -> float:
        return self._burst_bytes

    def set_limit(
        self,
        rate_bps: float | int | None,
        *,
        burst_bytes: float | int | None = None,
    ) -> None:
        if rate_bps is not None and rate_bps < 0:
            raise ValueError("rate_bps must be non-negative")
        if burst_bytes is not None and burst_bytes <= 0:
            raise ValueError("burst_bytes must be positive")

        self._refill_locked()
        if burst_bytes is not None:
            self._explicit_burst = float(burst_bytes)
        self._rate_bps = None if (rate_bps is None or rate_bps == 0) else float(rate_bps)
        self._burst_bytes = self._compute_burst(self._rate_bps)
        if self._rate_bps is None:
            self._tokens = 0.0
        else:
            self._tokens = min(self._tokens, self._burst_bytes)

        old_event = self._wake_event
        self._wake_event = asyncio.Event()
        old_event.set()

    def _refill_locked(self) -> None:
        now = time.monotonic()
        elapsed = max(0.0, now - self._last_refill)
        self._last_refill = now
        if self._rate_bps is not None:
            self._tokens = min(self._burst_bytes, self._tokens + elapsed * self._rate_bps)

    @staticmethod
    async def _wait_interruptible(
        wait_seconds: float,
        wake_event: asyncio.Event,
        pause_event: asyncio.Event | None,
    ) -> None:
        if wait_seconds <= 0 or wake_event.is_set():
            return
        if pause_event is not None and pause_event.is_set():
            return
        if pause_event is None:
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=wait_seconds)
            except TimeoutError:
                pass
            return

        wake_task = asyncio.create_task(wake_event.wait())
        pause_task = asyncio.create_task(pause_event.wait())
        try:
            await asyncio.wait(
                (wake_task, pause_task),
                timeout=wait_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            wake_task.cancel()
            pause_task.cancel()
            await asyncio.gather(wake_task, pause_task, return_exceptions=True)

    async def acquire(
        self,
        num_bytes: int,
        *,
        pause_event: asyncio.Event | None = None,
    ) -> None:
        if num_bytes <= 0 or self._rate_bps is None:
            return

        remaining = float(num_bytes)
        while remaining > 0:
            if pause_event is not None and pause_event.is_set():
                return
            async with self._lock:
                if pause_event is not None and pause_event.is_set():
                    return
                if self._rate_bps is None:
                    return
                self._refill_locked()
                if self._tokens >= remaining:
                    self._tokens -= remaining
                    return
                if self._tokens > 0:
                    remaining -= self._tokens
                    self._tokens = 0.0

                slice_bytes = min(
                    remaining,
                    max(1.0, self._burst_bytes * 0.4),
                    max(1.0, self._rate_bps * 0.1),
                )
                wait_seconds = slice_bytes / self._rate_bps
                wake_event = self._wake_event

                await self._wait_interruptible(wait_seconds, wake_event, pause_event)

                if pause_event is not None and pause_event.is_set():
                    return
                if self._rate_bps is None:
                    return
                self._refill_locked()
                if self._tokens > 0:
                    take = min(remaining, self._tokens)
                    self._tokens -= take
                    remaining -= take


async def acquire_limiters(
    num_bytes: int,
    *limiters: BandwidthLimiter | None,
    pause_event: asyncio.Event | None = None,
) -> None:
    if num_bytes <= 0:
        return
    active = [lim for lim in limiters if lim is not None and lim.is_limited]
    if not active:
        return
    if len(active) == 1:
        await active[0].acquire(num_bytes, pause_event=pause_event)
        return
    await asyncio.gather(
        *(lim.acquire(num_bytes, pause_event=pause_event) for lim in active)
    )
