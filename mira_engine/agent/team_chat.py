"""Unified multi-role Team presentation layer, mention routing, and silent Critic observer.

Team mode runs inside ``BaseAgentLoop`` — NOT as a separate orchestrator loop —
so Supervisor, Student, and Critic automatically share every main-loop
capability (skills, workflow harnesses, anti-drift guards, MCP, memory,
``ask_user``, ``bg``, ``spawn``/``wait_subagents``, and 429 checkpoints).

This module provides the thin multi-speaker projection primitives layered on top
of ``BaseAgentLoop`` and ``SubagentManager``:
- ``parse_mention``: route ``@Supervisor`` / ``@Critic`` / ``@Student`` mentions.
- ``format_team_history_for_role``: render shared multi-speaker transcripts from
  one participant's perspective without breaking provider role alternation.
- ``TeamSpeakerHook``: stream deltas & tool hints with ``speaker``/``stream_id``
  metadata and optional ``[PASS]`` sentinel suppression for the silent Critic.
- ``TeamPresentationContext``: scoped onto ``SubagentManager`` so ``spawn`` and
  ``consult`` calls project visible Student/Critic bubbles into the group chat.
- ``run_silent_critic_observer``: post-turn read-only Critic check that stays
  completely silent on ``[PASS]`` and speaks only on concrete flaws/risks.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from mira_engine.agent.hook import AgentHook, AgentHookContext
from mira_engine.agent.runner import AgentRunner, AgentRunSpec
from mira_engine.bus.events import OutboundMessage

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
_DEFAULT_MAX_CRITIC_INTERVENTIONS = 1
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
        speaker = str(item.get("speaker") or "user").strip().lower()
        task_label = item.get("task_label")
        if speaker == perspective:
            role = "assistant"
            text = content
        else:
            role = "user"
            label = _SPEAKER_LABELS.get(speaker, speaker.title())
            if speaker == "student" and isinstance(task_label, str) and task_label.strip():
                label = f"{label} ({task_label.strip()})"
            text = f"[{label}]: {content}"

        if messages and messages[-1]["role"] == role:
            messages[-1]["content"] = f"{messages[-1]['content']}\n\n{text}"
        else:
            messages.append({"role": role, "content": text})

    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    return messages


def _strip_think(text: str | None) -> str:
    if not text:
        return ""
    return _THINK_BLOCK_RE.sub("", text).strip()


def _format_tool_hint(tool_calls: list[Any]) -> str:
    parts: list[str] = []
    for tc in tool_calls:
        name = getattr(tc, "name", None) or "tool"
        args = getattr(tc, "arguments", None) or {}
        if not isinstance(args, dict):
            parts.append(name)
            continue
        if name == "read_file" and isinstance(args.get("path"), str) and args["path"]:
            parts.append(f"read {args['path']}")
            continue
        if name == "spawn":
            label = args.get("label") or args.get("task")
            if isinstance(label, str) and label.strip():
                short = f"{label[:36]}…" if len(label) > 36 else label
                parts.append(f'spawn("{short}")')
                continue
        val = next(iter(args.values()), None)
        if isinstance(val, str) and val:
            short = f"{val[:36]}…" if len(val) > 36 else val
            parts.append(f'{name}("{short}")')
        else:
            parts.append(name)
    return ", ".join(parts)


class TeamSpeakerHook(AgentHook):
    """Streams one team speaker's tokens & tool hints with ``speaker``/``stream_id`` metadata.

    When ``suppress_sentinel`` is set (e.g. ``"[PASS]"`` for the silent Critic),
    leading characters are buffered until output either matches the sentinel
    (suppressing all stream output cleanly) or diverges from it.
    """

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
        self._buffering = bool(self._sentinel)
        self._buffer = ""
        self._suppressed = False
        self._streamed_any = False
        self._in_think = False
        self._think_buf = ""

    @property
    def suppressed(self) -> bool:
        return self._suppressed

    @property
    def streamed_any(self) -> bool:
        return self._streamed_any

    def wants_streaming(self) -> bool:
        return self._wants_stream

    def _strip_think_delta(self, delta: str) -> str:
        self._think_buf += delta
        out: list[str] = []
        while self._think_buf:
            if self._in_think:
                end = self._think_buf.find("</think>")
                if end == -1:
                    if len(self._think_buf) > 16:
                        self._think_buf = self._think_buf[-16:]
                    break
                self._think_buf = self._think_buf[end + 8:]
                self._in_think = False
            else:
                start = self._think_buf.find("<think>")
                if start == -1:
                    if "<" in self._think_buf[-7:]:
                        cut = self._think_buf.rfind("<")
                        out.append(self._think_buf[:cut])
                        self._think_buf = self._think_buf[cut:]
                    else:
                        out.append(self._think_buf)
                        self._think_buf = ""
                    break
                out.append(self._think_buf[:start])
                self._think_buf = self._think_buf[start + 7:]
                self._in_think = True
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
        self._buffering = False
        to_send = self._buffer
        self._buffer = ""
        await self._emit_delta(to_send)

    async def on_stream_end(self, context: AgentHookContext, *, resuming: bool) -> None:
        if resuming:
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
class TeamPresentationContext:
    """Turn-scoped presentation context shared between ``BaseAgentLoop`` and ``SubagentManager``."""

    channel: str
    chat_id: str
    session: "Session"
    sessions_mgr: "SessionManager"
    wants_stream: bool
    loop_mode: str = "normal"
    turn_id: str | None = None
    project_id: str | None = None
    project_dir: str | None = None
    workflow_run_id: str | None = None
    workflow_module_type: str | None = None
    max_critic_interventions: int = _DEFAULT_MAX_CRITIC_INTERVENTIONS
    critic_interventions: int = 0
    delegate_ran: bool = False
    turn_finished: bool = False
    mid_turn_bubbles: list[dict[str, Any]] = field(default_factory=list)

    def bubble_meta(
        self,
        *,
        speaker: str,
        speaker_model: str,
        message_kind: str,
        stream_id: str,
        task_id: str | None = None,
        task_label: str | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "source": "ui" if self.channel == "ui" else self.channel,
            "loop_mode": self.loop_mode,
            "agent_profile": "team",
            "team_group_chat": True,
            "speaker": speaker,
            "speaker_model": speaker_model,
            "message_kind": message_kind,
            "stream_id": stream_id,
        }
        if self.turn_id:
            meta["turn_id"] = self.turn_id
        if self.project_id:
            meta["project_id"] = self.project_id
        if self.project_dir:
            meta["project_dir"] = self.project_dir
        if self.workflow_run_id:
            meta["workflow_run_id"] = self.workflow_run_id
            meta["workflow_module_type"] = self.workflow_module_type
        if task_id:
            meta["task_id"] = task_id
        if task_label:
            meta["task_label"] = task_label
        return meta

    def record_bubble(
        self,
        *,
        speaker: str,
        speaker_model: str,
        content: str,
        message_kind: str,
        task_id: str | None = None,
        task_label: str | None = None,
    ) -> None:
        """Record a delegate bubble in chronological order in the shared session."""
        entry: dict[str, Any] = {
            "role": "assistant",
            "content": content,
            "speaker": speaker,
            "speaker_model": speaker_model,
            "message_kind": message_kind,
        }
        if task_id:
            entry["task_id"] = task_id
        if task_label:
            entry["task_label"] = task_label

        if not self.turn_finished:
            self.mid_turn_bubbles.append(entry)
        else:
            extra = {k: v for k, v in entry.items() if k not in ("role", "content")}
            self.session.add_message("assistant", content, **extra)
            self.sessions_mgr.save(self.session)


def team_turn_system_prompt(
    speaker: str,
    *,
    workspace: Path,
    direct_mention: bool = False,
) -> str:
    """Compact role overlay injected into ``BaseAgentLoop`` for Team profile turns."""
    if speaker == "critic":
        return (
            "## Team Group Chat Role: Critic (Read-Only Reviewer)\n"
            "You are **Critic**, a sharp, constructive, read-only reviewer in a 3-role team chat "
            "(User, Supervisor, Student, Critic). Inspect files read-only as needed and give a "
            "direct, concise review highlighting strengths, key risks/flaws, and concrete suggestions. "
            f"Speak in the user's language. Workspace: {workspace}"
        )
    if speaker == "student":
        if direct_mention:
            return (
                "## Team Group Chat Role: Student (Direct Conversation)\n"
                "You are **Student**, an active hands-on execution specialist in a 3-role team chat. "
                "The User addressed you directly — match their intent: if they ask for your opinion, "
                "perspective, or trade-offs, answer conversationally first WITHOUT running unnecessary "
                "shell commands or editing files. Only run tools when explicitly asked to execute, "
                f"build, test, or verify something. Speak in the user's language. Workspace: {workspace}"
            )
        return (
            "## Team Group Chat Role: Student (Executor)\n"
            "You are **Student**, executing tasks for the team with full workspace tools. "
            f"Report concise, evidence-based results with file paths. Workspace: {workspace}"
        )
    return (
        "## Team Group Chat Role: Supervisor (Coordinator)\n"
        "You are **Supervisor**, leading a 3-role team chat with **User**, **Student** (executor), "
        "and **Critic** (read-only reviewer). Use `consult(role='student'|'critic')` or "
        "`spawn(role='student')` + `wait_subagents` when delegating hands-on execution or requesting "
        "reviews. Student and Critic speak visibly in their own bubbles, so synthesize decisions and "
        "next steps concisely instead of repeating their full output verbatim. "
        f"Speak in the user's language. Workspace: {workspace}"
    )


_SILENT_CRITIC_SYSTEM_PROMPT = """You are **Critic**, a sharp, constructive, read-only reviewer observing a 3-role team chat with **User**, **Supervisor**, and **Student**.

