"""The generic MCP channel: list any server's tools and call them by schema."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from mira_engine.mcp import servers

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "echo_mcp.py"


@pytest.fixture(autouse=True)
def echo_server(monkeypatch: pytest.MonkeyPatch) -> None:
    def connection(name: str) -> dict:
        if name != "echo":
            raise ValueError(f"MCP server '{name}' is not configured")
        return {
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(FIXTURE)],
            "env": None,
        }

    monkeypatch.setattr(servers, "_connection", connection)


def test_list_tools_returns_schema_and_annotations() -> None:
    result = servers.list_tools("echo")

    assert result["ok"] is True
    assert result["timeout"] > 0
    by_name = {tool["name"]: tool for tool in result["tools"]}
    assert {"echo", "add", "slow_job", "big_output", "fail", "image"} <= set(by_name)
    assert by_name["add"]["input_schema"]["properties"]["a"]["type"] == "integer"
    assert by_name["fail"]["annotations"]["destructiveHint"] is True
    assert by_name["echo"]["description"] == "Return the text unchanged."


def test_call_tool_returns_text_and_structured_content() -> None:
    result = servers.call_tool("echo", "add", {"a": 2, "b": 3})

    assert result["ok"] is True
    assert result["is_error"] is False
    assert result["content"][0]["type"] == "text"
    assert "5" in result["content"][0]["text"]
    assert result["structured"] == {"sum": 5}


def test_call_tool_echoes_arguments() -> None:
    result = servers.call_tool("echo", "echo", {"text": "hello mcp"})

    assert result["ok"] is True
    assert result["content"] == [{"type": "text", "text": "hello mcp"}]


def test_tool_errors_are_reported_not_raised() -> None:
    result = servers.call_tool("echo", "fail", {"message": "expected failure"})

    assert result["ok"] is False
    assert result["is_error"] is True
    assert any("expected failure" in block.get("text", "") for block in result["content"])


def test_large_output_is_returned_intact() -> None:
    result = servers.call_tool("echo", "big_output", {"size": 1000})

    assert result["ok"] is True
    assert len(result["content"][0]["text"]) == 1000


def test_image_content_is_normalized() -> None:
    result = servers.call_tool("echo", "image", {})

    assert result["ok"] is True
    block = result["content"][0]
    assert block["type"] == "image"
    assert block["mime_type"] == "image/png"
    assert block["data"]


def test_resource_content_is_normalized() -> None:
    result = servers.call_tool("echo", "resources", {})

    assert result["ok"] is True
    blocks = result["content"]
    assert [block["type"] for block in blocks] == [
        "text",
        "resource_link",
        "resource",
        "resource",
    ]
    assert blocks[1]["uri"] == "file:///tmp/sample.txt"
    assert blocks[1]["name"] == "sample"
    assert blocks[2]["text"] == "embedded body"
    assert blocks[3]["blob"] == "AAEC"


def test_async_tools_are_awaited() -> None:
    result = servers.call_tool("echo", "async_echo", {"text": "later", "delay_ms": 10})

    assert result["ok"] is True
    assert result["content"] == [{"type": "text", "text": "later"}]


def test_unknown_tool_is_a_tool_error_not_a_crash() -> None:
    result = servers.call_tool("echo", "does_not_exist", {})

    assert result["ok"] is False
    assert result["is_error"] is True
    assert result["server"] == "echo"
    assert result["tool"] == "does_not_exist"
    assert result["error"]


def test_timeout_is_bounded() -> None:
    result = servers.call_tool("echo", "slow_job", {"seconds": 5}, timeout=1)

    assert result["ok"] is False
    assert "timed out" in result["error"]


def test_unknown_server_raises_value_error() -> None:
    with pytest.raises(ValueError):
        servers.list_tools("missing")


def test_server_startup_failure_returns_an_error_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        servers,
        "_connection",
        lambda name: {
            "transport": "stdio",
            "command": "/definitely/not/a/real/mcp-server",
            "args": [],
            "env": None,
        },
    )

    result = servers.list_tools("echo", timeout=5)

    assert result["ok"] is False
    assert result["tools"] == []
    assert result["error"]
