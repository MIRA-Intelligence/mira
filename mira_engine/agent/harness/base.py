"""Abstract ``WorkflowHarness`` control plane for stateful multi-stage workflows.

A ``WorkflowHarness`` moves multi-stage pipeline enforcement out of fragile
prompt prose into deterministic runtime lifecycle hooks:
- ``build_iteration_directive()`` injects a compact live status block each turn.
- ``execution_guard()`` enforces stage budgets, delegation rules, and marker integrity.
- ``on_tool_result()`` observes actual tool outcomes (e.g. successful ``spawn`` /
  ``wait_subagents``) rather than pre-execution guesses.
- ``on_subagent_finished()`` records host-verified specialist completion events.
- ``completion_guard()`` enforces stage/final verification gates while allowing
  explicit blocks or clarifying questions to reach the user.
- ``extra_tools()`` optionally mounts workflow-scoped deterministic tools only
  while the harness is active.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mira_engine.agent.harness.delivery import Assignments
from mira_engine.agent.hook import AgentHook, AgentHookContext
from mira_engine.agent.tools.base import Tool

WORKFLOW_DIRECTIVE_TAG = "[Workflow Harness Status]"


@dataclass(frozen=True)
class WorkflowStatus:
    """Point-in-time snapshot of an active workflow harness."""

    harness_name: str
    current_stage_id: str | None
    current_stage_title: str | None
    stage_index: int
    total_stages: int
    project_root: Path | None
    completed_markers: tuple[str, ...]
    is_complete: bool


@dataclass(frozen=True)
class SubagentCompletionEvent:
    """Host-observed completion payload emitted by ``SubagentManager``."""

    task_id: str
    label: str
    role: str | None
    status: str
    result: str
    started_at: float
    finished_at: float
    stop_reason: str | None = None
    assignment: str | None = None
    delivery: dict | None = None


class WorkflowHarness(ABC):
    """Abstract base class for deterministic multi-stage workflow harnesses."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable identifier of the workflow (e.g. declared in ``harness.yaml``)."""

    @abstractmethod
    def status_snapshot(self) -> WorkflowStatus:
        """Inspect current workflow progress and return an immutable snapshot."""

    @abstractmethod
    def build_iteration_directive(self) -> str | None:
        """Return a compact status directive for ``before_iteration``, or None."""

    async def execution_guard(self, tool_name: str, params: dict[str, Any]) -> str | None:
        """Return an error string to block a tool call, or None to allow."""
        return None

    async def on_tool_result(self, tool_name: str, params: dict[str, Any], result: str) -> None:
        """Observe a completed tool call and its result."""

    async def on_subagent_finished(self, event: SubagentCompletionEvent) -> None:
        """Observe a finished subagent spawned while this harness is active."""

    async def completion_guard(self, final_content: str | None) -> str | None:
        """Return a continuation prompt to reject premature completion, or None."""
        return None

    @property
    def completion_exhausted(self) -> bool:
        """True when the last rejection exhausted all allowed retries."""
        return False

    def assignments(self) -> Assignments | None:
        """Return named jobs, {} for ordinary spawn, or None for an invalid task list."""
        return {}

    def extra_tools(self) -> list[Tool]:
        """Return workflow-scoped tools to register while this harness is active."""
        return []

    def should_clear_on_turn_end(self, final_content: str | None) -> bool:
        """Return True when persisted harness state should be cleared after the turn."""
        return self.status_snapshot().is_complete

    @abstractmethod
    def to_metadata(self) -> dict[str, Any]:
        """Serialize minimal state into ``session.metadata['_active_harness']``."""


class WorkflowHarnessHook(AgentHook):
    """``AgentHook`` adapter connecting any ``WorkflowHarness`` into the agent loop."""

    def __init__(self, harness: WorkflowHarness) -> None:
        super().__init__()
        self.harness = harness

    async def before_iteration(self, context: AgentHookContext) -> None:
        if not context.messages or context.messages[0].get("role") != "system":
            return
        directive = self.harness.build_iteration_directive()
        if not directive:
            return
        content = str(context.messages[0].get("content") or "")
        marker = f"\n\n{WORKFLOW_DIRECTIVE_TAG}"
        if marker in content:
            base = content.split(marker, 1)[0]
            context.messages[0]["content"] = f"{base}\n\n{directive}"
        else:
            context.messages[0]["content"] = f"{content}\n\n{directive}"

    async def after_iteration(self, context: AgentHookContext) -> None:
        if not context.tool_calls or not context.tool_results:
            return
        for tool_call, result in zip(context.tool_calls, context.tool_results):
            params = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
            await self.harness.on_tool_result(tool_call.name, params, str(result or ""))
