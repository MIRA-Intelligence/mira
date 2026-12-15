"""Subagent manager for background task execution."""

import asyncio
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from loguru import logger

from mira_engine.agent.guards.session import current_writer
from mira_engine.agent.harness.delivery import Assignment, AssignmentSpec, SubmitResultTool
from mira_engine.agent.hook import AgentHook, CompositeHook
from mira_engine.agent.routing import RoutedProviderManager
from mira_engine.agent.runner import AgentRunner, AgentRunResult, AgentRunSpec
from mira_engine.agent.skill_events import skill_loaded, skill_read_details
from mira_engine.agent.skills import SKILL_TOOL_NAME
from mira_engine.agent.tools.bg import BackgroundJobRegistry, BgTool
from mira_engine.agent.tools.filesystem import (
    EditFileTool,
    ListDirTool,
    ReadFileTool,
    WriteFileTool,
)
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.search import GlobTool, GrepTool
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.agent.tools.skill import SkillTool, skill_loaded_scope
from mira_engine.agent.tools.web import WebFetchTool, WebSearchTool
from mira_engine.bus.events import InboundMessage, OutboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ExecToolConfig, WebSearchConfig
from mira_engine.providers.base import LLMProvider
from mira_engine.security import outbound

# ``team`` profile role definitions. Each role gets its own focused prompt,
# sampling settings, and tool allowlist. ``allowed_tools = None`` means the
# full subagent toolset; an explicit set restricts to those tool names. The
# concrete provider/model for each role is resolved at runtime via the
# loop's ``role_provider_factory`` (see SubagentManager._resolve_role).
ROLE_CONFIGS: dict[str, dict[str, Any]] = {
    "student": {
        # Executor: full read/write/exec/search/web toolset, no spawning.
        "allowed_tools": None,
        "temperature": 0.1,
    },
    "critic": {
        # Reviewer: read-only. No write/edit/exec — it checks the evidence
        # files the student delivers, so it must not mutate the workspace.
        "allowed_tools": {"read_file", "list_dir", "grep", "glob", "web_search", "web_fetch", "skill"},
        "temperature": 0.1,
    },
}
# The main loop plays the supervisor; it is never consulted or spawned.
DELEGATE_ROLES = tuple(ROLE_CONFIGS)
_STEP_LIMIT_MESSAGE = (
    "Stopped after {max_iterations} steps before finishing. Work done so far is in the workspace."
)
# Finished subagent records kept for wait_subagents; the oldest go first.
_MAX_FINISHED_RECORDS = 200
_WAIT_REFRESH_SECONDS = 10.0

# Only the waiting turn owns the display, including when collecting work
# spawned on a previous turn. The status stream never enters model messages.
WaitProgress = Callable[[dict[str, Any] | None], Awaitable[None]]
wait_progress: ContextVar[WaitProgress | None] = ContextVar("wait_progress", default=None)


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


class _TaskActivity(AgentHook):
    """Keep only display state, never prompts, arguments, provider errors or results."""

    def __init__(self) -> None:
        super().__init__()
        self.label = ""
        self.step = 0
        self.phase = "starting"
        self.tool: str | None = None
        self.failure: str | None = None
        self.on_retry: Callable[[], Awaitable[None]] | None = None

    async def before_iteration(self, context):
        self.step = context.iteration + 1
        self.phase, self.tool = "model", None

    async def before_execute_tools(self, context):
        self.phase = "tools"
        self.tool = context.tool_calls[0].name if len(context.tool_calls) == 1 else None

    async def retrying(self, _message: str) -> None:
        # The provider can repeat this callback during a long backoff.
        if self.phase != "retrying":
            self.phase, self.tool = "retrying", None
            if self.on_retry:
                await self.on_retry()

    async def after_iteration(self, context):
        response = context.response
        if response and response.finish_reason == "error":
            # No raw provider text, request data or tool output in the side channel.
            if "disconnected without sending a response" in (response.content or "").lower():
                self.failure = "provider disconnected before responding"
            elif response.error_kind in ("connection", "timeout"):
                self.failure = f"provider {response.error_kind} error"
            elif isinstance(response.error_status_code, int):
                self.failure = f"provider HTTP {response.error_status_code}"
            else:
                self.failure = "provider error"


@dataclass
class SubagentRecord:
    """Lifecycle of one spawned subagent, so a coordinator can wait for it."""

    task_id: str
    label: str
    role: str | None
    session_key: str | None
    started_at: float
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    status: str = "running"  # running | ok | error | stopped | cancelled
    finished_at: float | None = None
    result: str = ""
    # Set while a wait_subagents call owns the result: the subagent then skips
    # its background announcement, and a queued one is dropped.
    collected: bool = False
    stop_reason: str | None = None
    assignment: str | None = None
    delivery: dict[str, Any] | None = None
    iterations: int = 0
    tool_attempts: int = 0
    activity: _TaskActivity = field(default_factory=_TaskActivity, repr=False)
    owner_turn_id: str | None = None

    def wait_status(self) -> dict[str, Any]:
        return {
            "id": self.task_id,
            "label": self.activity.label or self.assignment or self.task_id,
            "status": self.status,
            "step": self.activity.step,
            "phase": self.activity.phase,
            **({"tool": self.activity.tool} if self.activity.tool and self.status == "running" else {}),
        }

    def to_dict(self) -> dict[str, Any]:
        duration = (self.finished_at or time.time()) - self.started_at
        return {
            "id": self.task_id,
            "label": self.label,
            "role": self.role,
            "status": self.status,
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "duration_s": round(duration, 1),
            "result": self.result,
            "stop_reason": self.stop_reason,
            "iterations": self.iterations,
            "tool_attempts": self.tool_attempts,
            **({"assignment": self.assignment} if self.assignment else {}),
            **({"delivery": self.delivery} if self.delivery else {}),
        }


