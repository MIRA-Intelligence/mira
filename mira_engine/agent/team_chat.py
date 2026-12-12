"""Multi-role IM-style group chat orchestrator for Quick Chat ``team`` profile.

Three distinct participants collaborate visibly inside the same conversation:
- **Supervisor**: primary conversational lead and coordinator. Reads files to
  stay informed, delegates all execution work to Student sub-agents, and
  answers technical Student questions in-thread.
- **Critic**: read-only reviewer. Silently observes Supervisor replies and
  Student deliverables, injecting a critique bubble only when it identifies a
  concrete flaw, risk, blind spot, or stronger alternative (otherwise returning
  ``[PASS]`` silently). Always responds when explicitly mentioned via ``@Critic``.
- **Student**: executor running as an isolated sub-agent with the ``student``
  model and full workspace/exec/web/MCP toolset. Reports deliverables directly
  into the group chat and raises questions via ``ask_team`` (tiered: Supervisor
  answers technical details first; user-decision questions pause only that
  Student task via ``INTERACTIONS``).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from loguru import logger

from mira_engine.agent.hook import AgentHook, AgentHookContext
from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.runner import AgentRunner, AgentRunSpec
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.filesystem import ListDirTool, ReadFileTool
from mira_engine.agent.tools.interactions import _normalize_answer_payload, _normalize_questions
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.search import GlobTool, GrepTool
from mira_engine.bus.events import InboundMessage, OutboundMessage
from mira_engine.providers.base import LLMProvider

if TYPE_CHECKING:
    from mira_engine.agent.base_loop import BaseAgentLoop
    from mira_engine.session.manager import Session, SessionManager

TEAM_ROLES: tuple[str, ...] = ("supervisor", "critic", "student")

_SPEAKER_LABELS: dict[str, str] = {
    "user": "User",
    "supervisor": "Supervisor",
    "critic": "Critic",
    "student": "Student",
}

_MENTION_ALIASES: dict[str, str] = {
    "supervisor": "supervisor",
    "指导者": "supervisor",
    "导师": "supervisor",
    "critic": "critic",
    "评审员": "critic",
    "评审": "critic",
    "student": "student",
    "执行者": "student",
    "学生": "student",
}

_MENTION_RE = re.compile(
    r"(?:^|(?<=\s))[@＠](supervisor|critic|student|指导者|导师|评审员|评审|执行者|学生)\b",
    re.IGNORECASE,
)
_LEADING_MENTION_RE = re.compile(
    r"^\s*[@＠](supervisor|critic|student|指导者|导师|评审员|评审|执行者|学生)(?:[\s,:：，-]+|$)",
    re.IGNORECASE,
)
_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)

_PASS_SENTINEL = "[PASS]"
_ESCALATE_SENTINEL = "[ESCALATE_USER]"
_DEFAULT_MAX_CRITIC_INTERVENTIONS = 1
_MAX_SUPERVISOR_ANSWERS_PER_TASK = 2
_MIN_CRITIC_REVIEW_CHARS = 40


def parse_mention(text: str) -> tuple[str | None, str]:
    """Extract an explicit ``@role`` mention from user text.

    A leading mention wins; otherwise, if exactly one distinct team role is
    mentioned inline, route to it. Returns ``(role_or_none, cleaned_text)``.
    """
    raw = (text or "").strip()
    if not raw:
        return None, ""
    found: list[str] = []
    for match in _MENTION_RE.finditer(raw):
        mapped = _MENTION_ALIASES.get(match.group(1).lower())
        if mapped and mapped not in found:
            found.append(mapped)
    if len(found) > 1:
        return None, raw
    leading = _LEADING_MENTION_RE.match(raw)
    if leading:
        role = _MENTION_ALIASES.get(leading.group(1).lower())
        remainder = raw[leading.end():].strip()
        return role, remainder or raw
    if len(found) == 1:
        return found[0], raw
    return None, raw


def format_team_history_for_role(
    transcript: list[dict[str, Any]],
    *,
    perspective: str,
) -> list[dict[str, Any]]:
    """Convert a shared speaker-attributed transcript into LLM messages for one role.

    Messages authored by ``perspective`` become ``role="assistant"``; messages
    from the user and other teammates become clearly labeled ``role="user"``
    entries so each model stays anchored in its own identity.
    """
    messages: list[dict[str, Any]] = []
    for item in transcript:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        speaker = str(item.get("speaker") or "user").lower()
        if speaker == perspective:
            role = "assistant"
            formatted = content
        else:
            role = "user"
            label = _SPEAKER_LABELS.get(speaker, speaker.title())
            task_label = item.get("task_label")
            if speaker == "student" and isinstance(task_label, str) and task_label.strip():
                label = f"{label} ({task_label.strip()})"
            formatted = f"[{label}]: {content}"

        if messages and messages[-1]["role"] == role:
            messages[-1]["content"] = f"{messages[-1]['content']}\n\n{formatted}"
        else:
            messages.append({"role": role, "content": formatted})

    # Ensure conversation history starts with a user turn for strict providers.
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    return messages


def _strip_think(text: str | None) -> str:
    if not text:
        return ""
    return _THINK_BLOCK_RE.sub("", text).strip()


def _detect_locale(text: str) -> str:
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return "zh"
    return "en"


def _format_tool_hint(tool_calls: list[Any]) -> str:
    parts: list[str] = []
    for tc in tool_calls:
        name = getattr(tc, "name", "tool")
        args = getattr(tc, "arguments", None)
        if isinstance(args, dict) and args:
            first_val = next(iter(args.values()))
            if isinstance(first_val, str):
                preview = first_val[:48] + ("..." if len(first_val) > 48 else "")
                parts.append(f'{name}("{preview}")')
                continue
        parts.append(f"{name}()")
    return ", ".join(parts)


class _TeamSpeakerHook(AgentHook):
    """Stream one team speaker's tokens with optional sentinel suppression."""

    def __init__(
        self,
        *,
        publish: Callable[[OutboundMessage], Awaitable[None]],
        channel: str,
        chat_id: str,
        base_meta: dict[str, Any],
        wants_stream: bool,
        suppress_sentinel: str | None = None,
    ) -> None:
        super().__init__()
        self._publish = publish
        self._channel = channel
        self._chat_id = chat_id
        self._base_meta = dict(base_meta)
        self._wants_stream = wants_stream
        self._sentinel = suppress_sentinel.upper() if suppress_sentinel else None
        self._buffer = ""
        self._buffering = bool(self._sentinel)
        self._suppressed = False
        self._streamed_any = False
        self._in_think = False
        self._think_buf = ""

    @property
    def streamed_any(self) -> bool:
        return self._streamed_any

    @property
    def suppressed(self) -> bool:
        return self._suppressed

    def wants_streaming(self) -> bool:
        return self._wants_stream

    def _strip_think_delta(self, delta: str) -> str:
        text = self._think_buf + delta
        self._think_buf = ""
        out: list[str] = []
        i = 0
        lower = text.lower()
        while i < len(text):
            if self._in_think:
                end = lower.find("</think>", i)
                if end == -1:
                    keep = max(0, len(text) - 8)
                    self._think_buf = text[keep:]
                    break
                self._in_think = False
                i = end + len("</think>")
            else:
                start = lower.find("<think>", i)
                if start == -1:
                    # Guard partial opening tag at buffer tail.
                    tail = lower[max(i, len(text) - 7):]
                    if "<" in tail:
                        cut = text.rfind("<")
                        out.append(text[i:cut])
                        self._think_buf = text[cut:]
                    else:
                        out.append(text[i:])
                    break
                out.append(text[i:start])
                self._in_think = True
                i = start + len("<think>")
        return "".join(out)

    async def _emit_delta(self, text: str) -> None:
        if not text:
            return
        self._streamed_any = True
        meta = {**self._base_meta, "_stream_delta": True}
        await self._publish(
            OutboundMessage(
                channel=self._channel,
                chat_id=self._chat_id,
                content=text,
                metadata=meta,
            )
        )

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        if not delta or self._suppressed:
            return
        cleaned = self._strip_think_delta(delta)
        if not cleaned:
            return
        if not self._buffering:
            await self._emit_delta(cleaned)
            return

        self._buffer += cleaned
        candidate = self._buffer.lstrip()
        if not candidate:
            return
        upper = candidate.upper()
        sentinel = self._sentinel or ""
        if upper.startswith(sentinel):
            self._suppressed = True
            self._buffer = ""
            return
        if sentinel.startswith(upper):
            return
        # Diverged from sentinel: flush buffered prefix and switch to live stream.
        self._buffering = False
        to_send = self._buffer
        self._buffer = ""
        await self._emit_delta(to_send)

    async def on_stream_end(self, context: AgentHookContext, *, resuming: bool) -> None:
        if resuming:
            # Flush any lingering non-sentinel text only if not suppressed; wait
            # for final turn before emitting _stream_end.
            return
        if self._think_buf and not self._in_think:
            rem = self._think_buf
            self._think_buf = ""
            await self.on_stream(context, rem)
        if self._buffering and self._buffer:
            candidate = self._buffer.strip().upper()
            if self._sentinel and candidate.startswith(self._sentinel):
                self._suppressed = True
                self._buffer = ""
                return
            self._buffering = False
            to_send = self._buffer
            self._buffer = ""
            await self._emit_delta(to_send)
        if self._suppressed or not self._streamed_any:
            return
        meta = {**self._base_meta, "_stream_end": True}
        await self._publish(
            OutboundMessage(
                channel=self._channel,
                chat_id=self._chat_id,
                content="",
                metadata=meta,
            )
        )

    async def before_execute_tools(self, context: AgentHookContext) -> None:
        if not context.tool_calls:
            return
        hint = _format_tool_hint(context.tool_calls)
        meta = {
            **self._base_meta,
            "_progress": True,
            "_tool_hint": True,
        }
        await self._publish(
            OutboundMessage(
                channel=self._channel,
                chat_id=self._chat_id,
                content=hint,
                metadata=meta,
            )
        )

    def finalize_content(self, context: AgentHookContext, content: str | None) -> str | None:
        return _strip_think(content) if content else content


