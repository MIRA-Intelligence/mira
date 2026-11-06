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


async def test_timeout_must_be_positive_and_finite(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = []
    monkeypatch.setattr(mcp_servers, "call_tool", lambda *a, **k: called.append(1))

    for value in (0, -1, True, float("nan"), float("inf")):
        response = await ui_channel._handle_mcp_server_tool_call(
            _request(tool="add", body={"arguments": {}, "timeout": value})
        )
        assert response.status == 400, value
    assert called == []


async def test_call_defaults_arguments_to_an_empty_object(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}

    def fake_call(name, tool, arguments, *, timeout):
        seen.update({"arguments": arguments, "timeout": timeout})
        return {"ok": True, "server": name, "tool": tool, "is_error": False, "content": []}

    monkeypatch.setattr(mcp_servers, "call_tool", fake_call)

    response = await ui_channel._handle_mcp_server_tool_call(
        _request(tool="image", body={"timeout": "7"})
    )

    assert response.status == 200
    assert seen == {"arguments": {}, "timeout": 7.0}


async def test_call_uses_the_server_timeout_when_omitted(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}
    monkeypatch.setattr(mcp_servers, "default_timeout", lambda name: 3600.0)

    def fake_call(name, tool, arguments, *, timeout):
        seen.update({"timeout": timeout})
        return {"ok": True, "server": name, "tool": tool, "is_error": False, "content": []}

    monkeypatch.setattr(mcp_servers, "call_tool", fake_call)

    response = await ui_channel._handle_mcp_server_tool_call(
        _request(tool="add", body={"arguments": {}})
    )

    assert response.status == 200
    assert seen == {"timeout": 3600.0}


async def test_call_unknown_server_is_404(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*args, **kwargs):
        raise ValueError("MCP server 'missing' is not configured")

    monkeypatch.setattr(mcp_servers, "call_tool", missing)

    response = await ui_channel._handle_mcp_server_tool_call(
        _request(name="missing", tool="add", body={"arguments": {}})
    )

    assert response.status == 404
    assert json.loads(response.text)["error"].startswith("MCP server 'missing'")


async def test_invalid_json_body_is_400(ui_channel: UiChannel) -> None:
    from unittest.mock import AsyncMock

    request = _request(tool="add")
    request.json = AsyncMock(side_effect=ValueError("not json"))

    response = await ui_channel._handle_mcp_server_tool_call(request)

    assert response.status == 400
    assert json.loads(response.text)["error"] == "invalid JSON body"


async def test_tools_startup_failure_is_502(
    ui_channel: UiChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mcp_servers,
        "list_tools",
        lambda name: {"ok": False, "server": name, "tools": [], "error": "no such command"},
    )

    response = await ui_channel._handle_mcp_server_tools(_request())

    assert response.status == 502
    assert json.loads(response.text)["error"] == "no such command"
