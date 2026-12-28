"""Bind workflow state to the current coordinator, including skills loaded mid-turn."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from mira_engine import deliveries
from mira_engine.agent.harness.base import SubagentCompletionEvent, WorkflowHarness
from mira_engine.agent.harness.declarative import (
    DeclarativeWorkflowHarness,
    load_workflow_harness,
    restore_workflow_harness,
)
from mira_engine.agent.harness.delivery import assignment_scope
from mira_engine.agent.skills import RECOVERY_SKILL_DIR
from mira_engine.agent.tools.skill import skill_loaded_scope

if TYPE_CHECKING:
    from mira_engine.agent.skill_turn import TurnSkills
    from mira_engine.agent.skills import SkillsLoader
    from mira_engine.agent.subagent import SubagentManager, SubagentRecord
    from mira_engine.agent.tools.base import Tool
    from mira_engine.agent.tools.registry import ToolRegistry
    from mira_engine.channels.ui import UiChannel


class WorkflowTurn:
    def __init__(self, workspace: Path, metadata: dict[str, Any]) -> None:
        self.workspace = workspace
        self.recovery_ui: UiChannel | None = None
        self.active: WorkflowHarness | None = None
        self.extras: dict[str, Tool] = {}
        self._attachments: list[dict] = []
        saved = metadata.get("_active_harness")
        if isinstance(saved, dict):
            # All markers can exist while the completion gate is still pending.
            self._activate(restore_workflow_harness(saved, workspace=workspace))

    def _activate(self, harness: WorkflowHarness | None) -> None:
        if harness is None or (self.active and self.active.name == harness.name):
            return
        self.active = harness
        self._attachments.clear()
        self.extras.clear()
        self.extras.update((tool.name, tool) for tool in harness.extra_tools())

    def enable_recovery(self, ui: UiChannel | None, skills: SkillsLoader, turn: TurnSkills) -> None:
        self.recovery_ui = ui
        name = RECOVERY_SKILL_DIR.name
        if ui and (name in turn.selected or name in turn.continued):
            # A preloaded or continued skill will not trigger the skill tool callback.
            if skills.load_skill(name) and skills._skill_path(name) == RECOVERY_SKILL_DIR / "SKILL.md":
                self.load_recovery(name, RECOVERY_SKILL_DIR)

    def load_recovery(self, name: str, directory: Path) -> None:
        if self.recovery_ui is None or name != RECOVERY_SKILL_DIR.name or self.active:
            return
        if directory.resolve() == RECOVERY_SKILL_DIR.resolve():
            from mira_engine.agent.tools.recovery import RecoveryTool

            for single in (False, True):
                tool = RecoveryTool(self.recovery_ui, single=single)
                self.extras[tool.name] = tool

    def load(self, name: str, directory: Path) -> None:
        if name == RECOVERY_SKILL_DIR.name:
            self.load_recovery(name, directory)
            return
        self._activate(
            load_workflow_harness(directory, workspace=self.workspace, fallback_name=name)
        )

    def checkpoint(self) -> dict[str, Any] | None:
        return self.active.to_metadata() if self.active else None

    def track_attachments(self, cards: list[dict]) -> None:
        if not isinstance(self.active, DeclarativeWorkflowHarness) or not self.active.spec.completion_gate:
            return
        for card in cards:
            if card["kind"] == "mcp_bundle":
                card["verification"] = "pending"
                self._attachments.append(card.copy())

    def persist(self, metadata: dict[str, Any], final: str | None) -> None:
        if self.active is not None:
            passed = self.active.should_clear_on_turn_end(final)
            if passed:
                metadata.pop("_active_harness", None)
            else:
                metadata["_active_harness"] = self.active.to_metadata()
            if self._attachments:
                try:
                    deliveries.record_checks(metadata, self.active, passed, self._attachments)
                except Exception:
                    # An unreadable or absent proof cannot change the workflow outcome.
                    logger.debug("Attachment verification evidence unavailable")

    async def _guard(self, name: str, params: dict[str, Any]) -> str | None:
        if self.active:
            return await self.active.execution_guard(name, params)
        return None

    async def _finished(self, record: SubagentRecord) -> None:
        if self.active:
            await self.active.on_subagent_finished(
                SubagentCompletionEvent(
                    task_id=record.task_id,
                    label=record.label,
                    role=record.role,
                    status=record.status,
                    result=record.result,
                    started_at=record.started_at,
                    finished_at=record.finished_at or record.started_at,
                    assignment=record.assignment,
                    stop_reason=record.stop_reason,
                    delivery=record.delivery,
                )
            )

    @contextmanager
    def bind(self, tools: ToolRegistry, manager: SubagentManager | None):
        listener = manager.completion_scope(self._finished) if manager else nullcontext()
        token = current_workflow.set(self)
        try:
            with (
                tools.extra_tools(self.extras),
                tools.with_execution_guard(self._guard),
                skill_loaded_scope(self.load),
                assignment_scope(lambda: self.active.assignments() if self.active else {}),
                listener,
            ):
                yield
        finally:
            current_workflow.reset(token)


current_workflow: ContextVar[WorkflowTurn | None] = ContextVar("current_workflow", default=None)