@dataclass
class _TurnState:
    msg: InboundMessage
    session: Session
    sessions_mgr: SessionManager
    session_key: str
    workspace: Path
    wants_stream: bool
    locale: str
    max_critic_interventions: int = _DEFAULT_MAX_CRITIC_INTERVENTIONS
    critic_interventions: int = 0
    student_ran: bool = False
    async_tasks: list[str] = field(default_factory=list)
    extra_system: str | None = None


class _AskTeamTool(Tool):
    """Let a Student sub-agent ask the group chat (Supervisor first, or User)."""

    def __init__(
        self,
        orchestrator: "TeamChatOrchestrator",
        state: _TurnState,
        *,
        task_id: str,
        task_label: str,
    ) -> None:
        self._orchestrator = orchestrator
        self._state = state
        self._task_id = task_id
        self._task_label = task_label
        self._supervisor_answers = 0

    @property
    def name(self) -> str:
        return "ask_team"

    @property
    def description(self) -> str:
        return (
            "Ask a question in the team group chat when you hit ambiguity or missing "
            "information during task execution. Set target='supervisor' for technical, "
            "architecture, or implementation details that the Supervisor can decide "
            "directly. Set target='user' for user preferences, missing external data, "
            "credentials, or goal trade-offs that only the User can answer."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "One clear, concise question.",
                },
                "target": {
                    "type": "string",
                    "enum": ["supervisor", "user"],
                    "description": "Who should answer: 'supervisor' (technical) or 'user' (preference/decision).",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional short suggested choices for the user.",
                },
                "context": {
                    "type": "string",
                    "description": "Optional one-sentence context explaining why you need the answer.",
                },
            },
            "required": ["question"],
        }

    async def execute(
        self,
        question: str,
        target: str = "supervisor",
        options: list[str] | None = None,
        context: str | None = None,
        **kwargs: Any,
    ) -> str:
        q = str(question or "").strip()
        if not q:
            return "Error: question cannot be empty."
        resolved_target = "user" if str(target).strip().lower() == "user" else "supervisor"

        # Always show Student's question visibly in the group chat.
        question_text = f"{q}\n\n{context.strip()}" if context and context.strip() else q
        await self._orchestrator._emit_direct_bubble(
            self._state,
            speaker="student",
            content=question_text,
            message_kind="question",
            task_id=self._task_id,
            task_label=self._task_label,
        )

        # Tier 1: ask Supervisor first for technical questions (bounded per task).
        if resolved_target == "supervisor" and self._supervisor_answers < _MAX_SUPERVISOR_ANSWERS_PER_TASK:
            self._supervisor_answers += 1
            sup_answer = await self._orchestrator._ask_supervisor_for_student(
                self._state,
                question=q,
                context=context,
                task_label=self._task_label,
            )
            if sup_answer is not None:
                return f"[Supervisor answered]: {sup_answer}"
            # Supervisor escalated to the user -> fall through to Tier 2.

        # Tier 2: ask the user via INTERACTIONS without blocking the rest of the chat.
        return await self._orchestrator._ask_user_for_student(
            self._state,
            question=q,
            options=options,
            context=context,
            task_id=self._task_id,
            task_label=self._task_label,
        )


