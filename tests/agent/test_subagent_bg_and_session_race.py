"""Regression tests for:
1. SessionManager.append_ui_event preserving metadata written by another manager instance.
2. Default exec timeout = 120s and `bg` tool availability inside SubagentManager.
3. WaitSubagentsTool result compaction + BaseAgentLoop mid-turn stale tool-result pruning.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.skills import SKILL_TOOL_NAME
from mira_engine.agent.subagent import SubagentManager
from mira_engine.agent.tools.bg import BackgroundJobRegistry
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.agent.tools.wait_subagents import MAX_INLINE_RESULT_CHARS, WaitSubagentsTool
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ExecToolConfig
from mira_engine.providers.base import LLMProvider, LLMResponse
from mira_engine.session.manager import SessionManager


class _DummyProvider(LLMProvider):
    def __init__(self) -> None:
        super().__init__(api_key="test")

    async def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        return LLMResponse(content="ok", finish_reason="stop")

    def get_default_model(self) -> str:
        return "mock/test"


def test_append_ui_event_never_overwrites_metadata_saved_by_another_manager(tmp_path: Path) -> None:
    """Reproduce the BaseAgentLoop vs UiChannel SessionManager metadata race."""
    ui_mgr = SessionManager(tmp_path)
    loop_mgr = SessionManager(tmp_path)
    key = "ui:chat-race-1"

    # 1. UiChannel records the initial user event (caches empty metadata `{}`).
    ui_mgr.append_ui_event(key=key, role="user", content="start paper2mcp", msg_type="response")
    assert key in ui_mgr._cache

    # 2. BaseAgentLoop saves updated `_active_harness` metadata to disk.
    loop_sess = loop_mgr.get_or_create(key)
    loop_sess.metadata["_active_harness"] = {
        "harness_name": "paper2mcp",
        "current_stage": "execution",
        "completed_markers": [".pipeline/project_setup_done"],
    }
    loop_sess.metadata["_recent_skills"] = ["paper2mcp"]
    loop_mgr.save(loop_sess)

    # 3. UiChannel appends the final assistant UI event using its cached manager.
    ui_mgr.append_ui_event(key=key, role="assistant", content="Checkpoint saved.", msg_type="response")

    # 4. Reloading from disk MUST preserve `_active_harness` AND both UI events!
    reloaded = SessionManager(tmp_path).get_or_create(key)
    assert reloaded.metadata.get("_active_harness", {}).get("harness_name") == "paper2mcp"
    assert reloaded.metadata.get("_active_harness", {}).get("current_stage") == "execution"
    assert reloaded.metadata.get("_recent_skills") == ["paper2mcp"]
    assert [e["content"] for e in reloaded.ui_events] == ["start paper2mcp", "Checkpoint saved."]


def test_default_exec_timeout_is_120s_and_subagents_get_bg_tool(tmp_path: Path) -> None:
    assert ExecToolConfig().timeout == 120
    assert ExecTool().timeout == 120

    loop = BaseAgentLoop(
        bus=MessageBus(),
        provider=_DummyProvider(),
        workspace=tmp_path,
        model="mock/test",
    )
    assert loop.subagents.background_registry is loop._bg_registry

    # Plain subagent and student subagent both receive exec(background=True) + bg.
    for role in (None, "student"):
        tools = loop.subagents._build_tools(tmp_path, role=role, session_key="ui:sess-1")
        assert tools.has("exec")
        assert tools.has("bg")
        exec_tool = tools.get("exec")
        assert isinstance(exec_tool, ExecTool)
        assert exec_tool.enable_background is True
        assert exec_tool.background_registry is loop._bg_registry
        assert exec_tool.timeout == 120
        assert exec_tool._runtime_session_id.get() == "ui:sess-1"

    # Read-only critic MUST remain read-only (no exec, no bg).
    critic_tools = loop.subagents._build_tools(tmp_path, role="critic", session_key="ui:sess-1")
    assert not critic_tools.has("exec")
    assert not critic_tools.has("bg")
    assert critic_tools.has("read_file")


@pytest.mark.asyncio
async def test_wait_subagents_compacts_oversized_result_and_saves_full_file(tmp_path: Path) -> None:
    mgr = SubagentManager(
        provider=_DummyProvider(),
        workspace=tmp_path,
        bus=MessageBus(),
        model="mock/test",
        background_registry=BackgroundJobRegistry(),
    )
    huge = "HEAD_MARKER\n" + ("x" * (MAX_INLINE_RESULT_CHARS + 5000)) + "\nTAIL_MARKER"

    async def _fake_wait(ids: list[str], session_key: str | None, timeout: float) -> list[dict[str, Any]]:
        return [
            {"id": "sub123", "label": "executor-1", "role": "student", "status": "ok", "result": huge},
            {"id": "sub456", "label": "short-one", "role": None, "status": "ok", "result": "concise summary"},
        ]

    mgr.wait = _fake_wait  # type: ignore[method-assign]
    tool = WaitSubagentsTool(manager=mgr)
    raw_out = await tool.execute()
    payload = json.loads(raw_out)
    first, second = payload["subagents"]

    assert first["result_truncated"] is True
    assert first["full_result_chars"] == len(huge)
    assert len(first["result"]) < len(huge)
    assert "HEAD_MARKER" in first["result"]
    assert "TAIL_MARKER" in first["result"]
    saved = Path(first["full_result_path"])
    assert saved.is_file()
    assert saved.read_text(encoding="utf-8") == huge

    assert second["result"] == "concise summary"
    assert "result_truncated" not in second


def test_mid_turn_stale_tool_result_compaction_preserves_recent_and_skill_results() -> None:
    msgs: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    # Add 1 skill tool result + 12 large exec tool results (total 13 > trigger 10).
    skill_body = "SKILL_BODY_" + ("S" * 5000)
    msgs.append({"role": "tool", "tool_call_id": "sk0", "name": SKILL_TOOL_NAME, "content": skill_body})
    for i in range(12):
        msgs.append({
            "role": "tool",
            "tool_call_id": f"tc{i}",
            "name": "exec",
            "content": f"START_{i}_" + ("A" * 4000) + f"_END_{i}",
        })

    compacted = BaseAgentLoop._compact_stale_tool_results(msgs)
    # Original list is NOT mutated in-place.
    assert len(msgs[3]["content"]) > 4000
    # Skill instructions stay 100% verbatim even though it is the oldest tool message.
    assert compacted[2]["content"] == skill_body
    # Older exec results (indices 3..8) are compacted while keeping head + tail.
    for idx in range(3, 9):
        text = compacted[idx]["content"]
        assert "compacted" in text
        assert len(text) < 1600
        assert f"START_{idx - 3}_" in text and f"_END_{idx - 3}" in text
    # Most recent 6 tool results (indices 9..14) remain verbatim!
    for idx in range(9, 15):
        assert compacted[idx]["content"] == msgs[idx]["content"]
