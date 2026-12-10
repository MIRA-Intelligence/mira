"""PR-20 Wave 4 regression tests: hotfix cleanup, dedup, redaction, and static hygiene."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from mira_engine.agent.context import ContextBuilder
from mira_engine.agent.runner import AgentRunner, AgentRunSpec
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.registry import TOOL_ERROR_HINT, ToolRegistry
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.config.schema import Config
from mira_engine.config.ui_runtime import apply_ui_runtime_update
from mira_engine.observability import _context, diagnostic_context
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from mira_engine.session.manager import Session, sanitize_tool_pairs
from mira_server.spawner.launcher import read_engine_python


@pytest.mark.asyncio
async def test_exec_tool_no_longer_spawns_probe_shell_command(tmp_path: Path) -> None:
    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (b"hello\n", b"")
    mock_proc.returncode = 0

    with (
        patch("asyncio.create_subprocess_shell", side_effect=AssertionError("probe must not be called")),
        patch.object(ExecTool, "_spawn", return_value=mock_proc) as mock_spawn,
    ):
        tool = ExecTool(working_dir=str(tmp_path))
        result = await tool.execute(command="echo hello")

    assert "hello" in result
    assert mock_spawn.call_count == 1


def test_unified_sanitize_tool_pairs_drops_orphan_tools_and_incomplete_groups() -> None:
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "orphan_0", "content": "stray"},
        {
            "role": "assistant",
            "content": "checking",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "tool", "tool_call_id": "orphan_1", "content": "extra stray"},
        {
            "role": "assistant",
            "content": "partial",
            "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "a", "arguments": "{}"}},
                {"id": "c3", "type": "function", "function": {"name": "b", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c2", "content": "only one"},
    ]
    cleaned = sanitize_tool_pairs(messages)
    assert [m["role"] for m in cleaned] == ["user", "assistant", "tool", "assistant"]
    assert cleaned[2]["tool_call_id"] == "c1"
    assert cleaned[3] == {"role": "assistant", "content": "partial"}
    assert ContextBuilder._sanitize_tool_pairs(messages) == cleaned
    assert Session._strip_incomplete_tool_calls(messages) == cleaned


class _FailingTool(Tool):
    @property
    def name(self) -> str:
        return "fail_once"

    @property
    def description(self) -> str:
        return "returns an Error string"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> str:
        return "Error: bad input"


class _DummyProvider(LLMProvider):
    async def chat(self, *args, **kwargs) -> LLMResponse:
        return LLMResponse(content="done")

    def get_default_model(self) -> str:
        return "dummy/model"


@pytest.mark.asyncio
async def test_runner_does_not_append_tool_error_hint_twice() -> None:
    registry = ToolRegistry()
    registry.register(_FailingTool())
    runner = AgentRunner(provider=_DummyProvider())
    spec = AgentRunSpec(
        model="dummy/model",
        tools=registry,
        initial_messages=[],
        max_iterations=3,
        max_tool_result_chars=4000,
    )
    out, event, _ = await runner._run_tool(
        spec,
        ToolCallRequest(id="tc1", name="fail_once", arguments={}),
        {},
    )
    assert event["status"] == "error"
    assert out.count(TOOL_ERROR_HINT) == 1


def test_ui_runtime_rejects_boolean_for_max_tool_iterations(tmp_path: Path) -> None:
    cfg = Config()
    with pytest.raises(ValueError, match="max_tool_iterations"):
        apply_ui_runtime_update(
            cfg,
            {"runtime": {"max_tool_iterations": True}},
            current_projects_root=tmp_path,
        )


def test_read_engine_python_uses_ast_literal_eval_for_escaped_paths(tmp_path: Path) -> None:
    launcher = tmp_path / "engine-launch"
    launcher.write_text('ENGINE_PYTHON = "/opt/mira\\"test/bin/python"\n', encoding="utf-8")
    assert read_engine_python(launcher) == '/opt/mira"test/bin/python'

    bad = tmp_path / "bad-launch"
    bad.write_text("ENGINE_PYTHON = 12345\n", encoding="utf-8")
    assert read_engine_python(bad) is None


def test_observability_contextvar_has_no_mutable_default() -> None:
    assert _context.get() is None
    with diagnostic_context(request_id="req-pr20"):
        assert (_context.get() or {}).get("request_id") == "req-pr20"
    assert _context.get() is None