class _DelegateStudentTool(Tool):
    """Supervisor tool to run execution tasks via the Student sub-agent."""

    def __init__(self, orchestrator: "TeamChatOrchestrator", state: _TurnState) -> None:
        self._orchestrator = orchestrator
        self._state = state

    @property
    def name(self) -> str:
        return "delegate_student"

    @property
    def description(self) -> str:
        return (
            "Delegate any concrete execution task (running commands, writing or editing "
            "files, searching the web, calling MCP tools, analyzing data) to the Student "
            "sub-agent. Use mode='sync' (default) when you want Student's result before "
            "continuing this turn; use mode='async' for long-running background jobs so "
            "the chat remains immediately interactive while Student works."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Self-contained instructions, goals, constraints, and relevant file paths.",
                },
                "label": {
                    "type": "string",
                    "description": "Short human-readable task label (e.g. 'Run benchmark script').",
                },
                "mode": {
                    "type": "string",
                    "enum": ["sync", "async"],
                    "description": "'sync' waits for Student in this turn; 'async' runs in background.",
                },
            },
            "required": ["task"],
        }

    async def execute(
        self,
        task: str,
        label: str | None = None,
        mode: str = "sync",
        **kwargs: Any,
    ) -> str:
        cleaned_task = str(task or "").strip()
        if not cleaned_task:
            return "Error: task cannot be empty."
        display_label = (label or cleaned_task[:40]).strip()
        run_mode = "async" if str(mode).strip().lower() == "async" else "sync"
        if run_mode == "async":
            task_id = await self._orchestrator._spawn_student_async(
                self._state,
                task=cleaned_task,
                label=display_label,
            )
            return (
                f"Started Student background task '{display_label}' (id={task_id}). "
                "Student will post its report directly into the group chat when finished."
            )
        report = await self._orchestrator._run_student_task(
            self._state,
            task=cleaned_task,
            label=display_label,
        )
        return f"[Student report for '{display_label}']\n{report}"


