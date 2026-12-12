"""Declarative Skill Harness: stage tracking, delegation enforcement, and completion gates.

A multi-stage skill can ship an optional ``harness.yaml`` alongside ``SKILL.md``
to move workflow control from soft prompt text into deterministic runtime gates:
- ``before_iteration`` injects a compact live status directive for the current stage.
- ``execution_guard`` enforces coordinator delegation budgets and blocks forging
  stage markers before specialists have run.
- ``completion_guard`` runs deterministic verification commands (e.g.
  ``verify_workflow.py --through complete``) before allowing the coordinator to stop.
- Active harness state persists in ``session.metadata["_active_harness"]`` so
  interruptions (including HTTP 429 rate limits) resume at the exact active stage.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from loguru import logger

from mira_engine.agent.hook import AgentHook, AgentHookContext

CoordinatorMode = Literal["direct", "delegate"]

_HARNESS_DIRECTIVE_TAG = "[Skill Harness Status]"
_BLOCKED_MARKERS = ("blocked:", "cannot proceed", "unable to proceed", "无法继续", "被阻塞")


@dataclass(frozen=True)
class StageSpec:
    id: str
    title: str
    markers: tuple[str, ...] = ()
    coordinator_mode: CoordinatorMode = "direct"
    required_roles: tuple[str, ...] = ()
    max_coordinator_exec: int | None = None
    gate_command: str = ""
    prompt_hint: str = ""


@dataclass(frozen=True)
class SkillHarnessSpec:
    name: str
    skill_root: Path
    state_dir: str = ".pipeline"
    state_file: str = "reports/agent-runs.json"
    record_subagent_runs: bool = False
    bootstrap_tool: str = ""
    completion_gate: str = ""
    max_gate_retries: int = 4
    stages: tuple[StageSpec, ...] = ()


def _parse_stage(raw: dict[str, Any]) -> StageSpec:
    stage_id = str(raw.get("id") or "").strip()
    if not stage_id:
        raise ValueError("Harness stage missing 'id'")
    title = str(raw.get("title") or stage_id).strip()
    raw_markers = raw.get("markers")
    if isinstance(raw_markers, str):
        markers = (raw_markers.strip(),) if raw_markers.strip() else ()
    elif isinstance(raw_markers, list):
        markers = tuple(str(m).strip() for m in raw_markers if isinstance(m, str) and m.strip())
    elif isinstance(raw.get("marker"), str) and raw["marker"].strip():
        markers = (raw["marker"].strip(),)
    else:
        markers = ()

    mode_raw = str(raw.get("coordinator_mode") or "direct").strip().lower()
    mode: CoordinatorMode = "delegate" if mode_raw == "delegate" else "direct"

    raw_roles = raw.get("required_roles")
    roles = (
        tuple(str(r).strip() for r in raw_roles if isinstance(r, str) and r.strip())
        if isinstance(raw_roles, list)
        else ()
    )

    max_exec_raw = raw.get("max_coordinator_exec")
    max_exec = int(max_exec_raw) if isinstance(max_exec_raw, int) and max_exec_raw >= 0 else None

    return StageSpec(
        id=stage_id,
        title=title,
        markers=markers,
        coordinator_mode=mode,
        required_roles=roles,
        max_coordinator_exec=max_exec,
        gate_command=str(raw.get("gate_command") or "").strip(),
        prompt_hint=str(raw.get("prompt_hint") or "").strip(),
    )


def load_skill_harness(skill_root: Path, skill_name: str | None = None) -> SkillHarnessSpec | None:
    """Load ``harness.yaml`` from ``skill_root`` (or built-in default for known skills)."""
    resolved_root = Path(skill_root).expanduser().resolve(strict=False)
    yaml_path = resolved_root / "harness.yaml"
    if yaml_path.is_file():
        try:
            data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse skill harness {}: {}", yaml_path, exc)
            return None
        if not isinstance(data, dict):
            return None
        raw_stages = data.get("stages")
        stages = tuple(
            _parse_stage(item) for item in raw_stages if isinstance(item, dict)
        ) if isinstance(raw_stages, list) else ()
        return SkillHarnessSpec(
            name=str(data.get("name") or skill_name or resolved_root.name).strip(),
            skill_root=resolved_root,
            state_dir=str(data.get("state_dir") or ".pipeline").strip(),
            state_file=str(data.get("state_file") or "reports/agent-runs.json").strip(),
            record_subagent_runs=bool(data.get("record_subagent_runs", False)),
            bootstrap_tool=str(data.get("bootstrap_tool") or "").strip(),
            completion_gate=str(data.get("completion_gate") or "").strip(),
            max_gate_retries=max(1, int(data.get("max_gate_retries", 4))),
            stages=stages,
        )

    effective_name = (skill_name or resolved_root.name).strip().lower()
    if effective_name == "paper2mcp":
        from mira_engine.agent.harness.paper2mcp_driver import default_paper2mcp_harness

        return default_paper2mcp_harness(resolved_root)
    return None


@dataclass
class SkillHarnessSession:
    """Mutable runtime state for one active Skill Harness across a conversation."""

    spec: SkillHarnessSpec
    workspace: Path
    project_root: Path | None = None
    stage_exec_counts: dict[str, int] = field(default_factory=dict)
    stage_spawned_counts: dict[str, int] = field(default_factory=dict)
    gate_failures: int = 0

    def discover_project_root(self) -> Path | None:
        """Return ``project_root`` if set, else probe ``workspace`` for a `.pipeline` dir."""
        if self.project_root is not None and self.project_root.exists():
            return self.project_root
        if (self.workspace / self.spec.state_dir).is_dir():
            self.project_root = self.workspace
            return self.project_root
        if self.workspace.is_dir():
            candidates = sorted(
                (
                    child
                    for child in self.workspace.iterdir()
                    if child.is_dir() and (child / self.spec.state_dir).is_dir()
                ),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                self.project_root = candidates[0]
                return self.project_root
        return self.project_root

    def set_project_root(self, path: str | Path) -> Path:
        resolved = Path(path).expanduser().resolve(strict=False)
        self.project_root = resolved
        return resolved

    def completed_markers(self) -> list[str]:
        root = self.discover_project_root()
        if root is None:
            return []
        found: list[str] = []
        for stage in self.spec.stages:
            for marker in stage.markers:
                if (root / marker).exists() and marker not in found:
                    found.append(marker)
        return found

    def current_stage(self) -> StageSpec | None:
        if not self.spec.stages:
            return None
        root = self.discover_project_root()
        if root is None:
            return self.spec.stages[0]
        for stage in self.spec.stages:
            if not stage.markers:
                continue
            if not all((root / marker).exists() for marker in stage.markers):
                return stage
        return None

    def _has_recorded_runs_for_roles(self, roles: tuple[str, ...]) -> bool:
        if not roles:
            return True
        root = self.discover_project_root()
        if root is None:
            return False
        state_path = root / self.spec.state_file
        if not state_path.is_file():
            return False
        try:
            payload = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        runs = payload.get("runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            return False
        seen_roles = {
            str(item.get("role") or "").strip().lower()
            for item in runs
            if isinstance(item, dict) and item.get("status") == "succeeded"
        }
        return any(role.lower() in seen_roles for role in roles)

    def _project_python(self) -> str:
        root = self.discover_project_root()
        if root is not None and root.is_dir():
            for child in sorted(root.iterdir()):
                if child.is_dir() and (child.name.endswith("-env") or child.name in {".venv", "venv"}):
                    cand = child / "bin" / "python"
                    if cand.exists():
                        return str(cand)
        return sys.executable

    def _format_gate_command(self, template: str) -> str:
        root = self.discover_project_root() or self.workspace
        return template.format(
            project_root=str(root),
            skill_root=str(self.spec.skill_root),
            project_python=self._project_python(),
        )

    def _is_verification_exec(self, command: str) -> bool:
        return "verify_workflow.py" in command or "verify_mcp_server.py" in command

    async def execution_guard(self, name: str, params: dict[str, Any]) -> str | None:
        """Enforce stage delegation budgets and prevent marker forgery."""
        stage = self.current_stage()
        if stage is None:
            return None

        if name == "spawn":
            self.stage_spawned_counts[stage.id] = self.stage_spawned_counts.get(stage.id, 0) + 1
            return None

        if name == "write_file":
            raw_path = str(params.get("path") or "").replace("\\", "/")
            if stage.coordinator_mode == "delegate" and stage.required_roles:
                for marker in stage.markers:
                    if raw_path.endswith(marker) or raw_path.endswith(Path(marker).name):
                        spawned = self.stage_spawned_counts.get(stage.id, 0)
                        if spawned == 0 and not self._has_recorded_runs_for_roles(stage.required_roles):
                            roles_str = ", ".join(stage.required_roles)
                            return (
                                f"Error (Skill Harness — Stage '{stage.id}'): Cannot write completion "
                                f"marker '{marker}' before delegating to required specialist role(s) "
                                f"({roles_str}) via `spawn` and collecting results with `wait_subagents`."
                            )
            return None

        if name == "exec" and stage.coordinator_mode == "delegate":
            command = str(params.get("command") or "")
            if self._is_verification_exec(command):
                return None
            spawned = self.stage_spawned_counts.get(stage.id, 0)
            if (
                stage.max_coordinator_exec is not None
                and spawned == 0
                and not self._has_recorded_runs_for_roles(stage.required_roles)
            ):
                count = self.stage_exec_counts.get(stage.id, 0)
                if count >= stage.max_coordinator_exec:
                    roles_str = ", ".join(stage.required_roles) or "specialist"
                    return (
                        f"Error (Skill Harness — Stage '{stage.id}'): Coordinator direct `exec` "
                        f"budget ({stage.max_coordinator_exec}) reached before spawning specialists. "
                        f"You MUST delegate this stage's work by calling `spawn` for ({roles_str}) "
                        "and then `wait_subagents` instead of running all steps inline in the coordinator."
                    )
                self.stage_exec_counts[stage.id] = count + 1
        return None

    async def _run_gate_command(self, template: str, *, timeout_s: float = 60.0) -> tuple[bool, str]:
        rendered = self._format_gate_command(template)
        try:
            argv = shlex.split(rendered)
        except ValueError as exc:
            return False, f"Invalid gate command '{rendered}': {exc}"
        if not argv:
            return True, ""
        cwd = str(self.discover_project_root() or self.workspace)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            return False, f"Gate command timed out after {int(timeout_s)}s: {rendered}"
        except OSError as exc:
            return False, f"Gate command failed to start ({exc}): {rendered}"

        output = (stdout.decode("utf-8", errors="replace") + "\n" + stderr.decode("utf-8", errors="replace")).strip()
        return proc.returncode == 0, output[:2000]

    async def completion_guard(self, final_content: str | None) -> str | None:
        """Block premature completion until required stages and completion gate pass."""
        lower = (final_content or "").lower()
        if any(token in lower for token in _BLOCKED_MARKERS):
            return None
        if self.gate_failures >= self.spec.max_gate_retries:
            return None

        stage = self.current_stage()
        if stage is not None:
            self.gate_failures += 1
            missing = [m for m in stage.markers if self.project_root is None or not (self.project_root / m).exists()]
            roles_note = (
                f" Required specialist role(s) to delegate via `spawn` + `wait_subagents`: {', '.join(stage.required_roles)}."
                if stage.coordinator_mode == "delegate" and stage.required_roles
                else ""
            )
            return (
                f"[Skill Harness Gate — {self.spec.name}] Cannot finish yet: Stage '{stage.id}' "
                f"({stage.title}) is incomplete. Missing marker(s): {', '.join(missing) or 'stage gate'}."
                f"{roles_note} Continue executing this stage (or explicitly explain why the task is blocked)."
            )

        if self.spec.completion_gate:
            ok, output = await self._run_gate_command(self.spec.completion_gate)
            if not ok:
                self.gate_failures += 1
                return (
                    f"[Skill Harness Completion Gate — {self.spec.name}] Verification failed; "
                    f"fix the issues below before delivering the final answer:\n\n{output}"
                )
        return None

    def build_iteration_directive(self) -> str:
        stage = self.current_stage()
        root = self.discover_project_root()
        completed = self.completed_markers()
        total = len(self.spec.stages)
        if stage is None:
            stage_line = f"All {total} stages marked complete; run final verification & deliver."
            hint = ""
        else:
            idx = next((i + 1 for i, s in enumerate(self.spec.stages) if s.id == stage.id), 1)
            stage_line = f"Stage {idx}/{total}: `{stage.id}` — {stage.title} (mode={stage.coordinator_mode})"
            hint = stage.prompt_hint
        lines = [
            _HARNESS_DIRECTIVE_TAG,
            f"Skill: `{self.spec.name}` | {stage_line}",
            f"Project Root: `{root}`" if root else "Project Root: (not yet bootstrapped)",
            f"Completed Markers: {', '.join(completed) if completed else 'none'}",
        ]
        if stage is not None and stage.coordinator_mode == "delegate" and stage.required_roles:
            spawned = self.stage_spawned_counts.get(stage.id, 0)
            lines.append(
                f"Delegation Rule: Spawn specialist(s) [{', '.join(stage.required_roles)}] via `spawn` "
                f"and collect via `wait_subagents` (spawned so far in stage: {spawned})."
            )
        if hint:
            lines.append(f"Stage Checklist: {hint}")
        return "\n".join(lines)

    def to_metadata(self) -> dict[str, Any]:
        stage = self.current_stage()
        return {
            "skill_name": self.spec.name,
            "skill_root": str(self.spec.skill_root),
            "project_root": str(self.project_root) if self.project_root else None,
            "current_stage": stage.id if stage is not None else "complete",
            "completed_markers": self.completed_markers(),
        }

    @classmethod
    def from_metadata(cls, data: dict[str, Any], *, workspace: Path) -> "SkillHarnessSession | None":
        skill_root_raw = data.get("skill_root")
        skill_name = data.get("skill_name")
        if not isinstance(skill_root_raw, str) or not skill_root_raw.strip():
            return None
        spec = load_skill_harness(Path(skill_root_raw), skill_name=str(skill_name or ""))
        if spec is None:
            return None
        proj_raw = data.get("project_root")
        project_root = Path(proj_raw) if isinstance(proj_raw, str) and proj_raw.strip() else None
        return cls(spec=spec, workspace=workspace, project_root=project_root)


class SkillHarnessHook(AgentHook):
    """AgentHook that keeps a single up-to-date harness directive in the system prompt."""

    def __init__(self, harness: SkillHarnessSession) -> None:
        super().__init__()
        self.harness = harness

    async def before_iteration(self, context: AgentHookContext) -> None:
        if not context.messages or context.messages[0].get("role") != "system":
            return
        directive = self.harness.build_iteration_directive()
        content = str(context.messages[0].get("content") or "")
        marker = f"\n\n{_HARNESS_DIRECTIVE_TAG}"
        if marker in content:
            base = content.split(marker, 1)[0]
            context.messages[0]["content"] = f"{base}\n\n{directive}"
        else:
            context.messages[0]["content"] = f"{content}\n\n{directive}"
