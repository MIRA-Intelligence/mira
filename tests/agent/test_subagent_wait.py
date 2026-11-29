"""Tests for waiting on spawned subagents (wait_subagents)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.research_loop import ResearchAgentLoop
from mira_engine.agent.subagent import SubagentManager
from mira_engine.agent.tools.wait_subagents import WaitSubagentsTool
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ExecToolConfig
from mira_engine.providers.base import LLMProvider, LLMResponse


class _GatedProvider(LLMProvider):
    """Replies with the task text once the gate for that task opens."""

    def __init__(self):
        super().__init__()
        self.gates: dict[str, asyncio.Event] = {}

    def gate(self, task: str) -> asyncio.Event:
        return self.gates.setdefault(task, asyncio.Event())

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        task = messages[-1]["content"]
        await self.gate(task).wait()
        return LLMResponse(content=f"done: {task}")

    def get_default_model(self) -> str:
        return "test/model"

    def supports_vision(self, model: str | None = None) -> bool:
        return False


def _manager(tmp_path: Path) -> tuple[SubagentManager, _GatedProvider]:
    provider = _GatedProvider()
    mgr = SubagentManager(
        provider=provider,
        workspace=tmp_path,
        bus=MessageBus(),
        model="test/model",
        exec_config=ExecToolConfig(enable=False),
    )
    return mgr, provider


def _task_id(spawn_reply: str) -> str:
    return spawn_reply.split("(id: ", 1)[1].split(")", 1)[0]


async def test_wait_returns_parallel_results_and_suppresses_announcements(tmp_path: Path) -> None:
    mgr, provider = _manager(tmp_path)
    a = _task_id(await mgr.spawn("task a", label="A", session_key="ui:c1", role="student"))
    b = _task_id(await mgr.spawn("task b", label="B", session_key="ui:c1"))

    waiter = asyncio.create_task(mgr.wait([a, b], "ui:c1", timeout=5))
    await asyncio.sleep(0)
    provider.gate("task b").set()
    await asyncio.sleep(0.05)
    assert not waiter.done()  # a barrier: one finished subagent is not enough
    provider.gate("task a").set()
    results = await asyncio.wait_for(waiter, 5)

    assert [r["id"] for r in results] == [a, b]
    assert [r["status"] for r in results] == ["ok", "ok"]
    assert results[0]["role"] == "student"
    assert results[0]["result"] == "done: task a"
    assert results[0]["started_at"] and results[0]["finished_at"]
    assert mgr.bus.inbound.empty()


async def test_result_announced_before_wait_is_dropped_by_the_loop(tmp_path: Path) -> None:
    mgr, provider = _manager(tmp_path)
    tid = _task_id(await mgr.spawn("task a", session_key="ui:c1"))
    provider.gate("task a").set()
    while mgr.get_running_count():
        await asyncio.sleep(0.01)
    announced = mgr.bus.inbound.get_nowait()
    assert announced.metadata["subagent_task_id"] == tid
    assert f"(id: {tid})" in announced.content

    results = await mgr.wait([tid], "ui:c1", timeout=5)
    assert results[0]["status"] == "ok"
    assert mgr.is_collected(tid)

    fake_loop = SimpleNamespace(subagents=mgr)
    assert await BaseAgentLoop._process_message(fake_loop, announced) is None
    assert await ResearchAgentLoop._process_message(fake_loop, announced) is None


async def test_timeout_reports_running_and_keeps_the_announcement(tmp_path: Path) -> None:
    mgr, provider = _manager(tmp_path)
    tid = _task_id(await mgr.spawn("slow", session_key="ui:c1"))

    results = await mgr.wait([tid], "ui:c1", timeout=0.05)
    assert results[0]["status"] == "running"
    assert results[0]["finished_at"] is None
    assert not mgr.is_collected(tid)

    provider.gate("slow").set()
    announced = await asyncio.wait_for(mgr.bus.inbound.get(), 5)
    assert announced.metadata["subagent_task_id"] == tid


async def test_wait_without_ids_takes_uncollected_subagents_of_this_session(tmp_path: Path) -> None:
    mgr, provider = _manager(tmp_path)
    mine = _task_id(await mgr.spawn("mine", session_key="ui:c1"))
    other = _task_id(await mgr.spawn("other", session_key="ui:c2"))
    provider.gate("mine").set()
    provider.gate("other").set()

    results = await mgr.wait(None, "ui:c1", timeout=5)
    assert [r["id"] for r in results] == [mine]
    # Collected once: a second wait has nothing left.
    assert await mgr.wait(None, "ui:c1", timeout=5) == []
    # Another conversation's subagent is not visible by id either.
    foreign = await mgr.wait([other], "ui:c1", timeout=5)
    assert foreign == [{"id": other, "status": "unknown",
                        "result": "No subagent with this id in this conversation."}]


async def test_cancelled_subagent_is_reported_as_cancelled(tmp_path: Path) -> None:
    mgr, _provider = _manager(tmp_path)
    tid = _task_id(await mgr.spawn("never", session_key="ui:c1"))
    waiter = asyncio.create_task(mgr.wait([tid], "ui:c1", timeout=5))
    await asyncio.sleep(0)
    assert await mgr.cancel_by_session("ui:c1") == 1

    results = await asyncio.wait_for(waiter, 5)
    assert results[0]["status"] == "cancelled"


async def test_wait_tool_uses_turn_session_and_returns_json(tmp_path: Path) -> None:
    mgr, provider = _manager(tmp_path)
    tool = WaitSubagentsTool(mgr)
    tid = _task_id(await mgr.spawn("task a", label="A", session_key="ui:c1"))
    provider.gate("task a").set()

    tool.set_session_key("ui:other")
    assert json.loads(await tool.execute(ids=[tid]))["subagents"][0]["status"] == "unknown"

    tool.set_context("ui", "c1")
    payload = json.loads(await tool.execute(ids=[tid], timeout=5))
    assert payload["subagents"][0]["label"] == "A"
    assert payload["subagents"][0]["result"] == "done: task a"
    assert await tool.execute() == "No subagents to wait for in this conversation."


@pytest.mark.parametrize("timeout", [0, -5, 10**9])
def test_wait_tool_schema_bounds_timeout(timeout: int) -> None:
    tool = WaitSubagentsTool(SimpleNamespace())
    errors = tool.validate_params({"timeout": timeout})
    assert errors
