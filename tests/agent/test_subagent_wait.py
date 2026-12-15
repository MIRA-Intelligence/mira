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
from mira_engine.agent.subagent import SubagentManager, wait_progress
from mira_engine.agent.tools.wait_subagents import WaitSubagentsTool
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ExecToolConfig
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest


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


async def test_wait_progress_tracks_only_selected_jobs_until_barrier(tmp_path: Path) -> None:
    mgr, provider = _manager(tmp_path)
    a = _task_id(await mgr.spawn("private prompt", label="A", session_key="ui:c1"))
    b = _task_id(await mgr.spawn("other private prompt", session_key="ui:c1"))
    other = _task_id(await mgr.spawn("foreign", label="not mine", session_key="ui:c2"))
    events = asyncio.Queue()
    token = wait_progress.set(events.put)
    try:
        waiter = asyncio.create_task(mgr.wait([a, b, a, other], "ui:c1", timeout=5))
    finally:
        wait_progress.reset(token)
    initial = await asyncio.wait_for(events.get(), 2)
    assert initial["elapsed_s"] == 0 and initial["timeout_s"] == 5
    assert [x["id"] for x in initial["tasks"]] == [a, b]
    assert [x["label"] for x in initial["tasks"]] == ["A", b]
    provider.gate("private prompt").set()
    partial = await asyncio.wait_for(events.get(), 2)
    assert not waiter.done()
    assert [x["status"] for x in partial["tasks"]] == ["ok", "running"]
    assert "private" not in json.dumps(partial)
    assert "result" not in json.dumps(partial)
    provider.gate("other private prompt").set()
    rows = await asyncio.wait_for(waiter, 2)
    assert [x["status"] for x in rows] == ["ok", "ok", "unknown"]
    assert events.get_nowait() is None and events.empty()
    assert mgr.bus.inbound.empty()
    await mgr.cancel_by_session("ui:c2")


async def test_wait_status_is_turn_local_and_never_sent_to_non_ui(tmp_path, monkeypatch):
    loop = BaseAgentLoop(bus=MessageBus(), provider=_GatedProvider(), workspace=tmp_path)

    async def dispatch(msg):
        await asyncio.sleep(0)  # overlap two UI sessions and a CLI turn
        publish = wait_progress.get()
        if msg.channel == "ui":
            await publish({"tasks": [{"id": msg.chat_id}]})
            await publish(None)
        else:
            assert publish is None

    monkeypatch.setattr(loop, "_dispatch_with_context", dispatch)
    await asyncio.gather(*(
        loop._dispatch(InboundMessage(
            channel=channel, chat_id=chat, sender_id="test", content="private",
            metadata={"turn_id": f"turn-{chat}", "workflow_run_id": f"run-{chat}", "extra": "private"},
        ))
        for channel, chat in [("ui", "a"), ("ui", "b"), ("cli", "c")]
    ))
    assert wait_progress.get() is None
    snapshots = {"a": [], "b": []}
    while loop.bus.outbound_size:
        frame = await loop.bus.consume_outbound()
        if "_subagent_wait" not in frame.metadata:
            continue
        assert frame.channel == "ui" and frame.metadata["_activity_ping"]
        assert frame.metadata["turn_id"] == f"turn-{frame.chat_id}"
        assert frame.metadata["workflow_run_id"] == f"run-{frame.chat_id}"
        assert "private" not in str(frame.metadata)
        snapshots[frame.chat_id].append(frame.metadata["_subagent_wait"])
    for chat, updates in snapshots.items():
        assert updates == [{"tasks": [{"id": chat}]}, None]


async def test_retry_tool_and_model_progress_never_forward_raw_data(tmp_path, monkeypatch):
    mgr, provider = _manager(tmp_path)
    events = asyncio.Queue()
    run_tool, finish_tool, finish_job = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requests = 0

    async def chat(*, on_retry_wait, **kwargs):
        nonlocal requests
        requests += 1
        if requests == 1:
            await on_retry_wait("private provider error")
            await run_tool.wait()
            return LLMResponse(content=None, tool_calls=[
                ToolCallRequest(id="x", name="list_dir", arguments={"path": "private argument"}),
            ])
        await finish_job.wait()
        return LLMResponse(content="private result")

    async def list_dir(self, **kwargs):
        await finish_tool.wait()
        return "private output"

    async def next_phase(phase):
        async with asyncio.timeout(2):
            while (snapshot := await events.get()) is not None:
                assert "private" not in str(snapshot)
                row, = snapshot["tasks"]
                if row["phase"] == phase:
                    return row
        pytest.fail(f"Missing phase: {phase}")

    monkeypatch.setattr(provider, "chat_with_retry", chat)
    monkeypatch.setattr("mira_engine.agent.subagent._WAIT_REFRESH_SECONDS", 0.01)
    monkeypatch.setattr("mira_engine.agent.subagent.ListDirTool.execute", list_dir)
    tid = _task_id(await mgr.spawn("private prompt", label="scan", session_key="s"))
    token = wait_progress.set(events.put)
    try:
        waiter = asyncio.create_task(mgr.wait([tid], "s", 5))
        assert (await next_phase("retrying"))["step"] == 1
        run_tool.set()
        tool = await next_phase("tools")
        assert tool["tool"] == "list_dir" and tool["step"] == 1
        finish_tool.set()
        model = await next_phase("model")
        assert "tool" not in model and model["step"] == 2
        finish_job.set()
        row, = await asyncio.wait_for(waiter, 2)
        assert row["result"] == "private result" and requests == 2
        assert mgr._records[tid].activity.on_retry is None
    finally:
        wait_progress.reset(token)


@pytest.mark.parametrize("cancel", [True, False])
async def test_wait_progress_cleared_on_cancel_or_timeout(tmp_path, monkeypatch, cancel):
    mgr, provider = _manager(tmp_path)
    tid = _task_id(await mgr.spawn("slow", session_key="s"))
    monkeypatch.setattr("mira_engine.agent.subagent._WAIT_REFRESH_SECONDS", 0.005)
    snapshots = []
    ready = asyncio.Event()

    async def publish(snapshot):
        snapshots.append(snapshot)
        ready.set()
        if len(snapshots) == 1:
            raise RuntimeError("Progress transport unavailable")

    token = wait_progress.set(publish)
    try:
        waiter = asyncio.create_task(mgr.wait(None, "s", 5 if cancel else 0.05))
        await asyncio.wait_for(ready.wait(), 2)
        if cancel:
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        else:
            row, = await asyncio.wait_for(waiter, 2)
            assert row["status"] == "running"
            assert len(snapshots) > 2
        assert snapshots[-1] is None
        assert not mgr.is_collected(tid) and mgr._records[tid].activity.on_retry is None
        provider.gate("slow").set()
        announcement = await asyncio.wait_for(mgr.bus.consume_inbound(), 2)
        assert announcement.metadata["subagent_task_id"] == tid
    finally:
        wait_progress.reset(token)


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
