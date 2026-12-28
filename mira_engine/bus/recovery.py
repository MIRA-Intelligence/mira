"""One-shot controls for the foreground model request. Never store prompts here."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any
from uuid import uuid4


class ModelRecovery:
    def __init__(self, publish: Callable[[dict], Awaitable[None]]):
        self.publish = publish
        self.owner = asyncio.current_task()
        self.snapshot: dict[str, Any] | None = None
        self._answer: asyncio.Future[str | None] | None = None

    async def wait(self, *, delay: float | None = None, **details: Any) -> str | None:
        """A timed backoff or a pause. Cancellation propagates to the owning turn."""
        self._answer = asyncio.get_running_loop().create_future()
        deadline = time.monotonic() + delay if delay is not None else None
        self.snapshot = {
            "id": uuid4().hex, "paused": delay is None and not details.get("waiting"),
            "deadline": deadline, **details,
        }
        try:
            await self.publish(self.status())
            try:
                async with asyncio.timeout(delay):
                    return await self._answer
            except TimeoutError:
                return None
        finally:
            self._answer = None
            self.snapshot = None

    def status(self) -> dict[str, Any]:
        assert self.snapshot is not None
        data = self.snapshot.copy()
        deadline = data.pop("deadline", None)
        if deadline is not None:
            data["seconds"] = max(0, deadline - time.monotonic())
        return data

    def resolve(self, request_id: str, model: str | None) -> bool:
        if (not self.snapshot or self.snapshot["id"] != request_id
                or self._answer is None or self._answer.done()):
            return False
        if model is not None and (not isinstance(model, str) or model not in self.snapshot.get("models", [])):
            return False
        self._answer.set_result(model)
        return True


current_recovery: ContextVar[ModelRecovery | None] = ContextVar("model_recovery", default=None)


def foreground_recovery() -> ModelRecovery | None:
    recovery = current_recovery.get()
    if recovery and recovery.owner is asyncio.current_task():
        return recovery
    return None