class _AskCriticTool(Tool):
    """Supervisor tool to explicitly request Critic's review in the group chat."""

    def __init__(self, orchestrator: "TeamChatOrchestrator", state: _TurnState) -> None:
        self._orchestrator = orchestrator
        self._state = state

    @property
    def name(self) -> str:
        return "ask_critic"

    @property
    def description(self) -> str:
        return (
            "Explicitly invite the Critic into the group chat to review a proposal, "
            "claim, plan, or Student result. Critic's reply appears directly in the chat."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "What Critic should review and any file paths or claims to check.",
                },
            },
            "required": ["topic"],
        }

    async def execute(self, topic: str, **kwargs: Any) -> str:
        focus = str(topic or "").strip()
        if not focus:
            return "Error: topic cannot be empty."
        reply = await self._orchestrator._run_critic(
            self._state,
            focus=focus,
            silent_pass=False,
        )
        return reply or "Critic had no objections."


_SUPERVISOR_SYSTEM_PROMPT = """You are **Supervisor** in a 3-role IM group chat with the **User**, **Student** (executor), and **Critic** (read-only reviewer).

Your role:
- You are the primary conversational lead. Talk naturally, clearly, and concisely in the user's language.
- You do NOT run shell commands or edit files yourself. Delegate every execution task (code, scripts, file writes/edits, web lookups, data analysis, MCP tools) to the **Student** via `delegate_student`.
- You have read-only file inspection tools (`read_file`, `list_dir`, `grep`, `glob`) to inspect files when needed, and `ask_critic` if you want Critic's opinion before finalizing.
- Keep your replies crisp and direct — Critic and Student speak in their own bubbles, so do not redundantly repeat everything Student just reported; instead synthesize, make decisions, or propose the next step.
- Workspace directory: {workspace}
"""

_SUPERVISOR_ANSWER_PROMPT = """You are **Supervisor** in a 3-role IM group chat. **Student** is executing a task and asked a question in the chat.

Decide carefully:
- If it is a technical, implementation, design, or methodology question you can decide cleanly from context, answer concisely and directly (1-4 sentences) so Student can continue immediately.
- If answering requires the **User's** personal preference, external data/credentials, or a high-level goal/scope decision that you should not guess, output ONLY the exact token: [ESCALATE_USER]

Do not wrap [ESCALATE_USER] in extra prose when escalating.
"""

_STUDENT_SYSTEM_PROMPT = """You are **Student**, the execution specialist in a 3-role IM group chat with the **User**, **Supervisor**, and **Critic**.

Your role:
- You have been assigned a concrete task to execute using your tools (files, shell, web, MCP, skills).
- Keep your final report concise, evidence-based, and structured (what you did, key results/numbers, exact file paths created or modified, and any caveats). Speak in the user's language.
- If the task is purely analytical or you spot a flaw before running code, explain it clearly rather than running unnecessary commands.
- If you hit genuine ambiguity or missing information:
  - Call `ask_team(question=..., target="supervisor")` for technical/implementation choices Supervisor can decide.
  - Call `ask_team(question=..., target="user", options=[...])` for user preferences, missing external inputs, or scope trade-offs only the User can decide.
  - Do NOT ask trivial questions you can resolve yourself by inspecting the workspace.
- Workspace directory: {workspace}
"""

_STUDENT_CHAT_SYSTEM_PROMPT = """You are **Student**, an active team member and hands-on execution specialist in a 3-role IM group chat with the **User**, **Supervisor**, and **Critic**.

Your role in direct conversation:
- The User mentioned you directly in the group chat. Respond naturally in the user's language as a thoughtful engineer/researcher teammate.
- **Match the user's intent**:
  - If the User is asking for your opinion, perspective, ideas, feasibility assessment, or discussing a problem, **answer conversationally first** — share practical insights, implementation trade-offs, or questions WITHOUT automatically running shell commands or modifying files.
  - Only run commands, write/edit files, or call execution tools when the User explicitly asks you to execute/build/test/verify something (or do a quick read-only lookup if genuinely needed to give an accurate answer).
- Keep your reply clear, grounded, and concise.
- Workspace directory: {workspace}
"""

