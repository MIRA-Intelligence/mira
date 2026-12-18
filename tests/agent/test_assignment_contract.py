"""Host validation, coordinator scoping and resume semantics for declared assignments."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from jsonschema import Draft202012Validator

from mira_engine.agent.harness import (
    DeclarativeWorkflowHarness,
    SubagentCompletionEvent,
    load_workflow_harness,
    restore_workflow_harness,
)
from mira_engine.agent.harness.delivery import AssignmentSpec, SubmitResultTool, assignment_scope
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.spawn import SpawnTool

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {"$ref": "#/$defs/count"}}},
    "$defs": {"count": {"type": "integer", "exclusiveMinimum": 0}},
    "required": ["items"],
    "additionalProperties": False,
}
ASSIGNMENT = {
    "role": "scanner",
    "budget": {"max_iterations": 4, "reserve_finalization": 1},
    "output": {"schema": "schema.json", "destination": "reports/selection.json", "max_retries": 2},
}


def _load(tmp_path: Path, **overrides) -> DeclarativeWorkflowHarness:
    wf = tmp_path / "workflow"
    ws = tmp_path / "workspace"
    wf.mkdir(exist_ok=True)
    ws.mkdir(exist_ok=True)
    doc = {
        "stages": [{"id": "scan", "assignments": [ASSIGNMENT], "marker": "done"}],
        **overrides,
    }
    (wf / "schema.json").write_text(json.dumps(SCHEMA))
    (wf / "harness.yaml").write_text(yaml.safe_dump(doc))
    harness = load_workflow_harness(wf, workspace=ws)
    assert harness is not None
    return harness


def _tool(h: DeclarativeWorkflowHarness, role: str = "scanner") -> SubmitResultTool:
    spec, root = h.assignments()[role]
    return SubmitResultTool(spec, root=root)


def _event(tool: SubmitResultTool, *, status: str = "ok") -> SubagentCompletionEvent:
    return SubagentCompletionEvent(
        task_id="host-id",
        label="scan",
        role="student",
        status=status,
        result="claimed success",
        started_at=1,
        finished_at=2,
        assignment=tool.spec.role,
        stop_reason="submitted",
        delivery=tool.receipt,
    )


async def _start(h, role, task_id):
    await h.on_tool_result("spawn", {"assignment": role}, f"Subagent started (id: {task_id}).")


async def _wait(h, role, task_id, status="ok", **fields):
    row = {"id": task_id, "assignment": role, "status": status, **fields}
    await h.on_tool_result("wait_subagents", {}, json.dumps({"subagents": [row]}))


async def test_submit_result_strict_object_schema_atomic_receipt(tmp_path: Path) -> None:
    h = _load(tmp_path)
    assert not (h.workspace / ".pipeline").exists()
    tool = _tool(h)
    spec = tool.spec
    assert (spec.role, spec.max_iterations, spec.reserve_finalization, spec.max_retries) == (
        "scanner",
        4,
        1,
        2,
    )
    assert h.assignments()["scanner"][1] == h.workspace
    assert not h.extra_tools()
    assert tool.parameters["required"] == ["result"]
    Draft202012Validator(tool.parameters).validate({"result": {"items": [1]}})
    reg = ToolRegistry()
    reg.register(tool)
    path = h.workspace / spec.destination
    path.parent.mkdir()
    path.write_text("untouched")
    for i, params in enumerate(
        (
            {},
            {"result": '{"items":[1]}'},
            {"result": []},
            {"result": {"items": ["1"]}},
            {"result": {"items": [0]}},
            {"result": {"items": [True]}},
            {"result": {"items": [float("nan")]}},
            {"result": {"items": [1], "extra": 2}},
            {"result": {"items": [1]}, "destination": "../other"},
        ),
        start=1,
    ):
        assert (await reg.execute(tool.name, params)).startswith("Error")
        assert tool.attempts == i and not tool.submitted and not tool.receipt
        assert path.read_text() == "untouched"
    result = {"items": [1, 2]}
    # Keep the old file observable without an open handle blocking replacement on Windows.
    old = path.with_name("original.json")
    old.hardlink_to(path)
    receipt = json.loads(await reg.execute(tool.name, {"result": result}))
    assert old.read_text() == "untouched"
    assert tool.submitted and tool.receipt == receipt and tool.attempts == i
    assert receipt["path"] == spec.destination
    assert receipt["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert receipt["bytes"] == path.stat().st_size
    assert (await tool.execute(result={"items": [10]})).startswith("Error")
    assert json.loads(path.read_text()) == result


@pytest.mark.parametrize(
    "patch",
    [
        {"role": ""},
        {"budget": {"max_iterations": 0}},
        {"budget": {"max_iterations": 2, "reserve_finalization": 3}},
        {"budget": {"max_iterations": True}},
        {"budget": {"reserve_finalization": -1}},
        {"output": {"max_retries": -1}},
        {"output": {"schema": {"type": "invalid"}}},
        {"output": {"schema": {"type": "string"}}},
        {"output": {"schema": {"allOf": [{"$ref": "https://example.invalid/schema"}]}}},
        {"output": {"schema": {"$dynamicRef": "file:///tmp/schema.json"}}},
        {"output": {"schema": "missing.json"}},
        {"output": {"schema": "../schema.json"}},
        {"output": {"destination": "../outside.json"}},
        {"output": {"destination": "/absolute.json"}},
        {"output": {"destination": r"C:\outside.json"}},
    ],
)
def test_invalid_contract_rejected(tmp_path: Path, patch: dict) -> None:
    assignment = {**ASSIGNMENT, **patch}
    assignment["output"] = {**ASSIGNMENT["output"], **patch.get("output", {})}
    with pytest.raises(ValueError):
        _load(tmp_path, stages=[{"id": "bad", "assignments": [assignment]}])


def test_ambiguous_and_external_schema_declarations(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate assignment roles"):
        _load(tmp_path, stages=[{"id": "bad", "assignments": [ASSIGNMENT, ASSIGNMENT]}])
    with pytest.raises(ValueError, match="destinations"):
        _load(
            tmp_path,
            stages=[
                {"id": "a", "assignments": [ASSIGNMENT]},
                {"id": "b", "assignments": [ASSIGNMENT]},
            ],
        )
    (tmp_path / "other.json").write_text("{}")
    (tmp_path / "workflow" / "link.json").symlink_to(tmp_path / "other.json")
    with pytest.raises(ValueError, match="inside"):
        AssignmentSpec.parse(
            {
                "role": "scan",
                "output": {"schema": "link.json", "destination": "ok.json"},
            },
            (tmp_path / "workflow").resolve(),
        )


async def test_spawn_schema_and_execution_follow_live_stage_and_task_scope(tmp_path: Path) -> None:
    h = _load(
        tmp_path,
        stages=[
            {"id": "scan", "assignments": [ASSIGNMENT]},
            {
                "id": "review",
                "assignments": [
                    {
                        "role": "reviewer",
                        "output": {"schema": SCHEMA, "destination": "review.json"},
                    },
                ],
            },
            {"id": "old", "marker": "old.done"},
        ],
    )
    manager = SimpleNamespace(spawn=AsyncMock(return_value="started"))
    spawn = SpawnTool(manager)
    assert "assignment" not in spawn.parameters["properties"]

    async def scoped_call() -> None:
        with assignment_scope(h.assignments):
            assert spawn.parameters["properties"]["assignment"]["enum"] == ["scanner"]
            assert "assignment" in spawn.parameters["required"]
            with assignment_scope(lambda: {}):
                assert "assignment" not in spawn.parameters["properties"]
            assert (await spawn.execute(task="a")).startswith("Error")
            assert (await spawn.execute(task="a", assignment="other")).startswith("Error")
            manager.spawn.assert_not_awaited()
            await spawn.execute(task="a", assignment="scanner", role="student")
            args = manager.spawn.await_args.kwargs
            assert args["role"] == "student" and args["assignment"] == h.assignments()["scanner"]
            await _start(h, "scanner", "a")
            tool = _tool(h)
            await tool.execute(result={"items": [1]})
            await _wait(h, "scanner", "a", delivery=tool.receipt)
            assert spawn.parameters["properties"]["assignment"]["enum"] == ["reviewer"]
            assert (await spawn.execute(task="a", assignment="scanner")).startswith("Error")
            spawn.set_team_mode(False)
            assert "role" not in spawn.parameters["properties"]
            await spawn.execute(task="b", role="critic", assignment="reviewer")
            args = manager.spawn.await_args.kwargs
            assert args["role"] is None and args["assignment"][0].role == "reviewer"
            await _start(h, "reviewer", "b")
            tool = _tool(h, "reviewer")
            await tool.execute(result={"items": [2]})
            await _wait(h, "reviewer", "b", delivery=tool.receipt)
            assert h.current_stage().id == "old"
            assert "assignment" not in spawn.parameters["properties"]

    await asyncio.create_task(scoped_call())
    with assignment_scope(lambda: {}):
        await spawn.execute(task="plain")
        assert "assignment" not in manager.spawn.await_args.kwargs


async def test_markers_and_success_text_never_replace_receipts(tmp_path: Path) -> None:
    h = _load(tmp_path, audit_log="events.jsonl")
    assert await h.execution_guard("write_file", {"path": "done"})
    (h.workspace / "done").touch()
    tool = _tool(h)
    await tool.execute(result={"items": [1]})
    assert h.current_stage().id == "scan" and not h.completed_markers()
    await h.on_subagent_finished(_event(tool, status="error"))
    assert "scanner" in await h.completion_guard("All done.")
    await _start(h, "scanner", "host-id")
    await h.on_subagent_finished(_event(tool))
    assert h.current_stage().id == "scan"
    await _wait(h, "scanner", "host-id", delivery=tool.receipt)
    assert await h.completion_guard("All done.") is None
    assert h.completed_markers() == ("done",)
    events = [json.loads(line) for line in (h.workspace / "events.jsonl").read_text().splitlines()]
    assert events[0]["status"] == "failed"
    assert events[1] == {
        "agent_id": "host-id",
        "assignment": "scanner",
        "role": "student",
        "label": "scan",
        "status": "succeeded",
        "stop_reason": "submitted",
        "delivery": tool.receipt,
        "started_at": "1970-01-01T00:00:01Z",
        "finished_at": "1970-01-01T00:00:02Z",
    }
    meta = json.loads(json.dumps(h.to_metadata()))
    restored = restore_workflow_harness(meta, workspace=h.workspace)
    assert restored and restored.status_snapshot().is_complete
    (h.spec.workflow_root / "schema.json").write_text(json.dumps({"required": ["new_field"]}))
    assert "scanner" in restore_workflow_harness(meta, workspace=h.workspace).assignments()
    # No metadata => no host proof, even with both a marker and an audit file.
    assert _load(tmp_path, audit_log="events.jsonl").current_stage().id == "scan"
    path = h.workspace / tool.spec.destination
    path.write_text('{"items":[2]}')
    assert h.current_stage().id == restored.current_stage().id == "scan"
    assert "scanner" in restore_workflow_harness(meta, workspace=h.workspace).assignments()
    path.unlink()
    assert h.current_stage().id == "scan"


async def test_wait_tracks_matching_terminal_tasks_only_across_resume(tmp_path: Path) -> None:
    h = _load(
        tmp_path,
        stages=[
            {
                "id": "scan",
                "coordinator_mode": "delegate",
                "assignments": [ASSIGNMENT],
            }
        ],
    )
    await h.on_tool_result("spawn", {"assignment": "scanner"}, "Subagent [x] started (id: a).")
    h = restore_workflow_harness(h.to_metadata(), workspace=h.workspace)
    assert h is not None
    tool = _tool(h)
    await tool.execute(result={"items": [2]})
    row = {"id": "a", "status": "ok", "assignment": "scanner", "delivery": tool.receipt}
    for outcome in (
        "Error: timed out",
        "No subagents to wait for.",
        "not JSON",
        json.dumps({"subagents": [{**row, "status": "running"}]}),
        json.dumps({"subagents": [{**row, "id": "other"}]}),
    ):
        await h.on_tool_result("wait_subagents", {}, outcome)
        assert await h.execution_guard("exec", {"command": "work"})
        assert h.current_stage().id == "scan"
    await h.on_tool_result(
        "wait_subagents",
        {},
        json.dumps(
            {
                "subagents": [{**row, "status": "error", "result": json.dumps(row)}],
            }
        ),
    )
    assert await h.execution_guard("exec", {"command": "recover"}) is None
    assert h.current_stage().id == "scan"
    await h.on_tool_result("spawn", {"assignment": "scanner"}, "Subagent [x] started (id: b).")
    assert await h.execution_guard("exec", {"command": "work"})
    await h.on_tool_result("wait_subagents", {}, json.dumps({"subagents": [{**row, "id": "b"}]}))
    assert h.stage_waited["scan"] and h.status_snapshot().is_complete


async def test_partial_wait_does_not_release_parallel_assignment_barrier(tmp_path: Path) -> None:
    reviewer = {"role": "reviewer", "output": {"schema": {}, "destination": "review.json"}}
    h = _load(
        tmp_path,
        stages=[
            {
                "id": "scan",
                "marker": "done",
                "coordinator_mode": "delegate",
                "assignments": [ASSIGNMENT, reviewer],
                "max_coordinator_exec": 0,
            }
        ],
    )
    assert await h.execution_guard("exec", {"command": "work"})
    for role in ("scanner", "reviewer"):
        await h.on_tool_result("spawn", {"assignment": role}, f"Subagent started (id: {role}).")
    for role in ("reviewer", "scanner"):
        tool = _tool(h, role)
        await tool.execute(result={"items": [1]})
        row = {"id": role, "status": "ok", "assignment": role, "delivery": tool.receipt}
        await h.on_tool_result("wait_subagents", {}, json.dumps({"subagents": [row]}))
        h = restore_workflow_harness(h.to_metadata(), workspace=h.workspace)
        assert h is not None
        if role == "reviewer":
            assert await h.execution_guard("exec", {"command": "work"})
            assert await h.execution_guard("write_file", {"path": "done"})
    assert h.stage_waited["scan"] and h.stage_spawned_counts["scan"] == 2
    assert await h.execution_guard("exec", {"command": "work"}) is None
    assert await h.execution_guard("write_file", {"path": "done"}) is None
    (h.workspace / "done").touch()
    assert h.status_snapshot().is_complete


@pytest.mark.parametrize("roles", [["environment"], ["environment", "scanner"]])
async def test_mixed_routes_require_both_collected_outcomes(tmp_path: Path, roles) -> None:
    h = _load(tmp_path, stages=[{
        "id": "setup", "required_roles": roles, "assignments": [ASSIGNMENT],
        "coordinator_mode": "delegate", "marker": "done",
    }])
    manager = SimpleNamespace(spawn=AsyncMock(return_value="started"))
    spawn = SpawnTool(manager)
    spawn.set_team_mode(False)
    with assignment_scope(h.assignments):
        assert spawn.parameters["properties"]["assignment"]["enum"] == ["environment", "scanner"]
        assert (await spawn.execute(task="scan", label="scanner", role="student")).startswith("Error")
        assert (await spawn.execute(task="scan", assignment="verifier")).startswith("Error")
        manager.spawn.assert_not_awaited()
        await spawn.execute(task="prepare", assignment="environment", label="scanner")
        assert manager.spawn.await_args.kwargs["assignment"] == ("environment", h.workspace)
        assert manager.spawn.await_args.kwargs["role"] is None
    assert "successful return): environment" in h.build_iteration_directive()
    assert "submit_result): scanner" in h.build_iteration_directive()
    await _start(h, "environment", "a")
    await _start(h, "scanner", "b")
    assert await h.execution_guard("spawn", {"assignment": "environment"})
    (h.workspace / "done").touch()
    tool = _tool(h)
    await tool.execute(result={"items": [2]})
    await _wait(h, "environment", "a")
    await _wait(h, "environment", "b", delivery=tool.receipt)
    # Wrong assignment, no receipt, and an untracked host notification cannot satisfy scanner.
    await h.on_subagent_finished(_event(tool))
    await _start(h, "scanner", "c")
    await _wait(h, "scanner", "c", result=json.dumps(tool.receipt))
    h = restore_workflow_harness(h.to_metadata(), workspace=h.workspace)
    assert h.current_stage().id == "setup"
    assert "Ordinary assignments" not in h.build_iteration_directive()
    await _start(h, "scanner", "d")
    await _wait(h, "scanner", "d", delivery=tool.receipt)
    assert h.status_snapshot().is_complete
    assert restore_workflow_harness(h.to_metadata(), workspace=h.workspace).status_snapshot().is_complete


@pytest.mark.parametrize("status", ["error", "stopped", "unknown", "cancelled"])
async def test_ordinary_job_failure_reopens_only_its_slot(tmp_path, status):
    h = _load(tmp_path, stages=[{
        "id": "setup", "required_roles": ["environment"], "assignments": [ASSIGNMENT],
    }])
    await _start(h, "scanner", "a")
    tool = _tool(h)
    await tool.execute(result={"items": [2]})
    await _wait(h, "scanner", "a", delivery=tool.receipt)
    await _start(h, "environment", "b")
    await _wait(h, "environment", "b", status)
    assert h.current_stage().id == "setup" and h.stage_waited["setup"]
    await _start(h, "environment", "c")
    await _wait(h, "environment", "b")
    assert not h.status_snapshot().is_complete
    await _wait(h, "environment", "c")
    assert h.status_snapshot().is_complete


def _batch(tmp_path):
    return _load(tmp_path, stages=[{
        "id": "check", "required_roles": ["reviewer"],
        "assignments": [{
            "role": "reviewer",
            "for_each": {"manifest": "jobs.json", "key": "module", "bind": ["revision"]},
            "output": {
                "destination": "reports/check-{item}.json",
                "schema": {"properties": {"module": {"type": "string"}, "revision": {"type": "string"}}},
            },
        }],
    }])


async def test_manifest_pins_outputs_by_item_and_revision_across_resume(tmp_path):
    h = _batch(tmp_path)
    jobs = [{"module": "one", "revision": "v1"}, {"module": "two", "revision": "v2"}]
    path = h.workspace / "jobs.json"
    path.write_text(json.dumps(jobs))
    assert list(h.assignments()) == ["reviewer:one", "reviewer:two"]
    for i, job in enumerate(jobs):
        role = f"reviewer:{job['module']}"
        await _start(h, role, str(i))
        tool = _tool(h, role)
        assert tool.spec.destination == f"reports/check-{job['module']}.json"
        for invalid in (jobs[1 - i], {**job, "revision": "old"}, {"module": job["module"]}):
            assert (await tool.execute(result=invalid)).startswith("Error")
        await tool.execute(result=job)
        await _wait(h, role, str(i), delivery=tool.receipt)
        h = restore_workflow_harness(h.to_metadata(), workspace=h.workspace)
        assert h.status_snapshot().is_complete == (i == 1)
    meta = h.to_metadata()
    jobs[0]["revision"] = "v3"
    path.write_text(json.dumps(jobs))
    for active in (h, restore_workflow_harness(meta, workspace=h.workspace)):
        assert active.current_stage().id == "check"
        note = await active.completion_guard("done")
        assert "reviewer:one" in note and "reviewer:two" not in note


@pytest.mark.parametrize("content", [
    None, "bad json", "[]", '{"success":false}', '[{"module":"one"}]',
    '[{"module":"../oops","revision":"v1"}]',
    '[{"module":"a","revision":"v1"},{"module":"A","revision":"v2"}]',
])
async def test_missing_or_unsafe_manifest_never_falls_back_to_plain_spawn(tmp_path, content):
    h = _batch(tmp_path)
    if content is not None:
        (h.workspace / "jobs.json").write_text(content)
    assert h.current_stage().id == "check"
    assert "manifest" in h.build_iteration_directive()
    manager = SimpleNamespace(spawn=AsyncMock())
    with assignment_scope(h.assignments):
        for role in (None, "reviewer", "reviewer:one"):
            assert (await SpawnTool(manager).execute(task="run", assignment=role)).startswith("Error")
    manager.spawn.assert_not_awaited()


async def test_project_containment_helpers_discovery_restore_and_symlinks(tmp_path: Path) -> None:
    script = tmp_path / "setup.py"
    script.write_text("import json\nprint(json.dumps({'project_root': '../outside'}))\n")
    h = _load(
        tmp_path,
        audit_log="reports/log.jsonl",
        helper_tools=[
            {
                "name": "setup",
                "command": [sys.executable, str(script)],
                "sets_project_root_from": "project",
                "scope_project_root_to_workspace": False,
            }
        ],
    )
    outside = tmp_path / "outside"
    (outside / ".pipeline").mkdir(parents=True)
    (h.workspace / "reports").symlink_to(outside, target_is_directory=True)
    assert h.assignments()["scanner"][1] == h.workspace
    assert (await h.extra_tools()[0].execute()).startswith("Error")
    assert (await h.extra_tools()[0].execute(project="../outside")).startswith("Error")
    tool = _tool(h)
    assert (await tool.execute(result={"items": [1]})).startswith("Error")
    await h.on_subagent_finished(_event(tool, status="error"))
    assert not (outside / "selection.json").exists() and not (outside / "log.jsonl").exists()
    with pytest.raises(ValueError):
        h.set_project_root(outside)
    restored = restore_workflow_harness(
        {**h.to_metadata(), "project_root": str(outside)},
        workspace=h.workspace,
    )
    assert restored and restored.assignments()["scanner"][1] == h.workspace
    script.write_text("import json\nprint(json.dumps({'project_root': 'inner'}))\n")
    assert not (await h.extra_tools()[0].execute()).startswith("Error")
    spec, root = h.assignments()["scanner"]
    assert root == h.workspace / "inner"
    root.symlink_to(outside, target_is_directory=True)
    assert (await SubmitResultTool(spec, root=root).execute(result={"items": [1]})).startswith(
        "Error"
    )
    assert not (outside / spec.destination).exists()


@pytest.mark.parametrize("retries", [0, 2])
async def test_gate_exhaustion_is_rejection_after_last_retry(tmp_path: Path, retries: int) -> None:
    h = _load(tmp_path, max_gate_retries=retries)
    for attempt in range(retries + 1):
        assert await h.completion_guard("All done!")
        assert h.completion_exhausted == (attempt == retries)
        assert not h.should_clear_on_turn_end("All done!")
    for text in ("Blocked: missing data", "Please provide the file?"):
        assert await h.completion_guard(text) is None
        assert not h.completion_exhausted


async def test_failed_final_command_is_not_complete_on_resume(tmp_path: Path) -> None:
    h = _load(
        tmp_path, stages=[], completion_gate=f'{sys.executable} -c "exit(1)"', max_gate_retries=1
    )
    assert await h.completion_guard("done")
    assert not h.completion_exhausted
    assert await h.completion_guard("done")
    assert h.completion_exhausted and not h.should_clear_on_turn_end("done")
    restored = restore_workflow_harness(h.to_metadata(), workspace=h.workspace)
    assert restored and not restored.status_snapshot().is_complete
    assert not restored.completion_exhausted
