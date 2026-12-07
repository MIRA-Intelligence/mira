"""MCP connections reopen after a reconfigure and close in the task that opened them."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ChannelsConfig, ExecToolConfig
from mira_engine.providers.base import LLMProvider, LLMResponse
from mira_engine.session.manager import SessionManager


class _NoopProvider(LLMProvider):
    async def chat(self, *args, **kwargs) -> LLMResponse:
        return LLMResponse(content="ok")

    def get_default_model(self) -> str:
        return "dummy/default"


def _loop(tmp_path: Path) -> BaseAgentLoop:
    return BaseAgentLoop(
        bus=MessageBus(), provider=_NoopProvider(), workspace=tmp_path, model="dummy/default",
        channels_config=ChannelsConfig(), exec_config=ExecToolConfig(timeout=5),
        session_manager=SessionManager(tmp_path),
    )


def _fake_connect(events: list[tuple[str, object]]):
    @asynccontextmanager
    async def transport(name: str):
        events.append(("open", name, asyncio.current_task()))
        try:
            yield
        finally:
            events.append(("close", name, asyncio.current_task()))

    async def connect(servers, tools, stack, *, send_callback) -> None:
        for name in servers:
            await stack.enter_async_context(transport(name))

    return connect


async def test_connections_close_in_the_task_that_opened_them(monkeypatch, tmp_path: Path) -> None:
    events: list = []
    monkeypatch.setattr("mira_engine.agent.tools.mcp.connect_mcp_servers", _fake_connect(events))
    loop = _loop(tmp_path)
    loop._mcp_servers = {"time": object()}

    # A turn task connects; a different task (a settings change) releases.
    await asyncio.create_task(loop._connect_mcp())
    assert loop._mcp_connected is True
    await asyncio.create_task(loop._release_mcp())

    (_, _, opened_in), (_, _, closed_in) = events
    assert opened_in is closed_in
    assert loop._mcp_connected is False


async def test_next_turn_reconnects_after_servers_change(monkeypatch, tmp_path: Path) -> None:
    events: list = []
    monkeypatch.setattr("mira_engine.agent.tools.mcp.connect_mcp_servers", _fake_connect(events))
    loop = _loop(tmp_path)

    async def _process(msg, **kwargs):
        return None

    monkeypatch.setattr(loop, "_process_message", _process)
    msg = InboundMessage(channel="cli", sender_id="u", chat_id="direct", content="hi")

    await loop._dispatch_with_context(msg)  # nothing configured yet
    assert events == []

    # The MCP page installs a server: the runtime swap hands over the new set.
    await loop._release_mcp()
    loop._mcp_servers = {"time": object()}
    await loop._dispatch_with_context(msg)
    assert [e[:2] for e in events] == [("open", "time")]

    # Disabling it: the old connection closes, the next turn connects the new set.
    await loop._release_mcp()
    loop._mcp_servers = {"fetch": object()}
    await loop._dispatch_with_context(msg)
    assert [e[:2] for e in events] == [("open", "time"), ("close", "time"), ("open", "fetch")]
    await loop.close_mcp()
    assert events[-1][:2] == ("close", "fetch")
