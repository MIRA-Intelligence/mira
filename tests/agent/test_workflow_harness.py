"""Tests for GlobalAntiDriftGuard, WorkflowHarness ABC, and DeclarativeWorkflowHarness."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.harness import (
    WORKFLOW_DIRECTIVE_TAG,
    DeclarativeWorkflowHarness,
    GlobalAntiDriftGuard,
    SubagentCompletionEvent,
    WorkflowHarness,
    WorkflowHarnessHook,
    WorkflowStatus,
    check_blocking_sleep,
    check_exec_read_spam,
    check_global_venv_install,
    format_rate_limit_checkpoint,
    load_workflow_harness,
    restore_workflow_harness,
)
from mira_engine.agent.hook import AgentHookContext
from mira_engine.agent.subagent import SubagentManager
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest


# ---------------------------------------------------------------------------
# Layer 1 — GlobalAntiDriftGuard (blocks drift, zero false positives)
# ---------------------------------------------------------------------------


def test_global_venv_guard_blocks_bare_heavy_install_and_allows_isolated_envs() -> None:
    # Bare installs of heavy ML frameworks targeting shared global .venv -> blocked.
    assert check_global_venv_install("uv pip install torch nibabel") is not None
    assert check_global_venv_install("pip install pymupdf transformers") is not None
    assert check_global_venv_install("python -m pip install monai") is not None
    # Explicit pointer to global ~/.mira/workspace/.venv -> blocked.
    assert check_global_venv_install(
        "uv pip install --python ~/.mira/workspace/.venv/bin/python torch"
    ) is not None

    # Isolated project venvs, conda/mamba/poetry/pixi, explicit paths/vars -> ALLOWED.
    assert check_global_venv_install(
        "uv pip install --python ./proj-env/bin/python torch nibabel"
    ) is None
    assert check_global_venv_install(
        "source ./proj-env/bin/activate && pip install torch"
    ) is None
    assert check_global_venv_install("conda run -n bio pip install torch") is None
    assert check_global_venv_install("mamba run -n med pip install monai") is None
    assert check_global_venv_install("poetry run pip install transformers") is None
    assert check_global_venv_install("pixi run pip install jax") is None
    assert check_global_venv_install("/tmp/my_py312/bin/pip install torch") is None
    assert check_global_venv_install('"$PY" -m pip install torch') is None
    assert check_global_venv_install('"$ENV_DIR/bin/pip" install torch') is None

    # Everyday lighter packages (pytest, scipy, requests) -> ALLOWED even globally.
    assert check_global_venv_install("uv pip install pytest requests") is None
    assert check_global_venv_install("pip install scipy scikit-learn") is None


def test_exec_read_spam_and_blocking_sleep_zero_false_positives(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()

    # Pure single-file reads inside workspace -> redirected to read_file.
    assert check_exec_read_spam("cat README.md", workspace=ws) is not None
    assert check_exec_read_spam("head -n 120 train.py", workspace=ws) is not None
    assert check_exec_read_spam("head -40 train.py", workspace=ws) is not None
    assert check_exec_read_spam("sed -n '120,400p' paper.md", workspace=ws) is not None

    # Legitimate patterns MUST pass without blocking:
    # 1. tail (ReadFileTool cannot read backwards from EOF)
    assert check_exec_read_spam("tail -n 50 train.log", workspace=ws) is None
    assert check_exec_read_spam("tail -f server.log", workspace=ws) is None
    # 2. head -c / --bytes (binary prefix reads)
    assert check_exec_read_spam("head -c 256 model.bin", workspace=ws) is None
    assert check_exec_read_spam("head --bytes=64 header.dat", workspace=ws) is None
    # 3. Shell pipelines, redirections, and in-place edits
    assert check_exec_read_spam("cat a.txt b.txt > merged.txt", workspace=ws) is None
    assert check_exec_read_spam("cat README.md | grep -i install", workspace=ws) is None
    assert check_exec_read_spam("sed -i '' 's/foo/bar/g' a.txt", workspace=ws) is None
    # 4. Absolute paths outside workspace (read_file may be workspace-restricted)
    assert check_exec_read_spam("cat /tmp/external.log", workspace=ws) is None
    assert check_exec_read_spam("head -n 20 /Volumes/data/notes.txt", workspace=ws) is None

    # Standalone sleep >= 10 -> redirected; short or compound sleep -> ALLOWED.
    assert check_blocking_sleep("sleep 45") is not None
    assert check_blocking_sleep("sleep 10") is not None
    assert check_blocking_sleep("sleep 2") is None
    assert check_blocking_sleep("sleep 5 && curl -fsS http://127.0.0.1:8000/health") is None
    assert check_blocking_sleep("sleep 15 && ls -la output/") is None


@pytest.mark.asyncio
async def test_global_guard_respects_has_bg_tool_and_composes_with_existing_guard(tmp_path: Path) -> None:
    class _EchoTool(Tool):
        @property
        def name(self) -> str:
            return "exec"

        @property
        def description(self) -> str:
            return "echo"

        @property
        def parameters(self) -> dict[str, Any]:
            return {"type": "object", "properties": {"command": {"type": "string"}}}

        async def execute(self, command: str = "", **_: Any) -> str:
            return f"ran:{command}"

    reg = ToolRegistry()
    reg.register(_EchoTool())

    async def parent_guard(name: str, params: dict[str, Any]) -> str | None:
        if "forbidden" in str(params.get("command", "")):
            return "Error: blocked by parent policy"
        return None

    # Simulate subagent without `bg` tool -> standalone sleep is NOT falsely redirected to bg.
    subagent_guard = GlobalAntiDriftGuard(has_read_file=True, has_bg_tool=False, workspace=tmp_path)
    with reg.restrict_to({"exec"}, execution_guard=parent_guard):
        with reg.with_execution_guard(subagent_guard):
            assert "blocked by parent policy" in await reg.execute("exec", {"command": "forbidden"})
            assert "read_file" in await reg.execute("exec", {"command": "cat notes.txt"})
            assert (await reg.execute("exec", {"command": "sleep 15"})).startswith("ran:")
            assert (await reg.execute("exec", {"command": "tail -n 20 train.log"})).startswith("ran:")


# ---------------------------------------------------------------------------
# Layer 2a — WorkflowHarness ABC custom extensibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_workflow_harness_subclass_integrates_with_hook(tmp_path: Path) -> None:
    observed: list[tuple[str, str]] = []

    class _CustomHarness(WorkflowHarness):
        @property
        def name(self) -> str:
            return "custom-pipeline"

        def status_snapshot(self) -> WorkflowStatus:
            return WorkflowStatus(
                harness_name="custom-pipeline",
                current_stage_id="analyze",
                current_stage_title="Analyze",
                stage_index=1,
                total_stages=1,
                project_root=tmp_path,
                completed_markers=(),
                is_complete=False,
            )

        def build_iteration_directive(self) -> str:
            return f"{WORKFLOW_DIRECTIVE_TAG}\nWorkflow: custom-pipeline | Stage 1/1"

        async def on_tool_result(self, tool_name: str, params: dict[str, Any], result: str) -> None:
            observed.append((tool_name, result))

        def to_metadata(self) -> dict[str, Any]:
            return {"harness_name": self.name, "current_stage": "analyze"}

    harness = _CustomHarness()
    hook = WorkflowHarnessHook(harness)
    messages = [{"role": "system", "content": "Base system prompt"}]
    ctx = AgentHookContext(
        iteration=0,
        messages=messages,
        tool_calls=[ToolCallRequest(id="tc1", name="spawn", arguments={"label": "worker"})],
        tool_results=["Spawned worker"],
    )
    await hook.before_iteration(ctx)
    assert WORKFLOW_DIRECTIVE_TAG in messages[0]["content"]
    await hook.before_iteration(ctx)
    assert messages[0]["content"].count(WORKFLOW_DIRECTIVE_TAG) == 1
    await hook.after_iteration(ctx)
    assert observed == [("spawn", "Spawned worker")]


# ---------------------------------------------------------------------------
# Layer 2b — DeclarativeWorkflowHarness (`harness.yaml`)
# ---------------------------------------------------------------------------


def _write_sample_workflow_dir(root: Path, *, gate_passes: bool = True) -> Path:
    wf_dir = root / "sample-workflow"
    scripts_dir = wf_dir / "scripts"
    scripts_dir.mkdir(parents=True)

    # Helper bootstrap script declared via `helper_tools`
    (scripts_dir / "init_project.py").write_text(
        "import argparse, json\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--project-dir', required=True)\n"
        "p.add_argument('--tag', default='v1')\n"
        "args = p.parse_args()\n"
        "root = Path(args.project_dir)\n"
        "(root / '.pipeline').mkdir(parents=True, exist_ok=True)\n"
        "(root / '.pipeline' / 'bootstrap_done').write_text(args.tag, encoding='utf-8')\n"
        "print(json.dumps({'status': 'ok', 'project_root': str(root), 'tag': args.tag}))\n",
        encoding="utf-8",
    )

    # Deterministic completion gate script
    (scripts_dir / "verify.py").write_text(
        "import argparse, sys\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--project-root', required=True)\n"
        "args = p.parse_args()\n"
        "marker = Path(args.project_root) / 'FINAL_OK'\n"
        f"if {'True' if gate_passes else 'marker.exists()'}:\n"
        "    print('VERIFY_OK')\n"
        "    sys.exit(0)\n"
        "print('MISSING FINAL_OK', file=sys.stderr)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )

    (wf_dir / "harness.yaml").write_text(
        f"""schema_version: 1
