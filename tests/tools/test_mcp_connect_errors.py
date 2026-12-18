"""A failing HTTP MCP server must fail on its own, not cancel the caller."""

from __future__ import annotations

import asyncio
import sys
from contextlib import AsyncExitStack

import pytest
from aiohttp import web

from mira_engine.agent.tools.mcp import (
    connect_mcp_servers,
    mcp_status_snapshot,
    reset_mcp_status,
)
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.config.schema import MCPServerConfig
from mira_engine.mcp_hub.api import probe_server


@pytest.fixture
async def http_server():
    """Start a local server whose /unauthorized answers 401 and /hang never answers."""

    async def unauthorized(request: web.Request) -> web.Response:
        return web.Response(status=401, text="bad token")

    async def hang(request: web.Request) -> web.Response:
        await asyncio.sleep(30)
        return web.Response(status=500)

    app = web.Application()
    app.router.add_route("*", "/unauthorized", unauthorized)
    app.router.add_route("*", "/hang", hang)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    await runner.cleanup()


async def test_probe_reports_http_401_instead_of_cancelling(http_server: str) -> None:
    cfg = MCPServerConfig(url=f"{http_server}/unauthorized", headers={"Authorization": "Bearer nope"})

    result = await probe_server(cfg, timeout=10)

    assert result["ok"] is False
    assert "401" in result["error"]
    assert asyncio.current_task().cancelling() == 0


async def test_probe_timeout_still_applies(http_server: str) -> None:
    cfg = MCPServerConfig(url=f"{http_server}/hang")

    result = await probe_server(cfg, timeout=0.5)

    assert result == {"ok": False, "tools": [], "error": "no answer within 0.5s"}


async def test_one_rejected_server_does_not_stop_the_others(http_server: str) -> None:
    reset_mcp_status()
    servers = {
        "github": MCPServerConfig(url=f"{http_server}/unauthorized"),
        "later": MCPServerConfig(command="no-such-mcp-command"),
    }
    stack = AsyncExitStack()
    await stack.__aenter__()
    try:
        await connect_mcp_servers(servers, ToolRegistry(), stack)
    finally:
        await stack.aclose()

    status = mcp_status_snapshot()
    assert status["github"]["state"] == "failed"
    assert "401" in status["github"]["error"]
    # The loop went on to the next server after the rejected one.
    assert status["later"]["state"] == "failed"
    error = status["later"]["error"]
    assert error.startswith("FileNotFoundError:")
    # Windows CreateProcess reports the error code without the command name.
    expected = "[WinError 2]" if sys.platform == "win32" else "no-such-mcp-command"
    assert expected in error
