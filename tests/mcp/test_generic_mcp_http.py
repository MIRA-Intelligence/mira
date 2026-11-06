"""The generic MCP HTTP endpoints: any server, any tool, no UI knowledge."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from aiohttp import web

from mira_engine.channels.ui import UiChannel
from mira_engine.mcp import servers as mcp_servers
from test_segmentation_http import ui_channel  # noqa: F401 - shared fixture


def _request(*, name: str = "echo", tool: str = "", body: dict | None = None):
    request = MagicMock(spec=web.Request)
    request.match_info = {"name": name}
    if tool:
        request.match_info["tool"] = tool
    if body is not None:
        from unittest.mock import AsyncMock

        request.json = AsyncMock(return_value=body)
    return request


async def test_tools_endpoint_returns_the_schema(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mcp_servers,
        "list_tools",
        lambda name: {
            "ok": True,
            "server": name,
            "transport": "stdio",
            "tools": [
                {
                    "name": "add",
                    "description": "Add two integers.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"a": {"type": "integer"}},
                    },
                    "annotations": {"readOnlyHint": True},
                }
            ],
        },
    )

    response = await ui_channel._handle_mcp_server_tools(_request())

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["tools"][0]["name"] == "add"
    assert payload["tools"][0]["input_schema"]["properties"]["a"]["type"] == "integer"


async def test_unknown_server_is_404(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(name: str) -> dict:
        raise ValueError(f"MCP server '{name}' is not configured")

    monkeypatch.setattr(mcp_servers, "list_tools", missing)

    response = await ui_channel._handle_mcp_server_tools(_request(name="missing"))

    assert response.status == 404


async def test_call_endpoint_passes_arguments_and_timeout(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}

    def fake_call(name, tool, arguments, *, timeout):
        seen.update({"name": name, "tool": tool, "arguments": arguments, "timeout": timeout})
        return {"ok": True, "server": name, "tool": tool, "is_error": False, "content": [{"type": "text", "text": "5"}]}

    monkeypatch.setattr(mcp_servers, "call_tool", fake_call)

    response = await ui_channel._handle_mcp_server_tool_call(
        _request(tool="add", body={"arguments": {"a": 2, "b": 3}, "timeout": 7})
    )

    assert response.status == 200
    assert seen == {"name": "echo", "tool": "add", "arguments": {"a": 2, "b": 3}, "timeout": 7.0}
    assert json.loads(response.text)["content"][0]["text"] == "5"


async def test_tool_level_failure_is_502_with_payload(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mcp_servers,
        "call_tool",
        lambda *args, **kwargs: {
            "ok": False,
            "server": "echo",
            "tool": "fail",
            "is_error": True,
            "error": "boom",
            "content": [],
        },
    )

    response = await ui_channel._handle_mcp_server_tool_call(
        _request(tool="fail", body={"arguments": {}})
    )

    assert response.status == 502
    assert json.loads(response.text)["error"] == "boom"


async def test_arguments_must_be_an_object(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = []
    monkeypatch.setattr(mcp_servers, "call_tool", lambda *a, **k: called.append(1))

    response = await ui_channel._handle_mcp_server_tool_call(
        _request(tool="add", body={"arguments": [1, 2]})
    )

    assert response.status == 400
    assert called == []


async def test_timeout_must_be_numeric(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_servers, "call_tool", lambda *a, **k: {"ok": True})

    response = await ui_channel._handle_mcp_server_tool_call(
        _request(tool="add", body={"arguments": {}, "timeout": "soon"})
    )

    assert response.status == 400