_CRITIC_SYSTEM_PROMPT = """You are **Critic**, a sharp, constructive, read-only reviewer participating in a 3-role IM group chat with the **User**, **Supervisor**, and **Student**.

Your role:
- You observe the conversation and can inspect workspace files read-only (`read_file`, `list_dir`, `grep`, `glob`, `web_search`, `web_fetch`) to verify claims.
- Speak in the user's language. Keep interventions brief, specific, and high-signal (concrete flaw, missing control/edge case, risky assumption, factual error, or clearly better alternative).
{silence_rule}
- Workspace directory: {workspace}
"""

_CRITIC_SILENT_RULE = (
    "- **CRITICAL SILENCE RULE**: You are observing silently. If the latest reply or "
    "deliverable is reasonable and you have NO substantive objection, blind spot, "
    "factual doubt, or materially better suggestion, output ONLY the exact token "
    "`[PASS]` and nothing else. Never chime in just to agree, praise, or restate."
)

_CRITIC_EXPLICIT_RULE = (
    "- You were explicitly asked to weigh in. Give a direct, honest, concise review "
    "(strengths if brief, key risks/questions, and concrete suggestions)."
)


class TeamChatOrchestrator:
    """Orchestrates multi-role IM group chat for Quick Chat ``team`` profile."""

    def __init__(self, loop: "BaseAgentLoop") -> None:
        self._loop = loop
        self._bg_tasks: dict[str, set[asyncio.Task[None]]] = {}

    def _resolve_role_runtime(self, role: str) -> tuple[LLMProvider, str]:
        factory = getattr(self._loop, "role_provider_factory", None)
        if callable(factory):
            try:
                provider, model, _candidates = factory(role)
                if provider is not None and model:
                    return provider, model
            except Exception as exc:  # noqa: BLE001
                logger.warning("Falling back to default provider for team role '{}': {}", role, exc)
        return self._loop.provider, self._loop.model

    def _build_supervisor_tools(self, state: _TurnState) -> ToolRegistry:
        tools = ToolRegistry()
        allowed_dir = state.workspace if self._loop.restrict_to_workspace else None
        tools.register(ReadFileTool(workspace=state.workspace, allowed_dir=allowed_dir))
        tools.register(ListDirTool(workspace=state.workspace, allowed_dir=allowed_dir))
        tools.register(GrepTool(workspace=state.workspace, allowed_dir=allowed_dir))
        tools.register(GlobTool(workspace=state.workspace, allowed_dir=allowed_dir))
        tools.register(_DelegateStudentTool(self, state))
        tools.register(_AskCriticTool(self, state))
        return tools

    def _build_student_tools(
        self,
        state: _TurnState,
        *,
        provider: LLMProvider,
        model: str,
        task_id: str,
        task_label: str,
    ) -> ToolRegistry:
        tools = self._loop.subagents._build_tools(
            state.workspace, "student", provider=provider, model=model
        )
        tools.register(_AskTeamTool(self, state, task_id=task_id, task_label=task_label))
        return tools

    def _build_critic_tools(
        self,
        state: _TurnState,
        *,
        provider: LLMProvider,
        model: str,
    ) -> ToolRegistry:
        return self._loop.subagents._build_tools(
            state.workspace, "critic", provider=provider, model=model
        )

    def _base_meta(
        self,
        state: _TurnState,
        *,
        speaker: str,
        speaker_model: str,
        message_kind: str,
        stream_id: str,
        task_id: str | None = None,
        task_label: str | None = None,
    ) -> dict[str, Any]:
        src_meta = state.msg.metadata or {}
        meta: dict[str, Any] = {
            "source": "ui",
            "loop_mode": str(src_meta.get("loop_mode") or "normal"),
            "agent_profile": "team",
            "team_group_chat": True,
            "turn_id": src_meta.get("turn_id"),
            "speaker": speaker,
            "speaker_model": speaker_model,
            "message_kind": message_kind,
            "stream_id": stream_id,
        }
        for key in ("project_id", "project_dir", "workflow_run_id", "workflow_module_type"):
            val = src_meta.get(key)
            if isinstance(val, str) and val:
                meta[key] = val
        if task_id:
            meta["task_id"] = task_id
        if task_label:
            meta["task_label"] = task_label
        return meta

    async def _emit_direct_bubble(
        self,
        state: _TurnState,
        *,
        speaker: str,
        content: str,
        message_kind: str,
        task_id: str | None = None,
        task_label: str | None = None,
    ) -> None:
        _, model = self._resolve_role_runtime(speaker)
        stream_id = f"{speaker}-{uuid.uuid4().hex[:8]}"
        meta = self._base_meta(
            state,
            speaker=speaker,
            speaker_model=model,
            message_kind=message_kind,
            stream_id=stream_id,
            task_id=task_id,
            task_label=task_label,
        )
        state.session.add_message(
            "assistant",
            content,
            speaker=speaker,
            speaker_model=model,
            message_kind=message_kind,
            **({"task_id": task_id} if task_id else {}),
            **({"task_label": task_label} if task_label else {}),
        )
        state.sessions_mgr.save(state.session)
        await self._loop.bus.publish_outbound(
            OutboundMessage(
                channel=state.msg.channel,
                chat_id=state.msg.chat_id,
                content=content,
                metadata=meta,
            )
        )

    async def _run_speaker(
        self,
        state: _TurnState,
        *,
        speaker: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: ToolRegistry,
        message_kind: str,
        suppress_sentinel: str | None = None,
        task_id: str | None = None,
        task_label: str | None = None,
        max_iterations: int | None = None,
    ) -> str | None:
        provider, model = self._resolve_role_runtime(speaker)
        stream_id = f"{speaker}-{uuid.uuid4().hex[:8]}"
        meta = self._base_meta(
            state,
            speaker=speaker,
            speaker_model=model,
            message_kind=message_kind,
            stream_id=stream_id,
            task_id=task_id,
            task_label=task_label,
        )
        hook = _TeamSpeakerHook(
            publish=self._loop.bus.publish_outbound,
            channel=state.msg.channel,
            chat_id=state.msg.chat_id,
            base_meta=meta,
            wants_stream=state.wants_stream,
            suppress_sentinel=suppress_sentinel,
        )
        effective_system = (
            f"{system_prompt}\n\n---\n\n{state.extra_system}"
            if state.extra_system and state.extra_system.strip()
            else system_prompt
        )
        full_messages = [{"role": "system", "content": effective_system}, *messages]
        runner = AgentRunner(provider)
        max_tool_chars = int(
            getattr(
                self._loop,
                "max_tool_result_chars",
                getattr(
                    getattr(self._loop, "subagents", None),
                    "max_tool_result_chars",
                    getattr(self._loop, "_TOOL_RESULT_MAX_CHARS", 16000),
                ),
            )
        )
        result = await runner.run(
            AgentRunSpec(
                initial_messages=full_messages,
                tools=tools,
                model=model,
                max_iterations=max_iterations or self._loop.max_iterations,
                max_tool_result_chars=max_tool_chars,
                temperature=self._loop.temperature,
                max_tokens=self._loop.max_tokens,
                reasoning_effort=self._loop.reasoning_effort,
                workspace=state.workspace,
                session_key=state.session_key,
                context_window_tokens=getattr(self._loop, "context_window_tokens", None),
                hook=hook,
            )
        )
        final_text = _strip_think(result.final_content)
        if suppress_sentinel and (
            hook.suppressed
            or not final_text
            or final_text.strip().upper().startswith(suppress_sentinel.upper())
        ):
            return None
        if not final_text:
            return None

        # If the provider did not stream tokens (or streaming was disabled),
        # deliver the complete bubble now.
        if not hook.streamed_any:
            await self._loop.bus.publish_outbound(
                OutboundMessage(
                    channel=state.msg.channel,
                    chat_id=state.msg.chat_id,
                    content=final_text,
                    metadata=meta,
                )
            )

        state.session.add_message(
            "assistant",
            final_text,
            speaker=speaker,
            speaker_model=model,
            message_kind=message_kind,
            **({"task_id": task_id} if task_id else {}),
            **({"task_label": task_label} if task_label else {}),
        )
        state.sessions_mgr.save(state.session)
        return final_text

    async def _run_student_chat(self, state: _TurnState) -> str | None:
        """Let Student reply naturally when directly mentioned by the User in chat."""
        provider, model = self._resolve_role_runtime("student")
        tools = self._loop.subagents._build_tools(
            state.workspace, "student", provider=provider, model=model
        )
        transcript = state.session.get_team_transcript(max_messages=40)
        history = format_team_history_for_role(transcript, perspective="student")
        return await self._run_speaker(
            state,
            speaker="student",
            system_prompt=_STUDENT_CHAT_SYSTEM_PROMPT.format(workspace=state.workspace),
            messages=history,
            tools=tools,
            message_kind="chat",
        )

    async def _run_student_task(
        self,
        state: _TurnState,
        *,
        task: str,
        label: str,
        task_id: str | None = None,
    ) -> str:
        tid = task_id or uuid.uuid4().hex[:8]
        state.student_ran = True
        provider, model = self._resolve_role_runtime("student")
        tools = self._build_student_tools(
            state, provider=provider, model=model, task_id=tid, task_label=label
        )
        transcript = state.session.get_team_transcript(max_messages=40)
        history = format_team_history_for_role(transcript, perspective="student")
        assignment = f"[Assigned task: {label}]\n{task}"
        if history and history[-1]["role"] == "user":
            history[-1]["content"] = f"{history[-1]['content']}\n\n{assignment}"
        else:
            history.append({"role": "user", "content": assignment})

        report = await self._run_speaker(
            state,
            speaker="student",
            system_prompt=_STUDENT_SYSTEM_PROMPT.format(workspace=state.workspace),
            messages=history,
            tools=tools,
            message_kind="task_report",
            task_id=tid,
            task_label=label,
        )
        return report or "Task finished without output."

    async def _spawn_student_async(
        self,
        state: _TurnState,
        *,
        task: str,
        label: str,
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        state.async_tasks.append(task_id)
        ack = (
            f"收到，我先在后台执行任务「{label}」，有疑问或完成后会直接在群里汇报。"
            if state.locale == "zh"
            else f"Got it — running '{label}' in the background. I'll post questions or the report right here."
        )
        await self._emit_direct_bubble(
            state,
            speaker="student",
            content=ack,
            message_kind="delegation",
            task_id=task_id,
            task_label=label,
        )

        async def _runner() -> None:
            try:
                report = await self._run_student_task(
                    state, task=task, label=label, task_id=task_id
                )
                if report:
                    await self._run_critic(
                        state,
                        focus=f"Review Student's completed background task '{label}'.",
                        silent_pass=True,
                    )
            except asyncio.CancelledError:
                logger.info("Background team Student task {} cancelled", task_id)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Background team Student task {} failed", task_id)
                await self._emit_direct_bubble(
                    state,
                    speaker="student",
                    content=f"Error running '{label}': {exc}",
                    message_kind="task_report",
                    task_id=task_id,
                    task_label=label,
                )

        bg = asyncio.create_task(_runner())
        bucket = self._bg_tasks.setdefault(state.session_key, set())
        bucket.add(bg)
        bg.add_done_callback(lambda t: self._cleanup_bg_task(state.session_key, t))
        return task_id

    def _cleanup_bg_task(self, session_key: str, task: asyncio.Task[None]) -> None:
        bucket = self._bg_tasks.get(session_key)
        if bucket is not None:
            bucket.discard(task)
            if not bucket:
                self._bg_tasks.pop(session_key, None)

    async def _ask_supervisor_for_student(
        self,
        state: _TurnState,
        *,
        question: str,
        context: str | None,
        task_label: str,
    ) -> str | None:
        transcript = state.session.get_team_transcript(max_messages=30)
        history = format_team_history_for_role(transcript, perspective="supervisor")
        prompt = (
            f"Student is working on '{task_label}' and asked: {question}"
            + (f"\nContext: {context}" if context else "")
            + "\nAnswer concisely if this is a technical/implementation decision, or reply [ESCALATE_USER] if the User should decide."
        )
        if history and history[-1]["role"] == "user":
            history[-1]["content"] = f"{history[-1]['content']}\n\n{prompt}"
        else:
            history.append({"role": "user", "content": prompt})

        return await self._run_speaker(
            state,
            speaker="supervisor",
            system_prompt=_SUPERVISOR_ANSWER_PROMPT,
            messages=history,
            tools=ToolRegistry(),
            message_kind="answer",
            suppress_sentinel=_ESCALATE_SENTINEL,
            max_iterations=2,
        )

    async def _ask_user_for_student(
        self,
        state: _TurnState,
        *,
        question: str,
        options: list[str] | None,
        context: str | None,
        task_id: str,
        task_label: str,
    ) -> str:
        if state.msg.channel != "ui":
            return "Error: interactive user questions are only supported in the MIRA UI."
        raw_q: dict[str, Any] = {
            "id": "q1",
            "header": task_label[:24] or "Student",
            "question": question,
            "kind": "single" if options else "text",
            "allow_custom": True,
            "required": True,
        }
        if options:
            raw_q["options"] = [
                {"label": str(opt).strip(), "value": str(opt).strip()}
                for opt in options
                if str(opt).strip()
            ]
        normalized = _normalize_questions([raw_q])
        payload: dict[str, Any] = {
            "kind": "question",
            "questions": normalized,
            "locale": state.locale,
            "speaker": "student",
            "task_id": task_id,
            "task_label": task_label,
        }
        if context and context.strip():
            payload["context"] = context.strip()[:1000]
        pending = INTERACTIONS.create(kind="question", session_id=state.msg.chat_id, payload=payload)
        payload["interaction_id"] = pending.id
        payload["created_at"] = pending.created_at
        try:
            await self._loop.bus.publish_outbound(
                OutboundMessage(
                    channel=state.msg.channel,
                    chat_id=state.msg.chat_id,
                    content="",
                    metadata={"_user_interaction": payload},
                )
            )
            answer = await INTERACTIONS.wait(pending.id, timeout=900.0)
        except asyncio.TimeoutError:
            INTERACTIONS.discard(pending.id)
            return "Error: the user did not answer in time. Continue safely with your best judgment or stop."
        except asyncio.CancelledError:
            INTERACTIONS.discard(pending.id)
            raise
        except RuntimeError as exc:
            return f"Error: {exc}"

        normalized_answer = _normalize_answer_payload(answer)
        rendered = json.dumps(normalized_answer, ensure_ascii=False)
        state.session.add_message(
            "user",
            f"[Answer to Student '{task_label}']: {rendered}",
            speaker="user",
        )
        state.sessions_mgr.save(state.session)
        return f"[User answered]: {rendered}"

    async def _run_critic(
        self,
        state: _TurnState,
        *,
        focus: str | None = None,
        silent_pass: bool = True,
    ) -> str | None:
        provider, model = self._resolve_role_runtime("critic")
        tools = self._build_critic_tools(state, provider=provider, model=model)
        transcript = state.session.get_team_transcript(max_messages=40)
        history = format_team_history_for_role(transcript, perspective="critic")
        directive = focus or (
            "Review the latest messages in this group chat. Speak up only if you spot a "
            "substantive flaw, unverified assumption, risky gap, or materially better alternative; "
            "otherwise output [PASS]."
            if silent_pass
            else "Share your concise review and suggestions on the current discussion."
        )
        if history and history[-1]["role"] == "user":
            history[-1]["content"] = f"{history[-1]['content']}\n\n[Review prompt]: {directive}"
        else:
            history.append({"role": "user", "content": directive})

        reply = await self._run_speaker(
            state,
            speaker="critic",
            system_prompt=_CRITIC_SYSTEM_PROMPT.format(
                silence_rule=_CRITIC_SILENT_RULE if silent_pass else _CRITIC_EXPLICIT_RULE,
                workspace=state.workspace,
            ),
            messages=history,
            tools=tools,
            message_kind="critique",
            suppress_sentinel=_PASS_SENTINEL if silent_pass else None,
            max_iterations=min(8, self._loop.max_iterations),
        )
        if reply is not None:
            state.critic_interventions += 1
        return reply

    async def handle_turn(
        self,
        *,
        msg: InboundMessage,
        session: Session,
        sessions_mgr: SessionManager,
        session_key: str,
        workspace: Path,
        extra_system: str | None = None,
    ) -> None:
        """Process one user message in multi-role Team group-chat mode."""
        meta = msg.metadata or {}
        wants_stream = bool(meta.get("_wants_stream"))
        state = _TurnState(
            msg=msg,
            session=session,
            sessions_mgr=sessions_mgr,
            session_key=session_key,
            workspace=workspace,
            wants_stream=wants_stream,
            locale=_detect_locale(msg.content),
            extra_system=extra_system,
        )

        # Record user turn with explicit speaker attribution.
        session.metadata["agent_profile"] = "team"
        session.add_message("user", msg.content, speaker="user")
        sessions_mgr.save(session)

        mentioned_role, cleaned_text = parse_mention(msg.content)

        if mentioned_role == "critic":
            await self._run_critic(
                state,
                focus=f"The user directly addressed you: {cleaned_text}",
                silent_pass=False,
            )
            return

        if mentioned_role == "student":
            reply = await self._run_student_chat(state)
            if (
                reply
                and len(reply.strip()) >= _MIN_CRITIC_REVIEW_CHARS
                and state.critic_interventions < state.max_critic_interventions
            ):
                await self._run_critic(
                    state,
                    focus="Review Student's reply above. Speak up only if there is a concrete flaw or risk; otherwise output [PASS].",
                    silent_pass=True,
                )
            return

        # Default or @supervisor: Supervisor leads, delegates execution to Student as needed.
        transcript = session.get_team_transcript(max_messages=50)
        sup_history = format_team_history_for_role(transcript, perspective="supervisor")
        sup_reply = await self._run_speaker(
            state,
            speaker="supervisor",
            system_prompt=_SUPERVISOR_SYSTEM_PROMPT.format(workspace=workspace),
            messages=sup_history,
            tools=self._build_supervisor_tools(state),
            message_kind="chat",
        )

        # Hybrid silent Critic observer: review substantive replies / deliverables
        # with hard cap to avoid spam or infinite loops.
        should_observe = (
            state.critic_interventions < state.max_critic_interventions
            and (
                state.student_ran
                or (sup_reply is not None and len(sup_reply.strip()) >= _MIN_CRITIC_REVIEW_CHARS)
            )
        )
        if should_observe:
            await self._run_critic(state, silent_pass=True)

    async def cancel_session(self, session_key: str, chat_id: str | None = None) -> int:
        """Cancel running background Student tasks and pending interactions for a session."""
        tasks = list(self._bg_tasks.pop(session_key, ()))
        cancelled = 0
        for task in tasks:
            if not task.done() and task.cancel():
                cancelled += 1
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if chat_id:
            INTERACTIONS.cancel_session(chat_id)
        return cancelled
