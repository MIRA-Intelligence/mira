"""One set of behavioral checks for conversation, forked and synchronous drivers."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop, _turn_stop_reason
from mira_engine.agent.guards import GuardEngine
from mira_engine.agent.harness.delivery import AssignmentSpec, SubmitResultTool
from mira_engine.agent.runner import AgentRunner, AgentRunSpec
from mira_engine.agent.subagent import SubagentManager
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.filesystem import ReadFileTool
from mira_engine.agent.tools.registry import ToolRegistry, ToolTimeout
from mira_engine.agent.tools.wait_subagents import compact_wait_for_history
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from mira_engine.session.manager import SessionManager


class Provider(LLMProvider):
    def __init__(self, *script):
        super().__init__(api_key="test")
        self.script = iter(script)
        self.requests = []
        self.definitions = []

    def get_default_model(self):
        return "test/scripted"

    async def chat(self, messages, tools=None, **kwargs):
        self.requests.append(list(messages))
        self.definitions.append(tools)
        value = next(self.script)
        if isinstance(value, str):
            return LLMResponse(content=value)
        if isinstance(value, LLMResponse):
            return value
        return LLMResponse(content=None, tool_calls=value)

    chat_with_retry = chat

    async def chat_stream_with_retry(self, on_content_delta, **kwargs):
        response = await self.chat(**kwargs)
        if response.content:
            await on_content_delta(response.content)
        return response


class Echo(Tool):
    name = "echo"
    description = "Count actual calls and return JSON"
    parameters = {"type": "object", "properties": {"value": {"type": "integer"}}}
    read_only = True

    def __init__(self, changing=False):
        self.actual = 0
        self.changing = changing

    async def execute(self, value, **_):
        self.actual += 1
        return json.dumps({"prefix": "A" * 5000, "value": self.actual if self.changing else value})


def call(i, name="echo", **args):
    return ToolCallRequest(id=f"t{i}", name=name, arguments=args or {"value": 1})


async def run(driver, tmp_path, model, echo, *, limit=12):
    if driver == "main":
        loop = BaseAgentLoop(
            bus=MessageBus(), provider=model, workspace=tmp_path, max_iterations=limit
        )
        loop.tools.register(echo)
        _, _, messages = await loop._run_agent_loop([{"role": "user", "content": "go"}])
        return _turn_stop_reason.get(), messages
    tools = ToolRegistry()
    tools.register(echo)
    result = await AgentRunner(model).run(
        AgentRunSpec(
            initial_messages=[{"role": "user", "content": "go"}],
            tools=tools,
            workspace=tmp_path,
            model="test",
            max_iterations=limit,
            max_tool_result_chars=10_000,
            concurrent_tools=True,
        )
    )
    return result.stop_reason, result.messages


@pytest.mark.parametrize("driver", ["main", "child"])
async def test_graduated_guard_preserves_json_and_completes_batch(driver, tmp_path):
    provider = Provider([call(1)], [call(2)], [call(3)], [call(4), call(5, value=2)])
    echo = Echo()
    reason, history = await run(driver, tmp_path, provider, echo)
    assert reason == ("stopped" if driver == "main" else "tool_loop")
    assert echo.actual == 2
    assert "Duplicate call warning" in provider.requests[2][-1]["content"]
    assert "Duplicate call warning" not in str(history)
    results = [m for m in history if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == [f"t{i}" for i in range(1, 6)]
    assert json.loads(results[1]["content"])["value"] == 1
    assert "blocked" in results[2]["content"]
    assert all("repeated" in m["content"] for m in results[3:])
    assert history[-1]["role"] == "assistant"
    assert len(provider.requests) == 4


@pytest.mark.parametrize("driver", ["main", "child"])
async def test_change_of_strategy_after_block_and_changing_tail(driver, tmp_path):
    echo = Echo()
    provider = Provider([call(1), call(2), call(3)], [call(4, value=2)], "done")
    reason, messages = await run(driver, tmp_path, provider, echo)
    assert reason == "completed" and echo.actual == 3
    assert json.loads(messages[-2]["content"])["value"] == 2
    changing = Echo(changing=True)
    reason, _ = await run(
        driver, tmp_path, Provider(*([call(i)] for i in range(6)), "ok"), changing
    )
    assert reason == "completed" and changing.actual == 6


@pytest.mark.parametrize("driver", ["main", "child"])
async def test_last_step_is_a_real_boundary_not_an_extra_model_call(driver, tmp_path):
    provider = Provider([call(1)], [call(2, value=2)], [call(3, value=3), call(4, value=4)])
    echo = Echo()
    reason, history = await run(driver, tmp_path, provider, echo, limit=3)
    assert reason == "max_iterations"
    assert echo.actual == 2
    assert len(provider.requests) == 3
    assert "Last step" in provider.requests[-1][-1]["content"]
    assert provider.definitions[0] == provider.definitions[-1]
    assert len([m for m in history if m["role"] == "tool"]) == 4
    assert "Last step" not in str(history)


async def test_progress_shadow_is_bounded_and_privacy_preserving(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(
        "mira_engine.agent.guards.engine.emit_event", lambda kind, **kw: events.append(kw)
    )
    guard = GuardEngine(ToolRegistry(), workspace=tmp_path, limit=100)
    for n in range(12):
        request = call(n, "grep" if n % 2 else "list_dir", path="confidential")
        assert await guard.before_tool(request) is None
        guard.after_tool(request, "private output", "ok")
    for n in range(3):
        request = call(n, "exec", command=f"check {n}")
        assert await guard.before_tool(request) is None
        guard.after_tool(request, "Error: private output", "error")
    assert {e["reason"] for e in events} >= {"pattern_loop", "repeated_failure"}
    assert all(e["outcome"] == "shadow" for e in events)
    assert "private" not in str(events) and "confidential" not in str(events)
    assert not guard.stop and guard.progress.calls == 15
    advice = guard.request([], step=2, limit=100)[-1]["content"]
    assert "Three attempts returned the same error" in advice and "private" not in advice
    assert not guard.request([], step=3, limit=100)
    guard.progress.transition("review")
    for n in range(12):
        request = call(n, "grep", pattern=f"symbol_{n}")
        assert await guard.before_tool(request) is None
        guard.after_tool(request, str(n), "ok")
    assert guard.progress.signals["extended_exploration"] == 1
    assert not guard.stop


@pytest.mark.parametrize("tool", ["bg", "wait_subagents", "ask_user", "spawn", "consult"])
async def test_control_calls_are_not_looping_reads(tool):
    guards = GuardEngine(ToolRegistry(), workspace=None, limit=100)
    for i in range(6):
        request = call(i, tool, action="wait")
        assert await guards.before_tool(request) is None
        guards.after_tool(request, "pending", "ok")
    assert guards.stop is None


@pytest.mark.parametrize("driver", ["main", "child"])
async def test_exec_timeouts_pause_only_foreground_and_keep_receipts_plain(driver, tmp_path):
    class Batch(Tool):
        name = "exec"
        description = "Run batch"
        parameters = {"type": "object", "properties": {"command": {"type": "string"}}}

        def __init__(self):
            self.executed = []

        async def execute(self, command, **kwargs):
            self.executed.append(command)
            if command.startswith("slow"):
                return ToolTimeout("Error: Command timed out after 1 seconds")
            return "ok"

    batch = Batch()
    provider = Provider(
        *([call(i, "exec", command=f"slow-{i}")] for i in range(1, 4)),
        [call(4, "exec", command="slow-4"), call(5, "exec", command="slow-5"),
         call(6, "exec", command="offline", background=True)],
        [call(7, "exec", command="diagnose")],
        "complete",
    )
    reason, history = await run(driver, tmp_path, provider, batch)
    assert reason == "completed"
    assert batch.executed == ["slow-1", "slow-2", "slow-3", "offline", "diagnose"]
    assert "2 consecutive" in provider.requests[2][-1]["content"]
    assert "paused" in provider.requests[3][-1]["content"]
    if driver == "child":  # restricted registry has no bg tool
        assert "background=true" not in provider.requests[1][-1]["content"]
    results = [m["content"] for m in history if m["role"] == "tool"]
    assert len(results) == 7
    assert all("paused" in text for text in results[3:5])
    assert all("consecutive" not in text for text in results[:3])


@pytest.mark.parametrize("reset", ["stage", "success", "expiry", "text"])
async def test_timeout_pause_is_local_bounded_and_not_triggered_by_printed_text(reset):
    g = GuardEngine(ToolRegistry(), workspace=None, limit=20)
    for i in range(1, 4):
        g.request([], step=i, limit=20)
        attempt = call(i, "exec", command=f"run {i}")
        assert await g.before_tool(attempt) is None
        text = "Error: Command timed out after 120 seconds"
        g.after_tool(attempt, text if reset == "text" else ToolTimeout(text), "error")
    retry = call(4, "exec", command="probe")
    if reset != "text":
        assert "paused" in await g.before_tool(retry)
    if reset == "stage":
        g.transition("verify")
    elif reset == "success":
        g.after_tool(call(5, "list_dir", path="."), "logs", "ok")
    elif reset == "expiry":
        g.request([], step=4, limit=20)
        assert "paused" in await g.before_tool(retry)
        g.request([], step=5, limit=20)
    assert await g.before_tool(retry) is None
    assert not g.stop


async def test_turn_scoped_helper_overlays_are_isolated_even_with_same_name():
    registry = ToolRegistry()

    async def check():
        echo = Echo()
        with registry.extra_tools({"echo": echo}):
            await asyncio.sleep(0)
            assert registry.get("echo") is echo
            with registry.restrict_to(set()):
                assert registry.get("echo") is None
            assert len(registry.get_definitions()) == 1
        assert not registry.has("echo")

    await asyncio.gather(check(), check())


def contract(**kw):
    return AssignmentSpec(
        role="reviewer",
        destination="reports/check.json",
        schema={
            "type": "object",
            "properties": {"score": {"type": "integer"}},
            "required": ["score"],
        },
        **kw,
    )


async def test_delegate_delivers_only_after_validation_even_on_last_step(tmp_path):
    provider = Provider(
        "done",
        [call(1, "submit_result", result={"score": "wrong"})],
        [
            call(2, "submit_result", result={"score": 5}),
            call(3, "write_file", path="stray", content="x"),
        ],
    )
    manager = SubagentManager(provider, tmp_path, MessageBus(), max_iterations=10)
    await manager.spawn(
        "review", session_key="s", assignment=(contract(max_iterations=3), tmp_path)
    )
    rows = await manager.wait([], "s", 5)
    (row,) = rows
    assert row["status"] == "ok" and row["stop_reason"] == "completed"
    assert row["assignment"] == "reviewer" and row["role"] is None
    assert "submit_result" in provider.requests[1][-1]["content"]
    assert "Last step" in provider.requests[2][-1]["content"]
    assert len(provider.requests) == 3
    assert not (tmp_path / "stray").exists()
    data = (tmp_path / "reports/check.json").read_bytes()
    assert json.loads(data) == {"score": 5}
    assert row["delivery"]["sha256"] == hashlib.sha256(data).hexdigest()
    assert manager.bus.inbound.empty()


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        (["done", "done", "done"], "delivery_failed"),
        ([[call(i, "submit_result", result={})] for i in range(3)], "delivery_failed"),
        ([[call(i, "list_dir", path=".")] for i in range(4)], "tool_loop"),
        ([LLMResponse(content="429", finish_reason="error")], "error"),
    ],
)
async def test_failed_delegate_is_never_ok_or_delivered(tmp_path, script, reason):
    provider = Provider(*script)
    manager = SubagentManager(provider, tmp_path, MessageBus())
    listener = AsyncMock()
    with manager.completion_scope(listener):
        await manager.spawn("scan", session_key="s", assignment=(contract(), tmp_path))
        (row,) = await manager.wait([], "s", 5)
    assert row["status"] != "ok" and row["stop_reason"] == reason
    assert "delivery" not in row
    assert listener.await_count == 1 and listener.await_args.args[0].stop_reason == reason
    assert not (tmp_path / "reports/check.json").exists()
    assert len(provider.requests) == len(script)


async def test_submission_does_not_expand_read_only_role(tmp_path):
    manager = SubagentManager(Provider(), tmp_path, MessageBus())
    msg = await manager.spawn("review", role="critic", assignment=(contract(), tmp_path))
    assert msg.startswith("Error") and manager.get_running_count() == 0
    assert not manager._build_tools(tmp_path, "student").has("submit_result")


async def test_no_work_after_submission_and_no_extra_model_request(tmp_path):
    registry = ToolRegistry()
    delivery = SubmitResultTool(contract(), root=tmp_path)
    registry.register(delivery)
    echo = Echo()
    registry.register(echo)
    provider = Provider([call(1, "submit_result", result={"score": 42}), call(2)])
    result = await AgentRunner(provider).run(
        AgentRunSpec(
            initial_messages=[],
            tools=registry,
            model="test",
            max_iterations=8,
            max_tool_result_chars=1000,
            delivery=delivery,
            concurrent_tools=True,
        )
    )
    assert result.stop_reason == "completed" and result.tool_events[1]["status"] == "blocked"
    assert echo.actual == 0 and len(provider.requests) == 1
    assert [m["tool_call_id"] for m in result.messages if m["role"] == "tool"] == ["t1", "t2"]


async def test_budget_checkpoint_reloads_in_new_loop_and_rechecks_gate(tmp_path: Path):
    wf = tmp_path / "skills" / "sample-check"
    wf.mkdir(parents=True)
    (wf / "SKILL.md").write_text(
        "---\nname: sample-check\ndescription: demo\n---\nCheck selection."
    )
    (wf / "harness.yaml").write_text(
        "name: sample-check\nstages:\n  - id: inspect\n    marker: .pipeline/done\n"
        'completion_gate: \'"{runtime_python}" "{skill_root}/verify.py"\'\n'
    )
    (wf / "verify.py").write_text(
        "from pathlib import Path\nraise SystemExit(not Path('ready').exists())\n"
    )
    (tmp_path / ".pipeline").mkdir()
    msg = InboundMessage(channel="cli", chat_id="checkpoint", sender_id="user", content="check")
    provider = Provider([call(1, "skill", skill="sample-check")], "All done!")
    loop = BaseAgentLoop(bus=MessageBus(), workspace=tmp_path, provider=provider, max_iterations=2)
    response = await loop._process_message(msg)
    assert "Resume Checkpoint" in response.content and "inspect" in response.content
    assert _turn_stop_reason.get() == "max_iterations"
    (tmp_path / ".pipeline/done").touch()
    msg.content = "continue"
    next_loop = BaseAgentLoop(
        bus=MessageBus(), workspace=tmp_path, provider=Provider(*["All done!"] * 3)
    )
    response = await next_loop._process_message(msg)
    assert (
        "Stopped before verification" in response.content and _turn_stop_reason.get() == "stopped"
    )
    assert "_active_harness" in SessionManager(tmp_path).get_or_create("cli:checkpoint").metadata
    (tmp_path / "ready").touch()
    final_loop = BaseAgentLoop(bus=MessageBus(), workspace=tmp_path, provider=Provider("verified"))
    assert (await final_loop._process_message(msg)).content == "verified"
    assert (
        "_active_harness" not in SessionManager(tmp_path).get_or_create("cli:checkpoint").metadata
    )


async def test_rejected_stream_never_reaches_ui_or_restored_history(tmp_path):
    wf = tmp_path / "skills" / "review"
    wf.mkdir(parents=True)
    (wf / "SKILL.md").write_text("---\nname: review\ndescription: demo\n---\nReview.")
    (wf / "harness.yaml").write_text(
        "name: review\nmax_gate_retries: 0\nstages: [{id: scan, marker: done}]"
    )
    provider = Provider([call(1, "skill", skill="review")], "Unverified delivery!")
    loop = BaseAgentLoop(bus=MessageBus(), workspace=tmp_path, provider=provider)
    msg = InboundMessage(
        channel="ui",
        chat_id="pending",
        sender_id="user",
        content="run",
        metadata={"_wants_stream": True},
    )
    await loop._dispatch_with_context(msg)
    frames = []
    while not loop.bus.outbound.empty():
        frames.append(await loop.bus.consume_outbound())
    assert not any("Unverified delivery!" in frame.content for frame in frames)
    assert any("Resume Checkpoint" in frame.content for frame in frames)
    session = SessionManager(tmp_path).get_or_create("ui:pending")
    assert session.metadata["_active_harness"]["current_stage"] == "scan"
    assert "Unverified delivery!" not in str(session.messages)


@pytest.mark.parametrize("change", ["replaced", "trimmed"])
async def test_repeat_guard_releases_read_after_external_change_or_compaction(tmp_path, change):
    file = tmp_path / "data"
    file.write_text("original")
    reader = ReadFileTool(workspace=tmp_path)
    guard = GuardEngine(ToolRegistry(), workspace=tmp_path, limit=10)
    messages = []
    for i in (1, 2):
        guard.request(messages, step=i, limit=10)
        request = call(i, "read_file", path="data")
        assert not await guard.before_tool(request)
        result = await reader.execute(path="data")
        guard.after_tool(request, result, "ok")
        messages.append(
            {"role": "tool", "name": "read_file", "tool_call_id": request.id, "content": result}
        )
    if change == "trimmed":
        messages.clear()
    else:
        file.write_text("new data longer than the original")
    guard.request(messages, step=3, limit=10)
    assert await guard.before_tool(call(3, "read_file", path="data")) is None


def test_wait_receipts_remain_json_after_long_turn_and_small_history_cap(tmp_path):
    receipt = {"path": "reports/scan.json", "sha256": "f" * 64, "bytes": 8000}
    rows = [
        {
            "id": f"child-{i}",
            "label": "scan",
            "status": "ok",
            "assignment": "scan",
            "stop_reason": "completed",
            "delivery": receipt,
            "result": "x" * 2500,
        }
        for i in range(3)
    ]
    message = {"role": "tool", "name": "wait_subagents", "content": json.dumps({"subagents": rows})}
    loop = BaseAgentLoop(bus=MessageBus(), workspace=tmp_path, provider=Provider())
    session = loop.sessions.get_or_create("cli:wait")
    loop._save_turn(session, [message], 0)
    projected = loop._compact_stale_tool_results(
        [message] + [{"role": "tool", "content": "short"}] * 10
    )
    for result in (projected[0], session.messages[0]):
        assert len(result["content"]) < len(message["content"])
        records = json.loads(result["content"])["subagents"]
        assert [r["id"] for r in records] == ["child-0", "child-1", "child-2"]
        assert all(r["delivery"] == receipt and r["status"] == "ok" for r in records)
    assert compact_wait_for_history("not json", 500) is None


async def test_reserved_steps_reject_exploration_but_allow_submitting(tmp_path):
    delivery = SubmitResultTool(contract(max_iterations=5, reserve_finalization=2), root=tmp_path)
    engine = GuardEngine(ToolRegistry(), workspace=tmp_path, limit=5, delivery=delivery)
    for step in range(1, 6):
        messages = engine.request([], step=step, limit=5)
        assert bool(await engine.before_tool(call(step, "grep", pattern="more"))) == (step >= 4)
        if step >= 4:
            assert "submit_result" in messages[-1]["content"]
            assert (
                await engine.before_tool(call(step, "submit_result", result={"score": 3})) is None
            )


async def test_guard_state_never_crosses_parallel_workers_in_shared_runner(tmp_path):
    class Concurrent(Provider):
        async def chat_with_retry(self, messages, **kw):
            await asyncio.sleep(0)
            count = sum(m.get("role") == "tool" for m in messages)
            if count < 2:
                return LLMResponse(content=None, tool_calls=[call(count)])
            return LLMResponse(content="done")

    echo = Echo()
    registry = ToolRegistry()
    registry.register(echo)
    runner = AgentRunner(Concurrent())
    results = await asyncio.gather(
        *(
            runner.run(
                AgentRunSpec(
                    initial_messages=[],
                    tools=registry,
                    workspace=tmp_path,
                    model="mock",
                    max_iterations=8,
                    max_tool_result_chars=12000,
                )
            )
            for _ in range(4)
        )
    )
    assert echo.actual == 8
    assert all(r.stop_reason == "completed" and r.final_content == "done" for r in results)


async def test_replay_100_step_scanner_delivers_instead_of_exploring_forever(tmp_path):
    """Different lookups are not an exact repeat; the final step is still reserved."""
    provider = Provider(
        *([call(i, "grep", pattern=f"distinct_{i}", path=".")] for i in range(1, 100)),
        [
            call(100, "grep", pattern="another", path="."),
            call(101, "submit_result", result={"score": 9}),
        ],
    )
    manager = SubagentManager(provider, tmp_path, MessageBus(), max_iterations=100)
    lookup = AsyncMock(return_value="No matches found")
    build = manager._build_tools

    def fixture_tools(*args, **kwargs):
        tools = build(*args, **kwargs)
        tools.get("grep").execute = lookup
        return tools

    manager._build_tools = fixture_tools
    await manager.spawn(
        "inspect and deliver", session_key="scan", assignment=(contract(), tmp_path)
    )
    (row,) = await manager.wait([], "scan", 10)
    assert row["status"] == "ok" and row["delivery"]["path"] == "reports/check.json"
    assert row["iterations"] == 100 and row["tool_attempts"] == 101
    # Identical negative results trigger a one-step pause every 15 actual reads.
    assert lookup.await_count == 93
    assert sum("Further lookups are paused" in req[-1]["content"] for req in provider.requests) == 6
    assert len(provider.requests) == 100
    for step in (60, 80, 91, 100):
        assert "[Execution guard]" in provider.requests[step - 1][-1]["content"]
    assert "submit_result" in provider.requests[-1][-1]["content"]


async def test_unstructured_budget_handoff_is_not_success(tmp_path):
    manager = SubagentManager(
        Provider([call(1, "list_dir", path=".")], "Analysis incomplete."),
        tmp_path,
        MessageBus(),
        max_iterations=2,
    )
    await manager.spawn("investigate", session_key="chat")
    (row,) = await manager.wait([], "chat", 5)
    assert (row["status"], row["stop_reason"]) == ("stopped", "max_iterations")
    assert "Analysis incomplete." in row["result"]


async def test_nested_scopes_preserve_outer_control_and_visibility():
    registry = ToolRegistry()
    echo = Echo()
    registry.register(echo)
    outer = AsyncMock(return_value="pending control")
    inner = AsyncMock(return_value=None)
    with registry.restrict_to({"echo"}, execution_guard=outer):
        with registry.restrict_to({"echo", "write_file"}, execution_guard=inner):
            result = await registry.execute("echo", {"value": 1})
            assert GuardEngine.tool_status(result) == "blocked"
            assert echo.actual == 0 and not inner.await_count
        with registry.restrict_to(set()):
            assert not registry.has("echo")
    assert registry.has("echo")


async def test_parallel_different_call_breaks_repeat_streak(tmp_path):
    provider = Provider([call(1)], [call(2)], [call(3, value=2), call(4)], "done")
    echo = Echo()
    reason, _ = await run("child", tmp_path, provider, echo)
    assert reason == "completed" and echo.actual == 4


async def test_typed_assignment_needs_wait_and_receipt_across_turns(tmp_path):
    from mira_engine.agent.harness import load_workflow_harness, restore_workflow_harness
    from mira_engine.agent.workflow_turn import WorkflowTurn

    wf = tmp_path / "workflow"
    wf.mkdir()
    (wf / "harness.yaml").write_text(
        "name: demo\nstages:\n  - id: inspect\n    coordinator_mode: delegate\n"
        "    assignments:\n      - role: scanner\n"
        "        output: {destination: reports/selection.json, schema: {type: object}}\n"
    )
    h = load_workflow_harness(wf, workspace=tmp_path)
    manager = SubagentManager(
        Provider([call(1, "submit_result", result={"choice": "x"})]), tmp_path, MessageBus()
    )
    turn = WorkflowTurn(tmp_path, {})
    turn.active = h
    with turn.bind(ToolRegistry(), manager):
        reply = await manager.spawn(
            "review", session_key="s", assignment=h.assignments()["scanner"]
        )
        await h.on_tool_result("spawn", {"assignment": "scanner"}, reply)
        (record,) = manager._records.values()
        await record.task
        assert record.status == "ok"
        assert not h.status_snapshot().is_complete
        assert "Collect pending tasks" in h.build_iteration_directive()
    restored = restore_workflow_harness(h.to_metadata(), workspace=tmp_path)
    assert not restored.status_snapshot().is_complete
    rows = await manager.wait([record.task_id], "s", 1)
    await restored.on_tool_result("wait_subagents", {}, json.dumps({"subagents": rows}))
    assert restored.status_snapshot().is_complete
    (tmp_path / "reports/selection.json").write_text("{}")
    assert not restored.status_snapshot().is_complete



class InspectShell(Tool):
    name = "exec"
    description = "Simulate shell responses without executing commands"
    parameters = {"type": "object", "properties": {"command": {"type": "string"}}}

    def __init__(self, *, novel=False):
        self.novel = novel
        self.executed = []

    async def execute(self, command, **_):
        self.executed.append(command)
        return json.dumps({"value": command if self.novel else "same"})


@pytest.mark.parametrize("driver", ["main", "child"])
@pytest.mark.parametrize("novel", [True, False])
async def test_shell_discovery_warns_early_and_only_pauses_stale_lookups(driver, tmp_path, novel):
    shell = InspectShell(novel=novel)
    provider = Provider(
        *([call(i, "exec", command=f"rg symbol{i} . | head -30")] for i in range(15)),
        [call(15, "exec", command="ls -la"), call(16, "exec", command="pytest -q")],
        [call(17, "exec", command="ls -la")], "done",
    )
    reason, messages = await run(driver, tmp_path, provider, shell, limit=40)
    assert reason == "completed"
    assert "Review the evidence" in provider.requests[6][-1]["content"]
    assert "specific missing fact" in provider.requests[10][-1]["content"]
    assert ("Further lookups are paused" in provider.requests[15][-1]["content"]) == (not novel)
    assert shell.executed[-2:] == ["pytest -q", "ls -la"]
    assert shell.executed.count("ls -la") == (2 if novel else 1)
    assert "Review the evidence" not in str(messages)
    results = [m["content"] for m in messages if m["role"] == "tool"]
    assert len(results) == 18
    assert json.loads(results[0])["value"] == ("rg symbol0 . | head -30" if novel else "same")
    assert ("paused" in results[15]) == (not novel)


async def test_mixed_search_batch_resets_on_writes_stage_changes_and_new_instructions(tmp_path):
    guard = GuardEngine(ToolRegistry(), workspace=tmp_path, limit=100)
    for i in range(15):
        req = call(i, "grep", pattern=str(i)) if i % 2 else call(i, "exec", command=f"ls dir{i}")
        guard.after_tool(req, "same", "ok")
    assert "paused" in guard.request([], step=2, limit=100)[-1]["content"]
    assert not await guard.before_tool(call(99, "exec", command="ls", background=True))
    assert not await guard.before_tool(call(99, "ask_user", question="which?"))
    assert "paused" in await guard.before_tool(call(99, "grep", pattern="x"))
    guard.after_tool(call(100, "edit_file", path="x"), "changed", "ok")
    assert not await guard.before_tool(call(101, "grep", pattern="x"))
    for reset in (lambda: guard.transition("next"), guard.progress.reset_exploration):
        for i in range(6):
            guard.after_tool(call(i, "web_search", query=str(i)), str(i), "ok")
        reset()
        assert not guard.request([], step=3, limit=100)


async def test_auto_profile_reaches_live_stream_metadata(tmp_path, monkeypatch):
    from mira_engine.agent.guards.session import SessionGuard
    from mira_engine.agent.research_loop import ResearchAgentLoop

    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    provider = Provider("research", "answer")
    loop = ResearchAgentLoop(bus=MessageBus(), workspace=tmp_path, provider=provider)
    msg = InboundMessage(
        channel="ui", chat_id="auto", sender_id="user", content="讨论科研课题",
        metadata={"_wants_stream": True, "agent_profile": "auto", "loop_mode": "normal"},
    )
    async with SessionGuard().write(msg, "test"):
        await loop._dispatch_with_context(msg)
    frames = []
    while not loop.bus.outbound.empty():
        frame = await loop.bus.consume_outbound()
        if frame.metadata.get("_stream_delta") or frame.metadata.get("_stream_end"):
            frames.append(frame.metadata)
    assert len(frames) >= 2
    assert all(f["effective_agent_profile"] == "research" and f["agent_profile"] == "auto" for f in frames)
