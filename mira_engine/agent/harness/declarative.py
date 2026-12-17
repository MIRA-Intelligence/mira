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
from copy import deepcopy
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
from mira_engine.agent.harness.delivery import Assignments, AssignmentSpec, contained_path
from mira_engine.agent.tools.base import Tool
from mira_engine.runtime.python_env import detect_uv

CoordinatorMode = Literal["direct", "delegate"]


async def _workflow_argv(argv: list[str]) -> list[str]:
    """Resolve bare uv for bundled apps where neither uv nor Python is on PATH."""
    if argv and argv[0] in ("uv", "uv.exe"):
        uv = await asyncio.to_thread(detect_uv)
        if uv is not None:
            return [str(uv.path), *argv[1:]]
    return argv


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
    assignments: tuple[AssignmentSpec, ...] = ()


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
    if name == "submit_result":
        raise ValueError("submit_result is reserved for assigned subagents")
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


def _parse_stage(raw: dict[str, Any], workflow_root: Path) -> StageSpec:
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

    raw_assignments = raw.get("assignments", [])
    if not isinstance(raw_assignments, list):
        raise ValueError(f"Stage '{stage_id}' assignments must be a list")
    assignments = tuple(AssignmentSpec.parse(item, workflow_root) for item in raw_assignments)
    if len({item.role for item in assignments}) != len(assignments):
        raise ValueError(f"Stage '{stage_id}' has duplicate assignment roles")
    if assignments and raw_roles is not None and (
        not isinstance(raw_roles, list) or len(set(roles)) != len(raw_roles)
    ):
        raise ValueError(f"Stage '{stage_id}' requires unique, nonempty required_roles")

    return StageSpec(
        id=stage_id,
        title=title,
        markers=markers,
        coordinator_mode=mode,
        required_roles=roles,
        max_coordinator_exec=max_exec,
        lock_exec_until_wait=bool(raw.get("lock_exec_until_wait", True)),
        prompt_hint=str(raw.get("prompt_hint") or "").strip(),
        assignments=assignments,
    )


def parse_workflow_harness_spec(yaml_path: Path, *, fallback_name: str | None = None) -> WorkflowHarnessSpec | None:
    """Parse a ``harness.yaml`` file into an immutable ``WorkflowHarnessSpec``."""
    if not yaml_path.is_file():
        return None
    try:
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {yaml_path.name}") from exc
    if not isinstance(data, dict):
        raise ValueError("Workflow harness must be an object")
    if data.get("schema_version", 1) != 1:
        raise ValueError("Unsupported workflow harness schema_version")

    workflow_root = yaml_path.parent.expanduser().resolve(strict=False)
    raw_stages = data.get("stages")
    stages = (
        tuple(_parse_stage(item, workflow_root) for item in raw_stages if isinstance(item, dict))
        if isinstance(raw_stages, list)
        else ()
    )
    destinations = [Path(item.destination) for stage in stages for item in stage.assignments]
    if destinations and len({stage.id for stage in stages}) != len(stages):
        raise ValueError("Stages with assignments require unique stage ids")
    if len(set(destinations)) != len(destinations):
        raise ValueError("Assignment destinations must be unique across stages")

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
        max_gate_retries=max(0, int(data.get("max_gate_retries", 2))),
        allow_user_clarification=bool(data.get("allow_user_clarification", True)),
        exempt_exec_patterns=exempt_patterns,
        helper_tools=helper_tools,
        stages=stages,
        completion_gate=completion_gate,
    )


def _project_path(workspace: Path, path: str | Path, *, scoped: bool = True) -> Path:
    resolved = (workspace / Path(path).expanduser()).resolve()
    if scoped and not resolved.is_relative_to(workspace):
        raise ValueError(f"Project root ({resolved}) must stay inside the active workspace '{workspace}'.")
    return resolved


def _workflow_path(root: Path, relative: str) -> Path | None:
    """Missing and out-of-tree marker/state paths are never evidence of completion."""
    try:
        return contained_path(root, relative)
    except (ValueError, OSError, RuntimeError):
        return None