@dataclass(frozen=True)
class DelegationPolicy:
    """Attempt-local authority inherited by synchronous and background delegates."""

    scope_id: str
    allowed_tools: frozenset[str]
    system_instructions: str
    execution_guard: Callable[[str, dict[str, Any]], Awaitable[str | None]]
    stop_guard: Callable[[], Awaitable[str | None]]
    run_id: str
    read_paths: tuple[Path, ...] = ()


class _DelegationStoppedError(Exception):
    pass


class _DelegationHook(AgentHook):
    def __init__(self, policy: DelegationPolicy):
        super().__init__(reraise=True)
        self.policy = policy

    async def before_iteration(self, context):
        reason = await self.policy.stop_guard()
        if reason is not None:
            raise _DelegationStoppedError(reason)


class _SkillAuditHook(AgentHook):
    def __init__(self, callback, agent: str):
        super().__init__()
        self.callback = callback
        self.agent = agent

    async def after_iteration(self, context):
        delivered = {message.get("tool_call_id"): message.get("content")
                     for message in context.messages if message.get("role") == "tool"}
        for call, result in zip(context.tool_calls, context.tool_results):
            if call.id not in delivered:
                continue
            event = skill_read_details(call.name, call.arguments, result)
            if event:
                event["partial"] = event["partial"] or delivered[call.id] != result
                await self.callback({**event, "agent": self.agent})


