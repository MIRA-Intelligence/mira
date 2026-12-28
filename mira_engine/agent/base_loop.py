"""Base agent loop: general-purpose message processing engine.

This module hosts :class:`BaseAgentLoop`, a tool-using LLM driver intended
for general agent workloads. It deliberately omits Mira's research-specific
behaviour (auto-mode orchestration, task-plan guardrails, automation token
budgets, agent-profile contracts). For the research-flavoured superset see
:mod:`mira_engine.agent.research_loop`.

The split keeps the upstream Nanobot mental model intact for ``mira agent``
while letting the web/UI ``ResearchAgentLoop`` extend it without diverging
from a clean baseline.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
import weakref
from contextlib import AsyncExitStack, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from loguru import logger

from mira_engine.observability import correlation_id, diagnostic_context, emit_event, opaque_ref

from mira_engine.agent.context import ContextBuilder
from mira_engine.agent.guards import GuardEngine
from mira_engine.agent.guards.session import SessionGuard, Writer, answer_question, current_writer
from mira_engine.agent.workflow_turn import WorkflowTurn, current_workflow
from mira_engine.agent.token_usage import record_token_usage, track_token_usage
from mira_engine.agent.hook import AgentHook, AgentHookContext, CompositeHook
from mira_engine.agent.memory import Consolidator, Dream, MemoryStore, PrivateMemoryStore
from mira_engine.agent.python_runtime_hint import build_python_runtime_hint
from mira_engine.agent.routing import RoutedProviderManager
from mira_engine.agent.runner import AgentRunner
from mira_engine.agent.skill_events import skill_loaded, skill_read_details
from mira_engine.agent.skill_turn import (
    finish_turn_skills,
    prepare_turn_skills,
    recent_skill_names,
    record_invoked_skills,
    scoped_skill_history,
)
from mira_engine.agent.skills import SKILL_RESULT_MAX_CHARS, SKILL_TOOL_NAME
from mira_engine.agent.subagent import SubagentManager, wait_progress
from mira_engine.agent.tools.bg import BackgroundJob, BackgroundJobRegistry, BgTool
from mira_engine.agent.tools.job_activity import ForegroundJob, SnapshotSender, watch_job
from mira_engine.agent.tools.consult import ConsultRoleTool
from mira_engine.agent.tools.cron import CronTool
from mira_engine.agent.tools.hub import HubInstallTool, HubSearchTool
from mira_engine.agent.tools.knowledge import KnowledgeReadTool, KnowledgeScope, KnowledgeSearchTool
from mira_engine.agent.tools.filesystem import (
    EditFileTool,
    ListDirTool,
    ReadFileTool,
    WriteFileTool,
)
from mira_engine.agent.tools.message import MessageTool
from mira_engine.agent.tools.plan import SetPlanTool
from mira_engine.agent.tools.interactions import AskUserTool, PresentMcpFormTool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.search import GlobTool, GrepTool
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.agent.tools.skill import SkillTool
from mira_engine.agent.tools.spawn import SpawnTool
from mira_engine.agent.tools.vault import VaultTool, search_progress
from mira_engine.agent.tools.wait_subagents import WaitSubagentsTool, compact_wait_for_history
from mira_engine.agent.tools.web import WebFetchTool, WebSearchTool
from mira_engine.bus.activity import Phase, live_activity, report_activity
from mira_engine.bus.events import InboundMessage, OutboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.bus.recovery import ModelRecovery, current_recovery
from mira_engine.command.router import CommandContext, CommandRouter
from mira_engine.modules.literature_search import LiteratureSearchTool
from mira_engine.modules.tools import (
    InitiationResearchResultTool,
    PubMedSearchTool,
    WorkflowArtifactTool,
    WorkflowCompletionTool,
    WorkflowExperimentTool,
    WorkflowInteractionTool,
)
from mira_engine.projects import PROJECT_META_DIRNAME, PROJECT_META_FILENAME, ProjectRef
from mira_engine.security import outbound
from mira_engine.security.outbound_confirm import broker
from mira_engine.providers.base import LLMProvider
from mira_engine.session.manager import Session, SessionManager
from mira_engine.utils.helpers import normalize_citations
from mira_engine.utils.runtime import llm_error_code

if TYPE_CHECKING:
    from mira_engine.config.schema import (
        ChannelsConfig,
        DreamConfig,
        ExecToolConfig,
        KnowledgeConfig,
        WebSearchConfig,
    )
    from mira_engine.cron.service import CronService

UNIFIED_SESSION_KEY = "unified:default"

# Tools that block on a user response. A single assistant batch may invoke at
# most one of them: the next question must be decided after seeing the answer.
_INTERACTIVE_TOOL_NAMES = frozenset({"ask_user", "present_mcp_form", "recover_workspace", "restore_workspace_item"})

# Whether the last _run_agent_loop in this task ended on text the model streamed.
# Synthesized endings (iteration limit, stop guards, errors) are never streamed,
# so the dispatcher must still publish them or the client keeps waiting.
_final_content_streamed: ContextVar[bool] = ContextVar("mira_final_content_streamed", default=False)

# Why the current turn ended, reported to the UI in its turn_finished event so
# the client never has to infer the end of a turn from message text.
TURN_COMPLETED = "completed"
TURN_MAX_ITERATIONS = "max_iterations"
TURN_MAX_TOKENS = "max_tokens"
TURN_WAITING_INPUT = "waiting_input"
TURN_BUDGET_EXCEEDED = "budget_exceeded"
TURN_STOPPED = "stopped"
TURN_ERROR = "error"
_turn_stop_reason: ContextVar[str] = ContextVar("mira_turn_stop_reason", default=TURN_COMPLETED)
# The UI error code (utils/runtime.py) of a model refusal that ended the turn,
# e.g. "credits_exhausted" for Mira AI, so the client can offer the fix.
_turn_error_code: ContextVar[str | None] = ContextVar("mira_turn_error_code", default=None)


# reconfigure_runtime: leave this setting as it is.
_KEEP: Any = object()


def set_turn_stop_reason(reason: str) -> None:
    """Record why the turn running in this task ended (last writer wins)."""
    _turn_stop_reason.set(reason)


def turn_error_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Mark the turn's reply as an error with its code when a known model refusal ended it."""
    code = _turn_error_code.get()
    if code:
        metadata.update({"_error": True, "error_code": code})
    return metadata