class DeclarativeScriptTool(Tool):
    """Generic ``Tool`` wrapper executing a workflow-declared helper script."""

    def __init__(
        self,
        spec: HelperToolSpec,
        *,
        context_provider: Callable[[], dict[str, str]],
        workspace_provider: Callable[[], Path],
        on_project_root: Callable[[Path], None] | None = None,
        require_workspace: bool = False,
    ) -> None:
        self._spec = spec
        self._context_provider = context_provider
        self._workspace_provider = workspace_provider
        self._on_project_root = on_project_root
        self._require_workspace = require_workspace or spec.scope_project_root_to_workspace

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
                try:
                    pending_project_root = _project_path(workspace, raw_root, scoped=self._require_workspace)
                except (ValueError, OSError, RuntimeError) as exc:
                    return f"Error: {exc}"

        env = os.environ.copy()
        env["MIRA_HARNESS_ARGS_JSON"] = json.dumps(kwargs, ensure_ascii=False)
        env["MIRA_HARNESS_WORKSPACE"] = str(workspace)
        try:
            proc = await asyncio.create_subprocess_exec(
                *await _workflow_argv(argv),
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
            if pending_project_root is None and self._spec.sets_project_root_from and out:
                try:
                    parsed = json.loads(out)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict) and isinstance(parsed.get("project_root"), str) and parsed["project_root"].strip():
                    pending_project_root = Path(parsed["project_root"])
            if pending_project_root is not None:
                try:
                    # Resolve relative script output against its cwd and recheck after execution.
                    path = _project_path(workspace, pending_project_root, scoped=self._require_workspace)
                    self._on_project_root(path)
                except (ValueError, OSError, RuntimeError) as exc:
                    return f"Error: {exc}"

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
        self._has_assignments = any(stage.assignments for stage in spec.stages)
        self.project_root: Path | None = (
            _project_path(self.workspace, project_root) if project_root is not None else None
        )
        self.stage_exec_counts: dict[str, int] = {}
        self.stage_spawned_counts: dict[str, int] = {}
        self.stage_waited: dict[str, bool] = {}
        self._deliveries: dict[str, dict[str, dict[str, Any]]] = {}
        self._pending: dict[str, dict[str, str]] = {}
        self._routes: dict[str, tuple[Path, tuple[bytes, ...], Assignments]] = {}
        self.gate_failures: int = 0
        self._last_gate_passed: bool = False

    @property
    def name(self) -> str:
        return self.spec.name

    def set_project_root(self, path: str | Path) -> Path:
        root = _project_path(self.workspace, path, scoped=self._has_assignments)
        if self._has_assignments and root != (self.project_root or self.workspace):
            self._deliveries.clear()
            self._pending.clear()
            self.stage_spawned_counts.clear()
            self.stage_waited.clear()
            self.stage_exec_counts.clear()
        self.project_root = root
        return self.project_root

    def discover_project_root(self) -> Path | None:
        if self.project_root is not None:
            if self.project_root.resolve() != self.project_root:
                self.set_project_root(self.workspace)
            elif self.project_root.exists() or self._has_assignments:
                return self.project_root
        state = _workflow_path(self.workspace, self.spec.state_dir)
        if state and state.is_dir():
            self.project_root = self.workspace
            return self.project_root
        if self.spec.state_dir and self.workspace.is_dir():
            candidates = sorted(
                (
                    child
                    for child in self.workspace.iterdir()
                    if not child.is_symlink() and child.is_dir()
                    and (state := _workflow_path(child, self.spec.state_dir))
                    and state.is_dir()
                ),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                self.project_root = candidates[0]
                return self.project_root
        return self.workspace if self._has_assignments else self.project_root

    def _jobs(self, stage: StageSpec, root: Path) -> Assignments:
        """A contract upgrades a role; it never creates a second, untyped way to fill it."""
        if not stage.assignments:
            return {}
        try:
            inputs = tuple(
                contained_path(root, item.for_each.path).read_bytes() if item.for_each else b""
                for item in stage.assignments
            )
            # Recheck manifest bytes every time, but compile the bound schemas only on change.
            cached = self._routes.get(stage.id)
            if cached and cached[:2] == (root, inputs):
                return cached[2]
            typed = {item.role for item in stage.assignments}
            jobs: Assignments = {role: (role, root) for role in stage.required_roles if role not in typed}
            destinations = {
                Path(item.destination) for other in self.spec.stages if other != stage
                for item in other.assignments if not item.for_each
            }
            for template, data in zip(stage.assignments, inputs):
                for item in template.expand(data):
                    if item.role in jobs or Path(item.destination) in destinations:
                        raise ValueError(f"Conflicting assignment or destination: {item.role}")
                    jobs[item.role] = (item, root)
                    destinations.add(Path(item.destination))
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"Invalid assignment manifest for {stage.id}: {exc}") from exc
        self._routes[stage.id] = root, inputs, jobs
        return jobs

    def assignments(self) -> Assignments | None:
        stage = self.current_stage()
        if stage is None or not stage.assignments:
            return {}
        try:
            return self._jobs(stage, self.discover_project_root() or self.workspace)
        except ValueError:
            return None

    def _missing_assignments(self, stage: StageSpec, root: Path) -> list[str]:
        if not stage.assignments:
            return []
        try:
            jobs = self._jobs(stage, root)
        except ValueError as exc:
            return [str(exc)]
        deliveries = self._deliveries.get(stage.id, {})
        waiting = set(self._pending.get(stage.id, {}).values())
        # The same file can still be intact but refer to a superseded input revision.
        dynamic = any(item.for_each for item in stage.assignments)
        missing = []
        for role, (job, _) in jobs.items():
            receipt = deliveries.get(role)
            if role in waiting or not receipt:
                missing.append(role)
            elif isinstance(job, str):
                if receipt.get("kind") != "ordinary":
                    missing.append(role)
            elif not job.verifies(root, receipt, check_schema=dynamic):
                missing.append(role)
        return missing + sorted(waiting - jobs.keys())

    @staticmethod
    def _marker_exists(root: Path | None, marker: str) -> bool:
        path = _workflow_path(root, marker) if root is not None else None
        return path is not None and path.exists()

    def completed_markers(self) -> tuple[str, ...]:
        root = self.discover_project_root()
        if root is None:
            return ()
        found: list[str] = []
        for stage in self.spec.stages:
            if self._missing_assignments(stage, root):
                continue
            for marker in stage.markers:
                if self._marker_exists(root, marker) and marker not in found:
                    found.append(marker)
        return tuple(found)

    def current_stage(self) -> StageSpec | None:
        if not self.spec.stages:
            return None
        root = self.discover_project_root()
        if root is None:
            return self.spec.stages[0]
        for stage in self.spec.stages:
            if self._missing_assignments(stage, root) or not all(
                self._marker_exists(root, marker) for marker in stage.markers
            ):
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
                is_complete=self.spec.completion_gate is None or self._last_gate_passed,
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
        state_path = _workflow_path(root, self.spec.state_file)
        if state_path is None or not state_path.is_file():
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
                    cand = child / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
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
                require_workspace=self._has_assignments,
            )
            for helper_spec in self.spec.helper_tools
        ]

    async def execution_guard(self, tool_name: str, params: dict[str, Any]) -> str | None:
        stage = self.current_stage()
        if stage is None:
            return None

        if tool_name == "spawn" and stage.assignments:
            assignment = params.get("assignment")
            if assignment in self._pending.get(stage.id, {}).values():
                return f"Error: Collect {assignment} with wait_subagents before retrying."

        if tool_name == "write_file":
            raw_path = str(params.get("path") or "").replace("\\", "/")
            if stage.assignments:
                missing = self._missing_assignments(stage, self.discover_project_root() or self.workspace)
                if missing and any(
                    raw_path.endswith(marker) or Path(raw_path).name == Path(marker).name
                    for marker in stage.markers
                ):
                    return (
                        f"Error (Workflow Harness — Stage '{stage.id}'): Cannot write completion marker "
                        f"before verified delivery of assignment(s): {', '.join(missing)}."
                    )
            elif stage.coordinator_mode == "delegate" and stage.required_roles:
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
                and (stage.assignments or not self._has_recorded_runs_for_roles(stage.required_roles))
            ):
                count = self.stage_exec_counts.get(stage.id, 0)
                if count >= stage.max_coordinator_exec:
                    roles = tuple(self.assignments() or ()) or stage.required_roles
                    roles_str = ", ".join(roles) or "specialist"
                    return (
                        f"Error (Workflow Harness — Stage '{stage.id}'): Coordinator direct `exec` "
                        f"budget ({stage.max_coordinator_exec}) reached before spawning specialists. "
                        f"You MUST delegate this stage's work by calling `spawn` for ({roles_str}) "
                        "and then `wait_subagents` instead of running all steps inline."
                    )
                self.stage_exec_counts[stage.id] = count + 1
        return None

    def _record_delivery(
        self, stage: StageSpec, role: str, task_id: str, receipt: Any,
    ) -> None:
        root = self.discover_project_root() or self.workspace
        try:
            item, _ = self._jobs(stage, root)[role]
        except (KeyError, ValueError):
            return
        if not task_id:
            return
        if isinstance(item, str):
            if receipt is None or receipt == {"task_id": task_id, "kind": "ordinary"}:
                self._deliveries.setdefault(stage.id, {})[role] = {"task_id": task_id, "kind": "ordinary"}
        elif item.verifies(root, receipt):
            self._deliveries.setdefault(stage.id, {})[role] = {
                "task_id": task_id, "path": item.destination, "sha256": receipt["sha256"],
            }

    def _collect_wait(self, result: str) -> None:
        # Only host fields from the actual wait tool count, never a subagent's result text.
        try:
            payload = json.loads(result)
        except ValueError:
            return
        records = payload.get("subagents") if isinstance(payload, dict) else None
        if not isinstance(records, list):
            return
        for stage in self.spec.stages:
            pending = self._pending.get(stage.id)
            if not pending:
                continue
            for row in records:
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    continue
                if row.get("status") not in ("ok", "error", "stopped", "cancelled", "unknown"):
                    continue
                task_id = row["id"]
                role = pending.pop(task_id, None)
                if role and row["status"] == "ok" and row.get("assignment") == role:
                    self._record_delivery(stage, role, task_id, row.get("delivery"))
                elif role:
                    self._deliveries.get(stage.id, {}).pop(role, None)
            # A terminal failure unlocks coordinator recovery, not the completion gate.
            self.stage_waited[stage.id] = not pending

    async def on_tool_result(self, tool_name: str, params: dict[str, Any], result: str) -> None:
        stage = self.current_stage()
        if tool_name == "wait_subagents" and self._has_assignments:
            self._collect_wait(result)
        if stage is None:
            return
        result_stripped = result.strip()
        is_error = result_stripped.startswith("Error") or result_stripped.startswith("error:")

        if tool_name == "spawn" and not is_error:
            if stage.assignments:
                role = params.get("assignment")
                ids = re.findall(r"\(id: ([^()\s]+)\)", result)
                if not ids or not isinstance(role, str) or role not in (self.assignments() or {}):
                    return
                # Pin the default root before a worker creates nested state directories.
                self.project_root = self.project_root or self.workspace
                pending = self._pending.setdefault(stage.id, {})
                self._deliveries.get(stage.id, {}).pop(role, None)
                pending[ids[-1]] = role
            self.stage_waited[stage.id] = False
            self.stage_spawned_counts[stage.id] = self.stage_spawned_counts.get(stage.id, 0) + 1
        elif (
            tool_name == "wait_subagents" and not is_error and not stage.assignments
            and (not self._has_assignments or self.stage_spawned_counts.get(stage.id))
        ):
            # A timeout or steering wake-up yields running records, not a
            # completed barrier. Terminal failures still permit recovery.
            try:
                payload = json.loads(result)
            except ValueError:
                payload = None  # legacy plain-text wait results
            rows = payload.get("subagents") if isinstance(payload, dict) else None
            self.stage_waited[stage.id] = not (
                isinstance(rows, list) and any(isinstance(r, dict) and r.get("status") == "running" for r in rows)
            )

    async def on_subagent_finished(self, event: SubagentCompletionEvent) -> None:
        # An event can arrive before spawn returns, or after a retry on a later turn.
        # Keep the audit trail, but only a matching collected task can advance a stage.
        if not self.spec.audit_log:
            return
        root = self.discover_project_root()
        if root is None:
            return
        events_path = _workflow_path(root, self.spec.audit_log)
        if events_path is None:
            logger.warning("Refusing unsafe workflow audit_log path: {}", self.spec.audit_log)
            return
        events_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "agent_id": event.task_id,
            "label": event.label,
            "role": event.role,
            "status": "succeeded" if event.status == "ok" else "failed",
            "stop_reason": event.stop_reason,
            "assignment": event.assignment,
            "delivery": event.delivery,
            "started_at": datetime.fromtimestamp(event.started_at, timezone.utc).isoformat().replace("+00:00", "Z"),
            "finished_at": datetime.fromtimestamp(event.finished_at, timezone.utc).isoformat().replace("+00:00", "Z"),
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
        ctx = self._template_context()
        try:
            # Parse before substituting paths; spaces and backslashes are data.
            argv = [part.format(**ctx) for part in shlex.split(gate.command)]
        except ValueError as exc:
            return False, f"Invalid completion gate command '{gate.command}': {exc}"
        if not argv:
            return True, ""
        rendered = shlex.join(argv)
        cwd = str(self.discover_project_root() or self.workspace)
        try:
            proc = await asyncio.create_subprocess_exec(
                *await _workflow_argv(argv),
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

    @property
    def completion_exhausted(self) -> bool:
        # The first rejection grants retry #1; only rejection N+1 is terminal.
        return self.gate_failures > self.spec.max_gate_retries

    async def completion_guard(self, final_content: str | None) -> str | None:
        text = final_content or ""
        lower = text.lower()
        self._last_gate_passed = False
        if any(token in lower for token in _BLOCKED_MARKERS) or (
            self.spec.allow_user_clarification and self._looks_like_user_clarification(text)
        ):
            self.gate_failures = 0
            return None

        stage = self.current_stage()
        if stage is not None:
            self.gate_failures += 1
            root = self.discover_project_root()
            missing = [m for m in stage.markers if not self._marker_exists(root, m)]
            assignments = self._missing_assignments(stage, root or self.workspace)
            roles_note = ""
            if assignments:
                roles_note = f" Missing verified assignment deliveries: {', '.join(assignments)}."
                if self.assignments():
                    roles_note += " Use `spawn` with `assignment` and collect via `wait_subagents`."
            if not stage.assignments and stage.coordinator_mode == "delegate" and stage.required_roles:
                roles_note = (
                    f" Required specialist role(s) to delegate via `spawn` + `wait_subagents`: "
                    f"{', '.join(stage.required_roles)}."
                )
            return (
                f"[Workflow Harness Gate — {self.spec.name}] Cannot finish yet: Stage '{stage.id}' "
                f"({stage.title}) is incomplete. Missing marker(s): {', '.join(missing) or 'none'}."
                f"{roles_note} Continue executing this stage (or ask the user / explain why it is blocked)."
            )

        if self.spec.completion_gate is not None:
            ok, output = await self._run_gate_command(self.spec.completion_gate)
            if not ok:
                self.gate_failures += 1
                return (
                    f"[Workflow Harness Completion Gate — {self.spec.name}] Verification failed; "
                    f"fix the issues below before delivering the final answer:\n\n{output}"
                )
        self.gate_failures = 0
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
        if stage is not None and stage.assignments:
            missing = self._missing_assignments(stage, snap.project_root or self.workspace)
            pending = self._pending.get(stage.id, {})
            if pending:
                lines.append(f"Collect pending tasks via wait_subagents(ids={list(pending)}) before retrying: {pending}.")
            jobs = self.assignments()
            if jobs is None:
                lines.append(f"{', '.join(missing)}. Regenerate the task list before spawning.")
            else:
                available = set(missing) - set(pending.values())
                ordinary = [name for name, (job, _) in jobs.items() if name in available and isinstance(job, str)]
                typed = [name for name, (job, _) in jobs.items() if name in available and isinstance(job, AssignmentSpec)]
                if ordinary:
                    lines.append(f"Ordinary assignments (successful return): {', '.join(ordinary)}.")
                if typed:
                    lines.append(f"Verified assignments (worker must call submit_result): {', '.join(typed)}.")
                if available:
                    lines.append("Use spawn(assignment=...) for missing, non-pending work, then wait_subagents.")
                elif not pending:
                    lines.append("Assignments collected. Check the evidence before writing stage markers.")
        elif stage is not None and stage.coordinator_mode == "delegate" and stage.required_roles:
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
        metadata: dict[str, Any] = {
            "kind": "declarative",
            "harness_name": self.spec.name,
            "workflow_root": str(self.spec.workflow_root),
            "project_root": str(snap.project_root) if snap.project_root else None,
            "current_stage": snap.current_stage_id or ("complete" if snap.is_complete else "verification"),
            "completed_markers": list(snap.completed_markers),
        }
        if self._has_assignments:
            metadata["deliveries"] = deepcopy(self._deliveries)
            metadata["pending_assignments"] = deepcopy(self._pending)
            metadata["assignment_spawns"] = {
                stage_id: self.stage_spawned_counts[stage_id] for stage_id in self._pending
            }
        return metadata

    def restore_assignments(self, metadata: dict[str, Any]) -> None:
        """Revalidate host receipts against the current schema, project and file bytes."""
        deliveries = metadata.get("deliveries")
        pending = metadata.get("pending_assignments")
        counts = metadata.get("assignment_spawns")
        for stage in self.spec.stages:
            if not stage.assignments:
                continue
            try:
                jobs = self._jobs(stage, self.discover_project_root() or self.workspace)
            except ValueError:
                continue
            receipts = deliveries.get(stage.id) if isinstance(deliveries, dict) else None
            tasks = pending.get(stage.id) if isinstance(pending, dict) else None
            if isinstance(tasks, dict):
                self._pending[stage.id] = {
                    task: role for task, role in tasks.items()
                    if isinstance(task, str) and task and isinstance(role, str) and role in jobs
                }
            if isinstance(receipts, dict):
                for role, receipt in receipts.items():
                    if (
                        isinstance(receipt, dict) and isinstance(receipt.get("task_id"), str)
                        and role not in self._pending.get(stage.id, {}).values()
                    ):
                        self._record_delivery(stage, role, receipt["task_id"], receipt)
            if isinstance(tasks, dict):
                count = counts.get(stage.id) if isinstance(counts, dict) else None
                self.stage_spawned_counts[stage.id] = max(
                    count if type(count) is int else 0, len(self._pending[stage.id])
                )
                self.stage_waited[stage.id] = not self._pending[stage.id]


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
    project_root = None
    if isinstance(proj_raw, str) and proj_raw.strip():
        try:
            project_root = _project_path(workspace.expanduser().resolve(), proj_raw)
        except (ValueError, OSError, RuntimeError) as exc:
            logger.warning("Ignoring invalid saved project root and receipts: {}", exc)
    harness = load_workflow_harness(
        Path(raw_root),
        workspace=workspace,
        fallback_name=str(harness_name) if isinstance(harness_name, str) and harness_name.strip() else None,
        project_root=project_root,
    )
    if harness is not None and project_root is not None:
        harness.restore_assignments(metadata)
    return harness