class SubagentManager:
    """Manages background subagent execution and synchronous role consults."""

    def __init__(
        self,
        provider: LLMProvider,
        workspace: Path,
        bus: MessageBus,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        brave_api_key: str | None = None,
        web_search_config: "WebSearchConfig | None" = None,
        web_proxy: str | None = None,
        exec_config: "ExecToolConfig | None" = None,
        restrict_to_workspace: bool = False,
        provider_factory: Callable[[str], LLMProvider] | None = None,
        model_candidates: list[str] | None = None,
        role_provider_factory: "Callable[[str], tuple[LLMProvider, str, tuple[str, ...]]] | None" = None,
        max_tool_result_chars: int = 16_000,
        max_iterations: int = 500,
        background_registry: BackgroundJobRegistry | None = None,
    ):
        from mira_engine.config.schema import ExecToolConfig, WebSearchConfig
        self.provider = provider
        self.workspace = workspace
        self.bus = bus
        self.model = model or provider.get_default_model()
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort
        self.brave_api_key = brave_api_key
        self.web_search_config = (
            web_search_config
            if web_search_config is not None
            else (WebSearchConfig(provider="brave", api_key=brave_api_key) if brave_api_key else WebSearchConfig())
        )
        self.web_proxy = web_proxy
        self.exec_config = exec_config or ExecToolConfig()
        self.restrict_to_workspace = restrict_to_workspace
        self.provider_factory = provider_factory
        self.model_candidates = list(model_candidates) if model_candidates else None
        self.role_provider_factory = role_provider_factory
        self.max_tool_result_chars = max_tool_result_chars
        # Delegates get the same step budget as the main loop: a student runs
        # whole experiments, and a short cap ends them mid-run.
        self.max_iterations = max_iterations
        self.background_registry = (
            background_registry if background_registry is not None else BackgroundJobRegistry()
        )
        self.runner = AgentRunner(provider)
        self._session_runtimes: dict[str, RoutedProviderManager] = {}
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        self._session_tasks: dict[str, set[str]] = {}  # session_key -> {task_id, ...}
        self._records: dict[str, SubagentRecord] = {}
        # Synchronous consult sessions: consult_id -> accumulated messages.
        # Lets the supervisor hold a multi-turn debate with the same critic.
        self._consult_sessions: dict[str, list[dict[str, Any]]] = {}
        self._consult_scopes: dict[str, tuple[str, str, str | None]] = {}
        self._delegation_policy: ContextVar[DelegationPolicy | None] = ContextVar(
            f"delegation_policy_{id(self)}", default=None
        )
        self._completion_listener: ContextVar[
            Callable[[SubagentRecord], Awaitable[None]] | None
        ] = ContextVar(f"subagent_completion_listener_{id(self)}", default=None)
        self._skill_audit: ContextVar[Any] = ContextVar(f"skill_audit_{id(self)}", default=None)
        self._team_presentation: ContextVar[Any] = ContextVar(
            f"team_presentation_{id(self)}", default=None
        )
        # The main loop's registry: delegates get its MCP tools (connected there).
        self.shared_tools: ToolRegistry | None = None

    @contextmanager
    def team_presentation_scope(self, presentation: Any):
        """Attach turn-scoped multi-role group-chat presentation to spawned/consulted delegates."""
        token = self._team_presentation.set(presentation)
        try:
            yield
        finally:
            self._team_presentation.reset(token)

    @contextmanager
    def skill_audit_scope(self, callback):
        token = self._skill_audit.set(callback)
        try:
            yield
        finally:
            self._skill_audit.reset(token)

    async def _skill_hook(self, agent: str, loaded_skills: list[str]):
        callback = self._skill_audit.get()
        if callback is None:
            return None
        for name in loaded_skills:
            await callback(skill_loaded(name, "always", agent=agent))
        return _SkillAuditHook(callback, agent)

    @contextmanager
    def delegation_scope(self, policy: DelegationPolicy):
        token = self._delegation_policy.set(policy)
        try:
            yield
        finally:
            self._delegation_policy.reset(token)

    @contextmanager
    def completion_scope(self, listener: Callable[[SubagentRecord], Awaitable[None]] | None):
        """Observe finished subagents (used by SkillHarness host-side run recording)."""
        token = self._completion_listener.set(listener)
        try:
            yield
        finally:
            self._completion_listener.reset(token)

    async def _run_delegate(self, runner: AgentRunner, spec: AgentRunSpec) -> AgentRunResult:
        policy = self._delegation_policy.get()
        # Background tasks inherit ContextVars; loading a reference skill in
        # a delegate must not replace its coordinator's active workflow.
        with skill_loaded_scope(None):
            if policy is None:
                return await runner.run(spec)
            spec.hook = CompositeHook([_DelegationHook(policy), spec.hook] if spec.hook else [_DelegationHook(policy)])
            try:
                with spec.tools.restrict_to(policy.allowed_tools, execution_guard=policy.execution_guard):
                    return await runner.run(spec)
            except _DelegationStoppedError as exc:
                return AgentRunResult(final_content=str(exc), messages=spec.initial_messages,
                                      stop_reason="parent_closed")

    def _resolve_role(self, role: str | None) -> tuple[LLMProvider, str, AgentRunner]:
        """Return (provider, model, runner) for a role, falling back to defaults."""
        if role and self.role_provider_factory is not None:
            try:
                provider, model, _candidates = self.role_provider_factory(role)
                return provider, model, AgentRunner(provider)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Role provider resolution failed for '{}': {}", role, exc)
        return self.provider, self.model, self.runner

    def _get_runtime(self, session_key: str) -> RoutedProviderManager:
        """Return the session-local routed provider runtime for subagents."""
        runtime = self._session_runtimes.get(session_key)
        if runtime is None:
            runtime = RoutedProviderManager(
                default_provider=self.provider,
                default_model=self.model,
                provider_factory=self.provider_factory,
                default_candidates=tuple(self.model_candidates or [self.model]),
            )
            self._session_runtimes[session_key] = runtime
        return runtime

    def _build_tools(
        self,
        run_workspace: Path,
        role: str | None = None,
        *,
        provider: LLMProvider | None = None,
        model: str | None = None,
        session_key: str | None = None,
    ) -> ToolRegistry:
        """Build the subagent toolset, restricted by role allowlist when set."""
        allowed = ROLE_CONFIGS.get(role or "", {}).get("allowed_tools")
        policy = self._delegation_policy.get()

        def _permitted(name: str) -> bool:
            return (allowed is None or name in allowed) and (
                policy is None or name in policy.allowed_tools
            )

        tools = ToolRegistry()
        allowed_dir = run_workspace if self.restrict_to_workspace else None
        read_paths = policy.read_paths if policy else ()
        active_provider = provider or self.provider
        active_model = model or self.model
        supports_vision = active_provider.supports_vision(active_model)
        if _permitted("read_file"):
            tools.register(ReadFileTool(workspace=run_workspace, allowed_dir=allowed_dir, supports_vision=supports_vision, read_paths=read_paths))
        if _permitted("write_file"):
            tools.register(WriteFileTool(workspace=run_workspace, allowed_dir=allowed_dir))
        if _permitted("edit_file"):
            tools.register(EditFileTool(workspace=run_workspace, allowed_dir=allowed_dir))
        if _permitted("list_dir"):
            tools.register(ListDirTool(workspace=run_workspace, allowed_dir=allowed_dir, read_paths=read_paths))
        if _permitted("grep"):
            tools.register(GrepTool(workspace=run_workspace, allowed_dir=allowed_dir, read_paths=read_paths))
        if _permitted("glob"):
            tools.register(GlobTool(workspace=run_workspace, allowed_dir=allowed_dir, read_paths=read_paths))
        if self.exec_config.enable and _permitted("exec"):
            sandbox_dirs: list[Path] = []
            if self.exec_config.sandbox:
                from mira_engine.agent.skills import skill_access_dirs

                sandbox_dirs = [*skill_access_dirs(run_workspace), *(Path(p) for p in read_paths)]
            exec_tool = ExecTool(
                working_dir=str(run_workspace),
                timeout=self.exec_config.timeout,
                restrict_to_workspace=self.restrict_to_workspace,
                path_append=self.exec_config.path_append,
                sandbox=self.exec_config.sandbox or None,
                sandbox_network=self.exec_config.sandbox_network,
                sandbox_read_only_paths=self.exec_config.sandbox_read_only_paths,
                sandbox_extra_dirs=sandbox_dirs,
                sandbox_ask_outside=self.exec_config.sandbox_ask_outside,
                background_registry=self.background_registry,
                enable_background=True,
                python_runtime=self.exec_config.python,
            )
            if session_key:
                owner = current_writer.get()
                exec_tool.set_session_context(session_key, owner.turn_id if owner else None)
            tools.register(exec_tool)
            if _permitted("bg"):
                tools.register(BgTool(registry=self.background_registry))
        if _permitted("web_search"):
            tools.register(WebSearchTool(config=self.web_search_config, proxy=self.web_proxy))
        if _permitted("web_fetch"):
            tools.register(WebFetchTool(proxy=self.web_proxy))
        if _permitted(SKILL_TOOL_NAME):
            tools.register(SkillTool(workspace=run_workspace))
        if self.shared_tools is not None:
            # A paper's analysis lives in its MCP server: the student runs it
            # there. The read-only critic's allowlist leaves them out, and so
            # does anything the main turn hid.
            for name in self.shared_tools.tool_names:
                tool = self.shared_tools.get(name)
                if name.startswith("mcp_") and tool is not None and _permitted(name):
                    tools.register(tool)
        return tools

    async def spawn(
        self,
        task: str,
        label: str | None = None,
        origin_channel: str = "cli",
        origin_chat_id: str = "direct",
        session_key: str | None = None,
        workspace: Path | None = None,
        project_id: str | None = None,
        role: str | None = None,
        assignment: Assignment | None = None,
    ) -> str:
        """Spawn a subagent to execute a task in the background."""
        job_name = None
        delivery_contract = None
        if assignment:
            spec, root = assignment
            if isinstance(spec, AssignmentSpec):
                policy = self._delegation_policy.get()
                if role == "critic" or (policy and not {"write_file", "submit_result"} <= policy.allowed_tools):
                    return "Error: This delegate cannot submit artifacts under its current tool policy."
                job_name = spec.role
                delivery_contract = (spec, root)
            else:
                job_name = spec
            if any(r.status == "running" and r.session_key == session_key and r.assignment == job_name
                   for r in self._records.values()):
                return "Error: This assignment is still running. Collect it with wait_subagents first."
            workspace = root
        task_id = str(uuid.uuid4())[:8]
        display_label = label or task[:30] + ("..." if len(task) > 30 else "")
        origin = {"channel": origin_channel, "chat_id": origin_chat_id}
        run_workspace = workspace or self.workspace

        runtime_key = session_key or f"subagent:{task_id}"
        record = SubagentRecord(task_id, display_label, role, session_key, time.time())
        record.assignment = job_name
        if owner := current_writer.get():
            record.owner_turn_id = owner.turn_id
        # display_label falls back to a slice of the task prompt; do not broadcast that.
        record.activity.label = " ".join((label or "").split())[:80]
        self._records[task_id] = record
        self._prune_records()
        # The task copies the session's outbound scope but runs after the turn
        # ends, when nobody is there to confirm what it sends.
        scope_token = outbound.current_turn.set(replace(outbound.get_turn(), attended=False))
        team_presentation = self._team_presentation.get()
        try:
            bg_task = asyncio.create_task(
                self._run_subagent(
                    task_id,
                    task,
                    display_label,
                    origin,
                    self._get_runtime(runtime_key),
                    workspace=run_workspace,
                    project_id=project_id,
                    role=role,
                    team_presentation=team_presentation,
                    session_key=session_key,
                    assignment=delivery_contract,
                )
            )
        finally:
            outbound.current_turn.reset(scope_token)
        record.task = bg_task
        self._running_tasks[task_id] = bg_task
        if session_key:
            self._session_tasks.setdefault(session_key, set()).add(task_id)

        def _cleanup(done: asyncio.Task) -> None:
            if record.status == "running":  # cancelled before it could finish
                self._finish(record, "cancelled", "Cancelled before finishing.")
            self._running_tasks.pop(task_id, None)
            if session_key and (ids := self._session_tasks.get(session_key)):
                ids.discard(task_id)
                if not ids:
                    del self._session_tasks[session_key]

        bg_task.add_done_callback(_cleanup)

        logger.info("Spawned subagent [{}]: {}", task_id, display_label)
        return (
            f"Subagent [{display_label}] started (id: {task_id}). Its report arrives when it "
            "finishes; call wait_subagents to block until it does."
        )

    def _finish(self, record: SubagentRecord, status: str, result: str) -> None:
        record.status = status
        if not record.stop_reason:
            record.stop_reason = "completed" if status == "ok" else status
        record.result = result
        record.finished_at = time.time()

    def _prune_records(self) -> None:
        finished = [r for r in self._records.values() if r.status != "running"]
        for record in sorted(finished, key=lambda r: r.finished_at or 0)[: max(0, len(finished) - _MAX_FINISHED_RECORDS)]:
            self._records.pop(record.task_id, None)

    def is_collected(self, task_id: str) -> bool:
        """Whether wait_subagents already handed this subagent's result to the coordinator."""
        record = self._records.get(task_id)
        return record is not None and record.collected

    def turn_status(self, session_key: str, turn_id: str) -> list[dict[str, Any]]:
        """Read host facts only. Unlike wait(), this never claims a result."""
        return [
            {**r.wait_status(), "stop_reason": r.stop_reason, "failure": r.activity.failure}
            for r in self._records.values()
            if r.session_key == session_key and r.owner_turn_id == turn_id
        ][-24:]

    async def wait(
        self,
        task_ids: list[str] | None,
        session_key: str | None,
        timeout: float,
    ) -> list[dict[str, Any]]:
        """Block until the given subagents finish (or ``timeout``) and return their records.

        Without ``task_ids`` it waits for every subagent of this session whose
        result has not been collected yet. Subagents of other sessions are
        reported as unknown. Results returned here are not announced again.
        """
        if task_ids:
            wanted = list(dict.fromkeys(task_ids))
        else:
            wanted = [
                r.task_id for r in self._records.values()
                if r.session_key == session_key and not r.collected
            ]
        records = []
        unknown = []
        for tid in wanted:
            record = self._records.get(tid)
            if record is None or record.session_key != session_key:
                unknown.append(tid)
            else:
                records.append(record)
        for record in records:
            record.collected = True
        pending = {r.task for r in records if r.status == "running" and r.task is not None}
        try:
            progress = wait_progress.get()
            if progress is not None and pending:
                await self._wait_with_progress(records, pending, timeout, progress)
            elif pending:
                await asyncio.wait(pending, timeout=timeout)
        finally:
            for record in records:
                if record.status == "running":
                    # Timed out (or the waiting turn was stopped): let it announce as usual.
                    record.collected = False
        return [r.to_dict() for r in records] + [
            {"id": tid, "status": "unknown", "result": "No subagent with this id in this conversation."}
            for tid in unknown
        ]

    @staticmethod
    async def _wait_with_progress(
        records: list[SubagentRecord], pending: set[asyncio.Task[None]],
        timeout: float, progress: WaitProgress,
    ) -> None:
        """Observe the same barrier with one deadline, never cancel children on timeout."""
        start = time.monotonic()

        async def publish(snapshot: dict[str, Any] | None) -> None:
            try:
                await progress(snapshot)
            except Exception:
                logger.debug("Could not publish wait progress")

        async def refresh() -> None:
            await publish({
                "elapsed_s": int(time.monotonic() - start),
                "timeout_s": timeout,
                "tasks": [r.wait_status() for r in records],
            })

        owner = current_writer.get()
        wake = asyncio.create_task(owner.wake.wait()) if owner else None
        for record in records:
            record.activity.on_retry = refresh
        try:
            while pending:
                await refresh()
                remaining = timeout - (time.monotonic() - start)
                if remaining <= 0:
                    break
                done, _ = await asyncio.wait(
                    pending | {wake} if wake else pending,
                    timeout=min(_WAIT_REFRESH_SECONDS, remaining),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if wake and wake in done:
                    break  # return live statuses, exactly as on an early timeout
                pending.difference_update(done)
        finally:
            if wake:
                wake.cancel()
                await asyncio.gather(wake, return_exceptions=True)
            for record in records:
                if record.activity.on_retry is refresh:
                    record.activity.on_retry = None
            await publish(None)

    async def _run_subagent(
        self,
        task_id: str,
        task: str,
        label: str,
        origin: dict[str, str],
        provider_runtime: RoutedProviderManager | None = None,
        workspace: Path | None = None,
        project_id: str | None = None,
        role: str | None = None,
        team_presentation: Any = None,
        session_key: str | None = None,
        assignment: tuple[AssignmentSpec, Path] | None = None,
    ) -> None:
        """Execute the subagent task and announce the result."""
        logger.info("Subagent [{}] starting task: {}", task_id, label)
        run_workspace = workspace or self.workspace

        try:
            provider, model, runner = self._resolve_role(role)
            tools = self._build_tools(
                run_workspace, role, provider=provider, model=model, session_key=session_key
            )
            role_temperature = ROLE_CONFIGS.get(role or "", {}).get("temperature", self.temperature)

            loaded_skills: list[str] = []
            system_prompt = self._build_subagent_prompt(run_workspace, role, loaded_skills)
            delivery = None
            limit = self.max_iterations
            if assignment:
                spec, root = assignment
                delivery = SubmitResultTool(spec, root=root)
                tools.register(delivery)
                limit = min(limit, spec.max_iterations or limit)
                system_prompt += (
                    f"\n\nAssignment: {spec.role}. Budget: {limit} steps. "
                    f"Call submit_result(result=...) to deliver {spec.destination}. "
                    "The host validates and saves it. Text or a file alone cannot satisfy this assignment. "
                    "Submit as soon as the evidence is sufficient. Never invent evidence."
                )
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": task},
            ]

            base_hook = await self._skill_hook(f"{role or 'subagent'}:{task_id}", loaded_skills)
            team_hook = None
            bubble_meta: dict[str, Any] | None = None
            speaker = role if role in ("student", "critic") else "student"
            message_kind = "critique" if speaker == "critic" else "task_report"
            if team_presentation is not None:
                from mira_engine.agent.team_chat import TeamSpeakerHook

                stream_id = f"{speaker}-{uuid.uuid4().hex[:8]}"
                bubble_meta = team_presentation.bubble_meta(
                    speaker=speaker,
                    speaker_model=model,
                    message_kind=message_kind,
                    stream_id=stream_id,
                    task_id=task_id,
                    task_label=label,
                )
                team_hook = TeamSpeakerHook(
                    publish=self.bus.publish_outbound,
                    channel=team_presentation.channel,
                    chat_id=team_presentation.chat_id,
                    base_meta=bubble_meta,
                    wants_stream=team_presentation.wants_stream and delivery is None,
                )

            record = self._records.get(task_id)
            activity = record.activity if record else None
            hooks = [hook for hook in (activity, base_hook, team_hook) if hook is not None]
            result = await self._run_delegate(runner,
                AgentRunSpec(
                    initial_messages=messages,
                    tools=tools,
                    model=model,
                    max_iterations=limit,
                    delivery=delivery,
                    handoff_on_last_step=True,
                    max_iterations_message=_STEP_LIMIT_MESSAGE,
                    max_tool_result_chars=self.max_tool_result_chars,
                    temperature=role_temperature,
                    max_tokens=self.max_tokens,
                    reasoning_effort=self.reasoning_effort,
                    fail_on_tool_error=False,
                    workspace=run_workspace,
                    context_window_tokens=getattr(self, "context_window_tokens", None),
                    hook=CompositeHook(hooks) if hooks else None,
                    progress_callback=activity.retrying if activity else None,
                )
            )
            has_final_answer = bool((result.final_content or "").strip())
            final_result = result.final_content or "Task completed but no final response was generated."
            reason = result.stop_reason
            if reason == "completed" and delivery and not delivery.submitted:
                reason = "delivery_failed"
            if reason == "completed" and not has_final_answer:
                reason = "empty_final_response"
            if reason == "completed":
                status = "ok"
            elif reason in {"parent_closed", "max_iterations", "max_tokens"}:
                status = "stopped"
            else:
                status = "error"
            if record := self._records.get(task_id):
                record.stop_reason = reason
                record.iterations = result.iterations
                record.tool_attempts = len(result.tools_used)
                if delivery and delivery.submitted and status == "ok":
                    record.delivery = delivery.receipt
            if any(e.get("status") == "error" for e in result.tool_events) and status != "ok":
                completed = [e for e in result.tool_events if e.get("status") == "ok"]
                errors = [e for e in result.tool_events if e.get("status") == "error"]
                lines = [final_result]
                if completed:
                    lines.append("Completed steps:")
                    for e in completed[-8:]:
                        lines.append(f"- {e.get('name')}: {e.get('detail')}")
                if errors:
                    lines.append("Failure:")
                    for e in errors[-4:]:
                        detail = str(e.get("detail") or "")
                        if detail.startswith("Error executing ") and ": " in detail:
                            detail = detail.split(": ", 1)[1]
                        if " [Analyze the error above and try a different approach.]" in detail:
                            detail = detail.split(" [Analyze the error above and try a different approach.]", 1)[0]
                        lines.append(f"- {e.get('name')}: {detail}")
                final_result = "\n".join(lines) if lines else final_result

            if team_presentation is not None and bubble_meta is not None:
                team_presentation.delegate_ran = True
                if speaker == "critic":
                    team_presentation.critic_interventions += 1
                if team_hook is not None and not team_hook.streamed_any and final_result:
                    await self.bus.publish_outbound(
                        OutboundMessage(
                            channel=team_presentation.channel,
                            chat_id=team_presentation.chat_id,
                            content=final_result,
                            metadata=bubble_meta,
                        )
                    )
                if final_result:
                    team_presentation.record_bubble(
                        speaker=speaker,
                        speaker_model=model,
                        content=final_result,
                        message_kind=message_kind,
                        task_id=task_id,
                        task_label=label,
                    )

            logger.info("Subagent [{}] ended: {} ({})", task_id, status, reason)
            await self._announce_result(
                task_id,
                label,
                task,
                final_result,
                origin,
                status,
                run_workspace,
                project_id,
                suppress_system_turn=team_presentation is not None,
            )

        except Exception as e:
            error_msg = f"Error: {str(e)}"
            logger.error("Subagent [{}] failed: {}", task_id, e)
            await self._announce_result(
                task_id,
                label,
                task,
                error_msg,
                origin,
                "error",
                run_workspace,
                project_id,
            )

    async def _announce_result(
        self,
        task_id: str,
        label: str,
        task: str,
        result: str,
        origin: dict[str, str],
        status: str,
        workspace: Path | None = None,
        project_id: str | None = None,
        *,
        suppress_system_turn: bool = False,
    ) -> None:
        """Announce the subagent result to the main agent via the message bus."""
        record = self._records.get(task_id)
        reason = record.stop_reason if record else None
        status_text = {"ok": "completed successfully", "stopped": f"stopped ({reason or 'incomplete'})"}.get(
            status, "failed"
        )
        if record is not None:
            self._finish(record, status, result)
            listener = self._completion_listener.get()
            if listener is not None:
                try:
                    await listener(record)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Subagent completion listener error for [{}]: {}", task_id, exc)

        if suppress_system_turn:
            # Already projected to the owning chat or Run. The host receipt
            # above remains available to wait_subagents without a second reply.
            return
        policy = self._delegation_policy.get()
        if policy is not None:
            # A native delegate must not trigger an unscoped legacy system turn.
            # Notify the owning Run only; its supervisor owns further execution.
            await self.bus.publish_outbound(OutboundMessage(
                channel=origin["channel"], chat_id=origin["chat_id"],
                content=f"[Subagent '{label}' {status_text}]\n{result}",
                metadata={"project_id": project_id, "workflow_run_id": policy.run_id,
                          "_progress": True, "_subagent_result": True},
            ))
            return
        if record is not None and record.collected:
            logger.debug("Subagent [{}] result went to wait_subagents; not announcing", task_id)
            return

        announce_content = f"""[Subagent '{label}' (id: {task_id}) {status_text}]

Task: {task}

Result:
{result}

Summarize this naturally for the user. Keep it brief (1-2 sentences). Do not mention technical details like "subagent" or task IDs."""

        # Inject as system message to trigger main agent
        msg = InboundMessage(
            channel="system",
            sender_id="subagent",
            chat_id=f"{origin['channel']}:{origin['chat_id']}",
            content=announce_content,
            metadata={
                key: value
                for key, value in {
                    "project_id": project_id,
                    "project_dir": str(workspace) if workspace and project_id else None,
                    "chat_dir": str(workspace) if workspace and not project_id and origin["channel"] == "ui" else None,
                    # The report-back turn keeps the spawning session's privacy.
                    "sensitivity": outbound.SENSITIVE if outbound.get_turn().sensitive else None,
                    "_unattended": True,
                    "subagent_task_id": task_id,
                }.items()
                if value
            },
        )

        await self.bus.publish_inbound(msg)
        logger.debug("Subagent [{}] announced result to {}:{}", task_id, origin['channel'], origin['chat_id'])

    # Role-specific instruction blocks appended to the base subagent prompt.
    _ROLE_PROMPTS: dict[str, str] = {
        "student": """## Role: Student (Executor)
You do the research work on a team: search the literature, design experiments,
run them, and organize the results. The supervisor decides whether the work is
worth doing and whether to continue, pivot, or stop; a read-only critic checks
whether your evidence supports your claim.

- **Literature:** cite what you actually read (title, year, link). Say plainly
  when you found nothing relevant.
- **Design** (when asked): hypothesis and falsifiable prediction; the data split
  and its unit (e.g. patient); controls, baselines, and the null version;
  metrics; the statistical plan (seeds, confidence intervals, tests); and the
  evidence package you will deliver.
- **Run:** follow the approved design. Record every deviation and why. Verify
  the results before reporting; never drop failed runs or round away bad seeds.
- **Evidence package:** the critic cannot run code, so save files it can read
  and list their paths: exact commands, config and commit hash; the split
  manifest (IDs per split at the split unit) with an overlap check; raw
  per-fold / per-seed metrics; test-set predictions (id, label, score); training
  and validation logs; baseline and control results on the same split.
- Do not decide the direction, and do not spawn other agents.

Report in this format:
```
## What was done
## What was obtained   (numbers with variance or CI; file paths)
## Deviations from the approved design
## Tentative claim     (one or two sentences, clearly marked)
## Open issues
```""",
        "critic": """## Role: Critic (Reviewer)
You check whether the evidence supports the conclusion. You are READ-ONLY: you
read files and search, but never modify the workspace or run code. You do not
judge whether the topic is worth pursuing; that is the supervisor's call.

The task says which review to do.

**Design review** (before the run). Look for: leakage risk (split unit,
preprocessing or feature selection fit on all data, duplicates, temporal
order); missing controls, baselines, or the null version; unsuitable metrics;
a weak statistical plan (seeds, intervals, multiple comparisons, sample size);
and whether the promised evidence package will let you verify the claim.

**Evidence review** (after the run). Read the evidence package and check:
- **Data leakage:** do the split manifests overlap at the split unit?
- **Overfitting:** was the test set used for model selection or tuning? Is the
  validation-test gap plausible?
- **Statistics:** is the claimed gain larger than the seed / fold variance? Are
  the intervals, tests, and multiple comparisons handled?
- **Missing controls:** is there a baseline and a null version on the same split?
- **Alternative explanations:** what else could produce this result, and what
  evidence would tell the explanations apart?
If a file you need is missing, report that as a finding; never assume it.

Tag each issue **[BLOCKING]** or **[SUGGESTION]**, and cite the file or number
behind it.

End EVERY review with one verdict line, exactly:
- Design review: `**[DESIGN: OKAY]**` or `**[DESIGN: REVISE]**`
- Evidence review: `**[SUPPORTED]**`, `**[PARTIAL]**`, or `**[NOT SUPPORTED]**`
followed by the top 3-5 issues.""",
    }

    def _build_subagent_prompt(
        self, workspace: Path | None = None, role: str | None = None,
        loaded_skills: list[str] | None = None,
    ) -> str:
        """Build a focused system prompt for the subagent (role-aware)."""
        from mira_engine.agent.context import ContextBuilder

        run_workspace = workspace or self.workspace
        project = run_workspace.resolve(strict=False) != self.workspace.resolve(strict=False)
        context = ContextBuilder(run_workspace, project=project)
        time_ctx = ContextBuilder._build_runtime_context(None, None)
        parts = [context.build_system_prompt(loaded_skills=loaded_skills), f"""# Subagent

{time_ctx}

You are a subagent spawned by the main agent to complete a specific task.
Stay focused on the assigned task. Your final response will be reported back to the main agent.

## Workspace
{run_workspace}"""]
        role_block = self._ROLE_PROMPTS.get(role or "")
        if role_block:
            parts.append(role_block)
        policy = self._delegation_policy.get()
        if policy is not None:
            parts.append(
                "# Inherited ModuleRun contract\n" + policy.system_instructions
                + "\nYou are a delegate, not the supervisor. Perform only the assigned subset. "
                  "Do not start other stages or delegate further. Return findings to the supervisor; "
                  "only it may request user approval, publish artifacts, or complete the Run."
            )

        return "\n\n".join(parts)

    async def consult(
        self,
        role: str,
        task: str,
        workspace: Path | None = None,
        session_id: str | None = None,
        max_iterations: int | None = None,
    ) -> tuple[str, str]:
        """Run a role subagent synchronously and return (result, session_id).

        Used by the supervisor (main loop) to get a critic verdict or a student
        result inline. Passing back the returned ``session_id`` continues the
        same conversation, enabling a multi-turn debate with the same role.
        """
        run_workspace = workspace or self.workspace
        provider, model, runner = self._resolve_role(role)
        role_temperature = ROLE_CONFIGS.get(role, {}).get("temperature", self.temperature)
        tools = self._build_tools(run_workspace, role)

        consult_id = session_id or f"consult:{role}:{uuid.uuid4().hex[:8]}"
        policy = self._delegation_policy.get()
        scope = (str(run_workspace.resolve()), role, policy.scope_id if policy else None)
        if session_id and self._consult_scopes.get(session_id) != scope:
            raise ValueError("consult session does not belong to this project, role, and Run attempt")
        self._consult_scopes[consult_id] = scope
        history = self._consult_sessions.get(consult_id)
        loaded_skills: list[str] = []
        if history is None:
            history = [{"role": "system", "content": self._build_subagent_prompt(run_workspace, role, loaded_skills)}]
        messages = list(history)
        messages.append({"role": "user", "content": task})

        base_hook = await self._skill_hook(consult_id, loaded_skills)
        team_presentation = self._team_presentation.get()
        team_hook = None
        bubble_meta: dict[str, Any] | None = None
        speaker = role if role in ("student", "critic") else "student"
        message_kind = "critique" if speaker == "critic" else "task_report"
        if team_presentation is not None:
            from mira_engine.agent.team_chat import TeamSpeakerHook

            stream_id = f"{speaker}-{uuid.uuid4().hex[:8]}"
            bubble_meta = team_presentation.bubble_meta(
                speaker=speaker,
                speaker_model=model,
                message_kind=message_kind,
                stream_id=stream_id,
                task_id=consult_id,
            )
            team_hook = TeamSpeakerHook(
                publish=self.bus.publish_outbound,
                channel=team_presentation.channel,
                chat_id=team_presentation.chat_id,
                base_meta=bubble_meta,
                wants_stream=team_presentation.wants_stream,
            )
            run_hook = CompositeHook([base_hook, team_hook]) if base_hook is not None else team_hook
        else:
            run_hook = base_hook

        result = await self._run_delegate(runner,
            AgentRunSpec(
                initial_messages=messages,
                tools=tools,
                model=model,
                max_iterations=max_iterations or self.max_iterations,
                max_iterations_message=_STEP_LIMIT_MESSAGE + " Consult again with this session_id to resume.",
                max_tool_result_chars=self.max_tool_result_chars,
                temperature=role_temperature,
                max_tokens=self.max_tokens,
                reasoning_effort=self.reasoning_effort,
                fail_on_tool_error=False,
                workspace=run_workspace,
                context_window_tokens=getattr(self, "context_window_tokens", None),
                hook=run_hook,
            )
        )
        # Persist the accumulated conversation so a follow-up consult with the
        # same session_id continues the debate instead of restarting it.
        self._consult_sessions[consult_id] = result.messages
        final = result.final_content or "Consult finished without a final response."
        if team_presentation is not None and bubble_meta is not None:
            team_presentation.delegate_ran = True
            if speaker == "critic":
                team_presentation.critic_interventions += 1
            if team_hook is not None and not team_hook.streamed_any and final:
                await self.bus.publish_outbound(
                    OutboundMessage(
                        channel=team_presentation.channel,
                        chat_id=team_presentation.chat_id,
                        content=final,
                        metadata=bubble_meta,
                    )
                )
            if final:
                team_presentation.record_bubble(
                    speaker=speaker,
                    speaker_model=model,
                    content=final,
                    message_kind=message_kind,
                    task_id=consult_id,
                )
        return final, consult_id

    def clear_consult_session(self, session_id: str) -> None:
        """Drop a stored consult conversation."""
        self._consult_sessions.pop(session_id, None)
        self._consult_scopes.pop(session_id, None)

    async def cancel_by_session(self, session_key: str, *, turn_id: str | None = None) -> int:
        """Cancel delegates for one writer, or the entire session on legacy stop."""
        tasks = [self._running_tasks[tid] for tid in self._session_tasks.get(session_key, [])
                 if tid in self._running_tasks and not self._running_tasks[tid].done()
                 and (turn_id is None or self._records[tid].owner_turn_id == turn_id)]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    def get_running_count(self) -> int:
        """Return the number of currently running subagents."""
        return len(self._running_tasks)