name: sample-workflow
state_dir: .pipeline
audit_log: reports/subagent-events.jsonl
max_gate_retries: 2
allow_user_clarification: true
exempt_exec_patterns:
  - "scripts/verify.py"
helper_tools:
  - name: sample_bootstrap
    description: "Initialize project directory and bootstrap marker."
    command: ["{sys.executable}", "{{skill_root}}/scripts/init_project.py"]
    sets_project_root_from: project_dir
    parameters:
      project_dir:
        type: string
        required: true
      tag:
        type: string
        required: false
stages:
  - id: bootstrap
    title: "Bootstrap Project"
    coordinator_mode: direct
    markers:
      - .pipeline/bootstrap_done
    prompt_hint: "Run sample_bootstrap once."
  - id: build
    title: "Parallel Build"
    coordinator_mode: delegate
    required_roles: [builder, reviewer]
    max_coordinator_exec: 2
    lock_exec_until_wait: true
    markers:
      - .pipeline/build_done
    prompt_hint: "Spawn builder and reviewer, then wait_subagents."
completion_gate:
  command: "{sys.executable} {{skill_root}}/scripts/verify.py --project-root {{project_root}}"
  timeout_seconds: 30
""",
        encoding="utf-8",
    )
    return wf_dir


@pytest.mark.asyncio
async def test_declarative_harness_helper_tool_delegation_lock_and_audit(tmp_path: Path) -> None:
    wf_dir = _write_sample_workflow_dir(tmp_path, gate_passes=False)
    ws = tmp_path / "ws"
    ws.mkdir()

    harness = load_workflow_harness(wf_dir, workspace=ws)
    assert isinstance(harness, DeclarativeWorkflowHarness)
    assert harness.name == "sample-workflow"
    assert harness.current_stage().id == "bootstrap"

    # 1. Execute workflow-declared helper tool (zero hardcoding in mira_engine).
    extras = harness.extra_tools()
    assert [t.name for t in extras] == ["sample_bootstrap"]
    assert f"Workspace: `{ws.resolve()}`" in harness.build_iteration_directive()
    # Out-of-workspace path is rejected cleanly by default workspace containment.
    escaped = await extras[0].execute(project_dir=str(tmp_path / "outside-dir"), tag="alpha")
    assert escaped.startswith("Error:") and "must stay inside the active workspace" in escaped
    assert harness.project_root is None

    proj = ws / "demo-proj"
    out = json.loads(await extras[0].execute(project_dir="demo-proj", tag="alpha"))
    assert out["status"] == "ok"
    assert harness.project_root == proj.resolve()
    assert harness.current_stage().id == "build"

    # 2. Cannot forge completion marker before spawning specialists.
    forged = await harness.execution_guard("write_file", {"path": str(proj / ".pipeline/build_done")})
    assert forged is not None and "Cannot write completion marker" in forged

    # 3. Coordinator exec budget (2), exempt verify script does not consume budget.
    assert await harness.execution_guard("exec", {"command": "python scripts/verify.py"}) is None
    assert await harness.execution_guard("exec", {"command": "ls -la"}) is None
    assert await harness.execution_guard("exec", {"command": "git status"}) is None
    blocked_budget = await harness.execution_guard("exec", {"command": "echo 3rd"})
    assert blocked_budget is not None and "budget (2) reached" in blocked_budget

    # 4. A FAILED spawn must NOT unlock delegation!
    await harness.on_tool_result("spawn", {"label": "builder"}, "Error: invalid role")
    still_blocked = await harness.execution_guard("exec", {"command": "echo still"})
    assert still_blocked is not None and "budget (2) reached" in still_blocked

    # 5. A SUCCEEDED spawn locks coordinator exec until wait_subagents completes.
    await harness.on_tool_result("spawn", {"label": "builder"}, "Subagent [abc] started")
    locked = await harness.execution_guard("exec", {"command": "echo jump-ahead"})
    assert locked is not None and "wait_subagents" in locked

    # Yielding a wait for a correction (or timeout) is not a completed barrier.
    await harness.on_tool_result("wait_subagents", {}, '{"subagents":[{"id":"abc","status":"running"}]}')
    assert await harness.execution_guard("exec", {"command": "echo still-running"})

    # 6. Once wait_subagents returns (even if a specialist failed), exec unlocks for recovery.
    await harness.on_tool_result("wait_subagents", {}, "Subagent [abc] finished with error")
    assert await harness.execution_guard("exec", {"command": "echo inspect-failure"}) is None

    # 7. Subagent host audit log writes to declared `audit_log`.
    await harness.on_subagent_finished(
        SubagentCompletionEvent(
            task_id="abc",
            label="builder",
            role="builder",
            status="ok",
            result="done",
            started_at=1000.0,
            finished_at=1010.0,
        )
    )
    audit_path = proj / "reports" / "subagent-events.jsonl"
    assert audit_path.is_file()
    entry = json.loads(audit_path.read_text(encoding="utf-8").strip())
    assert entry["agent_id"] == "abc" and entry["status"] == "succeeded"


@pytest.mark.asyncio
async def test_declarative_completion_guard_clarification_vs_premature_finish(tmp_path: Path) -> None:
    wf_dir = _write_sample_workflow_dir(tmp_path, gate_passes=False)
    ws = tmp_path / "ws"
    proj = ws / "p"
    (proj / ".pipeline").mkdir(parents=True)
    (proj / ".pipeline" / "bootstrap_done").write_text("ok", encoding="utf-8")

    harness = load_workflow_harness(wf_dir, workspace=ws, project_root=proj)
    assert harness is not None

    # Clarifying questions to the user MUST pass through without blocking!
    assert await harness.completion_guard("论文没有公开代码仓库，请问您有本地源码路径吗？") is None
    assert await harness.completion_guard("Could you please confirm which branch you want to use?") is None

    # Explicit blocked report passes through.
    assert await harness.completion_guard("Blocked: repository requires authentication.") is None

    # Premature completion claim while Stage 2 incomplete is rejected.
    rejected = await harness.completion_guard("All done! Everything is built.")
    assert rejected is not None and "Stage 'build'" in rejected

    # Mark build done, but completion gate fails until FINAL_OK exists.
    (proj / ".pipeline" / "build_done").write_text("ok", encoding="utf-8")
    harness.gate_failures = 0
    gate_fail = await harness.completion_guard("All done!")
    assert gate_fail is not None and "MISSING FINAL_OK" in gate_fail
    assert harness.should_clear_on_turn_end("All done!") is False

    # Create FINAL_OK -> completion gate passes and harness requests clear.
    (proj / "FINAL_OK").write_text("ok", encoding="utf-8")
    assert await harness.completion_guard("All done!") is None
    assert harness.should_clear_on_turn_end("All done!") is True


def test_restore_workflow_harness_and_429_checkpoint(tmp_path: Path) -> None:
    wf_dir = _write_sample_workflow_dir(tmp_path)
    ws = tmp_path / "ws"
    proj = ws / "p"
    (proj / ".pipeline").mkdir(parents=True)
    (proj / ".pipeline" / "bootstrap_done").write_text("ok", encoding="utf-8")

    harness = load_workflow_harness(wf_dir, workspace=ws, project_root=proj)
    assert harness is not None
    meta = harness.to_metadata()
    assert meta["harness_name"] == "sample-workflow"
    assert meta["current_stage"] == "build"

    restored = restore_workflow_harness(meta, workspace=ws)
    assert restored is not None
    assert restored.project_root == proj.resolve()
    assert restored.current_stage().id == "build"

    summary = format_rate_limit_checkpoint(
        error_text="Error calling LLM: 429 Too Many Requests",
        harness_state=meta,
        workspace=ws,
    )
    assert "### Resume Checkpoint" in summary
    assert "`sample-workflow`" in summary
    assert "`build`" in summary


# ---------------------------------------------------------------------------
# End-to-end BaseAgentLoop & SubagentManager integration tests
# ---------------------------------------------------------------------------


class _ScriptedProvider(LLMProvider):
    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__(api_key="test")
        self._responses = list(responses)
        self.seen_messages: list[list[dict[str, Any]]] = []
        self.seen_tools: list[list[str]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        **_: Any,
    ) -> LLMResponse:
        self.seen_messages.append([dict(m) for m in messages])
        self.seen_tools.append([t["function"]["name"] for t in (tools or []) if "function" in t])
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(content="Done.", finish_reason="stop")

    async def chat_with_retry(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        return await self.chat(messages=messages, tools=tools, model=model, **kwargs)

    def get_default_model(self) -> str:
        return "mock/test-model"


@pytest.mark.asyncio
async def test_base_loop_end_to_end_declarative_harness_and_429_resume(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    skills_dir = ws / "skills"
    wf_dir = _write_sample_workflow_dir(skills_dir, gate_passes=True)
    (wf_dir / "SKILL.md").write_text("---\nname: sample-workflow\ndescription: demo\n---\nDemo.", encoding="utf-8")

    # Turn 1: loads skill, uses declarative helper tool, drifts into bare torch install & exec spam,
    # hits 429 mid-Stage 2 -> saves _active_harness + emits Resume Checkpoint.
    proj = ws / "proj1"
    provider = _ScriptedProvider(
        [
            LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="c1", name="skill", arguments={"skill": "sample-workflow"})],
            ),
            LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="c2", name="sample_bootstrap", arguments={"project_dir": str(proj)})],
            ),
            LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="c3", name="exec", arguments={"command": "uv pip install torch"})],
            ),
            LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="c4", name="exec", arguments={"command": "cat README.md"})],
            ),
            LLMResponse(
                content="Error calling LLM: HTTP 429 rate limit exceeded",
                finish_reason="error",
                error_code="rate_limit",
            ),
        ]
    )
    loop = BaseAgentLoop(bus=MessageBus(), provider=provider, workspace=ws, model="mock/test-model")
    out1 = await loop._process_message(
        InboundMessage(channel="cli", sender_id="u", chat_id="c1", content="run sample workflow")
    )
    assert out1 is not None
    assert "### Resume Checkpoint" in out1.content
    assert "`sample-workflow`" in out1.content
    assert "`build`" in out1.content

    # Helper tool was dynamically registered during turn, then cleanly unregistered afterward!
    assert "sample_bootstrap" in provider.seen_tools[1]
    assert not loop.tools.has("sample_bootstrap")

    # Both drift calls were blocked before execution.
    tool_msgs = [str(m.get("content", "")) for m in provider.seen_messages[-1] if m.get("role") == "tool"]
    assert any("Global Environment Guard" in t for t in tool_msgs)
    assert any("read_file" in t for t in tool_msgs)

    # Session persisted _active_harness for Stage 2 resume.
    session = loop.sessions.get_or_create("cli:c1")
    assert session.metadata["_active_harness"]["harness_name"] == "sample-workflow"
    assert session.metadata["_active_harness"]["current_stage"] == "build"


@pytest.mark.asyncio
async def test_subagent_inherits_safe_anti_drift_guard_without_bg_deadlock(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "train.log").write_text("line1\nline2\n", encoding="utf-8")

    # Subagent tries bare torch install (blocked), bare cat inside ws (blocked),
    # tail -n 5 train.log (allowed!), and finishes cleanly.
    provider = _ScriptedProvider(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallRequest(id="s1", name="exec", arguments={"command": "uv pip install torch"}),
                    ToolCallRequest(id="s2", name="exec", arguments={"command": "cat train.log"}),
                    ToolCallRequest(id="s3", name="exec", arguments={"command": "tail -n 5 train.log"}),
                ],
            ),
            LLMResponse(content="Subagent finished cleanly.", finish_reason="stop"),
        ]
    )
    mgr = SubagentManager(provider=provider, workspace=ws, bus=MessageBus(), model="mock/test-model")
    result, _ = await mgr.consult(role="student", task="inspect log", workspace=ws)
    assert "Subagent finished cleanly." in result

    tool_msgs = [str(m.get("content", "")) for m in provider.seen_messages[-1] if m.get("role") == "tool"]
    assert any("Global Environment Guard" in t for t in tool_msgs)
    assert any("read_file" in t for t in tool_msgs)
    assert any("line1" in t for t in tool_msgs)


def test_engine_has_zero_hardcoded_skill_specific_harness_references() -> None:
    """Guarantee mira_engine/agent/ contains zero hardcoded paper2mcp harness logic."""
    agent_dir = Path(__file__).resolve().parents[2] / "mira_engine" / "agent"
    offenders: list[str] = []
    for py_file in agent_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if "paper2mcp" in text.lower():
            offenders.append(str(py_file.relative_to(agent_dir.parent.parent)))
    assert offenders == []


@pytest.mark.asyncio
async def test_spawn_tool_hides_team_roles_outside_team_profile_and_tool_hint_uses_label(tmp_path: Path) -> None:
    from mira_engine.agent.tools.spawn import SpawnTool

    seen: dict[str, Any] = {}
    mgr = SubagentManager(
        provider=_ScriptedProvider([]),
        workspace=tmp_path,
        bus=MessageBus(),
        model="mock/test-model",
    )

    async def _fake_spawn(**kwargs: Any) -> str:
        seen.clear()
        seen.update(kwargs)
        return "started"

    mgr.spawn = _fake_spawn  # type: ignore[method-assign]
    tool = SpawnTool(manager=mgr)

    # Non-team mode hides `role` from schema and ignores any hallucinated role.
    tool.set_team_mode(False)
    assert "role" not in tool.parameters["properties"]
    assert "role='student'" not in tool.description
    assert await tool.execute(task="setup env", label="env-manager", role="student") == "started"
    assert seen["role"] is None
    assert seen["label"] == "env-manager"

    # Team mode exposes `role` and passes it through cleanly.
    tool.set_team_mode(True)
    assert tool.parameters["properties"]["role"]["enum"] == ["student", "critic"]
    assert await tool.execute(task="run exp", label="trainer", role="student") == "started"
    assert seen["role"] == "student"

    # _tool_hint prioritizes `label` even when `role` comes first in dict order.
    hint = BaseAgentLoop._tool_hint(
        [
            ToolCallRequest(
                id="s1",
                name="spawn",
                arguments={"role": "student", "label": "environment-manager", "task": "install deps"},
            ),
            ToolCallRequest(
                id="s2",
                name="spawn",
                arguments={"label": "tutorial-scanner", "task": "scan repo"},
            ),
        ]
    )
    assert hint == 'spawn("environment-manager", role="student"), spawn("tutorial-scanner")'

