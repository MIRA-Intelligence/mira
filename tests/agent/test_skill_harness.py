"""Tests for GlobalAntiDriftGuard, declarative SkillHarness, and paper2mcp stage driver."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.harness import (
    GlobalAntiDriftGuard,
    Paper2McpBootstrapTool,
    SkillHarnessHook,
    SkillHarnessSession,
    SkillHarnessSpec,
    StageSpec,
    check_blocking_sleep,
    check_exec_read_spam,
    check_global_venv_install,
    format_rate_limit_checkpoint,
    load_skill_harness,
    record_subagent_run,
)
from mira_engine.agent.hook import AgentHookContext
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.bus.queue import MessageBus
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest


class _ScriptedProvider(LLMProvider):
    def __init__(self, responses: list[LLMResponse], default_model: str = "weak-flash-model") -> None:
        super().__init__(api_key="test", api_base=None)
        self._responses = list(responses)
        self._default_model = default_model
        self.calls: list[list[dict[str, Any]]] = []

    def get_default_model(self) -> str:
        return self._default_model

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        self.calls.append(messages)
        if not self._responses:
            return LLMResponse(content="done")
        return self._responses.pop(0)

    async def chat_with_retry(self, *args: Any, **kwargs: Any) -> LLMResponse:
        return await self.chat(*args, **kwargs)

    async def chat_with_retry(self, *args: Any, **kwargs: Any) -> LLMResponse:
        return await self.chat(*args, **kwargs)


# ── Layer 1: Global anti-drift guards ────────────────────────────────────────


def test_global_venv_install_guard_blocks_heavy_global_and_allows_project_venv() -> None:
    # Heavy installs targeting global workspace .venv are blocked.
    blocked = check_global_venv_install("cd /tmp/chat && uv pip install torch nibabel")
    assert blocked is not None and "Global Environment Guard" in blocked
    assert "torch" in blocked and "nibabel" in blocked

    blocked_global_path = check_global_venv_install(
        "uv pip install --python ~/.mira/workspace/.venv/bin/python pymupdf"
    )
    assert blocked_global_path is not None

    # Explicit project-local venv installs are allowed!
    assert check_global_venv_install(
        "uv pip install --python /tmp/chat/le-mcp/le-mcp-env/bin/python torch nibabel pandas"
    ) is None
    assert check_global_venv_install(
        "source ./my-env/bin/activate && pip install torch"
    ) is None
    # Lightweight utility packages are allowed.
    assert check_global_venv_install("uv pip install pypdf") is None


def test_exec_read_spam_and_blocking_sleep_guards() -> None:
    # Pure single-file reads via exec are redirected to read_file.
    assert check_exec_read_spam("cat README.md") is not None
    assert check_exec_read_spam("head -120 /tmp/p28.txt") is not None
    assert check_exec_read_spam("tail -n 50 log.txt") is not None
    assert check_exec_read_spam("sed -n '120,400p' /tmp/p28.txt") is not None

    # Pipelines, mutations, and compound shell commands are NOT falsely blocked.
    assert check_exec_read_spam("cat a.txt | grep PSNR") is None
    assert check_exec_read_spam("sed -i 's/foo/bar/g' a.txt") is None
    assert check_exec_read_spam("python -c 'print(1)'") is None

    # Blocking sleep >= 5s is redirected to bg(action='wait'), short sleeps pass.
    assert check_blocking_sleep("sleep 45; tail -20 quick.log") is not None
    assert check_blocking_sleep("sleep 10") is not None
    assert check_blocking_sleep("sleep 0.5") is None


@pytest.mark.asyncio
async def test_global_guard_composes_with_existing_registry_guard() -> None:
    reg = ToolRegistry()
    global_guard = GlobalAntiDriftGuard()
    events: list[str] = []

    async def parent_guard(name: str, _params: dict[str, Any]) -> str | None:
        events.append(f"parent:{name}")
        return None

    with reg.restrict_to({"exec"}, execution_guard=parent_guard):
        with reg.with_execution_guard(global_guard):
            res = await global_guard("exec", {"command": "cat README.md"})
            assert res is not None and "read_file" in res
            composed = reg._execution_guard.get()
            assert composed is not None
            blocked = await composed("exec", {"command": "uv pip install torch"})
            assert blocked is not None and "Global Environment Guard" in blocked
    assert events == ["parent:exec"]


# ── Layer 2: Declarative SkillHarness (delegate enforcement & completion gate) ─


@pytest.mark.asyncio
async def test_skill_harness_enforces_delegation_budget_and_blocks_forged_markers(tmp_path: Path) -> None:
    skill_dir = tmp_path / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "harness.yaml").write_text(
        """
