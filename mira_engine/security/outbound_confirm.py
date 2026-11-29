"""Ask the user, mid-turn, whether one outbound action may go ahead.

The turn waits inside the tool call. The answer cannot come back as a chat
message (turns are serialized, so it would queue behind the turn that waits
for it); the UI channel resolves it straight from its WebSocket handler.
Anything other than an explicit allow (no Mira window open, timeout, /stop)
counts as deny.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable

from loguru import logger

from mira_engine.security.outbound import OutboundRequest, TurnScope

# Delivers a request frame to the session's Mira window; False when none is open.
Sender = Callable[[TurnScope, dict[str, Any]], Awaitable[bool]]


class ConfirmBroker:
    def __init__(self) -> None:
        self._sender: Sender | None = None
        self._pending: dict[str, tuple[TurnScope, asyncio.Future[bool]]] = {}
        self._frames: dict[str, dict[str, Any]] = {}

    def set_sender(self, sender: Sender | None) -> None:
        self._sender = sender

    def sender_is(self, sender: Sender) -> bool:
        return self._sender == sender

    async def ask(self, turn: TurnScope, req: OutboundRequest, timeout: float) -> bool:
        if self._sender is None:
            return False
        confirmation_id = uuid.uuid4().hex
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[confirmation_id] = (turn, future)
        frame = {**req.payload(), "confirmation_id": confirmation_id,
                 "expires_at": int((time.time() + timeout) * 1000)}
        self._frames[confirmation_id] = frame
        try:
            try:
                delivered = await self._sender(turn, frame)
            except Exception as exc:  # noqa: BLE001 - a broken socket is a deny
                logger.warning("Cannot deliver the outbound confirmation request: {}", exc)
                delivered = False
            if not delivered:
                return False
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            return False
        finally:
            self._pending.pop(confirmation_id, None)
            self._frames.pop(confirmation_id, None)

    def resolve(self, confirmation_id: str, allow: bool, *, chat_id: str | None = None) -> bool:
        """Answer a request; ``chat_id`` must match the chat that was asked."""
        entry = self._pending.get(confirmation_id)
        if entry is None or entry[1].done():
            return False
        if chat_id is not None and entry[0].chat_id != chat_id:
            return False
        entry[1].set_result(bool(allow))
        return True

    def pending_frames(self, channel: str, chat_id: str) -> list[dict[str, Any]]:
        """Open requests for a chat, to show again in a window that binds to it later."""
        return [self._frames[cid] for cid, (turn, future) in list(self._pending.items())
                if turn.channel == channel and turn.chat_id == chat_id and not future.done()
                and cid in self._frames]

    def _deny_where(self, match: Callable[[TurnScope], bool]) -> None:
        for turn, future in list(self._pending.values()):
            if match(turn) and not future.done():
                future.set_result(False)

    def cancel_session(self, session_key: str) -> None:
        """Deny everything a session is waiting on (/stop)."""
        self._deny_where(lambda turn: turn.session_key == session_key)

    def cancel_chat(self, channel: str, chat_id: str) -> None:
        """Deny everything asked of a chat whose window went away."""
        self._deny_where(lambda turn: turn.channel == channel and turn.chat_id == chat_id)

    def cancel_all(self) -> None:
        self._deny_where(lambda _turn: True)


broker = ConfirmBroker()
