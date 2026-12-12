"""Declarative ``WorkflowHarness`` driven strictly by ``harness.yaml``.

Any multi-stage skill or workflow directory can opt into deterministic workflow
control by placing a ``harness.yaml`` file in its root directory — without
hardcoding any skill-specific names, scripts, or tools inside ``mira_engine``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from loguru import logger

from mira_engine.agent.harness.base import (
    WORKFLOW_DIRECTIVE_TAG,
    SubagentCompletionEvent,
    WorkflowHarness,
    WorkflowStatus,
)
from mira_engine.agent.tools.base import Tool

CoordinatorMode = Literal["direct", "delegate"]

_BLOCKED_MARKERS = (
    "blocked:",
    "cannot proceed",
    "unable to proceed",
    "无法继续",
    "被阻塞",
    "已暂停",
)
_CLARIFICATION_PHRASES = (
    "please provide",
    "please confirm",
    "please specify",
    "which repository",
    "which repo",
    "could you share",
    "could you provide",
    "do you want me to",
    "would you like me to",
    "请提供",
    "请确认",
    "请问",
    "需要您",
    "您希望",
    "是否继续",
)
_COMPLETION_CLAIMS = (
    "all done",
    "completed successfully",
    "finished all stages",
    "ready for delivery",
    "全部完成",
    "已完成全部",
    "已经完成所有",
)


@dataclass(frozen=True)
class HelperParamSpec:
    name: str
    param_type: str = "string"
    description: str = ""
    required: bool = False
    flag: str = ""


@dataclass(frozen=True)
class HelperToolSpec:
    name: str
    description: str
    command: tuple[str, ...]
    parameters: tuple[HelperParamSpec, ...] = ()
    timeout_seconds: float = 180.0
    sets_project_root_from: str = ""
    scope_project_root_to_workspace: bool = True


@dataclass(frozen=True)
class CompletionGateSpec:
    command: str
    timeout_seconds: float = 90.0


@dataclass(frozen=True)
class StageSpec:
    id: str
    title: str
    markers: tuple[str, ...] = ()
    coordinator_mode: CoordinatorMode = "direct"
    required_roles: tuple[str, ...] = ()
    max_coordinator_exec: int | None = None
    lock_exec_until_wait: bool = True
    prompt_hint: str = ""


@dataclass(frozen=True)
class WorkflowHarnessSpec:
    name: str
    workflow_root: Path
    schema_version: int = 1
    state_dir: str = ".pipeline"
    state_file: str = ""
    audit_log: str = ""
    max_gate_retries: int = 2
    allow_user_clarification: bool = True
    exempt_exec_patterns: tuple[str, ...] = ()
    helper_tools: tuple[HelperToolSpec, ...] = ()
    stages: tuple[StageSpec, ...] = ()
    completion_gate: CompletionGateSpec | None = None


def _parse_helper_tool(raw: dict[str, Any]) -> HelperToolSpec:
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("helper_tools entry missing 'name'")
    description = str(raw.get("description") or f"Deterministic workflow helper tool '{name}'.").strip()
    raw_cmd = raw.get("command")
    if isinstance(raw_cmd, str) and raw_cmd.strip():
        command = tuple(shlex.split(raw_cmd))
    elif isinstance(raw_cmd, list) and raw_cmd:
        command = tuple(str(part) for part in raw_cmd if str(part).strip())
    else:
        raise ValueError(f"helper_tools '{name}' missing 'command'")

    params: list[HelperParamSpec] = []
    raw_params = raw.get("parameters")
    if isinstance(raw_params, dict):
        for p_name, p_cfg in raw_params.items():
            if not isinstance(p_name, str) or not p_name.strip():
                continue
            cfg = p_cfg if isinstance(p_cfg, dict) else {}
            params.append(
                HelperParamSpec(
                    name=p_name.strip(),
                    param_type=str(cfg.get("type") or "string").strip(),
                    description=str(cfg.get("description") or "").strip(),
                    required=bool(cfg.get("required", False)),
                    flag=str(cfg.get("flag") or f"--{p_name.strip().replace('_', '-')}").strip(),
                )
            )
    timeout = float(raw.get("timeout_seconds", 180.0))
    return HelperToolSpec(
        name=name,
        description=description,
        command=command,
        parameters=tuple(params),
        timeout_seconds=max(5.0, timeout),
        sets_project_root_from=str(raw.get("sets_project_root_from") or "").strip(),
        scope_project_root_to_workspace=bool(raw.get("scope_project_root_to_workspace", True)),
    )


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
        lock_exec_until_wait=bool(raw.get("lock_exec_until_wait", True)),
        prompt_hint=str(raw.get("prompt_hint") or "").strip(),
    )


def parse_workflow_harness_spec(yaml_path: Path, *, fallback_name: str | None = None) -> WorkflowHarnessSpec | None:
    """Parse a ``harness.yaml`` file into an immutable ``WorkflowHarnessSpec``."""
    if not yaml_path.is_file():
        return None
    try:
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to parse workflow harness {}: {}", yaml_path, exc)
        return None
    if not isinstance(data, dict):
        return None

    workflow_root = yaml_path.parent.expanduser().resolve(strict=False)
    raw_stages = data.get("stages")
    stages = (
        tuple(_parse_stage(item) for item in raw_stages if isinstance(item, dict))
        if isinstance(raw_stages, list)
        else ()
    )

    raw_helpers = data.get("helper_tools")
    helper_tools = (
        tuple(_parse_helper_tool(item) for item in raw_helpers if isinstance(item, dict))
        if isinstance(raw_helpers, list)
        else ()
    )

    raw_exempt = data.get("exempt_exec_patterns")
    exempt_patterns = (
        tuple(str(p).strip() for p in raw_exempt if isinstance(p, str) and p.strip())
        if isinstance(raw_exempt, list)
        else ()
    )

    completion_gate: CompletionGateSpec | None = None
    raw_gate = data.get("completion_gate")
    if isinstance(raw_gate, str) and raw_gate.strip():
        completion_gate = CompletionGateSpec(command=raw_gate.strip())
    elif isinstance(raw_gate, dict) and str(raw_gate.get("command") or "").strip():
        completion_gate = CompletionGateSpec(
            command=str(raw_gate["command"]).strip(),
            timeout_seconds=max(5.0, float(raw_gate.get("timeout_seconds", 90.0))),
        )

    return WorkflowHarnessSpec(
        name=str(data.get("name") or fallback_name or workflow_root.name).strip(),
        workflow_root=workflow_root,
        schema_version=int(data.get("schema_version", 1)),
        state_dir=str(data.get("state_dir") or ".pipeline").strip(),
        state_file=str(data.get("state_file") or "").strip(),
        audit_log=str(data.get("audit_log") or "").strip(),
        max_gate_retries=max(1, int(data.get("max_gate_retries", 2))),
        allow_user_clarification=bool(data.get("allow_user_clarification", True)),
        exempt_exec_patterns=exempt_patterns,
        helper_tools=helper_tools,
        stages=stages,
        completion_gate=completion_gate,
    )


class DeclarativeScriptTool(Tool):
    """Generic ``Tool`` wrapper executing a workflow-declared helper script."""

    def __init__(
        self,
        spec: HelperToolSpec,
        *,
        context_provider: Callable[[], dict[str, str]],
        workspace_provider: Callable[[], Path],
        on_project_root: Callable[[Path], None] | None = None,
    ) -> None:
        self._spec = spec
        self._context_provider = context_provider
        self._workspace_provider = workspace_provider
        self._on_project_root = on_project_root

    @property
    def name(self) -> str:
        return self._spec.name

    @property
    def description(self) -> str:
        return self._spec.description

    @property
    def parameters(self) -> dict[str, Any]:
        props: dict[str, Any] = {}
        required: list[str] = []
        for param in self._spec.parameters:
            entry: dict[str, Any] = {"type": param.param_type}
            if param.description:
                entry["description"] = param.description
            props[param.name] = entry
            if param.required:
                required.append(param.name)
        schema: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            schema["required"] = required
        return schema

    async def execute(self, **kwargs: Any) -> str:
        ctx = self._context_provider()
        argv = [part.format(**ctx) for part in self._spec.command]

        for param in self._spec.parameters:
            if param.name not in kwargs or kwargs[param.name] is None:
                continue
            val = kwargs[param.name]
            if isinstance(val, bool):
                if val:
                    argv.append(param.flag)
            else:
                argv.extend([param.flag, str(val)])

        workspace = self._workspace_provider().expanduser().resolve(strict=False)
        pending_project_root: Path | None = None
        if self._spec.sets_project_root_from:
            raw_root = kwargs.get(self._spec.sets_project_root_from)
            if isinstance(raw_root, str) and raw_root.strip():
                candidate = Path(raw_root).expanduser()
                if not candidate.is_absolute():
                    candidate = workspace / candidate
                resolved_root = candidate.resolve(strict=False)
                if self._spec.scope_project_root_to_workspace and not resolved_root.is_relative_to(workspace):
                    return (
                        f"Error: '{self._spec.sets_project_root_from}' ({resolved_root}) must stay inside "
                        f"the active workspace '{workspace}'. Pass a relative subdirectory name or a path "
                        f"under '{workspace}' (or omit it to use the default)."
                    )
                pending_project_root = resolved_root

        env = os.environ.copy()
        env["MIRA_HARNESS_ARGS_JSON"] = json.dumps(kwargs, ensure_ascii=False)
        env["MIRA_HARNESS_WORKSPACE"] = str(workspace)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(workspace),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self._spec.timeout_seconds,
            )
        except asyncio.TimeoutError:
            return f"Error: Helper tool '{self.name}' timed out after {int(self._spec.timeout_seconds)}s."
        except OSError as exc:
            return f"Error: Helper tool '{self.name}' failed to launch: {exc}"

        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = err or out or f"exit code {proc.returncode}"
            return f"Error: Helper tool '{self.name}' failed (exit {proc.returncode}): {detail[:4000]}"

        if self._on_project_root is not None:
            if pending_project_root is not None:
                self._on_project_root(pending_project_root)
            elif self._spec.sets_project_root_from and out:
                try:
                    parsed = json.loads(out)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict) and isinstance(parsed.get("project_root"), str) and parsed["project_root"].strip():
                    self._on_project_root(Path(parsed["project_root"]).expanduser().resolve(strict=False))

        return out or err or json.dumps({"status": "ok", "tool": self.name})


class DeclarativeWorkflowHarness(WorkflowHarness):
    """Pure ``harness.yaml``-driven implementation of ``WorkflowHarness``."""

    def __init__(
        self,
        spec: WorkflowHarnessSpec,
        *,
        workspace: Path,
        project_root: Path | None = None,
    ) -> None:
        self.spec = spec
        self.workspace = workspace.expanduser().resolve(strict=False)
        self.project_root: Path | None = (
            project_root.expanduser().resolve(strict=False) if project_root is not None else None
        )
        self.stage_exec_counts: dict[str, int] = {}
        self.stage_spawned_counts: dict[str, int] = {}
        self.stage_waited: dict[str, bool] = {}
        self.gate_failures: int = 0
        self._last_gate_passed: bool = False

    @property
    def name(self) -> str:
        return self.spec.name

    def set_project_root(self, path: str | Path) -> Path:
        self.project_root = Path(path).expanduser().resolve(strict=False)
        return self.project_root

    def discover_project_root(self) -> Path | None:
        if self.project_root is not None and self.project_root.exists():
            return self.project_root
        if self.spec.state_dir and (self.workspace / self.spec.state_dir).is_dir():
            self.project_root = self.workspace
            return self.project_root
        if self.spec.state_dir and self.workspace.is_dir():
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

    def completed_markers(self) -> tuple[str, ...]:
        root = self.discover_project_root()
        if root is None:
            return ()
        found: list[str] = []
        for stage in self.spec.stages:
            for marker in stage.markers:
                if (root / marker).exists() and marker not in found:
                    found.append(marker)
        return tuple(found)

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

    def status_snapshot(self) -> WorkflowStatus:
        stage = self.current_stage()
        root = self.discover_project_root()
        completed = self.completed_markers()
        total = len(self.spec.stages)
        if stage is None:
            return WorkflowStatus(
                harness_name=self.spec.name,
                current_stage_id=None,
                current_stage_title=None,
                stage_index=total,
                total_stages=total,
                project_root=root,
                completed_markers=completed,
                is_complete=True,
            )
        idx = next((i + 1 for i, s in enumerate(self.spec.stages) if s.id == stage.id), 1)
        return WorkflowStatus(
            harness_name=self.spec.name,
            current_stage_id=stage.id,
            current_stage_title=stage.title,
            stage_index=idx,
            total_stages=total,
            project_root=root,
            completed_markers=completed,
            is_complete=False,
        )

    def _has_recorded_runs_for_roles(self, roles: tuple[str, ...]) -> bool:
        if not roles:
            return True
        if not self.spec.state_file:
            return False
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

    def _template_context(self) -> dict[str, str]:
        root = self.discover_project_root() or self.workspace
        return {
            "project_root": str(root),
            "workspace": str(self.workspace),
            "workflow_root": str(self.spec.workflow_root),
            "skill_root": str(self.spec.workflow_root),
            "project_python": self._project_python(),
            "runtime_python": sys.executable,
        }

    def _is_exempt_exec(self, command: str) -> bool:
        return any(pat in command for pat in self.spec.exempt_exec_patterns)

    def extra_tools(self) -> list[Tool]:
        return [
            DeclarativeScriptTool(
                helper_spec,
                context_provider=self._template_context,
                workspace_provider=lambda: self.workspace,
                on_project_root=self.set_project_root,
            )
            for helper_spec in self.spec.helper_tools
        ]

    async def execution_guard(self, tool_name: str, params: dict[str, Any]) -> str | None:
        stage = self.current_stage()
        if stage is None:
            return None

        if tool_name == "write_file":
            raw_path = str(params.get("path") or "").replace("\\", "/")
            if stage.coordinator_mode == "delegate" and stage.required_roles:
                for marker in stage.markers:
                    if raw_path.endswith(marker) or raw_path.endswith(Path(marker).name):
                        spawned = self.stage_spawned_counts.get(stage.id, 0)
                        if spawned == 0 and not self._has_recorded_runs_for_roles(stage.required_roles):
                            roles_str = ", ".join(stage.required_roles)
                            return (
                                f"Error (Workflow Harness — Stage '{stage.id}'): Cannot write completion "
                                f"marker '{marker}' before delegating to required specialist role(s) "
                                f"({roles_str}) via `spawn` and collecting results with `wait_subagents`."
                            )
            return None

        if tool_name == "exec" and stage.coordinator_mode == "delegate":
            command = str(params.get("command") or "")
            if self._is_exempt_exec(command):
                return None

            spawned = self.stage_spawned_counts.get(stage.id, 0)
            waited = self.stage_waited.get(stage.id, False)

            if spawned > 0 and stage.lock_exec_until_wait and not waited:
                return (
                    f"Error (Workflow Harness — Stage '{stage.id}'): Specialists are running in parallel "
                    f"(spawned={spawned}). Call `wait_subagents` to collect their results before running "
                    "additional coordinator `exec` commands."
                )

            if (
                stage.max_coordinator_exec is not None
                and spawned == 0
                and not self._has_recorded_runs_for_roles(stage.required_roles)
            ):
                count = self.stage_exec_counts.get(stage.id, 0)
                if count >= stage.max_coordinator_exec:
                    roles_str = ", ".join(stage.required_roles) or "specialist"
                    return (
                        f"Error (Workflow Harness — Stage '{stage.id}'): Coordinator direct `exec` "
                        f"budget ({stage.max_coordinator_exec}) reached before spawning specialists. "
                        f"You MUST delegate this stage's work by calling `spawn` for ({roles_str}) "
                        "and then `wait_subagents` instead of running all steps inline."
                    )
                self.stage_exec_counts[stage.id] = count + 1
        return None

    async def on_tool_result(self, tool_name: str, params: dict[str, Any], result: str) -> None:
        stage = self.current_stage()
        if stage is None:
            return
        result_stripped = result.strip()
        is_error = result_stripped.startswith("Error") or result_stripped.startswith("error:")

        if tool_name == "spawn" and not is_error:
            self.stage_spawned_counts[stage.id] = self.stage_spawned_counts.get(stage.id, 0) + 1
        elif tool_name == "wait_subagents":
            # Unlock coordinator exec once wait_subagents completes, even if a
            # specialist failed, so the coordinator can inspect and recover.
            self.stage_waited[stage.id] = True

    async def on_subagent_finished(self, event: SubagentCompletionEvent) -> None:
        if not self.spec.audit_log:
            return
        root = self.discover_project_root()
        if root is None:
            return
        events_path = root / self.spec.audit_log
        events_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "agent_id": event.task_id,
            "label": event.label,
            "role": event.role,
            "status": "succeeded" if event.status == "ok" else "failed",
            "started_at": datetime.fromtimestamp(event.started_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "finished_at": datetime.fromtimestamp(event.finished_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    @staticmethod
    def _looks_like_user_clarification(final_content: str) -> bool:
        text = final_content.strip()
        if not text:
            return False
        lower = text.lower()
        if any(claim in lower for claim in _COMPLETION_CLAIMS):
            return False
        tail = text[-120:].rstrip("`\"' \n")
        if tail.endswith("?") or tail.endswith("？"):
            return True
        if any(phrase in lower for phrase in _CLARIFICATION_PHRASES):
            return True
        return bool(re.search(r"[?？]\s*$", text))

    async def _run_gate_command(self, gate: CompletionGateSpec) -> tuple[bool, str]:
        rendered = gate.command.format(**self._template_context())
        try:
            argv = shlex.split(rendered)
        except ValueError as exc:
            return False, f"Invalid completion gate command '{rendered}': {exc}"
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
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=gate.timeout_seconds)
        except asyncio.TimeoutError:
            return False, f"Completion gate timed out after {int(gate.timeout_seconds)}s: {rendered}"
        except OSError as exc:
            return False, f"Completion gate failed to start ({exc}): {rendered}"

        output = (stdout.decode("utf-8", errors="replace") + "\n" + stderr.decode("utf-8", errors="replace")).strip()
        return proc.returncode == 0, output[:2000]

    async def completion_guard(self, final_content: str | None) -> str | None:
        text = final_content or ""
        lower = text.lower()
        if any(token in lower for token in _BLOCKED_MARKERS):
            return None
        if self.spec.allow_user_clarification and self._looks_like_user_clarification(text):
            return None
        if self.gate_failures >= self.spec.max_gate_retries:
            return None

        stage = self.current_stage()
        if stage is not None:
            self.gate_failures += 1
            root = self.discover_project_root()
            missing = [m for m in stage.markers if root is None or not (root / m).exists()]
            roles_note = (
                f" Required specialist role(s) to delegate via `spawn` + `wait_subagents`: "
                f"{', '.join(stage.required_roles)}."
                if stage.coordinator_mode == "delegate" and stage.required_roles
                else ""
            )
            return (
                f"[Workflow Harness Gate — {self.spec.name}] Cannot finish yet: Stage '{stage.id}' "
                f"({stage.title}) is incomplete. Missing marker(s): {', '.join(missing) or 'stage gate'}."
                f"{roles_note} Continue executing this stage (or ask the user / explain why it is blocked)."
            )

        if self.spec.completion_gate is not None:
            ok, output = await self._run_gate_command(self.spec.completion_gate)
            if not ok:
                self.gate_failures += 1
                self._last_gate_passed = False
                return (
                    f"[Workflow Harness Completion Gate — {self.spec.name}] Verification failed; "
                    f"fix the issues below before delivering the final answer:\n\n{output}"
                )
        self._last_gate_passed = True
        return None

    def should_clear_on_turn_end(self, final_content: str | None) -> bool:
        if self.current_stage() is not None:
            return False
        if self.spec.completion_gate is not None:
            return self._last_gate_passed
        return True

    def build_iteration_directive(self) -> str:
        snap = self.status_snapshot()
        stage = self.current_stage()
        if snap.is_complete or stage is None:
            stage_line = f"All {snap.total_stages} stages marked complete; run final verification & deliver."
            hint = ""
        else:
            stage_line = (
                f"Stage {snap.stage_index}/{snap.total_stages}: `{stage.id}` — "
                f"{stage.title} (mode={stage.coordinator_mode})"
            )
            hint = stage.prompt_hint

        lines = [
            WORKFLOW_DIRECTIVE_TAG,
            f"Workflow: `{self.spec.name}` | {stage_line}",
            f"Workspace: `{self.workspace}`",
            f"Project Root: `{snap.project_root}`" if snap.project_root else "Project Root: (not yet initialized)",
            f"Completed Markers: {', '.join(snap.completed_markers) if snap.completed_markers else 'none'}",
        ]
        if stage is not None and stage.coordinator_mode == "delegate" and stage.required_roles:
            spawned = self.stage_spawned_counts.get(stage.id, 0)
            waited = self.stage_waited.get(stage.id, False)
            lines.append(
                f"Delegation Rule: Spawn specialist(s) [{', '.join(stage.required_roles)}] via `spawn` "
                f"and collect via `wait_subagents` (spawned={spawned}, waited={waited})."
            )
        if hint:
            lines.append(f"Stage Checklist: {hint}")
        return "\n".join(lines)

    def to_metadata(self) -> dict[str, Any]:
        snap = self.status_snapshot()
        return {
            "kind": "declarative",
            "harness_name": self.spec.name,
            "workflow_root": str(self.spec.workflow_root),
            "project_root": str(snap.project_root) if snap.project_root else None,
            "current_stage": snap.current_stage_id or "complete",
            "completed_markers": list(snap.completed_markers),
        }


def load_workflow_harness(
    workflow_root: Path,
    *,
    workspace: Path,
    fallback_name: str | None = None,
    project_root: Path | None = None,
) -> DeclarativeWorkflowHarness | None:
    """Load ``<workflow_root>/harness.yaml`` if present, else return None."""
    yaml_path = Path(workflow_root).expanduser().resolve(strict=False) / "harness.yaml"
    spec = parse_workflow_harness_spec(yaml_path, fallback_name=fallback_name)
    if spec is None:
        return None
    return DeclarativeWorkflowHarness(spec, workspace=workspace, project_root=project_root)


def restore_workflow_harness(
    metadata: dict[str, Any],
    *,
    workspace: Path,
) -> DeclarativeWorkflowHarness | None:
    """Reconstruct a ``DeclarativeWorkflowHarness`` from ``session.metadata['_active_harness']``."""
    raw_root = metadata.get("workflow_root")
    if not isinstance(raw_root, str) or not raw_root.strip():
        return None
    harness_name = metadata.get("harness_name")
    proj_raw = metadata.get("project_root")
    project_root = Path(proj_raw) if isinstance(proj_raw, str) and proj_raw.strip() else None
    return load_workflow_harness(
        Path(raw_root),
        workspace=workspace,
        fallback_name=str(harness_name) if isinstance(harness_name, str) and harness_name.strip() else None,
        project_root=project_root,
    )
