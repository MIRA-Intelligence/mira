"""Pending questions and forms waiting for an answer from a UI client.

The agent tool blocks on a future; the UI answers over HTTP. Keeping this in one
small broker means the same mechanism serves ``ask_user``, schema-driven MCP
forms and destructive-tool confirmation, and no chat-history entry is invented
while the turn is paused.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


interaction_workflow_run: ContextVar[str | None] = ContextVar("interaction_workflow_run", default=None)


@dataclass
class PendingInteraction:
    id: str
    kind: str
    session_id: str
    payload: dict[str, Any]
    future: asyncio.Future[Any] = field(repr=False)
    created_at: float = field(default_factory=time.time)


class InteractionBroker:
    """Process-local registry of questions the agent is waiting on."""

    def __init__(self) -> None:
        self._pending: dict[str, PendingInteraction] = {}

    def create(
        self,
        *,
        kind: str,
        session_id: str,
        payload: dict[str, Any],
    ) -> PendingInteraction:
        if run_id := interaction_workflow_run.get():
            payload["workflow_run_id"] = run_id
        interaction_id = f"int-{uuid.uuid4().hex[:16]}"
        pending = PendingInteraction(
            id=interaction_id,
            kind=kind,
            session_id=session_id,
            payload=payload,
            future=asyncio.get_running_loop().create_future(),
        )
        self._pending[interaction_id] = pending
        return pending

    async def wait(self, interaction_id: str, *, timeout: float | None = None) -> Any:
        pending = self._pending.get(interaction_id)
        if pending is None:
            raise KeyError(interaction_id)
        try:
            return await asyncio.wait_for(pending.future, timeout=timeout)
        finally:
            self._pending.pop(interaction_id, None)

    def resolve(self, interaction_id: str, response: Any) -> bool:
        pending = self._pending.get(interaction_id)
        if pending is None or pending.future.done():
            return False
        pending.future.set_result(response)
        return True

    def unavailable(self, interaction_id: str) -> None:
        pending = self._pending.get(interaction_id)
        if pending and not pending.future.done():
            pending.future.set_exception(RuntimeError("This UI cannot display the interaction. Ask in chat instead."))

    def discard(self, interaction_id: str) -> None:
        pending = self._pending.pop(interaction_id, None)
        if pending is not None and not pending.future.done():
            pending.future.cancel()

    def cancel_session(self, session_id: str) -> int:
        """Drop every question belonging to a session that is no longer active."""
        ids = [key for key, item in self._pending.items() if item.session_id == session_id]
        for interaction_id in ids:
            self.discard(interaction_id)
        return len(ids)

    def pending_for_session(self, session_id: str) -> list[PendingInteraction]:
        return [item for item in self._pending.values() if item.session_id == session_id]


#: One broker per engine process. UI and agent tools run in the same process.
INTERACTIONS = InteractionBroker()