class _IncrementalThinkStripper:
    """O(N) streaming filter that strips ``<think>...</think>`` blocks and
    normalizes native citation markup across arbitrary chunk boundaries."""

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"
    _MAX_ENTITY_HOLD = 512

    def __init__(self) -> None:
        self._in_think = False
        self._pending = ""
        self._started_output = False
        self._chunks: list[str] = []

    def reset(self) -> None:
        self._in_think = False
        self._pending = ""
        self._started_output = False
        self._chunks.clear()

    @staticmethod
    def _prefix_overlap(text: str, tag: str) -> int:
        max_len = min(len(text), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if text.endswith(tag[:length]):
                return length
        return 0

    def _emit_visible(self, text: str) -> str:
        if not text:
            return ""
        if "\ue200" in text or "\ue201" in text or "\ue202" in text:
            text = normalize_citations(text)
        if not self._started_output:
            text = text.lstrip()
            if not text:
                return ""
            self._started_output = True
        self._chunks.append(text)
        return text

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        self._pending += delta
        out_parts: list[str] = []

        while self._pending:
            if self._in_think:
                close_idx = self._pending.find(self._CLOSE_TAG)
                if close_idx != -1:
                    self._in_think = False
                    self._pending = self._pending[close_idx + len(self._CLOSE_TAG):]
                    continue
                keep = len(self._CLOSE_TAG) - 1
                if len(self._pending) > keep:
                    self._pending = self._pending[-keep:]
                break

            open_idx = self._pending.find(self._OPEN_TAG)
            if open_idx != -1:
                before = self._pending[:open_idx]
                emitted = self._emit_visible(before)
                if emitted:
                    out_parts.append(emitted)
                self._in_think = True
                self._pending = self._pending[open_idx + len(self._OPEN_TAG):]
                continue

            entity_idx = self._pending.rfind("\ue200")
            if entity_idx != -1 and "\ue201" not in self._pending[entity_idx:]:
                if len(self._pending) - entity_idx <= self._MAX_ENTITY_HOLD:
                    before = self._pending[:entity_idx]
                    emitted = self._emit_visible(before)
                    if emitted:
                        out_parts.append(emitted)
                    self._pending = self._pending[entity_idx:]
                    break

            overlap = self._prefix_overlap(self._pending, self._OPEN_TAG)
            safe_end = len(self._pending) - overlap
            if safe_end > 0:
                emitted = self._emit_visible(self._pending[:safe_end])
                if emitted:
                    out_parts.append(emitted)
                self._pending = self._pending[safe_end:]
            break

        return "".join(out_parts)

    def finalize(self) -> tuple[str, str | None]:
        """Flush any trailing non-tag text and return ``(trailing_delta, full_clean)``."""
        trailing = ""
        if not self._in_think and self._pending:
            trailing = self._emit_visible(self._pending)
            self._pending = ""
        full = "".join(self._chunks).strip() or None
        return trailing, full


class BaseAgentLoop:
    """General-purpose agent loop.

    Responsibilities:

    1. Receives messages from the bus
    2. Builds context with history, memory, and (suggested) skills
    3. Calls the LLM via :meth:`_run_agent_loop`
    4. Executes tool calls
    5. Sends responses back

    Anything specific to Mira's research workflow (auto-mode while-loop,
    task-plan guardrails, automation policies, token-budget broadcasting,
    agent profiles) lives in :class:`ResearchAgentLoop`. This class is the
    nanobot-style baseline that ``mira agent`` should target.
    """

    _TOOL_RESULT_MAX_CHARS = 500
    _RUNTIME_CHECKPOINT_KEY = "_runtime_checkpoint"
    # Marker reserved for synthetic auto-continue prompts that subclasses may
    # inject. The base loop never produces them, but ``_save_turn`` filters
    # them out so subclasses can rely on a single sentinel definition.
    _AUTO_CONTINUE_MARKER = "[AUTO-CONTINUE-INTERNAL]"

    def __init__(
        self,
        bus: MessageBus,
        provider: LLMProvider,
        workspace: Path,
        model: str | None = None,
        max_iterations: int = 40,
        temperature: float = 0.1,
        max_tokens: int = 4096,
        memory_window: int = 100,
        reasoning_effort: str | None = None,
        brave_api_key: str | None = None,
        web_search_config: WebSearchConfig | None = None,
        web_proxy: str | None = None,
        exec_config: ExecToolConfig | None = None,
        knowledge_config: KnowledgeConfig | None = None,
        cron_service: CronService | None = None,
        timezone: str | None = None,
        restrict_to_workspace: bool = False,
        session_manager: SessionManager | None = None,
        mcp_servers: dict | None = None,
        channels_config: ChannelsConfig | None = None,
        provider_factory: Callable[[str], LLMProvider] | None = None,
        model_candidates: list[str] | None = None,
        role_provider_factory: "Callable[[str], tuple[LLMProvider, str, tuple[str, ...]]] | None" = None,
        context_window_tokens: int | None = None,
        hooks: list[AgentHook] | None = None,
        unified_session: bool = False,
        mesh_runtime: Any = None,
    ):
        from mira_engine.config.schema import ExecToolConfig, KnowledgeConfig, WebSearchConfig
        self.bus = bus
        self.channels_config = channels_config
        self.mesh_runtime = mesh_runtime
        self.provider_factory = provider_factory
        self.role_provider_factory = role_provider_factory
        self.provider = provider
        self.workspace = workspace
        self.model = model or provider.get_default_model()
        self.model_candidates = list(model_candidates) if model_candidates else None
        self.max_iterations = max_iterations
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.memory_window = memory_window
        self.context_window_tokens = context_window_tokens or 65_536
        self.reasoning_effort = reasoning_effort
        self.brave_api_key = brave_api_key
        self.web_search_config = (
            web_search_config
            if web_search_config is not None
            else (WebSearchConfig(provider="brave", api_key=brave_api_key) if brave_api_key else WebSearchConfig())
        )
        self.web_proxy = web_proxy
        self.exec_config = exec_config or ExecToolConfig()
        self.knowledge_config = knowledge_config or KnowledgeConfig()
        self._knowledge_scope: KnowledgeScope | None = None
        self.cron_service = cron_service
        self.timezone = timezone
        self.restrict_to_workspace = restrict_to_workspace
        self._unified_session = unified_session
        self._start_time = time.time()
        self._turn_usage_var: ContextVar[dict[str, int] | None] = ContextVar(
            f"mira_turn_usage_{id(self)}", default=None
        )
        self._turn_tokens_var: ContextVar[int | None] = ContextVar(
            f"mira_turn_tokens_{id(self)}", default=None
        )
        self._last_usage_fallback: dict[str, int] = {}
        self._last_loop_tokens_used_fallback: int = 0

        self.context = ContextBuilder(
            workspace,
            project=False,
            mesh_summary_provider=self._mesh_peers_summary,
        )
        self.sessions = session_manager or SessionManager(workspace)
        self._project_sessions: dict[str, SessionManager] = {}
        self._project_contexts: dict[str, ContextBuilder] = {}
        self._project_consolidators: dict[str, Consolidator] = {}
        self.tools = ToolRegistry()
        # Shared registry for `exec(background=true)` jobs (used by both the
        # main loop and spawned/consulted subagents; drained on shutdown).
        self._bg_registry = BackgroundJobRegistry()
        self.subagents = SubagentManager(
            provider=provider,
            workspace=workspace,
            bus=bus,
            model=self.model,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            reasoning_effort=reasoning_effort,
            brave_api_key=brave_api_key,
            web_search_config=self.web_search_config,
            web_proxy=web_proxy,
            exec_config=self.exec_config,
            restrict_to_workspace=restrict_to_workspace,
            provider_factory=provider_factory,
            model_candidates=self.model_candidates,
            role_provider_factory=role_provider_factory,
            max_iterations=self.max_iterations,
            background_registry=self._bg_registry,
        )
        self.subagents.shared_tools = self.tools
        self._session_model_runtimes: dict[str, RoutedProviderManager] = {}
        self._hook = CompositeHook(list(hooks)) if hooks else None

        self._running = False
        self._mcp_servers = mcp_servers or {}
        # (task, release): the task that owns the open MCP connections.
        self._mcp_holder: tuple[asyncio.Task[None], asyncio.Event] | None = None
        self._mcp_connected = False
        self._mcp_connecting = False
        self._consolidating: set[str] = set()  # Session keys with consolidation in progress
        self._consolidation_tasks: set[asyncio.Task] = set()  # Strong refs to in-flight tasks
        self._consolidation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._active_tasks: dict[str, list[asyncio.Task]] = {}  # session_key -> tasks
        self._processing_lock = asyncio.Lock()
        self._active_stream_turns: int = 0
        self._stream_turns_drained = asyncio.Event()
        self._stream_turns_drained.set()
        self._runtime_swap_waiting = asyncio.Event()
        self._runtime_swap_waiting.set()
        # Runtime swap saved while a turn held the lock or streamed; applied once drained.
        self._pending_runtime_swap: Callable[[], Awaitable[None]] | None = None
        self._runtime_swap_task: asyncio.Task[None] | None = None
        self._register_default_tools()
        self._command_router = CommandRouter()
        from mira_engine.command.builtin import register_builtin_commands

        register_builtin_commands(self._command_router)
        self._dream_config: DreamConfig | None = None
        self._rebuild_memory_helpers()

    @property
    def _last_usage(self) -> dict[str, int]:
        var = getattr(self, "_turn_usage_var", None)
        if var is not None:
            val = var.get()
            if val is not None:
                return val
        return getattr(self, "_last_usage_fallback", {})

    @_last_usage.setter
    def _last_usage(self, value: dict[str, int]) -> None:
        var = getattr(self, "_turn_usage_var", None)
        if var is not None:
            var.set(value)
        self._last_usage_fallback = value

    @property
    def _last_loop_tokens_used(self) -> int:
        var = getattr(self, "_turn_tokens_var", None)
        if var is not None:
            val = var.get()
            if val is not None:
                return val
        return getattr(self, "_last_loop_tokens_used_fallback", 0)

    @_last_loop_tokens_used.setter
    def _last_loop_tokens_used(self, value: int) -> None:
        var = getattr(self, "_turn_tokens_var", None)
        if var is not None:
            var.set(value)
        self._last_loop_tokens_used_fallback = value

    def _rebuild_memory_helpers(self) -> None:
        generation_max_tokens = getattr(getattr(self.provider, "generation", None), "max_tokens", None)
        completion_tokens = (
            int(generation_max_tokens)
            if isinstance(generation_max_tokens, int | float)
            else self.max_tokens
        )
        self.consolidator = Consolidator(
            store=MemoryStore(self.workspace, project=False),
            provider=self.provider,
            model=self.model,
            sessions=self.sessions,
            context_window_tokens=self.context_window_tokens,
            build_messages=self.context.build_messages,
            get_tool_definitions=self.tools.get_definitions,
            max_completion_tokens=completion_tokens,
        )
        from mira_engine.config.schema import DreamConfig

        dream_config = self._dream_config or DreamConfig()
        self.dream = Dream(
            store=self.consolidator.store,
            provider=self.provider,
            model=dream_config.model_override or self.model,
            max_batch_size=dream_config.max_batch_size,
            max_iterations=dream_config.max_iterations,
        )
        # Private chats' history goes to MIRA_HOME/private/mind and is folded there.
        self.private_dream = Dream(
            store=PrivateMemoryStore(),
            provider=self.provider,
            model=dream_config.model_override or self.model,
            max_batch_size=dream_config.max_batch_size,
            max_iterations=dream_config.max_iterations,
        )

    async def run_dreams(self) -> bool:
        """The shared Dream, then the private one; True if either did work."""
        did_work = await self.dream.run()
        return await self.private_dream.run() or did_work

    def configure_dream(self, config: DreamConfig) -> None:
        """Apply the configured Dream batch size, tool budget and model override."""
        self._dream_config = config
        self._rebuild_memory_helpers()

    async def reconfigure_runtime(
        self,
        *,
        provider: LLMProvider,
        model: str,
        provider_factory: Callable[[str], LLMProvider] | None,
        model_candidates: list[str] | None = None,
        role_provider_factory: "Callable[[str], tuple[LLMProvider, str, tuple[str, ...]]] | None" = None,
        workspace: Path,
        max_iterations: int,
        max_tokens: int,
        reasoning_effort: str | None,
        restrict_to_workspace: bool,
        brave_api_key: str | None = None,
        web_search_config: WebSearchConfig | None = None,
        web_proxy: str | None = None,
        exec_config: ExecToolConfig | None = None,
        knowledge_config: KnowledgeConfig | None = None,
        timezone: str | None = None,
        channels_config: ChannelsConfig | None = None,
        context_window_tokens: int | None = None,
        temperature: float | None | object = _KEEP,
        auto_max_rounds: int | None = None,
        mcp_servers: dict | None = None,
    ) -> None:
        """Apply UI-saved runtime config to the live agent loop.

        Limits (iterations, tokens, reasoning, temperature, auto rounds) take
        effect at once, even mid-turn: the loop reads them on every LLM call.
        Swapping the provider, workspace, tools and MCP connections waits for
        the running turn, but in the background, so saving settings never
        blocks behind a long turn.
        """
        self._apply_runtime_limits(
            max_iterations=max_iterations,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
            auto_max_rounds=auto_max_rounds,
        )

        async def _swap() -> None:
            await self._swap_runtime(
                provider=provider,
                model=model,
                provider_factory=provider_factory,
                model_candidates=model_candidates,
                role_provider_factory=role_provider_factory,
                workspace=workspace,
                restrict_to_workspace=restrict_to_workspace,
                brave_api_key=brave_api_key,
                web_search_config=web_search_config,
                web_proxy=web_proxy,
                exec_config=exec_config,
                knowledge_config=knowledge_config,
                timezone=timezone,
                channels_config=channels_config,
                context_window_tokens=context_window_tokens,
                mcp_servers=mcp_servers,
            )

        idle = (
            not self._processing_lock.locked()
            and self._active_stream_turns == 0
            and (self._runtime_swap_task is None or self._runtime_swap_task.done())
        )
        if idle:
            # Nothing running: swap now, so errors reach the caller as before.
            self._pending_runtime_swap = None
            self._runtime_swap_waiting.clear()
            try:
                async with self._processing_lock:
                    await self._stream_turns_drained.wait()
                    await _swap()
            finally:
                self._runtime_swap_waiting.set()
            return
        # Newest settings win if several saves arrive during one turn.
        self._pending_runtime_swap = _swap
        if self._runtime_swap_task is None or self._runtime_swap_task.done():
            self._runtime_swap_task = asyncio.create_task(self._apply_pending_runtime_swap())
        logger.info("Runtime limits applied; provider/workspace swap deferred until active turns end")

    def _apply_runtime_limits(
        self,
        *,
        max_iterations: int,
        max_tokens: int,
        reasoning_effort: str | None,
        temperature: float | None | object = _KEEP,
        auto_max_rounds: int | None = None,  # used by ResearchAgentLoop
    ) -> None:
        """Knobs the loop reads on every call, so changing them mid-turn is safe."""
        self.max_iterations = max_iterations
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort
        if temperature is not _KEEP:
            self.temperature = temperature
        subagents = getattr(self, "subagents", None)
        if subagents is not None:
            subagents.temperature = self.temperature
            subagents.max_tokens = self.max_tokens
            subagents.reasoning_effort = self.reasoning_effort
            subagents.max_iterations = self.max_iterations

    async def _apply_pending_runtime_swap(self) -> None:
        self._runtime_swap_waiting.clear()
        try:
            while self._pending_runtime_swap is not None:
                async with self._processing_lock:
                    await self._stream_turns_drained.wait()
                    swap, self._pending_runtime_swap = self._pending_runtime_swap, None
                    if swap is None:
                        continue
                    try:
                        await swap()
                    except Exception:
                        # Deferred: no caller is waiting to receive the error.
                        logger.exception("Failed to apply the deferred runtime config update")
        finally:
            self._runtime_swap_waiting.set()

    async def _swap_runtime(
        self,
        *,
        provider: LLMProvider,
        model: str,
        provider_factory: Callable[[str], LLMProvider] | None,
        model_candidates: list[str] | None,
        role_provider_factory: "Callable[[str], tuple[LLMProvider, str, tuple[str, ...]]] | None",
        workspace: Path,
        restrict_to_workspace: bool,
        brave_api_key: str | None,
        web_search_config: WebSearchConfig | None = None,
        web_proxy: str | None = None,
        exec_config: ExecToolConfig | None,
        knowledge_config: KnowledgeConfig | None,
        timezone: str | None,
        channels_config: ChannelsConfig | None,
        context_window_tokens: int | None,
        mcp_servers: dict | None = None,
    ) -> None:
        """Replace provider, workspace, tools and MCP connections (caller holds the lock)."""
        next_workspace = workspace.expanduser()
        workspace_changed = next_workspace != self.workspace
        old_provider = self.provider

        await self._release_mcp()
        if mcp_servers is not None:
            from mira_engine.agent.tools.mcp import reset_mcp_status

            # The new servers connect lazily on the next turn.
            self._mcp_servers = mcp_servers
            reset_mcp_status()

        self.provider = provider
        self.model = model or provider.get_default_model()
        self.provider_factory = provider_factory
        self.model_candidates = list(model_candidates) if model_candidates else None
        self.role_provider_factory = role_provider_factory
        self.workspace = next_workspace
        from mira_engine.config.schema import WebSearchConfig

        self.brave_api_key = brave_api_key
        if web_search_config is not None:
            self.web_search_config = web_search_config
        elif brave_api_key:
            self.web_search_config = WebSearchConfig(provider="brave", api_key=brave_api_key)
        else:
            self.web_search_config = WebSearchConfig()
        self.web_proxy = web_proxy
        if exec_config is not None:
            self.exec_config = exec_config
        if knowledge_config is not None:
            self.knowledge_config = knowledge_config
        self.timezone = timezone
        self.restrict_to_workspace = restrict_to_workspace
        if channels_config is not None:
            self.channels_config = channels_config
        if context_window_tokens is not None:
            self.context_window_tokens = context_window_tokens

        if workspace_changed:
            self.context = ContextBuilder(
                next_workspace,
                project=False,
                mesh_summary_provider=self._mesh_peers_summary,
            )
            self.sessions = SessionManager(next_workspace)
            self._project_sessions.clear()
            self._project_contexts.clear()

        self._project_consolidators.clear()
        self._session_model_runtimes.clear()

        self.subagents.provider = provider
        self.subagents.model = self.model
        self.subagents.workspace = next_workspace
        self.subagents.brave_api_key = self.brave_api_key
        self.subagents.web_search_config = self.web_search_config
        self.subagents.web_proxy = self.web_proxy
        self.subagents.exec_config = self.exec_config
        self.subagents.restrict_to_workspace = self.restrict_to_workspace
        self.subagents.provider_factory = provider_factory
        self.subagents.model_candidates = self.model_candidates
        self.subagents.role_provider_factory = role_provider_factory
        self.subagents.runner = AgentRunner(provider)
        self.subagents._session_runtimes.clear()

        self.tools = ToolRegistry()
        self._register_default_tools()
        self.subagents.shared_tools = self.tools
        self._rebuild_memory_helpers()

        if old_provider is not None and old_provider is not provider:
            aclose = getattr(old_provider, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception as exc:
                    logger.warning("Failed to close replaced provider {}: {}", type(old_provider).__name__, exc)

        logger.info("Agent runtime reconfigured: model={}, workspace={}", self.model, self.workspace)

    async def _show_vault_matches(self, turn: outbound.TurnScope, matches: dict[str, str]) -> None:
        await self.bus.publish_outbound(OutboundMessage(
            channel="ui", chat_id=turn.chat_id, content="",
            metadata={"_vault_matches": matches, "project_dir": turn.project_dir,
                      "sensitivity": outbound.SENSITIVE},
        ))

    def _register_default_tools(self) -> None:
        """Register the default set of tools."""
        allowed_dir = self.workspace if self.restrict_to_workspace else None
        skill_access_dirs = self._skill_access_dirs_for_workspace(self.workspace)

        supports_vision = self.provider.supports_vision(self.model)
        self.tools.register(ReadFileTool(workspace=self.workspace, allowed_dir=allowed_dir, extra_allowed_dirs=skill_access_dirs, supports_vision=supports_vision))
        self.tools.register(WriteFileTool(workspace=self.workspace, allowed_dir=allowed_dir))
        self.tools.register(EditFileTool(workspace=self.workspace, allowed_dir=allowed_dir))
        self.tools.register(ListDirTool(workspace=self.workspace, allowed_dir=allowed_dir, extra_allowed_dirs=skill_access_dirs))
        self.tools.register(
            GrepTool(
                workspace=self.workspace,
                allowed_dir=allowed_dir,
                extra_allowed_dirs=skill_access_dirs,
            )
        )
        self.tools.register(
            GlobTool(
                workspace=self.workspace,
                allowed_dir=allowed_dir,
                extra_allowed_dirs=skill_access_dirs,
            )
        )
        from mira_engine.agent.tools import mcp_offline

        # Private sessions call bundle MCP servers in the same sandbox as their commands.
        mcp_offline.configure(self.exec_config.sandbox)
        if self.exec_config.enable:
            self.tools.register(ExecTool(
                working_dir=str(self.workspace),
                timeout=self.exec_config.timeout,
                restrict_to_workspace=self.restrict_to_workspace,
                path_append=self.exec_config.path_append,
                sandbox=self.exec_config.sandbox or None,
                sandbox_network=self.exec_config.sandbox_network,
                sandbox_read_only_paths=self.exec_config.sandbox_read_only_paths,
                sandbox_ask_outside=self.exec_config.sandbox_ask_outside,
                sandbox_extra_dirs=skill_access_dirs,
                background_registry=self._bg_registry,
                enable_background=True,
                python_runtime=self.exec_config.python,
            ))
            self.tools.register(BgTool(registry=self._bg_registry))
        self.tools.register(WebSearchTool(config=self.web_search_config, proxy=self.web_proxy))
        self.tools.register(WebFetchTool(proxy=self.web_proxy))
        self.tools.register(SkillTool(workspace=self.workspace))
        self.tools.register(HubSearchTool(proxy=self.web_proxy))
        self.tools.register(HubInstallTool(workspace=self.workspace, proxy=self.web_proxy))
        self.tools.register(PubMedSearchTool(proxy=self.web_proxy))
        self.tools.register(LiteratureSearchTool(self.tools, proxy=self.web_proxy))
        self._knowledge_scope = KnowledgeScope() if self.knowledge_config.enabled else None
        if self._knowledge_scope is not None:
            self.tools.register(KnowledgeSearchTool(self._knowledge_scope))
            self.tools.register(KnowledgeReadTool(self._knowledge_scope))
        self.tools.register(VaultTool(self._show_vault_matches))
        self.tools.register(MessageTool(send_callback=self.bus.publish_outbound))
        self.tools.register(SetPlanTool())
        self.tools.register(AskUserTool(send_callback=self.bus.publish_outbound))
        self.tools.register(PresentMcpFormTool(self.tools, send_callback=self.bus.publish_outbound))
        self.tools.register(WorkflowInteractionTool())
        self.tools.register(InitiationResearchResultTool())
        self.tools.register(WorkflowArtifactTool())
        self.tools.register(WorkflowCompletionTool())
        self.tools.register(WorkflowExperimentTool())
        self.tools.register(SpawnTool(manager=self.subagents))
        self.tools.register(WaitSubagentsTool(manager=self.subagents))
        self.tools.register(ConsultRoleTool(manager=self.subagents))
        if self.cron_service:
            cron_tool = CronTool(self.cron_service)
            setattr(cron_tool, "_default_timezone", self.timezone)
            self.tools.register(cron_tool)
        if self.mesh_runtime is not None:
            from mira_engine.agent.tools.mesh import (
                MeshCallTool,
                MeshPeersTool,
                MeshTransferTool,
            )

            self.tools.register(MeshPeersTool(self.mesh_runtime))
            self.tools.register(MeshCallTool(self.mesh_runtime))
            max_transfer_mb = getattr(
                getattr(getattr(self.mesh_runtime, "_config", None), "mesh", None),
                "max_transfer_mb",
                20,
            )
            self.tools.register(
                MeshTransferTool(
                    self.mesh_runtime,
                    workspace=self.workspace,
                    allowed_dir=allowed_dir,
                    max_transfer_mb=int(max_transfer_mb),
                )
            )

    def _mesh_peers_summary(self) -> str:
        mesh_runtime = getattr(self, "mesh_runtime", None)
        if mesh_runtime is None or not mesh_runtime.active:
            return ""
        return mesh_runtime.prompt_peers_summary()

    def _skill_access_dirs_for_workspace(self, workspace: Path) -> list[Path]:
        if not (self.restrict_to_workspace or self.exec_config.sandbox):
            return []
        from mira_engine.agent.skills import skill_access_dirs
        from mira_engine.config.paths import get_mind_dir

        # The host-side file tools may read the mind (history grep, MEMORY.md) but
        # refuse writes; the sandbox drops it (see sandbox.private_dirs).
        return [*skill_access_dirs(workspace), get_mind_dir().resolve()]

        from mira_engine.agent.skills import SkillsLoader

        def _add_skill_dir(path: Path) -> None:
            try:
                resolved = path.resolve()
            except Exception:
                return
            if resolved != workspace and resolved not in skill_access_dirs:
                skill_access_dirs.append(resolved)

        skills_loader = SkillsLoader(workspace)
        for root in skills_loader.workspace_skills_roots:
            _add_skill_dir(root)
        if skills_loader.builtin_skills:
            _add_skill_dir(skills_loader.builtin_skills)
        for skill in skills_loader.list_skills(filter_unavailable=False):
            skill_path = Path(skill["path"])
            _add_skill_dir(skill_path.parent)
            parent = skill_path.parent.parent
            if parent != skill_path.parent:
                _add_skill_dir(parent)
        return skill_access_dirs

    async def _connect_mcp(self) -> None:
        """Connect the configured MCP servers; called before each turn, a no-op once connected."""
        if self._mcp_connected or self._mcp_connecting or not self._mcp_servers:
            return
        self._mcp_connecting = True
        from mira_engine.agent.tools.mcp import connect_mcp_servers

        await self._release_mcp(keep_connecting=True)
        servers, tools = self._mcp_servers, self.tools
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        release = asyncio.Event()

        async def hold() -> None:
            # MCP transports run anyio task groups, which must be closed by the
            # task that opened them: one task owns the connections until released.
            try:
                async with AsyncExitStack() as stack:
                    try:
                        from mira_engine.cli import desktop_session

                        if desktop_session.active():
                            from mira_engine.mcp_hub.lazy import cached

                            async def discover(name, cfg):
                                async with AsyncExitStack() as own:
                                    try:
                                        async with asyncio.timeout(120):
                                            await connect_mcp_servers(
                                                {name: cfg}, tools, own, send_callback=self.bus.publish_outbound,
                                            )
                                    except TimeoutError:
                                        logger.warning("MCP discovery timed out for {}", name)
                                        return
                                    await release.wait()

                            pending = []
                            for name, cfg in servers.items():
                                session = await asyncio.to_thread(cached, name, cfg) if cfg.enabled and cfg.bundle else None
                                if session is None and cfg.enabled:
                                    pending.append((name, cfg))
                                else:
                                    await connect_mcp_servers(
                                        {name: cfg}, tools, stack, send_callback=self.bus.publish_outbound,
                                        deferred=session,
                                    )
                            workers = [asyncio.create_task(discover(*item)) for item in pending]

                            async def close_workers():
                                for worker in workers:
                                    worker.cancel()
                                await asyncio.gather(*workers, return_exceptions=True)

                            stack.push_async_callback(close_workers)
                        else:
                            await connect_mcp_servers(servers, tools, stack, send_callback=self.bus.publish_outbound)
                    except Exception as exc:
                        ready.set_exception(exc)
                        return
                    ready.set_result(None)
                    await release.wait()
            except (RuntimeError, BaseExceptionGroup):
                pass  # MCP SDK cancel scope cleanup is noisy but harmless
            finally:
                if not ready.done():
                    ready.cancel()

        self._mcp_holder = (asyncio.create_task(hold(), name="mcp-connections"), release)
        try:
            await asyncio.shield(ready)
            self._mcp_connected = True
        except asyncio.CancelledError:
            if not ready.cancelled():
                raise  # this turn was stopped; the next one retries
        except Exception as e:
            logger.error("Failed to connect MCP servers (will retry next message): {}", e)
        finally:
            self._mcp_connecting = False

    async def _release_mcp(self, *, keep_connecting: bool = False) -> None:
        """Close the open MCP connections; the next turn reconnects."""
        holder, self._mcp_holder = self._mcp_holder, None
        self._mcp_connected = False
        if not keep_connecting:
            self._mcp_connecting = False
        from mira_engine.agent.tools import mcp_offline

        await mcp_offline.pool.close_all()
        if holder is None:
            return
        task, release = holder
        release.set()
        _done, pending = await asyncio.wait({task}, timeout=10)
        for stuck in pending:
            stuck.cancel()

    @staticmethod
    def _project_ref_from_metadata(metadata: dict[str, Any] | None) -> ProjectRef | None:
        meta = metadata or {}
        raw_project_dir = meta.get("project_dir")
        if not isinstance(raw_project_dir, str) or not raw_project_dir.strip():
            return None
        try:
            project_dir = Path(raw_project_dir).expanduser().resolve(strict=False)
        except OSError:
            return None
        raw_project_id = meta.get("project_id")
        project_id = raw_project_id.strip() if isinstance(raw_project_id, str) and raw_project_id.strip() else project_dir.name
        return ProjectRef(project_id=project_id, project_dir=project_dir, metadata=meta)

    @staticmethod
    def _chat_dir_from_metadata(metadata: dict[str, Any] | None) -> Path | None:
        """The Quick Chat working directory the UI channel created for this turn."""
        raw_chat_dir = (metadata or {}).get("chat_dir")
        if not isinstance(raw_chat_dir, str) or not raw_chat_dir.strip():
            return None
        chat_dir = Path(raw_chat_dir).expanduser()
        return chat_dir if chat_dir.is_dir() else None

    @staticmethod
    def _project_scope_key(project_ref: ProjectRef) -> str:
        return outbound.project_scope_key(project_ref.project_dir)

    @classmethod
    def _scoped_session_key(cls, project_ref: ProjectRef | None, session_key: str) -> str:
        if project_ref is None:
            return session_key
        return f"project:{cls._project_scope_key(project_ref)}:{session_key}"

    def _get_project_sessions(self, project_ref: ProjectRef | str) -> SessionManager:
        """Return a per-project SessionManager, creating one if needed."""

        if isinstance(project_ref, ProjectRef):
            cache_key = self._project_scope_key(project_ref)
            project_dir = project_ref.project_dir
        else:
            project_dir = Path(project_ref)
            cache_key = str(project_dir.expanduser().resolve(strict=False))
        manager = self._project_sessions.get(cache_key)
        if manager is None or manager.workspace.resolve(strict=False) != project_dir.resolve(strict=False):
            manager = SessionManager(project_dir)
            self._project_sessions[cache_key] = manager
        return manager

    def _get_project_context(self, project_ref: ProjectRef | None) -> ContextBuilder:
        if project_ref is None:
            return self.context
        cache_key = self._project_scope_key(project_ref)
        ctx = self._project_contexts.get(cache_key)
        if ctx is None or ctx.workspace.resolve(strict=False) != project_ref.project_dir.resolve(strict=False):
            ctx = ContextBuilder(
                project_ref.project_dir,
                project=True,
                mesh_summary_provider=self._mesh_peers_summary,
            )
            self._project_contexts[cache_key] = ctx
        return ctx

    def _get_project_consolidator(
        self,
        project_ref: ProjectRef | None,
        sessions_mgr: SessionManager,
        ctx: ContextBuilder,
    ) -> Consolidator:
        if project_ref is None:
            return self.consolidator
        cache_key = self._project_scope_key(project_ref)
        consolidator = self._project_consolidators.get(cache_key)
        if consolidator is None or getattr(consolidator.store, "workspace", None) != project_ref.project_dir:
            generation_max_tokens = getattr(getattr(self.provider, "generation", None), "max_tokens", None)
            completion_tokens = (
                int(generation_max_tokens)
                if isinstance(generation_max_tokens, int | float)
                else self.max_tokens
            )
            consolidator = Consolidator(
                store=MemoryStore(project_ref.project_dir, project=True),
                provider=self.provider,
                model=self.model,
                sessions=sessions_mgr,
                context_window_tokens=self.context_window_tokens,
                build_messages=ctx.build_messages,
                get_tool_definitions=self.tools.get_definitions,
                max_completion_tokens=completion_tokens,
            )
            self._project_consolidators[cache_key] = consolidator
        return consolidator

    # Tools that fail outside a ModuleRun / legacy plan event. Hiding them keeps
    # their schemas (~2.5K tokens) off every ordinary chat request.
    _MODULE_RUN_ONLY_TOOLS = frozenset({
        "request_workflow_interaction",
        "record_initiation_research_result",
        "literature_search",
        "publish_workflow_artifact",
        "record_workflow_experiment",
        "complete_workflow_run",
    })
    _PLAN_EVENT_ONLY_TOOLS = frozenset({"set_plan"})

    async def _turn_profile(
        self, selected: str, msg: InboundMessage, session: Session,
        sessions_mgr: SessionManager, key: str,
    ) -> str:
        from mira_engine.agent.auto_profile import resolve_session_profile

        if selected != "auto":
            return selected
        if msg.metadata.get("_plan_event") or msg.metadata.get("workflow_run_id"):
            # Synthetic plan events must never change the conversation's choice.
            effective = "research"
        elif msg.metadata.get("agent_profile") == "auto" or "auto_profile" in session.metadata:
            previous = session.metadata.get("auto_profile")
            if previous is None and not session.messages and msg.content.strip():
                await report_activity("selecting")
            effective = await resolve_session_profile(session, msg.content, self._get_model_runtime(key))
            if previous != session.metadata.get("auto_profile"):
                # Persist before task execution so a stopped turn won't classify again.
                sessions_mgr.save(session)
        else:
            # Programmatic callers without a selector do not request a model call.
            effective = "normal"
        if msg.channel == "ui":
            msg.metadata["effective_agent_profile"] = effective
            if writer := current_writer.get():
                writer.effective_profile = effective
        return effective

    def _scope_turn_tools(self, meta: dict[str, Any], *, profile: str | None = None) -> None:
        """Hide tools this turn cannot use; a ModuleRun scopes its own tools."""
        if meta.get("workflow_run_id"):
            hidden: set[str] = set()
        else:
            hidden = set(self._MODULE_RUN_ONLY_TOOLS)
            if not meta.get("_plan_event"):
                hidden |= self._PLAN_EVENT_ONLY_TOOLS
        mesh_runtime = getattr(self, "mesh_runtime", None)
        if mesh_runtime is None or not mesh_runtime.active:
            from mira_engine.agent.tools.mesh import MESH_TOOL_NAMES

            hidden |= MESH_TOOL_NAMES
        effective_profile = (profile if profile is not None else meta.get("agent_profile")) or ""
        team = effective_profile == "team"
        if not team and (effective_profile or meta.get("loop_mode")):
            # Ordinary spawn remains available, but a non-Team profile cannot
            # select a role through the synchronous delegation path either.
            hidden.add("consult")
        self.tools.hide_for_turn(hidden)
        spawn_tool = self.tools.get("spawn")
        if spawn_tool is not None and hasattr(spawn_tool, "set_team_mode"):
            spawn_tool.set_team_mode(team)

    def _set_tool_context(
        self,
        channel: str,
        chat_id: str,
        message_id: str | None = None,
        project_ref: ProjectRef | None = None,
        session_key: str | None = None,
        workflow_run_id: str | None = None,
        chat_dir: Path | None = None,
    ) -> None:
        """Update context for all tools that need routing info."""
        from mira_engine.agent.interactions import interaction_workflow_run
        from mira_engine.agent.tools.mcp import set_mcp_turn_context

        interaction_workflow_run.set(workflow_run_id)

        set_mcp_turn_context(channel, chat_id)
        if project_ref is not None:
            allowed_dir = project_ref.project_dir if self.restrict_to_workspace else None
            extra_allowed_dirs = self._skill_access_dirs_for_workspace(project_ref.project_dir)
            for tool in getattr(self.tools, "_tools", {}).values():
                if hasattr(tool, "set_runtime_context"):
                    tool.set_runtime_context(
                        workspace=project_ref.project_dir,
                        allowed_dir=allowed_dir,
                        extra_allowed_dirs=extra_allowed_dirs,
                    )
                if hasattr(tool, "set_project_context"):
                    tool.set_project_context(project_ref.project_id, str(project_ref.project_dir))
                if hasattr(tool, "set_workflow_run_context"):
                    tool.set_workflow_run_context(workflow_run_id)
        else:
            for tool in getattr(self.tools, "_tools", {}).values():
                if hasattr(tool, "clear_runtime_context"):
                    tool.clear_runtime_context()
                if hasattr(tool, "clear_project_context"):
                    tool.clear_project_context()
                # A chat is a working directory, not a project. Bind this before
                # the profile selects which delegation tools are visible.
                if chat_dir is not None and hasattr(tool, "set_default_cwd"):
                    tool.set_default_cwd(chat_dir)

        for name in (
            "message",
            "spawn",
            "wait_subagents",
            "cron",
            "ask_user",
            "present_mcp_form",
        ):
            if tool := self.tools.get(name):
                if hasattr(tool, "set_context"):
                    tool.set_context(channel, chat_id, *([message_id] if name == "message" else []))
                if session_key and hasattr(tool, "set_session_key"):
                    tool.set_session_key(session_key)

        if session_key and (exec_tool := self.tools.get("exec")):
            if hasattr(exec_tool, "set_session_context"):
                exec_tool.set_session_context(session_key, message_id)

    def _enter_turn_scope(
        self,
        *,
        session: Session,
        sessions_mgr: SessionManager,
        project_ref: ProjectRef | None,
        channel: str,
        chat_id: str,
        key: str,
        raw_key: str,
        meta: dict[str, Any],
        system: bool = False,
        chat_dir: Path | None = None,
    ) -> outbound.TurnScope:
        """Set who this turn belongs to for the outbound gate (security/outbound.py).

        A session that was ever private stays private: the engine's own record
        (MIRA_HOME/private, which agents cannot write) wins over a client that
        forgets to send the flag and over edits to the session or project files.
        """
        project_dir = project_ref.project_dir if project_ref is not None else None
        flagged = outbound.normalize_sensitivity(meta.get("sensitivity")) == outbound.SENSITIVE
        sensitive = (
            flagged
            or outbound.is_marked(session_key=key, project_dir=project_dir)
            or session.metadata.get("sensitivity") == outbound.SENSITIVE
            or (project_ref is not None and self._project_is_sensitive(project_ref))
        )
        # Nobody can confirm in scheduled runs, heartbeats or a background
        # subagent's report-back turn.
        attended = not (
            system
            or meta.get("_unattended")
            or raw_key.startswith("cron:")
            or raw_key == "heartbeat"
        )
        scope = outbound.TurnScope(
            session_key=key,
            channel=channel,
            chat_id=chat_id,
            sensitivity=outbound.SENSITIVE if sensitive else "normal",
            attended=attended,
            write_root=str(project_dir or chat_dir or (self.workspace if channel != "ui" else "")),
            project_dir=str(project_dir) if project_dir else "",
        )
        if sensitive:
            scope = replace(scope, write_root=outbound.private_write_root(scope))
            # Other chats and workflows share the project's files and history.
            outbound.mark_private(session_key=key, project_dir=project_dir)
            if session.metadata.get("sensitivity") != outbound.SENSITIVE:
                session.metadata["sensitivity"] = outbound.SENSITIVE
                sessions_mgr.save(session)
        if writer := current_writer.get():
            writer.sensitive = scope.sensitive
        outbound.set_turn(scope)
        return scope

    @staticmethod
    def _project_is_sensitive(project_ref: ProjectRef) -> bool:
        path = project_ref.project_dir / PROJECT_META_DIRNAME / PROJECT_META_FILENAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and data.get("sensitivity") == outbound.SENSITIVE

    @staticmethod
    def _strip_think(text: str | None) -> str | None:
        """Remove <think>…</think> blocks and normalize native citation markup."""
        if not text:
            return None
        # Called once per streamed token on the accumulated text; the regex
        # passes only run when their markers are actually present.
        cleaned = text
        if "<think>" in cleaned:
            cleaned = re.sub(r"<think>[\s\S]*?</think>", "", cleaned)
            cleaned = re.sub(r"<think>[\s\S]*$", "", cleaned)
        if "\ue200" in cleaned or "\ue201" in cleaned or "\ue202" in cleaned:
            cleaned = normalize_citations(cleaned)
        return cleaned.strip() or None

    @staticmethod
    async def _emit_activity_ping(on_progress: Callable[..., Awaitable[None]]) -> None:
        """Tell UI clients the engine is active without exposing tool details."""
        try:
            params = inspect.signature(on_progress).parameters
        except (TypeError, ValueError):
            params = {}
        supports_activity_ping = "activity_ping" in params or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
        if supports_activity_ping:
            await on_progress("Mira is working...", activity_ping=True)

    @classmethod
    async def _activity_ping_loop(
        cls,
        on_progress: Callable[..., Awaitable[None]],
        *,
        interval_seconds: float = 10.0,
    ) -> None:
        """Keep long-running tool calls visibly alive in UI clients."""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await cls._emit_activity_ping(on_progress)
            except Exception as exc:
                logger.debug("Activity ping failed; stopping heartbeat: {}", exc)
                return

    @staticmethod
    def _tool_hint(tool_calls: list) -> str:
        """Format tool calls as concise hint, e.g. 'web_search("query")'."""
        def _fmt(tc):
            args = (tc.arguments[0] if isinstance(tc.arguments, list) else tc.arguments) or {}
            if not isinstance(args, dict):
                return tc.name
            if tc.name == "read_file":
                path = args.get("path")
                if isinstance(path, str) and path:
                    return f"read {path}"
            if tc.name == "spawn":
                label = args.get("label") or args.get("task")
                role = args.get("role")
                if isinstance(label, str) and label.strip():
                    short = f"{label[:40]}…" if len(label) > 40 else label
                    if isinstance(role, str) and role.strip():
                        return f'spawn("{short}", role="{role.strip()}")'
                    return f'spawn("{short}")'
            val = next(iter(args.values()), None)
            if not isinstance(val, str):
                return tc.name
            return f'{tc.name}("{val[:40]}…")' if len(val) > 40 else f'{tc.name}("{val}")'
        return ", ".join(_fmt(tc) for tc in tool_calls)

    @staticmethod
    def _extract_read_file_path(arguments: object) -> str | None:
        """Extract read_file path argument from model tool-call payload."""
        payload = arguments[0] if isinstance(arguments, list) and arguments else arguments
        if not isinstance(payload, dict):
            return None
        value = payload.get("path")
        return value if isinstance(value, str) else None

    @staticmethod
    def _extract_skill_name_from_path(path: str) -> str | None:
        """Return skill name when path targets a skills/**/SKILL.md file."""
        normalized = path.strip().replace("\\", "/")
        if not normalized.lower().endswith("/skill.md"):
            return None

        parts = [part for part in normalized.split("/") if part]
        if len(parts) < 2 or parts[-1].lower() != "skill.md":
            return None
        return parts[-2]

    @classmethod
    def _build_skill_invoked_event(
        cls,
        *,
        tool_name: str,
        arguments: object,
    ) -> dict[str, Any] | None:
        """Build audit payload when agent loads a skill (skill tool or SKILL.md read)."""
        if tool_name == SKILL_TOOL_NAME:
            skill_name = arguments.get("skill") if isinstance(arguments, dict) else None
            if not isinstance(skill_name, str) or not skill_name.strip():
                return None
            return {"tool": tool_name, "skill_name": skill_name.strip().lstrip("/")}
        if tool_name != "read_file":
            return None
        path = cls._extract_read_file_path(arguments)
        if not path:
            return None
        skill_name = cls._extract_skill_name_from_path(path)
        if not skill_name:
            return None
        return {
            "tool": tool_name,
            "skill_name": skill_name,
            "path": path,
        }

    @staticmethod
    async def _audit_turn_skills(audit_cb, turn_skills, loaded_skills: list[str]) -> None:
        """Audit skills in context at turn start: always-on/re-attached ones and UI selections."""
        for name in loaded_skills:
            await audit_cb(skill_loaded(name, "always", tool="system_prompt"))
        for name in turn_skills.restored:
            await audit_cb(skill_loaded(name, "recent", tool=SKILL_TOOL_NAME))
        for name in turn_skills.injected:
            await audit_cb(skill_loaded(name, "manual", tool=SKILL_TOOL_NAME))
        for name in turn_skills.selected:
            await audit_cb({"tool": SKILL_TOOL_NAME, "skill_name": name, "selected": True})

    def _compose_extra_system(
        self,
        ui_system_instructions: object,
        guard_notice: object,
    ) -> str | None:
        """Merge optional UI instructions, guardrail notices, and a venv
        usage hint when ``tools.exec.python.manager`` is active."""
        base = (
            ui_system_instructions.strip()
            if isinstance(ui_system_instructions, str) and ui_system_instructions.strip()
            else ""
        )
        notice = (
            guard_notice.strip()
            if isinstance(guard_notice, str) and guard_notice.strip()
            else ""
        )
        python_hint = build_python_runtime_hint(
            getattr(getattr(self, "exec_config", None), "python", None)
        ) or ""
        sections = [chunk for chunk in (python_hint, base, notice) if chunk]
        return "\n\n".join(sections) if sections else None

    def _with_knowledge(
        self,
        extra_system: str | None,
        meta: dict[str, Any],
        project_ref: ProjectRef | None,
    ) -> str | None:
        """Scope the kb tools to this turn's knowledge bases and describe them."""
        scope = self._knowledge_scope
        if scope is None:
            return extra_system
        section = scope.begin_turn(meta, project_ref.project_dir if project_ref else None)
        return "\n\n".join(part for part in (extra_system, section) if part) or None

    def _get_model_runtime(self, session_key: str, *, role: str | None = None) -> RoutedProviderManager:
        """Return the session-local model runtime, creating it on demand."""
        if role and self.role_provider_factory is not None:
            # Keep role routes separate: switching profile must not reuse the
            # default route, nor change another concurrent project's provider.
            session_key = f"{session_key}:role:{role}"
        runtime = self._session_model_runtimes.get(session_key)
        if runtime is None:
            provider, model, candidates = self.provider, self.model, tuple(self.model_candidates or [self.model])
            provider_factory = self.provider_factory
            if role and self.role_provider_factory is not None:
                provider, model, candidates = self.role_provider_factory(role)
                # Role candidates belong to the role's explicit provider, not
                # the possibly different globally forced provider.
                provider_factory = None
            runtime = RoutedProviderManager(
                default_provider=provider,
                default_model=model,
                provider_factory=provider_factory,
                default_candidates=candidates,
            )
            self._session_model_runtimes[session_key] = runtime
        return runtime

    _MID_TURN_TOOL_COMPACT_TRIGGER = 10
    _MID_TURN_KEEP_RECENT_TOOLS = 6
    _MID_TURN_STALE_TOOL_MAX_CHARS = 1_500
    _MID_TURN_STALE_TOOL_HEAD = 700
    _MID_TURN_STALE_TOOL_TAIL = 500

    @classmethod
    def _compact_stale_tool_results(cls, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Compact oversized tool results from earlier steps of a long turn.

        Prevents single-turn coordinator context from ballooning to hundreds of
        kilobytes across multi-stage workflows, while keeping the most recent
        tool outputs and loaded ``skill`` instructions completely intact.
        """
        tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        if len(tool_indices) <= cls._MID_TURN_TOOL_COMPACT_TRIGGER:
            return messages
        keep_recent = set(tool_indices[-cls._MID_TURN_KEEP_RECENT_TOOLS:])
        compacted: list[dict[str, Any]] | None = None
        for idx in tool_indices:
            if idx in keep_recent:
                continue
            msg = messages[idx]
            if msg.get("name") == SKILL_TOOL_NAME:
                continue
            content = msg.get("content")
            if not isinstance(content, str) or len(content) <= cls._MID_TURN_STALE_TOOL_MAX_CHARS:
                continue
            if compacted is None:
                compacted = list(messages)
            if msg.get("name") == "wait_subagents":
                summary = compact_wait_for_history(content, cls._MID_TURN_STALE_TOOL_MAX_CHARS)
                if summary is not None:
                    compacted[idx] = {**msg, "content": summary}
                    continue
            omitted = len(content) - (cls._MID_TURN_STALE_TOOL_HEAD + cls._MID_TURN_STALE_TOOL_TAIL)
            new_content = (
                content[: cls._MID_TURN_STALE_TOOL_HEAD]
                + f"\n\n[... compacted {omitted} chars from earlier step in this turn ...]\n\n"
                + content[-cls._MID_TURN_STALE_TOOL_TAIL :]
            )
            compacted[idx] = {**msg, "content": new_content}
        return compacted if compacted is not None else messages

    async def _run_agent_loop(
        self,
        initial_messages: list[dict],
        model_runtime: RoutedProviderManager | None = None,
        on_progress: Callable[..., Awaitable[None]] | None = None,
        on_stream: Callable[[str], Awaitable[None]] | None = None,
        on_stream_end: Callable[..., Awaitable[None]] | None = None,
        audit_hook: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        completion_guard: Callable[[str | None], Awaitable[str | None]] | None = None,
        turn_stop_guard: Callable[[], Awaitable[str | None]] | None = None,
    ) -> tuple[str | None, list[str], list[dict]]:
        """Run the agent iteration loop. Returns (final_content, tools_used, messages)."""
        messages = initial_messages
        iteration = 0
        final_content = None
        tools_used: list[str] = []
        active_provider: LLMProvider | None = None
        active_route = None
        selected_model = None
        loop_tokens_used = 0
        hook = getattr(self, "_hook", None)
        workflow = current_workflow.get()
        writer = current_writer.get()
        workspace = workflow.workspace if workflow else getattr(self, "workspace", None)
        guards = GuardEngine(self.tools, workspace=workspace, limit=self.max_iterations)
        _final_content_streamed.set(False)
        set_turn_stop_reason(TURN_COMPLETED)
        _turn_error_code.set(None)

        def _make_stream_callbacks():
            stripper = _IncrementalThinkStripper()

            async def _stream_delta(delta: str) -> None:
                out = stripper.feed(delta)
                if out and on_stream and not defer_stream:
                    await on_stream(out)
                elif delta:
                    # Count withheld fragments, never forward their text.
                    await report_activity("receiving")

            async def _stream_reset() -> None:
                # A provider retry/fallback restarts generation; drop
                # the partial text so it is not duplicated.
                stripper.reset()
                if on_stream_end and not defer_stream:
                    try:
                        await on_stream_end(resuming=False, reset=True)
                    except TypeError:
                        pass

            return stripper, _stream_delta, _stream_reset

        while iteration < self.max_iterations:
            if writer:
                writer.step, writer.tool = iteration + 1, None
                writer.accepting = iteration + 1 < self.max_iterations
                if writer.instructions:
                    guards.progress.reset_exploration()
                writer.inject(messages)
            if turn_stop_guard is not None:
                stop_message = await turn_stop_guard()
                if stop_message is not None:
                    final_content = stop_message
                    messages = self.context.add_assistant_message(messages, stop_message)
                    set_turn_stop_reason(TURN_WAITING_INPUT)
                    break
            hook_ctx = AgentHookContext(iteration=iteration, messages=messages)
            if hook:
                await hook.before_iteration(hook_ctx)
            iteration += 1
            iteration_streamed = False

            use_routed_runtime = model_runtime is not None and (
                self.provider_factory is not None or self.role_provider_factory is not None
            )
            request_messages = self._compact_stale_tool_results(messages)
            # Workflow text is provisional until its gate accepts it. Keep the
            # transport streaming, but never publish a failed completion claim.
            defer_stream = bool(workflow and workflow.active)
            if workflow and workflow.active:
                # Keep the dynamic status off the saved history and stable system prefix.
                stage = workflow.active.status_snapshot().current_stage_id
                guards.transition(stage)
                if writer:
                    writer.stage = stage
                directive = workflow.active.build_iteration_directive()
                if directive:
                    request_messages = [*request_messages, {"role": "user", "content": directive}]
            request_messages = guards.request(request_messages, step=iteration, limit=self.max_iterations)
            if use_routed_runtime and active_route is None:
                assert model_runtime is not None
                active_provider, active_route = await model_runtime.resolve(request_messages, iteration)
            if not use_routed_runtime:
                selected_model = selected_model or self.model
            recovery = writer.recovery if writer else None
            if recovery and recovery.owner is not asyncio.current_task():
                recovery = None
            request = dict(
                messages=request_messages, tools=self.tools.get_definitions(),
                temperature=self.temperature, max_tokens=self.max_tokens,
                reasoning_effort=self.reasoning_effort,
            )
            # Only retry this generation. The iteration, guards, tool results and
            # workflow state all stay in the current coroutine while paused.
            while True:
                await report_activity("model")
                stream = on_stream is not None and (
                    use_routed_runtime or hasattr(self.provider, "chat_stream_with_retry")
                )
                if stream:
                    stripper, _stream_delta, _stream_reset = _make_stream_callbacks()
                    request.update(on_content_delta=_stream_delta, on_stream_reset=_stream_reset)
                token = current_recovery.set(recovery)
                try:
                    if use_routed_runtime:
                        assert model_runtime is not None and active_route is not None
                        generate = model_runtime.chat_stream_with_retry if stream else model_runtime.chat
                        response, active_route = await generate(active_route, **request)
                    else:
                        generate = self.provider.chat_stream_with_retry if stream else self.provider.chat_with_retry
                        response = await generate(model=selected_model, **request)
                finally:
                    current_recovery.reset(token)
                if response.finish_reason != "error":
                    break
                response.tool_calls = []
                if stream:
                    # Never replace the error with text from the final failed attempt.
                    _, partial = stripper.finalize()
                    if partial:
                        await _stream_reset()
                if not recovery or not LLMProvider._is_transient_response(response):
                    break
                if use_routed_runtime:
                    active_provider = model_runtime.provider_for_model(active_route.model)
                provider = active_provider or self.provider
                failed_model = active_route.model if active_route else selected_model
                candidates = active_route.candidates if active_route else ()
                options = list(dict.fromkeys(
                    m for m in (*candidates, *provider.recovery_models) if m and m != failed_model
                ))
                choice = await recovery.wait(model=failed_model, models=options)
                if choice:
                    # Pin the override to this loop. Saved alternatives use the
                    # current provider; explicit route candidates keep their own.
                    if use_routed_runtime:
                        if choice in candidates:
                            active_provider = model_runtime.provider_for_model(choice)
                        model_runtime = RoutedProviderManager(active_provider, choice)
                        active_route = replace(active_route, model=choice, candidates=(choice,))
                    selected_model = choice
            if stream:
                trailing, clean_streamed = stripper.finalize()
                if trailing and on_stream and not defer_stream:
                    await on_stream(trailing)
                iteration_streamed = bool(clean_streamed)
                if response.content and clean_streamed and response.finish_reason != "error":
                    response.content = clean_streamed
                if on_stream_end and not defer_stream and not (writer and writer.instructions):
                    await on_stream_end(resuming=False)
            await record_token_usage(response.usage, getattr(active_route, "model", None) or selected_model)
            guards.progress.usage(response.usage or {})
            if isinstance(response.usage, dict):
                self._last_usage = {
                    "prompt_tokens": int(response.usage.get("prompt_tokens", 0) or 0),
                    "completion_tokens": int(response.usage.get("completion_tokens", 0) or 0),
                    "cached_tokens": int(response.usage.get("cached_tokens", 0) or 0),
                }
                usage_total = response.usage.get("total_tokens")
                if isinstance(usage_total, int) and usage_total > 0:
                    loop_tokens_used += usage_total
            hook_ctx.response = response
            hook_ctx.usage = dict(response.usage or {})
            hook_ctx.tool_calls = list(response.tool_calls or [])

            if writer and writer.instructions and iteration < self.max_iterations:
                # The model answered an obsolete request. No tool call from this
                # response has been admitted yet, so discard the whole batch.
                if on_stream_end and not defer_stream and iteration_streamed:
                    await _stream_reset()
                continue

            if response.has_tool_calls:
                if on_progress:
                    await self._emit_activity_ping(on_progress)
                    thought = self._strip_think(response.content)
                    if thought:
                        await on_progress(thought)
                    await on_progress(self._tool_hint(response.tool_calls), tool_hint=True)

                tool_call_dicts = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False)
                        }
                    }
                    for tc in response.tool_calls
                ]
                messages = self.context.add_assistant_message(
                    messages, response.content, tool_call_dicts,
                    reasoning_content=response.reasoning_content,
                    thinking_blocks=response.thinking_blocks,
                )
                if hook:
                    await hook.before_execute_tools(hook_ctx)

                interactive_used: str | None = None
                for tool_call in response.tool_calls:
                    tools_used.append(tool_call.name)
                    logger.info("Tool call: {} (arguments omitted)", tool_call.name)
                    blocked = (
                        "Error: Skipped because the user supplied a new instruction."
                        if writer and writer.instructions else await guards.before_tool(tool_call)
                    )
                    if blocked is not None:
                        emit_event("tool.blocked", tool=tool_call.name, reason="execution_guard")
                        messages = self.context.add_tool_result(messages, tool_call.id, tool_call.name, blocked)
                        hook_ctx.tool_results.append(blocked)
                        hook_ctx.tool_events.append({"name": tool_call.name, "status": "blocked", "detail": blocked})
                        continue
                    if tool_call.name in _INTERACTIVE_TOOL_NAMES and interactive_used is not None:
                        result = (
                            f"Error: '{tool_call.name}' was not executed because "
                            f"'{interactive_used}' already ran in this batch. Only one "
                            "interactive tool call is allowed per assistant turn. Wait for "
                            "the user's answer, then ask the next question in a new turn."
                        )
                        logger.warning(
                            "Blocked second interactive tool call in one batch: {}",
                            tool_call.name,
                        )
                        emit_event(
                            "tool.blocked",
                            tool=tool_call.name,
                            reason="interactive_batch",
                        )
                        messages = self.context.add_tool_result(
                            messages, tool_call.id, tool_call.name, result
                        )
                        hook_ctx.tool_results.append(result)
                        hook_ctx.tool_events.append(
                            {"name": tool_call.name, "status": "blocked", "detail": result}
                        )
                        continue
                    tool_started = time.monotonic()
                    if writer:
                        writer.tool = tool_call.name
                    await report_activity("tool")
                    emit_event("tool.started", tool=tool_call.name)
                    if audit_hook:
                        skill_event = self._build_skill_invoked_event(
                            tool_name=tool_call.name,
                            arguments=tool_call.arguments,
                        )
                        if skill_event:
                            await audit_hook(skill_event)
                    ping_task: asyncio.Task[None] | None = None
                    # For an active UI wait the barrier itself emits structured heartbeats.
                    if on_progress and not (tool_call.name == "wait_subagents" and wait_progress.get()):
                        ping_task = asyncio.create_task(self._activity_ping_loop(on_progress))
                    try:
                        manager = getattr(self, "subagents", None)
                        scope = manager.skill_audit_scope(audit_hook) if manager is not None else nullcontext()
                        with scope:
                            if tool_call.name == "vault":
                                token = search_progress.set(on_progress)
                                try:
                                    result = await self.tools.execute(tool_call.name, tool_call.arguments)
                                finally:
                                    search_progress.reset(token)
                            else:
                                result = await self.tools.execute(tool_call.name, tool_call.arguments)
                            if tool_call.name in _INTERACTIVE_TOOL_NAMES:
                                interactive_used = tool_call.name
                    except asyncio.CancelledError:
                        # /stop and shutdown cancel tools; they are not tool failures.
                        emit_event("tool.cancelled", tool=tool_call.name)
                        raise
                    except BaseException as exc:
                        emit_event("tool.failed", level="ERROR", tool=tool_call.name, exception=exc)
                        raise
                    finally:
                        if writer:
                            writer.tool = None
                        emit_event("tool.finished", tool=tool_call.name,
                                   duration_ms=round((time.monotonic() - tool_started) * 1000, 2))
                        if ping_task is not None:
                            ping_task.cancel()
                            with suppress(asyncio.CancelledError):
                                await ping_task
                    messages = self.context.add_tool_result(
                        messages, tool_call.id, tool_call.name, result
                    )
                    if audit_hook:
                        loaded_event = skill_read_details(tool_call.name, tool_call.arguments, result)
                        if loaded_event:
                            await audit_hook(loaded_event)
                    status = guards.tool_status(result)
                    guards.after_tool(tool_call, result, status)
                    if status == "ok" and workflow and workflow.active:
                        tool_args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
                        await workflow.active.on_tool_result(tool_call.name, tool_args, str(result or ""))
                    hook_ctx.tool_results.append(result)
                    hook_ctx.tool_events.append(
                        {"name": tool_call.name, "status": status, "detail": str(result)}
                    )
                # Finish the batch's tool-result protocol, but never ask the model
                # to continue after a durable user-input/control boundary.
                if turn_stop_guard is not None:
                    stop_message = await turn_stop_guard()
                    if stop_message is not None:
                        final_content = stop_message
                        messages = self.context.add_assistant_message(messages, stop_message)
                        set_turn_stop_reason(TURN_WAITING_INPUT)
                        hook_ctx.final_content = stop_message
                        hook_ctx.stop_reason = "durable_boundary"
                        if hook:
                            await hook.after_iteration(hook_ctx)
                        break
                if guards.stop:
                    final_content = guards.checkpoint(guards.stop.guidance, workflow.checkpoint() if workflow else None)
                    messages = self.context.add_assistant_message(messages, final_content)
                    set_turn_stop_reason(TURN_STOPPED)
                    hook_ctx.final_content, hook_ctx.stop_reason = final_content, guards.stop.reason
                    if hook:
                        await hook.after_iteration(hook_ctx)
                    break
            else:
                clean = self._strip_think(response.content)
                if response.finish_reason == "error":
                    logger.error("LLM returned an error (response content omitted)")
                    emit_event("provider.failed", level="ERROR", reason="error_finish_reason")
                    final_content = clean or "Sorry, I encountered an error calling the AI model."
                    err_code = llm_error_code(response.error_code)
                    is_rate_limited = err_code == "rate_limit" or (
                        isinstance(final_content, str)
                        and ("429" in final_content or "rate limit" in final_content.lower())
                    )
                    if is_rate_limited:
                        from mira_engine.agent.harness.guards import format_rate_limit_checkpoint

                        final_content = format_rate_limit_checkpoint(
                            error_text=final_content,
                            harness_state=workflow.checkpoint() if workflow else None,
                            workspace=workspace,
                        )
                    # Save a neutral placeholder so the session doesn't end
                    # with an orphaned user message (consecutive users cause
                    # permanent 400 loops with strict providers like Anthropic).
                    messages = self.context.add_assistant_message(
                        messages, "(error — see previous log)"
                    )
                    set_turn_stop_reason(TURN_ERROR)
                    _turn_error_code.set(err_code)
                    hook_ctx.final_content = final_content
                    hook_ctx.stop_reason = "error"
                    if hook:
                        await hook.after_iteration(hook_ctx)
                    break
                if clean is None and iteration < self.max_iterations:
                    logger.warning("Received think-only/empty final response, retrying")
                    continue
                messages = self.context.add_assistant_message(
                    messages, clean, reasoning_content=response.reasoning_content,
                    thinking_blocks=response.thinking_blocks,
                )
                if hook:
                    clean = hook.finalize_content(hook_ctx, clean)
                continuation = await completion_guard(clean) if completion_guard else None
                exhausted = False
                if continuation is None and workflow and workflow.active:
                    continuation = await workflow.active.completion_guard(clean)
                    exhausted = workflow.active.completion_exhausted
                if continuation:
                    if exhausted or iteration >= self.max_iterations:
                        final_content = guards.checkpoint(
                            "Stopped before verification passed.\n" + continuation,
                            workflow.checkpoint() if workflow else None,
                        )
                        messages[-1] = {"role": "assistant", "content": final_content}
                        set_turn_stop_reason(TURN_STOPPED if exhausted else TURN_MAX_ITERATIONS)
                        hook_ctx.final_content, hook_ctx.stop_reason = final_content, "incomplete"
                        if hook:
                            await hook.after_iteration(hook_ctx)
                        break
                    messages.append({"role": "user", "content": f"{self._AUTO_CONTINUE_MARKER}\n{continuation}"})
                    hook_ctx.final_content = None
                    hook_ctx.stop_reason = "contract_continuation"
                    if hook:
                        await hook.after_iteration(hook_ctx)
                    continue
                final_content = clean
                if defer_stream and on_stream and iteration_streamed and clean:
                    await on_stream(clean)
                    if on_stream_end:
                        await on_stream_end(resuming=False)
                _final_content_streamed.set(iteration_streamed)
                # "length": the reply was cut off by the output token limit.
                set_turn_stop_reason(
                    TURN_MAX_TOKENS if response.finish_reason == "length" else TURN_COMPLETED
                )
                hook_ctx.final_content = final_content
                hook_ctx.stop_reason = "completed"
                if hook:
                    await hook.after_iteration(hook_ctx)
                break

            if hook:
                await hook.after_iteration(hook_ctx)

        if final_content is None and iteration >= self.max_iterations:
            logger.warning("Max iterations ({}) reached", self.max_iterations)
            final_content = (
                f"I stopped before finishing: this turn reached the limit of "
                f"{self.max_iterations} iteration{'s' if self.max_iterations != 1 else ''}. "
                "Reply \"continue\" and I will pick up "
                "where I left off, or break the task into smaller steps."
            )
            if workflow and workflow.active:
                final_content = guards.checkpoint(final_content, workflow.checkpoint())
            # Close the turn in the transcript too, so the saved session does not
            # end on a bare tool result and the next message reads as a follow-up.
            messages = self.context.add_assistant_message(messages, final_content)
            set_turn_stop_reason(TURN_MAX_ITERATIONS)

        guards.finish(_turn_stop_reason.get())
        self._last_loop_tokens_used = loop_tokens_used
        return final_content, tools_used, messages

    async def run(self) -> None:
        """Run the agent loop, dispatching messages as tasks to stay responsive to /stop."""
        self._running = True
        await self._connect_mcp()
        from mira_engine.cli import desktop_session
        if desktop_session.active():
            self._desktop_skill_warmup = asyncio.create_task(self._warm_skill_scan_cache())
            desktop_session.report("agent-ready")
        else:
            await self._warm_skill_scan_cache()
        logger.info("Agent loop started")

        while self._running:
            try:
                msg = await asyncio.wait_for(self.bus.consume_inbound(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            control = (msg.metadata or {}).get("_control")
            if control and await self._handle_control(msg, control):
                continue
            if msg.content.strip().lower() == "/stop" and (msg.metadata or {}).get("busy_action") not in ("ask", "steer", "interrupt"):
                await self._handle_stop(msg)
            elif (msg.metadata or {}).get("busy_action"):
                self._schedule_dispatch(msg)
            elif self._command_router.is_priority(msg.content):
                project_ref = self._project_ref_from_metadata(msg.metadata)
                key = (
                    UNIFIED_SESSION_KEY
                    if self._unified_session and not msg.session_key_override
                    else msg.session_key
                )
                scoped_key = self._scoped_session_key(project_ref, key)
                sessions_mgr = self._get_project_sessions(project_ref) if project_ref else self.sessions
                session = sessions_mgr.get_or_create(key)
                if project_ref is not None:
                    msg.metadata = {
                        **dict(msg.metadata or {}),
                        "project_id": project_ref.project_id,
                        "project_dir": str(project_ref.project_dir),
                    }
                ctx = CommandContext(
                    msg=msg,
                    session=session,
                    key=scoped_key,
                    raw=msg.content.strip(),
                    loop=self,
                )
                response = await self._command_router.dispatch_priority(ctx)
                if response is not None:
                    await self.bus.publish_outbound(response)
            else:
                self._schedule_dispatch(msg)

    @cached_property
    def _session_guards(self) -> weakref.WeakValueDictionary[str, SessionGuard]:
        return weakref.WeakValueDictionary()

    def _dispatch_key(self, msg: InboundMessage) -> str:
        key = msg.session_key
        if msg.channel == "system":
            # A completion notification is a writer for the originating conversation.
            key = msg.chat_id if ":" in msg.chat_id else "cli:direct"
        elif getattr(self, "_unified_session", False) and not msg.session_key_override:
            key = UNIFIED_SESSION_KEY
        return self._scoped_session_key(self._project_ref_from_metadata(msg.metadata), key)

    def _schedule_dispatch(self, msg: InboundMessage) -> None:
        key = self._dispatch_key(msg)
        task = asyncio.create_task(self._dispatch(msg))
        self._active_tasks.setdefault(key, []).append(task)
        task.add_done_callback(self._make_dispatch_done_callback(msg, key))

    def _make_dispatch_done_callback(
        self, msg: InboundMessage, effective_key: str
    ):
        """Drop finished tasks and publish a CLI-facing error if dispatch crashed."""

        def _callback(task: asyncio.Task) -> None:
            active = self._active_tasks.get(effective_key, [])
            if task in active:
                active.remove(task)
                if not active:
                    self._active_tasks.pop(effective_key, None)
            if task.cancelled():
                return
            try:
                exc = task.exception()
            except asyncio.CancelledError:
                return
            if exc is None:
                return
            logger.opt(exception=exc).error(
                "Unhandled error in dispatch for session {}", msg.session_key
            )
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            loop.create_task(self._publish_dispatch_failure(msg, exc))

        return _callback

    def _build_error_outbound(
        self, msg: InboundMessage, exc: BaseException
    ) -> OutboundMessage:
        """Build a user-facing error reply that explains *exc* concisely.

        The English ``content`` serves channels without their own i18n (CLI,
        Telegram, ...). The structured ``error_code``/``error_detail`` metadata
        lets the UI localize the message via its own translation layer.
        """
        from mira_engine.utils.runtime import (
            build_dispatch_error_text,
            classify_exception,
            error_detail_text,
        )

        metadata = dict(msg.metadata or {})
        metadata["_error"] = True
        metadata["error_type"] = type(exc).__name__
        metadata["error_code"] = classify_exception(exc)
        metadata["error_detail"] = error_detail_text(exc)
        return OutboundMessage(
            channel=msg.channel,
            chat_id=msg.chat_id,
            content=build_dispatch_error_text(exc, channel=msg.channel),
            metadata=metadata,
        )

    async def _publish_dispatch_failure(
        self, msg: InboundMessage, exc: BaseException
    ) -> None:
        await self.bus.publish_outbound(self._build_error_outbound(msg, exc))

    async def _handle_control(self, msg: InboundMessage, control: str) -> bool:
        """Hook for subclasses to handle ``_control`` metadata messages.

        The base loop has no control messages of its own and always returns
        ``False``. Subclasses (notably :class:`ResearchAgentLoop`) override
        this to handle entries such as ``set_mode`` without forking ``run``.
        """
        return False

    async def _handle_stop(self, msg: InboundMessage) -> None:
        """Cancel all active tasks and subagents for the session."""
        metadata = msg.metadata or {}
        # /stop bypasses _dispatch, so it needs its own correlation scope.
        with diagnostic_context(request_id=correlation_id(metadata.get("_diagnostic_request_id")),
                                session_ref=opaque_ref(msg.session_key), channel=msg.channel):
            emit_event("agent.stop.requested")
            total = await self._handle_stop_with_context(msg)
            emit_event("agent.stop.completed", count=total)

    async def _handle_stop_with_context(self, msg: InboundMessage) -> int:
        scoped_key = self._dispatch_key(msg)
        meta = msg.metadata or {}
        # A typed /stop has its own new message ID. Only a stop frame targets
        # a specific writer; never let a delayed click kill its successor.
        scoped_turn = meta.get("loop_mode") == "normal" or meta.get("workflow_run_id")
        target = meta.get("turn_id") if "_stop_request_id" in meta and scoped_turn else None
        if isinstance(target, str) and target:
            guard = self._session_guards.get(scoped_key)
            if not guard:
                return await self._stop_ack(msg, 0, 0, 0)
            owner = guard.owner
            task = guard.tasks.get(target)
            if not task or not owner or target != owner.turn_id:
                cancelled = int(bool(task and task.cancel()))
                if task:
                    await asyncio.gather(task, return_exceptions=True)
                await self._side_reply(
                    msg, "stop", owner, "Request cancelled." if cancelled else "That request is no longer active.",
                )
                return cancelled
            if not guard.drained.is_set():
                await self._side_reply(msg, "stop", owner, "任务正在停止。 / Already stopping.")
                return 0
            counts = await self._stop_writer(guard, scoped_key, owner, task)
            return await self._stop_ack(msg, *counts)
        counts = await self._cancel_session_work(scoped_key, chat_id=msg.chat_id)
        return await self._stop_ack(msg, *counts)

    async def _stop_writer(
        self, guard: SessionGuard, key: str, owner: Writer, task: asyncio.Task,
    ) -> tuple[int, int, int]:
        owner.accepting = False
        guard.drained.clear()
        try:
            return await self._cancel_session_work(
                key, chat_id=owner.chat_id, target_task=task, turn_id=owner.turn_id,
            )
        finally:
            guard.drained.set()

    async def _stop_ack(
        self, msg: InboundMessage, cancelled: int, sub_cancelled: int, background_cancelled: int,
    ) -> int:
        total = cancelled + sub_cancelled + background_cancelled
        content = f"⏹ Stopped {total} task(s)." if total else "No active task to stop."
        metadata = dict(msg.metadata or {})
        metadata.update({
            "_stop_ack": True,
            "request_id": metadata.get("_stop_request_id"),
            "cancelled_agent_tasks": cancelled,
            "cancelled_subagents": sub_cancelled,
            "cancelled_background_jobs": background_cancelled,
        })
        await self.bus.publish_outbound(OutboundMessage(
            channel=msg.channel, chat_id=msg.chat_id, content=content,
            metadata=metadata,
        ))
        return total

    def _prepare_team_turn_metadata(
        self, msg: InboundMessage, *, workflow_key: str | None = None, follow_up: bool = False,
    ) -> str | None:
        """Stamp speaker/stream_id metadata onto Team-profile turns before streaming starts."""
        meta = msg.metadata if isinstance(msg.metadata, dict) else None
        if meta is None:
            meta = {}
            msg.metadata = meta
        # NativeModuleRuntime must resolve the owning attempt before choosing
        # a speaker. The inbound profile can be stale after a reconnect.
        if meta.get("workflow_run_id") and workflow_key is None:
            return None
        key = msg.session_key
        profile = meta.get("agent_profile") or getattr(self, "_session_agent_profiles", {}).get(key)
        if profile != "team":
            return None
        from mira_engine.agent.team_chat import parse_mention

        mentioned_role, _ = parse_mention(msg.content)
        # A live Run needs its supervisor to own approval and completion.
        speaker = "supervisor" if workflow_key and not follow_up else mentioned_role or "supervisor"
        if not meta.get("stream_id"):
            if workflow_key:
                speaker_model = self._get_model_runtime(workflow_key, role=speaker).default_model
            else:
                _, speaker_model, _ = self.subagents._resolve_role(speaker)
            meta["agent_profile"] = "team"
            meta["team_group_chat"] = True
            meta["speaker"] = speaker
            meta["speaker_model"] = speaker_model
            meta["message_kind"] = "critique" if speaker == "critic" else "chat"
            meta["stream_id"] = f"{speaker}-{uuid.uuid4().hex[:8]}"
        return str(meta.get("speaker") or speaker)

    async def _cancel_session_work(
        self, scoped_key: str, *, chat_id: str | None = None,
        target_task: asyncio.Task | None = None, turn_id: str | None = None,
    ) -> tuple[int, int, int]:
        """Cancel agent, subagent and background work owned by a session."""
        tasks = [target_task] if target_task else self._active_tasks.pop(scoped_key, [])
        cancelled = sum(1 for t in tasks if not t.done() and t.cancel())
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        broker.cancel_session(scoped_key)
        scope = {"turn_id": turn_id} if turn_id else {}
        sub_cancelled = await self.subagents.cancel_by_session(scoped_key, **scope)
        if chat_id:
            from mira_engine.agent.interactions import INTERACTIONS

            INTERACTIONS.cancel_session(chat_id)
        registry = getattr(self, "_bg_registry", None)
        background_cancelled = (
            await registry.kill_by_session(scoped_key, **scope) if registry is not None else 0
        )
        return cancelled, sub_cancelled, background_cancelled

    async def _dispatch(self, msg: InboundMessage) -> None:
        key = self._dispatch_key(msg)
        guard = self._session_guards.setdefault(key, SessionGuard())
        meta = msg.metadata or {}
        turn_id = meta.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            turn_id = f"turn-{uuid.uuid4().hex[:12]}"
            if msg.channel == "ui":
                msg.metadata = {**meta, "turn_id": turn_id}
        if turn_id in guard.tasks:
            return  # duplicate delivery of a live request
        task = asyncio.current_task()
        assert task is not None
        guard.tasks[turn_id] = task
        try:
            action = guard.action(msg)
            owner = guard.owner
            interrupt = None
            if action == "interrupt":
                target = meta.get("target_turn_id")
                if (
                    not owner or owner.chat_id != msg.chat_id or owner.turn_id != target
                    or not guard.drained.is_set() or not (previous := guard.tasks.get(target))
                    or previous.cancelling() or not msg.content.strip()
                ):
                    await self._side_reply(
                        msg, action, owner,
                        "目标任务已结束或正在停止，未发送新消息。 / The target turn is no longer active.",
                    )
                    return

                async def stop_previous() -> None:
                    await self._stop_writer(guard, key, owner, previous)

                interrupt = stop_previous
            elif action not in ("write", "queue"):
                await self._handle_side_message(msg, key, action, owner)
                return
            if action == "queue" and owner:
                await self._side_reply(msg, "queue", owner, "已排队，当前任务结束后执行。 / Queued after the current task.")
            async with guard.write(msg, turn_id, interrupt=interrupt) as writer:
                if action == "queue" and self.sessions.get_or_create(msg.session_key).metadata.get("_active_harness"):
                    # A checkpoint is not a handoff to an unrelated job.
                    await self._side_reply(
                        msg, "queue", owner,
                        "原工作流尚未完成，新任务未启动，请在新对话中发送。 / Workflow paused. Open a new chat for this task.",
                    )
                    return
                await self._dispatch_writer(msg, writer)
        finally:
            guard.tasks.pop(turn_id, None)

    async def _side_reply(
        self, msg: InboundMessage, action: str, owner: Writer | None, text: str,
    ) -> None:
        meta = msg.metadata or {}
        await self.bus.publish_outbound(OutboundMessage(
            channel=msg.channel, chat_id=msg.chat_id, content=text,
            metadata={
                "_side_reply": True, "busy_action": action, "turn_id": meta.get("turn_id"),
                "parent_turn_id": meta.get("target_turn_id") or (owner.turn_id if owner else None),
                **{k: meta[k] for k in ("project_id", "workflow_run_id") if k in meta},
                **({"sensitivity": outbound.SENSITIVE} if (
                    (owner and owner.sensitive) or meta.get("sensitivity") == outbound.SENSITIVE
                ) else {}),
            },
        ))

    async def _handle_side_message(
        self, msg: InboundMessage, key: str, action: str, owner: Writer | None,
    ) -> None:
        meta = msg.metadata or {}
        target = meta.get("target_turn_id")
        if not owner or owner.chat_id != msg.chat_id or (target and owner.turn_id != target):
            text = "目标任务已结束或已切换，未执行新任务。 / The target turn is no longer active."
        elif msg.media or meta.get("selected_skill_ids") or not msg.content.strip():
            text = "追问和补充仅支持文字，请将其他任务排队。 / Queue attachments or skills as a new task."
        elif action == "steer":
            if not owner.accepting:
                text = "当前任务正在结束，请稍后重新发送。 / The writer is finishing. Please resend."
            elif meta.get("sensitivity") == outbound.SENSITIVE and not owner.sensitive:
                text = "不能把私密指令加入普通任务。 / Cannot steer a non-private task with private input."
            else:
                owner.steer(msg.content)
                text = "补充指令已收到，将在下一步处理。 / Instruction received for the next step."
        elif action == "ask":
            sensitive = owner.sensitive or meta.get("sensitivity") == outbound.SENSITIVE or outbound.is_marked(session_key=key)
            token = outbound.set_turn(outbound.TurnScope(
                session_key=key, channel=msg.channel, chat_id=msg.chat_id,
                sensitivity=outbound.SENSITIVE if sensitive else "normal",
            ))
            try:
                jobs = self.subagents.turn_status(key, owner.turn_id)
                text = await answer_question(self.provider, self.model, msg.content, owner, jobs)
                await self._side_reply(msg, action, owner, self._strip_think(text) or "No answer available.")
            finally:
                outbound.current_turn.reset(token)
            return
        else:
            text = "Unsupported busy action."
        await self._side_reply(msg, action, owner, text)

    async def _dispatch_writer(self, msg: InboundMessage, writer: Writer) -> None:
        metadata = msg.metadata or {}
        request_id = correlation_id(metadata.get("_diagnostic_request_id"))
        started = time.monotonic()
        with diagnostic_context(request_id=request_id, run_id=correlation_id(),
                                session_ref=opaque_ref(msg.session_key), channel=msg.channel,
                                workflow_run_id=metadata.get("workflow_run_id")):
            emit_event("agent.dispatch.started")
            # Only the UI renders turn state; other channels would print the
            # empty lifecycle messages.
            lifecycle = msg.channel == "ui"
            turn_id = writer.turn_id
            if lifecycle:
                await self._publish_turn_event(msg, turn_id, "started")

            async def live_frame(details: dict[str, Any]) -> None:
                # Activity pings are live-only: neither chat history nor LLM context.
                await self.bus.publish_outbound(OutboundMessage(
                    channel=msg.channel, chat_id=msg.chat_id, content="Mira is working...",
                    metadata={
                        **{k: metadata[k] for k in ("project_id", "workflow_run_id") if k in metadata},
                        "turn_id": turn_id, "_progress": True, "_activity_ping": True,
                        **details,
                    },
                ))

            async def show_wait(snapshot: dict[str, Any] | None) -> None:
                await live_frame({"_subagent_wait": snapshot})

            owner = asyncio.current_task()

            def observe_job(job: BackgroundJob | ForegroundJob) -> SnapshotSender | None:
                # Delegates inherit context variables but never own this window's activity line.
                scope = outbound.get_turn()
                if (
                    asyncio.current_task() is not owner or not scope.attended
                    or not scope.session_key or job.owner_session_id != scope.session_key
                    or job.owner_turn_id != turn_id
                ):
                    return None

                async def send(snapshot: dict[str, Any], output: dict[str, str] | None) -> None:
                    # Only the details view requests text. Never put it in the activity frame.
                    identity = (msg.chat_id, metadata.get("workflow_run_id") or "", turn_id)
                    if output is not None and await self.bus.command_outputs.update(job.output_id, identity, output):
                        snapshot["output_id"] = job.output_id
                    else:
                        self.bus.command_outputs.discard(job.output_id)
                        snapshot.pop("events", None)
                    await live_frame({
                        "_activity_phase": "tool",
                        "_activity_tool": "exec" if isinstance(job, ForegroundJob) else "bg",
                        "_activity_step": writer.step, "_activity_job": snapshot,
                    })

                return send

            async def show_phase(phase: Phase, fragments: int) -> None:
                details: dict[str, Any] = {"_activity_phase": phase, "_activity_step": writer.step}
                if fragments:
                    details["_activity_fragments"] = fragments
                if phase == "tool" and writer.tool in {
                    "exec", "read_file", "write_file", "edit_file", "list_dir", "web_search",
                    "web_fetch", "vault", "spawn", "consult", "wait_subagents", "bg",
                }:
                    details["_activity_tool"] = writer.tool
                await live_frame(details)

            if lifecycle and metadata.get("_supports_model_recovery"):
                async def show_recovery(status: dict) -> None:
                    phase = "model" if status.get("waiting") else "retry"
                    await live_frame({"_activity_phase": phase, "_activity_step": writer.step,
                                      "_model_recovery": status})

                writer.recovery = ModelRecovery(show_recovery)
                self.bus.model_recoveries[msg.chat_id, turn_id] = writer.recovery

            set_turn_stop_reason(TURN_COMPLETED)
            stop_reason: str | None = None
            wait_token = wait_progress.set(show_wait if lifecycle else None)
            job_token = watch_job.set(observe_job if lifecycle else None)
            try:
                with live_activity(show_phase if lifecycle else None):
                    await self._dispatch_with_context(msg)
            except asyncio.CancelledError:
                stop_reason = TURN_STOPPED
                emit_event("agent.dispatch.cancelled")
                raise
            except Exception as exc:
                stop_reason = TURN_ERROR
                emit_event("agent.dispatch.failed", level="ERROR", exception=exc)
                raise
            finally:
                watch_job.reset(job_token)
                if writer.recovery:
                    self.bus.model_recoveries.pop((msg.chat_id, turn_id), None)
                writer.accepting = False
                if writer.instructions and lifecycle and stop_reason != TURN_STOPPED:
                    await self._side_reply(msg, "steer", writer, "有补充指令未执行，请重新发送。 / Unapplied instruction; please resend.")
                wait_progress.reset(wait_token)
                emit_event("agent.dispatch.finished",
                           duration_ms=round((time.monotonic() - started) * 1000, 2))
                # Exactly one turn_finished per turn, however it ended, so the
                # client never keeps a "thinking" state for a finished turn.
                if lifecycle:
                    await self._publish_turn_event(
                        msg, turn_id, "finished", stop_reason or _turn_stop_reason.get(),
                    )

    async def _publish_turn_event(
        self,
        msg: InboundMessage,
        turn_id: str,
        event: str,
        stop_reason: str | None = None,
    ) -> None:
        metadata = dict(msg.metadata or {})
        metadata.update({"_turn_event": event, "turn_id": turn_id})
        if outbound.current_turn.get() is not None:
            metadata["sensitivity"] = outbound.get_turn().sensitivity  # lets the UI show a private session as such
        if stop_reason is not None:
            metadata["stop_reason"] = stop_reason
        await self.bus.publish_outbound(OutboundMessage(
            channel=msg.channel, chat_id=msg.chat_id, content="", metadata=metadata,
        ))

    async def _dispatch_with_context(self, msg: InboundMessage) -> None:
        """Process a message under the global lock."""
        # Servers added or re-enabled since the last turn connect now.
        await self._connect_mcp()
        if getattr(self, "_unified_session", False) and not msg.session_key_override:
            msg.session_key_override = UNIFIED_SESSION_KEY
        self._prepare_team_turn_metadata(msg)

        # Interactive pauses must not hold the global non-streaming lock.
        streaming = bool((msg.metadata or {}).get("_wants_stream"))
        if streaming or (msg.channel == "ui" and (msg.metadata or {}).get("_supports_model_recovery")):
            # A native Run stamps the attempt's speaker before the first
            # token. Copy per frame, not before resolving the attempt.
            stream_meta = msg.metadata if (msg.metadata or {}).get("workflow_run_id") else dict(msg.metadata or {})
            _final_content_streamed.set(False)
            streamed_any = False
            fallback_prefix = "MIRA_SKILL_FALLBACK_REQUIRED:"
            inspect_fallback_prefix = bool(stream_meta.get("selected_skill_ids"))
            pending_prefix = ""
            fallback_detected = False

            def _stream_metadata() -> dict[str, Any]:
                frame = dict(stream_meta)
                writer = current_writer.get()
                if writer and writer.effective_profile:
                    frame["effective_agent_profile"] = writer.effective_profile
                return frame

            async def _on_stream(delta: str) -> None:
                nonlocal streamed_any, inspect_fallback_prefix, pending_prefix, fallback_detected
                if not delta:
                    return
                if fallback_detected:
                    pending_prefix += delta
                    return
                if inspect_fallback_prefix:
                    pending_prefix += delta
                    candidate = pending_prefix.lstrip()
                    if candidate == fallback_prefix:
                        fallback_detected = True
                        return
                    if fallback_prefix.startswith(candidate):
                        return
                    if candidate.startswith(fallback_prefix):
                        fallback_detected = True
                        return
                    delta = pending_prefix
                    pending_prefix = ""
                    inspect_fallback_prefix = False
                streamed_any = True
                meta = _stream_metadata()
                meta["_stream_delta"] = True
                await self.bus.publish_outbound(
                    OutboundMessage(
                        channel=msg.channel,
                        chat_id=msg.chat_id,
                        content=delta,
                        metadata=meta,
                    )
                )

            async def _on_stream_end(*, resuming: bool = False, reset: bool = False) -> None:
                nonlocal streamed_any, pending_prefix, inspect_fallback_prefix, fallback_detected
                if resuming:
                    return
                if reset:
                    # Withdraw the partial reply the client already shows.
                    streamed_any = False
                    pending_prefix = ""
                    fallback_detected = False
                    inspect_fallback_prefix = bool(stream_meta.get("selected_skill_ids"))
                    meta = _stream_metadata()
                    meta["_stream_reset"] = True
                    await self.bus.publish_outbound(
                        OutboundMessage(
                            channel=msg.channel,
                            chat_id=msg.chat_id,
                            content="",
                            metadata=meta,
                        )
                    )
                    return
                if pending_prefix and not fallback_detected:
                    streamed_any = True
                    meta = _stream_metadata()
                    meta["_stream_delta"] = True
                    await self.bus.publish_outbound(OutboundMessage(
                        channel=msg.channel,
                        chat_id=msg.chat_id,
                        content=pending_prefix,
                        metadata=meta,
                    ))
                    pending_prefix = ""
                meta = _stream_metadata()
                meta["_stream_end"] = True
                await self.bus.publish_outbound(
                    OutboundMessage(
                        channel=msg.channel,
                        chat_id=msg.chat_id,
                        content="",
                        metadata=meta,
                    )
                )

            await self._runtime_swap_waiting.wait()
            self._active_stream_turns += 1
            self._stream_turns_drained.clear()
            try:
                response = await self._process_message(
                    msg, on_stream=_on_stream if streaming else None,
                    on_stream_end=_on_stream_end if streaming else None,
                )
                # Publish the final response unless its text already reached the
                # client as deltas: the runtime may never have streamed (e.g. a
                # routed provider without token streaming), or the turn ended
                # on text the model never produced (iteration limit, a stop
                # guard, an error), and without it the client keeps "thinking".
                if (
                    response is not None
                    and not (response.metadata or {}).get("_already_published")
                    and (not streamed_any or not _final_content_streamed.get())
                ):
                    await self.bus.publish_outbound(response)
            except asyncio.CancelledError:
                logger.info("Task cancelled for session {}", msg.session_key)
                raise
            except KeyboardInterrupt:
                raise asyncio.CancelledError() from None
            except SystemExit:
                raise asyncio.CancelledError() from None
            except Exception as exc:
                logger.exception("Error processing message for session {}", msg.session_key)
                emit_event("agent.turn.failed", level="ERROR", exception=exc)
                set_turn_stop_reason(TURN_ERROR)
                await self.bus.publish_outbound(self._build_error_outbound(msg, exc))
            finally:
                self._active_stream_turns = max(0, self._active_stream_turns - 1)
                if self._active_stream_turns == 0:
                    self._stream_turns_drained.set()
            return
        async with self._processing_lock:
            try:
                response = await self._process_message(msg)
                if response is not None and not (response.metadata or {}).get("_already_published"):
                    await self.bus.publish_outbound(response)
                elif msg.channel == "cli":
                    await self.bus.publish_outbound(OutboundMessage(
                        channel=msg.channel, chat_id=msg.chat_id,
                        content="", metadata=msg.metadata or {},
                    ))
            except asyncio.CancelledError:
                logger.info("Task cancelled for session {}", msg.session_key)
                raise
            except KeyboardInterrupt:
                raise asyncio.CancelledError() from None
            except SystemExit:
                raise asyncio.CancelledError() from None
            except Exception as exc:
                logger.exception("Error processing message for session {}", msg.session_key)
                emit_event("agent.turn.failed", level="ERROR", exception=exc)
                set_turn_stop_reason(TURN_ERROR)
                await self.bus.publish_outbound(self._build_error_outbound(msg, exc))

    async def _warm_skill_scan_cache(self) -> None:
        """Pre-scan built-in skills off the event loop so Ctrl+C stays responsive."""
        skills = getattr(getattr(self, "context", None), "skills", None)
        plugin_manager = getattr(skills, "plugin_manager", None) if skills else None
        if plugin_manager is None:
            return
        try:
            await asyncio.to_thread(plugin_manager.warm_builtin_manifest_cache)
        except Exception:
            logger.debug("Skill manifest warmup failed", exc_info=True)

    async def close_mcp(self) -> None:
        """Close MCP connections."""
        if self._consolidation_tasks:
            await asyncio.gather(*list(self._consolidation_tasks), return_exceptions=True)
        await self._release_mcp()
        # Drain background jobs alongside MCP because every shutdown path that
        # cares about clean teardown already calls ``close_mcp``. Best-effort:
        # we never let a stuck child block engine exit.
        try:
            await self._bg_registry.shutdown()
        except Exception:
            logger.exception("Failed to shut down background job registry")

    def stop(self) -> None:
        """Stop the agent loop."""
        self._running = False
        logger.info("Agent loop stopping")

    def _on_session_reset(self, session_key: str) -> None:
        """Hook fired after a ``/new`` reset clears the session messages.

        Base implementation only drops the cached model runtime so the next
        message rebuilds routing state. Subclasses may extend this to clear
        their own per-session caches (e.g. token totals).
        """
        self._session_model_runtimes.pop(session_key, None)
        for role in ("supervisor", "student", "critic"):
            self._session_model_runtimes.pop(f"{session_key}:role:{role}", None)

    @track_token_usage
    async def _process_message(
        self,
        msg: InboundMessage,
        session_key: str | None = None,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
        on_stream: Callable[[str], Awaitable[None]] | None = None,
        on_stream_end: Callable[..., Awaitable[None]] | None = None,
        audit_hook: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        completion_guard: Callable[[str | None], Awaitable[str | None]] | None = None,
        turn_stop_guard: Callable[[], Awaitable[str | None]] | None = None,
    ) -> OutboundMessage | None:
        """Process a single inbound message and return the response.

        This is the nanobot-style baseline: build context, invoke the agent
        loop once, persist the turn, return the answer. No auto-mode loop,
        no task-plan guardrails, no automation token budget. Mira's research
        flavoured override lives in :class:`ResearchAgentLoop`.
        """
        # System messages: parse origin from chat_id ("channel:chat_id")
        if msg.channel == "system":
            channel, chat_id = (msg.chat_id.split(":", 1) if ":" in msg.chat_id
                                else ("cli", msg.chat_id))
            logger.info("Processing system message from {}", msg.sender_id)
            meta = msg.metadata or {}
            if (task_id := meta.get("subagent_task_id")) and self.subagents.is_collected(task_id):
                # The coordinator already got this result from wait_subagents.
                return None
            project_ref = self._project_ref_from_metadata(meta)
            chat_dir = None if project_ref else self._chat_dir_from_metadata(meta)
            raw_key = f"{channel}:{chat_id}"
            key = self._scoped_session_key(project_ref, raw_key)
            sessions_mgr = self._get_project_sessions(project_ref) if project_ref else self.sessions
            session = sessions_mgr.get_or_create(raw_key)
            model_runtime = self._get_model_runtime(key)
            self._enter_turn_scope(session=session, sessions_mgr=sessions_mgr, project_ref=project_ref,
                                   channel=channel, chat_id=chat_id, key=key, raw_key=raw_key,
                                   meta=meta, system=True, chat_dir=chat_dir)
            self._set_tool_context(
                channel,
                chat_id,
                meta.get("message_id"),
                project_ref=project_ref,
                session_key=key,
                chat_dir=chat_dir,
            )
            self._scope_turn_tools(meta)
            history = session.get_history(max_messages=self.memory_window)
            ctx = self._get_project_context(project_ref)
            messages = ctx.build_messages(
                history=scoped_skill_history(history, set()),
                current_message=msg.content, channel=channel, chat_id=chat_id,
                project_dir=str(project_ref.project_dir) if project_ref else None,
                working_dir=str(chat_dir) if chat_dir else None,
            )
            final_content, _, all_msgs = await self._run_agent_loop(messages, model_runtime=model_runtime)
            record_invoked_skills(session.metadata, all_msgs[1 + len(history):])
            self._save_turn(session, all_msgs, 1 + len(history))
            sessions_mgr.save(session)
            return OutboundMessage(channel=channel, chat_id=chat_id,
                                  content=final_content or "Background task completed.")

        logger.info("Processing message on {} (content length={})", msg.channel, len(msg.content))

        meta = msg.metadata or {}
        project_ref = self._project_ref_from_metadata(meta)
        project_dir = str(project_ref.project_dir) if project_ref else None
        chat_dir = None if project_ref else self._chat_dir_from_metadata(meta)
        raw_key = session_key or msg.session_key
        key = self._scoped_session_key(project_ref, raw_key)
        sessions_mgr = self._get_project_sessions(project_ref) if project_ref else self.sessions

        session = sessions_mgr.get_or_create(raw_key)
        self._enter_turn_scope(session=session, sessions_mgr=sessions_mgr, project_ref=project_ref,
                               channel=msg.channel, chat_id=msg.chat_id, key=key, raw_key=raw_key,
                               meta=meta, chat_dir=chat_dir)
        memory_workspace = project_ref.project_dir if project_ref else self.workspace
        ctx = self._get_project_context(project_ref)
        project_consolidator = self._get_project_consolidator(project_ref, sessions_mgr, ctx)

        # Slash commands
        cmd = msg.content.strip().lower()
        if cmd == "/new":
            if msg.channel == "cli":
                snapshot = session.messages[session.last_consolidated:]
                session.clear()
                sessions_mgr.save(session)
                sessions_mgr.invalidate(session.key)
                self._on_session_reset(key)
                if snapshot:
                    self._schedule_background(project_consolidator.archive(snapshot))
                return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id,
                                      content="New session started.")
            ok = await self._consolidate_memory(session, archive_all=True, workspace_override=memory_workspace)
            if not ok:
                return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id,
                                      content="Memory archival failed. Session was not reset.")
            session.clear()
            sessions_mgr.save(session)
            sessions_mgr.invalidate(session.key)
            self._on_session_reset(key)
            return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id,
                                  content="New session started.")
        if cmd == "/help":
            ctx = CommandContext(
                msg=msg,
                session=session,
                key=key,
                raw=msg.content.strip(),
                loop=self,
            )
            handled = await self._command_router.dispatch(ctx)
            if handled is not None:
                return handled

        if cmd.startswith("/"):
            ctx = CommandContext(
                msg=msg,
                session=session,
                key=key,
                raw=msg.content.strip(),
                loop=self,
            )
            handled = await self._command_router.dispatch(ctx)
            if handled is not None:
                return handled

        unconsolidated = len(session.messages) - session.last_consolidated
        if (unconsolidated >= self.memory_window and key not in self._consolidating):
            self._consolidating.add(key)
            lock = project_consolidator.get_lock(session.key)
            _mw = memory_workspace

            async def _consolidate_and_unlock():
                try:
                    async with lock:
                        if await self._consolidate_memory(session, workspace_override=_mw):
                            sessions_mgr.save(session)
                finally:
                    self._consolidating.discard(key)
                    _task = asyncio.current_task()
                    if _task is not None:
                        self._consolidation_tasks.discard(_task)

            _task = asyncio.create_task(_consolidate_and_unlock())
            self._consolidation_tasks.add(_task)

        self._set_tool_context(
            msg.channel,
            msg.chat_id,
            meta.get("turn_id") or meta.get("message_id"),
            project_ref=project_ref,
            session_key=key,
            workflow_run_id=meta.get("workflow_run_id")
            if isinstance(meta.get("workflow_run_id"), str)
            else None,
            chat_dir=chat_dir,
        )
        selected = meta.get("agent_profile") or getattr(self, "_session_agent_profiles", {}).get(key)
        self._scope_turn_tools(meta, profile=selected)
        profile = await self._turn_profile(selected or "auto", msg, session, sessions_mgr, key)
        if message_tool := self.tools.get("message"):
            if isinstance(message_tool, MessageTool):
                message_tool.start_turn()

        await project_consolidator.maybe_consolidate_by_tokens(session)
        is_module_run = bool(meta.get("workflow_run_id"))
        is_team_chat = profile == "team"
        team_speaker: str | None = None
        team_mentioned_role: str | None = None
        current_user_content = msg.content
        team_presentation = None
        if is_team_chat:
            from mira_engine.agent.team_chat import (
                TeamPresentationContext,
                format_team_history_for_role,
                parse_mention,
                team_turn_system_prompt,
            )

            self._prepare_team_turn_metadata(msg)
            meta = msg.metadata or {}
            team_mentioned_role, cleaned_content = parse_mention(msg.content)
            team_speaker = meta.get("speaker") or "supervisor"
            if team_mentioned_role == team_speaker:
                current_user_content = cleaned_content
            transcript = session.get_team_transcript(max_messages=60)
            has_other_speakers = any(
                item.get("speaker") not in (None, "user", team_speaker)
                for item in transcript
            )
            if has_other_speakers and not (is_module_run and team_speaker == "supervisor"):
                history = format_team_history_for_role(transcript, perspective=team_speaker)
            else:
                history = session.get_history(max_messages=self.memory_window)
            model_runtime = self._get_model_runtime(key, role=team_speaker)
            team_presentation = TeamPresentationContext(
                channel=msg.channel,
                chat_id=msg.chat_id,
                session=session,
                sessions_mgr=sessions_mgr,
                wants_stream=bool(meta.get("_wants_stream")),
                loop_mode=str(meta.get("loop_mode") or "normal"),
                turn_id=meta.get("turn_id") if isinstance(meta.get("turn_id"), str) else None,
                project_id=project_ref.project_id if project_ref else None,
                project_dir=project_dir,
                workflow_run_id=meta.get("workflow_run_id"),
                workflow_module_type=meta.get("workflow_module_type"),
            )
        else:
            history = session.get_history(max_messages=self.memory_window)
            model_runtime = self._get_model_runtime(key)
        extra_system = self._compose_extra_system(
            meta.get("_ui_system_instructions"),
            meta.get("_task_plan_guard_notice"),
        )
        if is_team_chat and team_speaker is not None:
            team_prompt = team_turn_system_prompt(
                team_speaker,
                workspace=chat_dir or (project_ref.project_dir if project_ref else self.workspace),
                direct_mention=(team_mentioned_role == team_speaker),
            )
            if is_module_run and team_speaker == "supervisor" and team_mentioned_role in {"critic", "student"}:
                team_prompt += (
                    f"\nThe user addressed @{team_mentioned_role}. Once permitted by this Run, "
                    f"consult(role='{team_mentioned_role}', task=...) before synthesizing the answer. "
                    "Request any required scope approval first."
                )
            extra_system = f"{extra_system}\n\n{team_prompt}" if extra_system else team_prompt
        extra_system = self._with_knowledge(extra_system, meta, project_ref)

        turn_skills = prepare_turn_skills(
            ctx.skills, meta, current_user_content, recent=recent_skill_names(session.metadata), history=history,
            session_metadata=session.metadata,
        )
        selected_skills = turn_skills.selected
        if on_progress and selected_skills:
            try:
                await on_progress(f"skill -> {', '.join(selected_skills)}", tool_hint=True)
            except TypeError:
                await on_progress(f"skill -> {', '.join(selected_skills)}")
        skill_hint = turn_skills.mandatory_hint
        if extra_system:
            extra_system = skill_hint + "\n\n" + extra_system if skill_hint else extra_system
        else:
            extra_system = skill_hint or None
        loaded_skills: list[str] = []
        # Module executors already supply the profile once, inside the Run
        # contract. Direct teammates must not inherit the Supervisor persona.
        from mira_engine.profiles import resolve_agents_source

        agents_filename, agents_override = None, None
        if not is_module_run and profile and team_speaker not in {"student", "critic"}:
            agents_filename, agents_override = resolve_agents_source(profile)
        initial_messages = ctx.build_messages(
            history=turn_skills.history,
            current_message=current_user_content,
            loaded_skills=loaded_skills,
            media=msg.media if msg.media else None,
            channel=msg.channel, chat_id=msg.chat_id,
            project_dir=project_dir,
            agents_filename=agents_filename,
            agents_override=agents_override,
            extra_system=extra_system,
            working_dir=str(chat_dir) if chat_dir else None,
            relevant_skills=turn_skills.suggested,
        )
        initial_messages.extend(turn_skills.synthetic_messages)

        async def _bus_progress(
            content: str,
            *,
            tool_hint: bool = False,
            activity_ping: bool = False,
        ) -> None:
            progress_meta = dict(msg.metadata or {})
            progress_meta["_progress"] = True
            progress_meta["_tool_hint"] = tool_hint
            if activity_ping:
                progress_meta["_activity_ping"] = True
            await self.bus.publish_outbound(OutboundMessage(
                channel=msg.channel, chat_id=msg.chat_id, content=content, metadata=progress_meta,
            ))

        progress_cb = on_progress or _bus_progress
        skill_reads: set[str] = set()
        loaded_this_turn: set[tuple[str | None, str]] = set()
        audit_cb = None
        emit_audit_to_channel = msg.channel == "ui" or bool(meta.get("_emit_skill_audit"))
        if emit_audit_to_channel or audit_hook:
            async def _audit(details: dict[str, Any]) -> None:
                if details.get("loaded"):
                    identity = (details.get("agent"), details.get("skill_name"))
                    if identity in loaded_this_turn:
                        return
                    loaded_this_turn.add(identity)
                audit_context = meta.get("_audit_context")
                enriched_details = {
                    **(audit_context if isinstance(audit_context, dict) else {}),
                    **details,
                }
                skill_name = enriched_details.get("skill_name")
                if (
                    details.get("tool") == "read_file" and not details.get("agent")
                    and isinstance(skill_name, str) and skill_name.strip()
                ):
                    skill_reads.add(skill_name.strip())
                if audit_hook:
                    await audit_hook(enriched_details)
                if not emit_audit_to_channel:
                    return
                metadata = dict(msg.metadata or {})
                metadata["_audit_only"] = True
                metadata["_audit_event"] = (
                    "skill_loaded" if details.get("loaded") else
                    "skill_selected" if details.get("selected") else "skill_invoked"
                )
                metadata["_audit_details"] = enriched_details
                await self.bus.publish_outbound(OutboundMessage(
                    channel=msg.channel,
                    chat_id=msg.chat_id,
                    content="",
                    metadata=metadata,
                ))

            audit_cb = _audit
        if audit_cb:
            await self._audit_turn_skills(audit_cb, turn_skills, loaded_skills)
        harness_workspace = chat_dir or (project_ref.project_dir if project_ref else self.workspace)
        # A replacement must not resume the stopped skill on this or later turns.
        if meta.get("busy_action") == "interrupt" and session.metadata:
            session.metadata.pop("_active_harness", None)
        workflow = WorkflowTurn(harness_workspace, session.metadata or {})
        if msg.channel == "ui" and not meta.get("workflow_run_id"):
            workflow.enable_recovery(getattr(self, "recovery_ui", None), ctx.skills, turn_skills)
        if not workflow.active and selected_skills:
            skills = {s["name"]: s for s in ctx.skills.list_skills(filter_unavailable=False)}
            for sk_name in selected_skills:
                sk_meta = skills.get(sk_name)
                if sk_meta and sk_meta.get("path"):
                    workflow.load(sk_name, Path(sk_meta["path"]).parent)
                    if workflow.active:
                        break

        run_kwargs: dict[str, Any] = {
            "model_runtime": model_runtime,
            "on_progress": progress_cb,
            "audit_hook": audit_cb,
            "completion_guard": completion_guard,
        }
        if turn_stop_guard is not None:
            run_kwargs["turn_stop_guard"] = turn_stop_guard
        if on_stream is not None:
            run_kwargs["on_stream"] = on_stream
        if on_stream_end is not None:
            run_kwargs["on_stream_end"] = on_stream_end

        await self._emit_activity_ping(progress_cb)
        team_scope_ctx = (
            self.subagents.team_presentation_scope(team_presentation)
            if is_team_chat and team_presentation is not None
            else nullcontext()
        )
        if is_team_chat and team_speaker == "critic":
            from mira_engine.agent.subagent import ROLE_CONFIGS

            restrict_ctx = (
                self.tools.restrict_to(ROLE_CONFIGS["critic"]["allowed_tools"])
                if ROLE_CONFIGS["critic"]["allowed_tools"] is not None
                else nullcontext()
            )
        else:
            restrict_ctx = nullcontext()
        with restrict_ctx, team_scope_ctx, workflow.bind(self.tools, getattr(self, "subagents", None)):
            final_content, _, all_msgs = await self._run_agent_loop(initial_messages, **run_kwargs)

        if isinstance(session.metadata, dict):
            workflow.persist(session.metadata, final_content)

        if final_content is None:
            final_content = "I've completed processing but have no response to give."

        if isinstance(session.metadata, dict):
            if selected and (is_team_chat or meta.get("loop_mode") == "normal"):
                session.metadata["agent_profile"] = selected
            finish_turn_skills(session.metadata, turn_skills, all_msgs[1 + len(history):], skill_reads)

        self._save_turn(
            session,
            all_msgs,
            1 + len(history),
            speaker=team_speaker,
            speaker_model=meta.get("speaker_model") if is_team_chat else None,
            message_kind=meta.get("message_kind") if is_team_chat else None,
            mid_turn_bubbles=team_presentation.mid_turn_bubbles if team_presentation is not None else None,
        )
        if team_presentation is not None:
            team_presentation.turn_finished = True
        sessions_mgr.save(session)

        if (mt := self.tools.get("message")) and isinstance(mt, MessageTool) and mt._sent_in_turn:
            return None

        logger.info("Response on {} (content length={})", msg.channel, len(final_content))
        outbound_meta = turn_error_metadata(dict(msg.metadata or {}))
        fallback_prefix = "MIRA_SKILL_FALLBACK_REQUIRED:"
        if selected_skills and final_content.lstrip().startswith(fallback_prefix):
            final_content = final_content.lstrip()[len(fallback_prefix):].lstrip()
            outbound_meta["_skill_fallback_required"] = True
            outbound_meta["selected_skill_ids"] = selected_skills
        outbound_msg = OutboundMessage(
            channel=msg.channel, chat_id=msg.chat_id, content=final_content,
            metadata=outbound_meta,
        )
        if (
            is_team_chat
            and not is_module_run
            and team_presentation is not None
            and team_speaker != "critic"
            and not meta.get("_skip_critic_observer")
        ):
            from mira_engine.agent.team_chat import run_silent_critic_observer

            if on_stream is None or not _final_content_streamed.get():
                await self.bus.publish_outbound(outbound_msg)
                outbound_meta["_already_published"] = True
            await run_silent_critic_observer(
                self,
                presentation=team_presentation,
                workspace=chat_dir or (project_ref.project_dir if project_ref else self.workspace),
                latest_text=final_content,
                project_instructions=meta.get("_ui_system_instructions") if project_ref else None,
            )
        return outbound_msg

    def _save_turn(
        self,
        session: Session,
        messages: list[dict],
        skip: int,
        *,
        speaker: str | None = None,
        speaker_model: str | None = None,
        message_kind: str | None = None,
        mid_turn_bubbles: list[dict[str, Any]] | None = None,
    ) -> None:
        """Save new-turn messages into session, truncating large tool results."""
        saved_entries: list[dict[str, Any]] = []
        for m in messages[skip:]:
            entry = dict(m)
            role, content = entry.get("role"), entry.get("content")
            if role == "assistant" and not content and not entry.get("tool_calls"):
                continue  # skip empty assistant messages — they poison session context
            if role == "tool" and isinstance(content, str) and len(content) > self._TOOL_RESULT_MAX_CHARS:
                cap = int(getattr(self, "max_tool_result_chars", self._TOOL_RESULT_MAX_CHARS))
                # Skill instructions stay whole so later turns keep following them.
                if entry.get("name") == SKILL_TOOL_NAME:
                    cap = max(cap, SKILL_RESULT_MAX_CHARS)
                if len(content) > cap:
                    summary = compact_wait_for_history(content, cap) if entry.get("name") == "wait_subagents" else None
                    entry["content"] = summary or content[:cap] + "\n... (truncated)"
            elif role == "user":
                if isinstance(content, str) and content.startswith(ContextBuilder._RUNTIME_CONTEXT_TAG):
                    # Strip the runtime-context prefix, keep only the user text.
                    parts = content.split("\n\n", 1)
                    if len(parts) > 1 and parts[1].strip():
                        entry["content"] = parts[1]
                    else:
                        continue
                if (
                    isinstance(entry.get("content"), str)
                    and self._AUTO_CONTINUE_MARKER in entry["content"]
                ):
                    continue
                if speaker:
                    entry.setdefault("speaker", "user")

            # Replace base64 image blocks with text placeholders for ANY role
            # (tool/assistant/user) so they never persist in the session log:
            # text-only providers reject `image_url` content blocks (e.g.
            # Moonshot's "unknown variant image_url, expected text"), and the
            # UI cannot render base64. The live turn keeps the real image; it is
            # re-read on demand if the model needs it again.
            cur = entry.get("content")
            if isinstance(cur, list):
                if role == "user":
                    # Drop runtime-context text blocks from multimodal messages.
                    cur = [
                        c
                        for c in cur
                        if not (
                            isinstance(c, dict)
                            and c.get("type") == "text"
                            and isinstance(c.get("text"), str)
                            and c["text"].startswith(ContextBuilder._RUNTIME_CONTEXT_TAG)
                        )
                    ]
                filtered = self._strip_image_blocks(cur)
                if not filtered:
                    continue
                entry["content"] = filtered
            if role == "assistant" and speaker:
                entry.setdefault("speaker", speaker)
                if speaker_model:
                    entry.setdefault("speaker_model", speaker_model)
                if message_kind:
                    entry.setdefault("message_kind", message_kind)
            entry.setdefault("timestamp", datetime.now().isoformat())
            saved_entries.append(entry)

        if mid_turn_bubbles:
            # Insert mid-turn delegate bubbles (Student/Critic) chronologically
            # before the main speaker's final synthesis assistant message.
            insert_at = len(saved_entries)
            if saved_entries and saved_entries[-1].get("role") == "assistant" and not saved_entries[-1].get("tool_calls"):
                insert_at = len(saved_entries) - 1
            stamped_bubbles: list[dict[str, Any]] = []
            for b in mid_turn_bubbles:
                b_entry = dict(b)
                b_entry.setdefault("timestamp", datetime.now().isoformat())
                stamped_bubbles.append(b_entry)
            saved_entries[insert_at:insert_at] = stamped_bubbles

        session.messages.extend(saved_entries)
        session.updated_at = datetime.now()

    @staticmethod
    def _strip_image_blocks(content: list[Any]) -> list[Any]:
        """Replace base64 ``image_url`` blocks with short text placeholders.

        Non-image blocks pass through untouched. Used by ``_save_turn`` so a
        multimodal message (e.g. a ``read_file`` image result) is never written
        to the session log as raw base64.
        """
        filtered: list[Any] = []
        for c in content:
            if not isinstance(c, dict):
                filtered.append(c)
                continue
            image_url = c.get("image_url")
            url = image_url.get("url", "") if isinstance(image_url, dict) else ""
            if c.get("type") == "image_url" and isinstance(url, str) and url.startswith("data:image/"):
                ctx_meta = c.get("_meta")
                path = ctx_meta.get("path") if isinstance(ctx_meta, dict) else None
                filtered.append({"type": "text", "text": f"[image: {path}]" if path else "[image]"})
            else:
                filtered.append(c)
        return filtered

    def _restore_runtime_checkpoint(self, session: Session) -> bool:
        checkpoint = (session.metadata or {}).get(self._RUNTIME_CHECKPOINT_KEY)
        if not isinstance(checkpoint, dict):
            return False

        assistant = checkpoint.get("assistant_message")
        completed = checkpoint.get("completed_tool_results") or []
        pending = checkpoint.get("pending_tool_calls") or []
        if not isinstance(assistant, dict):
            if isinstance(session.metadata, dict):
                session.metadata.pop(self._RUNTIME_CHECKPOINT_KEY, None)
            return False

        reconstructed: list[dict[str, Any]] = [assistant]
        for item in completed:
            if isinstance(item, dict):
                reconstructed.append(item)
        for tc in pending:
            if not isinstance(tc, dict):
                continue
            tc_id = tc.get("id")
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            reconstructed.append(
                {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": fn.get("name") or "tool",
                    "content": "Tool execution was interrupted before this tool finished.",
                }
            )

        existing = list(session.messages or [])
        if existing == reconstructed:
            pass
        elif len(existing) < len(reconstructed) and existing == reconstructed[: len(existing)]:
            session.messages = reconstructed
        elif len(existing) >= len(reconstructed) and existing[-len(reconstructed) :] == reconstructed:
            pass
        else:
            session.messages = reconstructed

        if isinstance(session.metadata, dict):
            session.metadata.pop(self._RUNTIME_CHECKPOINT_KEY, None)
        return True

    async def _consolidate_memory(
        self, session, archive_all: bool = False, workspace_override: Path | None = None,
    ) -> bool:
        """Delegate to MemoryStore.consolidate(). Returns True on success."""
        ws = workspace_override or self.workspace
        project = ws.resolve(strict=False) != self.workspace.resolve(strict=False)
        return await MemoryStore(ws, project=project).consolidate(
            session, self.provider, self.model,
            archive_all=archive_all, memory_window=self.memory_window,
        )

    async def process_direct(
        self,
        content: str,
        session_key: str = "cli:direct",
        channel: str = "cli",
        chat_id: str = "direct",
        on_progress: Callable[[str], Awaitable[None]] | None = None,
        audit_hook: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> OutboundMessage | str | None:
        """Process a message directly (for CLI or cron usage).

        ``metadata`` is forwarded into the synthesised :class:`InboundMessage`
        so callers can inject CLI flags (``run_mode``, ``agent_profile``,
        ``automation_policy``, ``project_dir``, …) that subclasses interpret.
        """
        msg = InboundMessage(
            channel=channel,
            sender_id="user",
            chat_id=chat_id,
            content=content,
            metadata=dict(metadata or {}),
        )
        with diagnostic_context(run_id=correlation_id(), session_ref=opaque_ref(session_key), channel=channel):
            emit_event("agent.direct.started")
            started = time.monotonic()
            scope_token = outbound.current_turn.set(None)
            try:
                key = self._scoped_session_key(self._project_ref_from_metadata(msg.metadata), session_key)
                guard = self._session_guards.setdefault(key, SessionGuard())
                async with guard.write(msg, f"direct-{uuid.uuid4().hex}"):
                    await self._connect_mcp()
                    response = await self._process_message(
                        msg,
                        session_key=session_key,
                        on_progress=on_progress,
                        audit_hook=audit_hook,
                    )
            except asyncio.CancelledError:
                emit_event("agent.direct.cancelled")
                raise
            except Exception as exc:
                emit_event("agent.direct.failed", level="ERROR", exception=exc)
                raise
            finally:
                outbound.current_turn.reset(scope_token)
                emit_event("agent.direct.finished",
                           duration_ms=round((time.monotonic() - started) * 1000, 2))
        if response is None:
            return ""
        if isinstance(response, OutboundMessage) and isinstance(content, str) and content.strip().startswith("/"):
            return response
        if isinstance(response, OutboundMessage) and channel == "cli":
            return response.content
        return response

    def _schedule_background(self, coro: Awaitable[Any]) -> asyncio.Task:
        """Track background coroutines so shutdown can await completion."""
        task = asyncio.create_task(coro)
        self._consolidation_tasks.add(task)

        def _cleanup(done: asyncio.Task) -> None:
            self._consolidation_tasks.discard(done)

        task.add_done_callback(_cleanup)
        return task


__all__ = ["BaseAgentLoop", "UNIFIED_SESSION_KEY"]
