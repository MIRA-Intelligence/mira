import socket
import uuid
from unittest.mock import AsyncMock

import pytest
from mcp import types

from mira_engine.cli import desktop_session
from mira_engine.config.schema import MCPServerConfig
from mira_engine.mcp_hub import lazy


def test_desktop_does_not_replace_existing_listener(monkeypatch):
    monkeypatch.setenv("MIRA_DESKTOP_SESSION", str(uuid.uuid4()))
    monkeypatch.setattr(desktop_session, "_instance", "")
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        selected = desktop_session.reserve("127.0.0.1", port)
        with desktop_session.take_listener() as listener:
            assert selected != port
            assert listener.getsockname() == ("127.0.0.1", selected)


@pytest.mark.asyncio
async def test_cached_bundle_revalidates_definitions_before_execution(monkeypatch):
    from mira_engine.agent.tools import mcp

    cfg = MCPServerConfig(command="python", bundle="mr")
    t = types.Tool(name="predict", inputSchema={"type": "object"})
    live = AsyncMock()
    live.list_tools.return_value = types.ListToolsResult(tools=[t])
    connect = AsyncMock(return_value=live)
    monkeypatch.setattr(mcp, "connect_mcp_session", connect)
    lazy.save("mr", cfg, [t], [], [])
    session = lazy.cached("mr", cfg)
    assert (await session.list_tools()).tools == [t]
    connect.assert_not_called()
    await session.call_tool("predict", arguments={})
    live.call_tool.assert_awaited_once()
    assert lazy.cached("mr", cfg.model_copy(update={"permission": "blocked"})) is None
    live.list_tools.return_value = types.ListToolsResult(tools=[])
    with pytest.raises(RuntimeError, match="definitions changed"):
        await session.call_tool("predict", arguments={})
    live.call_tool.assert_awaited_once()
    assert lazy.cached("mr", cfg) is None


def test_drain_includes_background_jobs_and_bundle_install():
    from types import SimpleNamespace

    active = SimpleNamespace(running=True)
    agent = SimpleNamespace(
        _active_tasks={}, _processing_lock=SimpleNamespace(locked=lambda: False),
        subagents=SimpleNamespace(get_running_count=lambda: 0), _bg_registry=SimpleNamespace(list=lambda: [active]),
    )
    api = SimpleNamespace(installing=False)
    channels = SimpleNamespace(channels={"ui": SimpleNamespace(_mcp_api=api)})
    assert desktop_session.busy(agent, channels)
    active.running = False
    assert not desktop_session.busy(agent, channels)
    api.installing = True
    assert desktop_session.busy(agent, channels)


@pytest.mark.asyncio
async def test_deferred_literature_tools_remain_visible_after_dev_integration(monkeypatch):
    from contextlib import AsyncExitStack
    from types import SimpleNamespace

    from mira_engine.agent.tools import mcp
    from mira_engine.agent.tools.registry import ToolRegistry

    definition = types.Tool(
        name="lookup", inputSchema={"type": "object", "properties": {"q": {"type": "string"}}},
    )
    session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[definition])),
        list_resources=AsyncMock(return_value=SimpleNamespace(resources=[])),
        list_prompts=AsyncMock(return_value=SimpleNamespace(prompts=[])),
    )
    connect = AsyncMock()
    monkeypatch.setattr(mcp, "connect_mcp_session", connect)
    monkeypatch.setattr(mcp, "_mcp_status", {})
    async with AsyncExitStack() as stack:
        await mcp.connect_mcp_servers(
            {"library": MCPServerConfig(command="mock", permission="auto")},
            ToolRegistry(), stack, deferred=session,
        )
    connect.assert_not_awaited()
    state = mcp.mcp_status_snapshot()["library"]
    assert state["state"] == "idle"
    assert state["literature_tools"] == [
        {"server": "library", "tool": "mcp_library_lookup", "original": "lookup", "field": "q"},
    ]
