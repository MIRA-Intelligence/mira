"""Transient, content-free UI updates for the foreground writer."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from loguru import logger

Phase = Literal["selecting", "model", "receiving", "retry", "tool"]
Reporter = Callable[[Phase, int], Awaitable[None]]
_report: ContextVar[Callable[[Phase], Awaitable[None]] | None] = ContextVar("foreground_activity", default=None)


@contextmanager
def live_activity(send: Reporter | None) -> Iterator[None]:
    owner = asyncio.current_task()
    fragments = 0
    last_sent = None

    async def publish(phase: Phase) -> None:
        nonlocal fragments, last_sent
        # Context variables are inherited by child tasks. Background workers
        # must never keep a stalled foreground request looking busy.
        if asyncio.current_task() is not owner or send is None:
            return
        if phase == "receiving":
            fragments += 1
            now = time.monotonic()
            if last_sent is not None and now - last_sent < 2:
                return
            last_sent = now
        else:
            fragments, last_sent = 0, None
        try:
            await send(phase, fragments)
        except Exception as exc:
            logger.debug("UI activity unavailable ({})", type(exc).__name__)

    token = _report.set(publish if send else None)
    try:
        yield
    finally:
        _report.reset(token)


async def report_activity(phase: Phase) -> None:
    if report := _report.get():
        await report(phase)