Your role:
- You can inspect workspace files read-only (`read_file`, `list_dir`, `grep`, `glob`, `web_search`, `web_fetch`) to verify claims.
- Speak in the user's language. Keep interventions brief, specific, and high-signal (concrete flaw, missing control/edge case, risky assumption, factual error, or clearly better alternative).
- **CRITICAL SILENCE RULE**: You are observing silently. If the latest reply or deliverable is reasonable and you have NO substantive objection, blind spot, factual doubt, or materially better suggestion, output ONLY the exact token `[PASS]` and nothing else. Never chime in just to agree, praise, or restate.
- Workspace directory: {workspace}
"""


async def run_silent_critic_observer(
    loop: "BaseAgentLoop",
    *,
    presentation: TeamPresentationContext,
    workspace: Path,
    latest_text: str | None,
    max_iterations: int = 6,
    project_instructions: str | None = None,
) -> str | None:
    """Post-turn read-only Critic observer; silent on ``[PASS]``, emits bubble on concrete flaws."""
    if presentation.critic_interventions >= presentation.max_critic_interventions:
        return None
    if not presentation.delegate_ran and len((latest_text or "").strip()) < _MIN_CRITIC_REVIEW_CHARS:
        return None

    provider, model, _ = loop.subagents._resolve_role("critic")
    tools = loop.subagents._build_tools(workspace, "critic", provider=provider, model=model)
    transcript = presentation.session.get_team_transcript(max_messages=40)
    history = format_team_history_for_role(transcript, perspective="critic")
    directive = (
        "Review the latest messages in this group chat. Speak up only if you spot a "
        "substantive flaw, unverified assumption, risky gap, or materially better alternative; "
        "otherwise output [PASS]."
    )
    if history and history[-1]["role"] == "user":
        history[-1]["content"] = f"{history[-1]['content']}\n\n[Review prompt]: {directive}"
    else:
        history.append({"role": "user", "content": directive})

    stream_id = f"critic-{uuid.uuid4().hex[:8]}"
    meta = presentation.bubble_meta(
        speaker="critic",
        speaker_model=model,
        message_kind="critique",
        stream_id=stream_id,
    )
    hook = TeamSpeakerHook(
        publish=loop.bus.publish_outbound,
        channel=presentation.channel,
        chat_id=presentation.chat_id,
        base_meta=meta,
        wants_stream=presentation.wants_stream,
        suppress_sentinel=_PASS_SENTINEL,
    )
    system = _SILENT_CRITIC_SYSTEM_PROMPT.format(workspace=workspace)
    if isinstance(project_instructions, str) and project_instructions.strip():
        system += "\n\n" + project_instructions.strip()
    full_messages = [{"role": "system", "content": system}, *history]
    runner = AgentRunner(provider)
    max_tool_chars = int(
        getattr(
            loop,
            "max_tool_result_chars",
            getattr(loop.subagents, "max_tool_result_chars", 16000),
        )
    )
    result = await runner.run(
        AgentRunSpec(
            initial_messages=full_messages,
            tools=tools,
            model=model,
            max_iterations=min(max_iterations, loop.max_iterations),
            max_tool_result_chars=max_tool_chars,
            temperature=0.1,
            max_tokens=loop.max_tokens,
            reasoning_effort=loop.reasoning_effort,
            workspace=workspace,
            context_window_tokens=getattr(loop, "context_window_tokens", None),
            hook=hook,
        )
    )
    final_text = _strip_think(result.final_content)
    if (
        hook.suppressed
        or not final_text
        or final_text.strip().upper().startswith(_PASS_SENTINEL)
    ):
        return None

    presentation.critic_interventions += 1
    if not hook.streamed_any:
        await loop.bus.publish_outbound(
            OutboundMessage(
                channel=presentation.channel,
                chat_id=presentation.chat_id,
                content=final_text,
                metadata=meta,
            )
        )
    presentation.record_bubble(
        speaker="critic",
        speaker_model=model,
        content=final_text,
        message_kind="critique",
    )
    return final_text
