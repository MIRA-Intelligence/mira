"""Short-lived, display-only command tails. Never part of the chat event stream."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import Context
from dataclasses import dataclass

from mira_engine.security import outbound


@dataclass
class _Preview:
    owner: tuple[str, str, str]  # chat, workflow run, turn
    scope: outbound.TurnScope
    streams: dict[str, str]
    expiry: asyncio.TimerHandle


class CommandOutputs:
    """Only the authenticated details view can request a preview by its opaque ID."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, _Preview] = OrderedDict()

    def discard(self, key: str) -> None:
        if entry := self._entries.pop(key, None):
            entry.expiry.cancel()

    async def update(self, key: str, owner: tuple[str, str, str], streams: dict[str, str]) -> bool:
        scope = await asyncio.to_thread(outbound.get_turn)
        self.discard(key)
        if scope.sensitive or not scope.attended or scope.channel != "ui":
            return False
        if len(self._entries) >= 32:
            self._entries.popitem(last=False)[1].expiry.cancel()
        # A timer must not keep the writer's context (including its chat) alive.
        expiry = asyncio.get_running_loop().call_later(600, self.discard, key, context=Context())
        self._entries[key] = _Preview(owner, scope, streams, expiry)
        return True

    async def read(self, key: str, owner: tuple[str, str, str]) -> dict[str, str] | None:
        entry = self._entries.get(key)
        if not entry or entry.owner != owner:
            return None
        # Reading a vault item can make a formerly ordinary conversation private.
        if await asyncio.to_thread(outbound.is_marked, session_key=entry.scope.session_key,
                                   project_dir=entry.scope.project_dir or None):
            self.discard(key)
            return None
        latest = self._entries.get(key)
        return latest.streams if latest and latest.owner == owner and latest.scope == entry.scope else None