name: my-workflow
state_dir: .pipeline
stages:
  - id: setup
    title: Environment and scanning
    marker: .pipeline/setup_done
    coordinator_mode: delegate
    required_roles: [environment, scanner]
    max_coordinator_exec: 2
    prompt_hint: Spawn environment + scanner in parallel.
""",
        encoding="utf-8",
    )

    spec = load_skill_harness(skill_dir)
    assert spec is not None and spec.name == "my-workflow"

    proj = tmp_path / "proj"
    (proj / ".pipeline").mkdir(parents=True)
    harness = SkillHarnessSession(spec=spec, workspace=tmp_path, project_root=proj)

    # First 2 coordinator execs allowed; 3rd exec before spawning specialists is blocked!
    assert await harness.execution_guard("exec", {"command": "ls"}) is None
    assert await harness.execution_guard("exec", {"command": "pwd"}) is None
    blocked_exec = await harness.execution_guard("exec", {"command": "python check.py"})
    assert blocked_exec is not None and "MUST delegate" in blocked_exec and "environment, scanner" in blocked_exec

    # Trying to forge the completion marker before spawning specialists is blocked!
    blocked_marker = await harness.execution_guard(
        "write_file",
        {"path": str(proj / ".pipeline" / "setup_done"), "content": "ok"},
    )
    assert blocked_marker is not None and "Cannot write completion marker" in blocked_marker

    # Calling spawn unlocks the delegation budget and marker write.
    assert await harness.execution_guard("spawn", {"task": "scan repo"}) is None
    assert await harness.execution_guard("exec", {"command": "ls"}) is None
    assert await harness.execution_guard(
        "write_file",
        {"path": str(proj / ".pipeline" / "setup_done"), "content": "ok"},
    ) is None


@pytest.mark.asyncio
async def test_skill_harness_completion_gate_and_hook_injection(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / ".pipeline").mkdir(parents=True)
    gate_script = tmp_path / "gate.py"
    gate_script.write_text(
        "import sys, pathlib\n"
        "ok = (pathlib.Path(sys.argv[1]) / 'dist' / 'out.zip').exists()\n"
        "if not ok:\n"
        "    print('Missing dist/out.zip', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print('GATE OK')\n",
        encoding="utf-8",
    )

    spec = SkillHarnessSpec(
        name="demo-harness",
        skill_root=tmp_path,
        completion_gate=f'"{sys.executable}" "{gate_script}" "{{project_root}}"',
        stages=(
            StageSpec(
                id="stage1",
                title="Build artifact",
                markers=(".pipeline/stage1_done",),
                coordinator_mode="direct",
                prompt_hint="Produce dist/out.zip and mark stage1_done.",
            ),
        ),
    )
    harness = SkillHarnessSession(spec=spec, workspace=tmp_path, project_root=proj)

    # Hook injects status once and replaces in-place on subsequent iterations (no bloat).
    hook = SkillHarnessHook(harness)
    msgs = [{"role": "system", "content": "Base system prompt"}]
    await hook.before_iteration(AgentHookContext(iteration=0, messages=msgs))
    await hook.before_iteration(AgentHookContext(iteration=1, messages=msgs))
    assert msgs[0]["content"].count("[Skill Harness Status]") == 1
    assert "Stage 1/1: `stage1`" in msgs[0]["content"]

    # Premature completion fails because stage1_done is missing.
    cont1 = await harness.completion_guard("All done!")
    assert cont1 is not None and "stage1_done" in cont1

    # Write stage marker, but dist/out.zip still missing -> completion_gate catches it!
    (proj / ".pipeline" / "stage1_done").write_text("ok\n", encoding="utf-8")
    cont2 = await harness.completion_guard("All done!")
    assert cont2 is not None and "Missing dist/out.zip" in cont2

    # Once dist/out.zip exists, completion_guard passes cleanly!
    (proj / "dist").mkdir()
    (proj / "dist" / "out.zip").write_bytes(b"zip")
    assert await harness.completion_guard("Delivered dist/out.zip") is None

    # Explicit blocked response is allowed to stop without looping.
    harness.gate_failures = 0
    (proj / "dist" / "out.zip").unlink()
    assert await harness.completion_guard("Blocked: upstream repository requires private SSH key.") is None


@pytest.mark.asyncio
async def test_base_loop_429_produces_resumable_harness_checkpoint(tmp_path: Path) -> None:
    proj = tmp_path / "demo-mcp"
    (proj / ".pipeline").mkdir(parents=True)
    (proj / ".pipeline" / "project_setup_done").write_text("ok\n", encoding="utf-8")
    (proj / ".pipeline" / "source_setup_done").write_text("ok\n", encoding="utf-8")
    (proj / ".pipeline" / "workspace_setup_done").write_text("ok\n", encoding="utf-8")

    skill_dir = tmp_path / "skills" / "paper2mcp"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: paper2mcp\ndescription: test\n---\n# paper2mcp\n", encoding="utf-8")

    provider = _ScriptedProvider([
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id="tc-1", name="skill", arguments={"skill": "paper2mcp"})],
        ),
        LLMResponse(
            content="Error: NVIDIA API returned HTTP 429: Priority-based rate limit exceeded",
            finish_reason="error",
            error_code="rate_limit",
            error_should_retry=False,
        ),
    ])
    loop = BaseAgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="weak-flash-model",
    )

    reply = await loop.process_direct(
        "Convert repo with paper2mcp",
        session_key="cli:harness-429",
        channel="cli",
        chat_id="harness-429",
    )
    assert "429" in reply
    assert "### Resume Checkpoint" in reply
    assert "`paper2mcp`" in reply
    assert "`setup`" in reply

    # Session metadata persisted `_active_harness` so the next turn resumes at `setup` automatically!
    session = loop.sessions.get_or_create("cli:harness-429")
    saved = session.metadata.get("_active_harness")
    assert isinstance(saved, dict)
    assert saved["skill_name"] == "paper2mcp"
    assert saved["current_stage"] == "setup"
    assert saved["project_root"] == str(proj)

    # Checkpoint formatter also works standalone without a harness.
    plain = format_rate_limit_checkpoint(error_text="HTTP 429", harness_state=None, workspace=tmp_path)
    assert "### Resume Checkpoint" in plain and str(tmp_path) in plain


# ── Layer 3: Deterministic paper2mcp bootstrap & subagent run recording ──────


@pytest.mark.asyncio
async def test_paper2mcp_bootstrap_tool_and_subagent_run_recorder(tmp_path: Path) -> None:
    # Create a tiny local git repo as source.
    src_repo = tmp_path / "Lorentz-Encoding"
    src_repo.mkdir()
    (src_repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (src_repo / "model.py").write_text("def run(): return 42\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=src_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=src_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=src_repo, check=True)
    subprocess.run(["git", "add", "."], cwd=src_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=src_repo, check=True)

    ready_paths: list[Path] = []
    tool = Paper2McpBootstrapTool(
        workspace_provider=lambda: tmp_path,
        on_project_ready=lambda p: ready_paths.append(p),
    )

    raw = await tool.execute(
        project_dir="le-mcp",
        repo_source=str(src_repo),
        create_venv=False,
    )
    out = json.loads(raw)
    proj = tmp_path / "le-mcp"
    assert out["ok"] is True
    assert out["route"] == "python"
    assert len(out["commit"]) == 40
    assert ready_paths == [proj.resolve()]
    assert (proj / ".pipeline" / "project_setup_done").is_file()
    assert (proj / ".pipeline" / "source_setup_done").is_file()
    assert (proj / ".pipeline" / "workspace_setup_done").is_file()
    assert (proj / ".pipeline" / "language.json").is_file()
    assert (proj / "repo" / "Lorentz-Encoding" / "model.py").is_file()

    # Record implementer + verifier subagent runs deterministically and verify separation guard.
    (proj / "reports" / "impl.md").write_text("# impl report\n", encoding="utf-8")
    (proj / "src" / "tools" / "cest.py").write_text("def tool(): return 1\n", encoding="utf-8")
    impl_rec = record_subagent_run(
        proj,
        run_id="impl-1",
        role="implementer",
        task="cest",
        agent_id="agent-impl-1",
        status="succeeded",
        started_at="2026-12-12T10:00:00Z",
        finished_at="2026-12-12T10:05:00Z",
        owned_paths=["reports/impl.md", "src/tools/cest.py"],
        report_rel="reports/impl.md",
        produced_files=["src/tools/cest.py"],
    )
    assert impl_rec["report_sha256"] and "src/tools/cest.py" in impl_rec["produced_files"]

    (proj / "reports" / "verify.md").write_text("# verify report\n", encoding="utf-8")
    # Reusing the implementer's agent_id for verifier is deterministically rejected!
    with pytest.raises(ValueError, match="fresh distinct agents"):
        record_subagent_run(
            proj,
            run_id="ver-bad",
            role="verifier",
            task="cest",
            agent_id="agent-impl-1",
            status="succeeded",
            started_at="2026-12-12T10:06:00Z",
            finished_at="2026-12-12T10:07:00Z",
            owned_paths=["reports/verify.md", "src/tools/cest.py"],
            report_rel="reports/verify.md",
            implementation_run_id="impl-1",
            tested_files=["src/tools/cest.py"],
        )

    # Distinct verifier agent_id succeeds and persists valid schema-1 record!
    ver_rec = record_subagent_run(
        proj,
        run_id="ver-1",
        role="verifier",
        task="cest",
        agent_id="agent-ver-1",
        status="succeeded",
        started_at="2026-12-12T10:06:00Z",
        finished_at="2026-12-12T10:07:00Z",
        owned_paths=["reports/verify.md", "src/tools/cest.py"],
        report_rel="reports/verify.md",
        implementation_run_id="impl-1",
        tested_files=["src/tools/cest.py"],
    )
    assert ver_rec["implementation_run_id"] == "impl-1"
    saved_state = json.loads((proj / "reports" / "agent-runs.json").read_text(encoding="utf-8"))
    assert len(saved_state["runs"]) == 2


@pytest.mark.asyncio
async def test_weak_model_drift_blocked_end_to_end_in_base_loop(tmp_path: Path) -> None:
    proj = tmp_path / "demo-mcp"
    (proj / ".pipeline").mkdir(parents=True)
    for marker in ("project_setup_done", "source_setup_done", "workspace_setup_done"):
        (proj / ".pipeline" / marker).write_text("ok\n", encoding="utf-8")

    skill_dir = tmp_path / "skills" / "paper2mcp"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: paper2mcp\ndescription: test\n---\n# paper2mcp\n", encoding="utf-8")

    # Script a weak model that loads paper2mcp, then tries every bad habit:
    # 1) heavy global pip install, 2) exec('cat ...'), 3) exec('sleep 45'),
    # 4) forging stage marker without spawning specialists.
    provider = _ScriptedProvider([
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id="c1", name="skill", arguments={"skill": "paper2mcp"})],
        ),
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(id="c2", name="exec", arguments={"command": "uv pip install torch"}),
                ToolCallRequest(id="c3", name="exec", arguments={"command": "cat README.md"}),
                ToolCallRequest(id="c4", name="exec", arguments={"command": "sleep 45"}),
                ToolCallRequest(
                    id="c5",
                    name="write_file",
                    arguments={"path": str(proj / ".pipeline" / "environment_and_selection_done"), "content": "ok"},
                ),
            ],
        ),
        LLMResponse(content="Blocked: waiting for user confirmation of repo credentials."),
    ])
    loop = BaseAgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="weak-flash-model",
    )

    reply = await loop.process_direct(
        "Convert this repo with paper2mcp",
        session_key="cli:weak-drift",
        channel="cli",
        chat_id="weak-drift",
    )
    assert "Blocked" in reply

    # Inspect the tool results fed back to the model on call #3: all 4 drift actions were blocked!
    tool_msgs = [m for m in provider.calls[2] if m.get("role") == "tool"]
    contents = {m.get("tool_call_id"): str(m.get("content") or "") for m in tool_msgs}
    assert "Global Environment Guard" in contents["c2"]
    assert "read_file" in contents["c3"]
    assert "bg(action='wait'" in contents["c4"]
    assert "Cannot write completion marker" in contents["c5"]
    # Dynamic bootstrap tool is cleaned up after the turn.
    assert not loop.tools.has("paper2mcp_bootstrap")
    # Stage marker was NOT forged on disk.
    assert not (proj / ".pipeline" / "environment_and_selection_done").exists()


@pytest.mark.asyncio
async def test_weak_model_drift_blocked_end_to_end_in_base_loop(tmp_path: Path) -> None:
    proj = tmp_path / "demo-mcp"
    (proj / ".pipeline").mkdir(parents=True)
    for marker in ("project_setup_done", "source_setup_done", "workspace_setup_done"):
        (proj / ".pipeline" / marker).write_text("ok\n", encoding="utf-8")

    skill_dir = tmp_path / "skills" / "paper2mcp"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: paper2mcp\ndescription: test\n---\n# paper2mcp\n", encoding="utf-8")

    # Script a weak model that loads paper2mcp, then tries every bad habit:
    # 1) heavy global pip install, 2) exec('cat ...'), 3) exec('sleep 45'),
    # 4) forging stage marker without spawning specialists.
    provider = _ScriptedProvider([
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id="c1", name="skill", arguments={"skill": "paper2mcp"})],
        ),
        LLMResponse(
            content="",
            tool_calls=[
                ToolCallRequest(id="c2", name="exec", arguments={"command": "uv pip install torch"}),
                ToolCallRequest(id="c3", name="exec", arguments={"command": "cat README.md"}),
                ToolCallRequest(id="c4", name="exec", arguments={"command": "sleep 45"}),
                ToolCallRequest(
                    id="c5",
                    name="write_file",
                    arguments={"path": str(proj / ".pipeline" / "environment_and_selection_done"), "content": "ok"},
                ),
            ],
        ),
        LLMResponse(content="Blocked: waiting for user confirmation of repo credentials."),
    ])
    loop = BaseAgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="weak-flash-model",
    )

    reply = await loop.process_direct(
        "Convert this repo with paper2mcp",
        session_key="cli:weak-drift",
        channel="cli",
        chat_id="weak-drift",
    )
    assert "Blocked" in reply

    # Inspect the tool results fed back to the model on call #3: all 4 drift actions were blocked!
    tool_msgs = [m for m in provider.calls[2] if m.get("role") == "tool"]
    contents = {m.get("tool_call_id"): str(m.get("content") or "") for m in tool_msgs}
    assert "Global Environment Guard" in contents["c2"]
    assert "read_file" in contents["c3"]
    assert "bg(action='wait'" in contents["c4"]
    assert "Cannot write completion marker" in contents["c5"]
    # Dynamic bootstrap tool is cleaned up after the turn.
    assert not loop.tools.has("paper2mcp_bootstrap")
    # Stage marker was NOT forged on disk.
    assert not (proj / ".pipeline" / "environment_and_selection_done").exists()
