"""Injectable clock.

The daemon never calls time.time() directly. Tests (and the TASKPARKING_CLOCK
env var) swap in a FakeClock so timer parks and expiry run in milliseconds.
"""

from __future__ import annotations

import asyncio
import os
import time


class Clock:
    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class FakeClock(Clock):
    """A clock that only moves when told to. sleep() yields to the loop once."""

    def __init__(self, start: float = 1_700_000_000.0):
        self._now = start

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def set(self, t: float) -> None:
        self._now = t

    async def sleep(self, seconds: float) -> None:
        # Don't actually wait; let other coroutines run.
        await asyncio.sleep(0)


def clock_from_env() -> Clock:
    """TASKPARKING_CLOCK=fake:<epoch> -> FakeClock; anything else -> real clock."""
    spec = os.environ.get("TASKPARKING_CLOCK", "")
    if spec.startswith("fake"):
        _, _, start = spec.partition(":")
        return FakeClock(float(start) if start else 1_700_000_000.0)
    return Clock()
