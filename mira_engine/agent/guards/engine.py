"""Shared guard lifecycle. Each invocation, including each fork, owns one engine."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from mira_engine.agent.guard_context import ReadContext
from mira_engine.agent.guards.exploration import is_exploration
from mira_engine.agent.guards.progress import ProgressTracker, fingerprint
from mira_engine.agent.harness.guards import GlobalAntiDriftGuard
from mira_engine.agent.tools.filesystem import ReadFileText
from mira_engine.agent.tools.registry import BlockedToolResult, ToolTimeout
from mira_engine.observability import emit_event
from mira_engine.utils.runtime import repeated_external_lookup_error

if TYPE_CHECKING:
    from mira_engine.agent.harness.delivery import SubmitResultTool
    from mira_engine.agent.tools.registry import ToolRegistry
    from mira_engine.providers.base import ToolCallRequest


class Action(StrEnum):
    WARN = "warn"
    BLOCK = "block"
    STOP = "stop"
    FINALIZE = "finalize"
    SHADOW = "shadow"


@dataclass(frozen=True, slots=True)
class GuardDecision:
    action: Action
    reason: str
    guidance: str = ""


class AgentGuard(Protocol):
    """A policy can refuse an attempt or give feedback on an actual outcome."""

    def before_call(self, name: str, key: bytes) -> GuardDecision | None: ...

    def after_call(self, name: str, key: bytes, output: bytes) -> GuardDecision | None: ...


class ExactRepeatGuard:
    """Two equal observations, then a refused attempt, then a local stop.

    An active wait, user decision or new assignment is not a duplicate. A
    blocked call is not a new observation of the underlying resource.
    """

    _EXEMPT = frozenset(
        {
            "bg",
            "wait_subagents",
            "spawn",
            "consult",
            "ask_user",
            "present_mcp_form",
            "request_workflow_interaction",
            "submit_result",
            "web_fetch",
            "web_search",
        }
    )

    def __init__(self) -> None:
        self.last: tuple[bytes, bytes] | None = None
        self.previous_attempt: bytes | None = None
        self.count = 0

    def reset(self) -> None:
        self.last, self.count = None, 0
        self.previous_attempt = None

    def before_call(self, name: str, key: bytes) -> GuardDecision | None:
        # A parallel batch can be preflighted before the preceding *different*
        # read in that batch has returned. Track attempts separately from results.
        same_attempt = self.previous_attempt == key
        self.previous_attempt = key
        if (
            same_attempt
            and name not in self._EXEMPT
            and self.last
            and self.last[0] == key
            and self.count >= 2
        ):
            self.count += 1
            if self.count >= 4:
                return GuardDecision(
                    Action.STOP,
                    "tool_loop",
                    "已停止本回合：连续重复相同的工具调用，请利用已有结果或调整策略。\n"
                    "Tool loop guard: Stopped after repeated identical tool calls. "
                    "Use the previous result or change strategy before resuming.",
                )
            return GuardDecision(
                Action.BLOCK,
                "duplicate_call",
                "Duplicate tool call blocked: two identical results already available. "
                "Use them or change approach.",
            )
        return None

    def after_call(self, name: str, key: bytes, output: bytes) -> GuardDecision | None:
        if name in self._EXEMPT:
            self.last, self.count = None, 0
            return None
        pair = key, output
        self.count = self.count + 1 if self.last == pair else 1
        self.last = pair
        if self.count == 2:
            return GuardDecision(
                Action.WARN,
                "duplicate_result",
                "Duplicate call warning: two consecutive calls returned identical results. "
                "Use the existing evidence or change approach.",
            )
        return None


@dataclass
class BudgetManager:
    limit: int
    reserve: int = 1
    step: int = 0
    structured: bool = False

    @property
    def last(self) -> bool:
        # A one-shot invocation has no previous step to summarize.
        return (self.structured or self.limit > 1) and self.step >= self.limit

    @property
    def submitting(self) -> bool:
        # Only opted-in workflows reserve multiple submission steps.
        return self.structured and self.step > self.limit - self.reserve

    def reminder(self) -> GuardDecision | None:
        if self.last or self.submitting:
            text = (
                "Only submit_result can run. Submit the verified result now; "
                "if blocked, describe missing evidence without inventing it."
                if self.structured
                else "No more tools will run. Report what is done, what is still missing and the next step."
            )
            if self.last:
                return GuardDecision(Action.FINALIZE, "last_step", "Last step. " + text)
            return GuardDecision(
                Action.FINALIZE, "submission_window", "Reserved delivery steps. " + text
            )
        remaining = self.limit - self.step + 1
        if remaining == max(self.reserve + 1, (self.limit + 9) // 10) and self.limit >= 10:
            return GuardDecision(
                Action.FINALIZE,
                "reserve",
                f"{remaining} steps left including this step. Finish deliverables and validation "
                "now. The last step is reserved for the final result.",
            )
        if self.limit >= 10 and self.step in {self.limit * 6 // 10, self.limit * 8 // 10}:
            return GuardDecision(
                Action.WARN,
                "budget",
                f"{remaining} steps remaining. Prioritize missing deliverables over exploration.",
            )
        return None


_EXPLORATION_GUIDANCE = {
    "diagnose_failure": (
        "Three attempts returned the same error. Identify the failed prerequisite before retrying. "
        "Choose a different approach or report the specific blocker."
    ),
    "review_exploration": (
        "Review the evidence already gathered. If it answers the request, finish now. "
        "Otherwise take the smallest useful next action within scope."
    ),
    "focus_exploration": (
        "Before another lookup, identify the specific missing fact and how it changes the next action. "
        "Give a short progress update if needed. Avoid broad searches or unrelated changes."
    ),
    "stalled_exploration": (
        "Recent lookups keep returning the same evidence. Further lookups are paused for this step. "
        "Use existing results, answer the user or explain the precise blocker. Do not make a change "
        "merely to show progress."
    ),
}


class GuardEngine:
    """Govern both drivers without replacing their authorization or cancellation policies."""

    _TIMEOUT_PAUSE_THRESHOLD = 3

    def __init__(
        self,
        tools: ToolRegistry,
        *,
        workspace: Path | None,
        limit: int,
        delivery: SubmitResultTool | None = None,
        policies: tuple[AgentGuard, ...] | None = None,
    ) -> None:
        self.workspace = workspace
        self.delivery = delivery
        self.budget = BudgetManager(
            limit,
            min(limit, delivery.spec.reserve_finalization) if delivery else 1,
            structured=delivery is not None,
        )
        self.progress = ProgressTracker()
        self._pause_lookups_at = -1
        self.reads = ReadContext()
        self._last_read_id: str | None = None
        self.policies = policies if policies is not None else (ExactRepeatGuard(),)
        self._anti_drift = GlobalAntiDriftGuard(
            workspace=workspace,
            has_read_file=tools.has("read_file"),
            has_bg_tool=tools.has("bg"),
        )
        self.lookups: dict[str, int] = {}
        self._notes: dict[str, str] = {}
        self._rejections = 0
        self._exec_timeouts = 0
        self._pause_exec_through = -1
        self.stop: GuardDecision | None = None

    def _record(self, decision: GuardDecision) -> None:
        self.progress.signals[decision.reason] += 1
        emit_event(
            "agent.guard",
            reason=decision.reason,
            outcome=decision.action.value,
            count=self.budget.step,
        )
        if decision.action == Action.STOP:
            self.stop = decision
        if decision.action in (Action.WARN, Action.FINALIZE):
            self._notes[decision.reason] = decision.guidance

    def request(self, messages: list[dict], *, step: int, limit: int) -> list[dict]:
        self.budget.step = step
        self.budget.limit = limit
        if reminder := self.budget.reminder():
            self._record(reminder)
        if not (self.budget.last or self.budget.submitting):
            if reason := self.progress.exploration_checkpoint():
                if reason == "stalled_exploration":
                    self._pause_lookups_at = step
                self._record(GuardDecision(Action.WARN, reason, _EXPLORATION_GUIDANCE[reason]))
        if self._last_read_id and not any(
            m.get("tool_call_id") == self._last_read_id
            and isinstance(m.get("content"), ReadFileText)
            for m in messages
        ):
            self._reset_repeat()
        projected = self.reads.project(messages)
        if not self._notes:
            return projected
        # Model-only feedback, never append warnings to JSON tool results or
        # rewrite the system prefix, persisted history, or API tool definitions.
        note = "[Execution guard] " + " ".join(self._notes.values())
        self._notes.clear()
        return [*projected, {"role": "user", "content": note}]

    def checkpoint(self, message: str, workflow: dict[str, Any] | None) -> str:
        lines = [
            message,
            "",
            "### Resume Checkpoint",
            f"- Steps: {self.budget.step}/{self.budget.limit}; "
            f"tool attempts: {self.progress.calls}; blocked: {self.progress.blocked}.",
        ]
        if workflow:
            lines.append(
                f"- Workflow: `{workflow['harness_name']}`; next stage: `{workflow['current_stage']}`."
            )
            if root := workflow.get("project_root"):
                lines.append(f"- Project: `{root}`")
            if markers := workflow.get("completed_markers"):
                lines.append("- Recorded markers: " + ", ".join(markers))
        lines.append(
            "- Resume in this conversation with `continue`. Check outstanding work before retrying."
        )
        return "\n".join(lines)

    @property
    def submitted(self) -> bool:
        return self.delivery is not None and self.delivery.submitted

    def reject_submission(self) -> None:
        self._rejections += 1
        if self.delivery and self._rejections > self.delivery.spec.max_retries:
            self._record(
                GuardDecision(
                    Action.STOP,
                    "delivery_failed",
                    "No validated submission after the allowed retries.",
                )
            )

    def _reset_repeat(self) -> None:
        self._last_read_id = None
        self._notes.pop("duplicate_result", None)
        for policy in self.policies:
            if isinstance(policy, ExactRepeatGuard):
                policy.reset()

    def transition(self, stage: str | None) -> None:
        if stage != self.progress.stage:
            self._reset_repeat()
            self._reset_timeouts()
            self.progress.transition(stage)
            self._pause_lookups_at = -1

    def _reset_timeouts(self) -> None:
        self._exec_timeouts = 0
        self._pause_exec_through = -1
        self._notes.pop("exec_timeout", None)

    def _exec_timed_out(self) -> None:
        self._exec_timeouts += 1
        count = self._exec_timeouts
        note = "Foreground exec timed out." if count == 1 else f"{count} consecutive foreground exec timeouts."
        if count >= self._TIMEOUT_PAUSE_THRESHOLD:
            # Bound the pause even for a worker with only exec. Never relaunch
            # a command automatically: it may already have written output.
            self._pause_exec_through = self.budget.step + 1
            note += " Foreground exec is paused for one model step."
        note += " Check partial output before retrying; diagnose the cause or reduce the workload."
        if self._anti_drift.has_bg_tool:
            note += " If safe to restart, use background=true for long jobs and monitor with bg."
        self._record(GuardDecision(Action.WARN, "exec_timeout", note))

    def finish(self, reason: str) -> None:
        # No arguments, paths, content or raw model output in diagnostics.
        emit_event(
            "agent.guard.finished",
            reason=reason,
            count=self.progress.calls,
            phase="assignment" if self.delivery else "run",
            outcome="stopped" if self.stop else reason,
        )

    @staticmethod
    def tool_status(result: object) -> str:
        if isinstance(result, BlockedToolResult):
            return "blocked"
        if isinstance(result, str) and result.startswith("Error"):
            return "error"
        return "ok"

    async def before_tool(self, call: ToolCallRequest) -> str | None:
        name = call.name
        decision = self.stop
        if not decision and self.submitted:
            decision = GuardDecision(Action.BLOCK, "already_submitted", "Result already delivered.")
        if (
            not decision
            and (self.budget.last or self.budget.submitting)
            and not (self.delivery and name == "submit_result")
        ):
            reason = (
                "Only submit_result is allowed during delivery."
                if self.delivery
                else "No tools on the last step."
            )
            decision = GuardDecision(Action.BLOCK, "last_step_blocked", reason)
        if not decision:
            if (
                name == "read_file"
                and self._last_read_id
                and not self.reads.still_current(self._last_read_id)
            ):
                self._reset_repeat()
            key = fingerprint((name, call.arguments))
            for policy in self.policies:
                decision = policy.before_call(name, key)
                if decision is not None:
                    self._record(decision)
                    if decision.action in (Action.BLOCK, Action.STOP):
                        self.progress.observe(name, key, b"", "blocked")
                        return "Error: " + decision.guidance
            decision = None
            if isinstance(call.arguments, dict):
                if (
                    name == "exec"
                    and self.budget.step <= self._pause_exec_through
                    and call.arguments.get("background") is not True
                ):
                    decision = GuardDecision(
                        Action.BLOCK, "exec_timeout_pause",
                        "Foreground exec paused after consecutive timeouts. Inspect logs or partial output first.",
                    )
                elif self.budget.step == self._pause_lookups_at and is_exploration(name, call.arguments):
                    decision = GuardDecision(
                        Action.BLOCK, "exploration_pause",
                        "Lookup paused for this step after repeated evidence. Use the existing results.",
                    )
                elif reason := await self._anti_drift(name, call.arguments):
                    decision = GuardDecision(Action.BLOCK, "anti_drift", reason)
                elif reason := repeated_external_lookup_error(name, call.arguments, self.lookups):
                    decision = GuardDecision(Action.BLOCK, "external_lookup", reason)
        if not decision:
            return None
        if decision is not self.stop:
            self._record(decision)
        self.progress.observe(name, b"", b"", "blocked")
        return (
            decision.guidance
            if decision.guidance.startswith("Error")
            else "Error: " + decision.guidance
        )

    def after_tool(self, call: ToolCallRequest, result: Any, status: str) -> None:
        name = call.name
        self._last_read_id = call.id if isinstance(result, ReadFileText) else None
        key, output = fingerprint((name, call.arguments)), fingerprint(result)
        inspection = is_exploration(name, call.arguments)
        if status == "ok" and not inspection:
            self._pause_lookups_at = -1
        if signal := self.progress.observe(name, key, output, status, inspection=inspection):
            self._record(GuardDecision(Action.SHADOW, signal))
        if status == "blocked":
            return
        if name == "exec" and isinstance(result, ToolTimeout):
            self._exec_timed_out()
        elif self._exec_timeouts and status == "ok":
            self._reset_timeouts()
        if self.delivery and name == "submit_result" and not self.submitted:
            self.reject_submission()
        if isinstance(call.arguments, dict):
            signal = self.reads.observe(
                call.id, name, call.arguments, result, workspace=self.workspace
            )
            if signal:
                self._record(GuardDecision(Action.SHADOW, signal))
        for policy in self.policies:
            if decision := policy.after_call(name, key, output):
                self._record(decision)
