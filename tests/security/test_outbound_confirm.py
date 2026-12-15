"""In-turn outbound confirmation broker (security/outbound_confirm.py)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from mira_engine.security.outbound import OutboundRequest, TurnScope
from mira_engine.security.outbound_confirm import ConfirmBroker

TURN = TurnScope(session_key="ui:a", channel="ui", chat_id="a", sensitivity="sensitive")
REQ = OutboundRequest(tool="web_search", kind="network", target="api.tavily.com", summary="q")


def _broker(delivered: bool = True) -> tuple[ConfirmBroker, list[dict[str, Any]]]:
    broker, frames = ConfirmBroker(), []

    async def sender(turn: TurnScope, frame: dict[str, Any]) -> bool:
        frames.append(frame)
        return delivered

    broker.set_sender(sender)
    return broker, frames


async def test_no_window_means_deny() -> None:
    assert await ConfirmBroker().ask(TURN, REQ, 5) is False
    broker, _ = _broker(delivered=False)
    assert await broker.ask(TURN, REQ, 5) is False


async def test_resolve_answers_the_waiting_call() -> None:
    broker, frames = _broker()
    task = asyncio.create_task(broker.ask(TURN, REQ, 5))
    await asyncio.sleep(0)
    frame = frames[0]
    assert frame["tool"] == "web_search" and frame["expires_at"] > 0
    assert broker.resolve(frame["confirmation_id"], True, chat_id="a")
    assert await task is True
    assert not broker.resolve(frame["confirmation_id"], True)  # answered once


async def test_another_chat_cannot_answer() -> None:
    broker, frames = _broker()
    task = asyncio.create_task(broker.ask(TURN, REQ, 0.2))
    await asyncio.sleep(0)
    assert not broker.resolve(frames[0]["confirmation_id"], True, chat_id="b")
    assert await task is False


async def test_timeout_means_deny() -> None:
    broker, _ = _broker()
    assert await broker.ask(TURN, REQ, 0.01) is False


@pytest.mark.parametrize("cancel", [
    lambda b: b.cancel_session("ui:a"),
    lambda b: b.cancel_chat("ui", "a"),
    lambda b: b.cancel_all(),
])
async def test_stop_or_closed_window_denies(cancel) -> None:
    broker, _ = _broker()
    task = asyncio.create_task(broker.ask(TURN, REQ, 5))
    await asyncio.sleep(0)
    cancel(broker)
    assert await task is False


async def test_a_failing_sender_is_a_deny() -> None:
    broker = ConfirmBroker()

    async def sender(turn: TurnScope, frame: dict[str, Any]) -> bool:
        raise ConnectionResetError

    broker.set_sender(sender)
    assert await broker.ask(TURN, REQ, 5) is False
