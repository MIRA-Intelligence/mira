"""Spawn tool for creating background subagents."""

from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mira_engine.agent.harness.delivery import current_assignments
from mira_engine.agent.subagent import DELEGATE_ROLES
from mira_engine.agent.tools.base import UNSET, Tool, turn_value

if TYPE_CHECKING:
    from mira_engine.agent.subagent import SubagentManager


class SpawnTool(Tool):
    """Tool to spawn a subagent for background task execution."""

    def __init__(self, manager: "SubagentManager"):
        self._manager = manager
        self._origin_channel = "cli"
        self._origin_chat_id = "direct"
        self._session_key = "cli:direct"
        self._project_id: str | None = None
        self._project_dir: Path | None = None
        self._runtime_origin_channel: ContextVar[str | None] = ContextVar(
            "spawn_origin_channel",
            default=UNSET,
        )
        self._runtime_origin_chat_id: ContextVar[str | None] = ContextVar(
            "spawn_origin_chat_id",
            default=UNSET,
        )
        self._runtime_session_key: ContextVar[str | None] = ContextVar(
            "spawn_session_key",
            default=UNSET,
        )
        self._runtime_project_id: ContextVar[str | None] = ContextVar(
            "spawn_project_id",
            default=UNSET,
        )
        self._runtime_project_dir: ContextVar[Path | None] = ContextVar(
            "spawn_project_dir",
            default=UNSET,
        )
        self._team_mode: bool = True
        self._runtime_team_mode: ContextVar[bool | object] = ContextVar(
            "spawn_team_mode",
            default=UNSET,
        )

    def set_team_mode(self, enabled: bool) -> None:
        """Enable or hide Team-profile delegate roles (student/critic) for this turn."""
        self._runtime_team_mode.set(bool(enabled))

    def _is_team_mode(self) -> bool:
        return bool(turn_value(self._runtime_team_mode, self._team_mode))

    def set_context(self, channel: str, chat_id: str) -> None:
        """Set the origin context for subagent announcements."""
        self._origin_channel = channel
        self._origin_chat_id = chat_id
        self._session_key = f"{channel}:{chat_id}"
        self._runtime_origin_channel.set(channel)
        self._runtime_origin_chat_id.set(chat_id)
        self._runtime_session_key.set(f"{channel}:{chat_id}")

    def set_session_key(self, session_key: str) -> None:
        """Set the scoped session key used for cancellation and routing."""

        self._session_key = session_key
        self._runtime_session_key.set(session_key)

    def set_project_context(self, project_id: str, project_dir: str) -> None:
        """Set the current project for spawned subagents."""

        self._project_id = project_id
        self._project_dir = Path(project_dir)
        self._runtime_project_id.set(project_id)
        self._runtime_project_dir.set(Path(project_dir))

    def clear_project_context(self) -> None:
        """Clear the current project for spawned subagents."""

        self._project_id = None
        self._project_dir = None
        self._runtime_project_id.set(None)
        self._runtime_project_dir.set(None)

    def set_default_cwd(self, path: Path) -> None:
        """Pass this chat's directory to the worker without assigning a project."""
        self._runtime_project_dir.set(path)

    @property
    def name(self) -> str:
        return "spawn"

    @property
    def description(self) -> str:
        base = (
            "Spawn a subagent to handle a task in the background. "
            "Use this for complex or time-consuming tasks that can run independently. "
            "The subagent will complete the task and report back when done; to block "
            "until it does (e.g. a barrier before the next phase), call wait_subagents "
            "with the returned id."
        )
        if self._is_team_mode():
            return (
                base
                + " In team mode, pass role='student' for long experiments so it works as "
                "the team's executor."
            )
        return base

    @property
    def parameters(self) -> dict[str, Any]:
        props: dict[str, Any] = {
            "task": {
                "type": "string",
                "description": "The task for the subagent to complete",
            },
            "label": {
                "type": "string",
                "description": "Optional short label for the task (for display)",
            },
        }
        if self._is_team_mode():
            props["role"] = {
                "type": "string",
                "enum": list(DELEGATE_ROLES),
                "description": "Optional team role whose rules and tools the subagent follows.",
            }
        required = ["task"]
        if assignments := current_assignments():
            props["assignment"] = {
                "type": "string",
                "enum": list(assignments),
                "description": "Required workflow assignment, independent of any team role.",
            }
            required.append("assignment")
        return {
            "type": "object",
            "properties": props,
            "required": required,
        }

    async def execute(
        self, task: str, label: str | None = None, role: str | None = None,
        assignment: str | None = None, **kwargs: Any,
    ) -> str:
        """Spawn a subagent to execute the given task."""
        options = {}
        assignments = current_assignments()
        if assignments is None:
            return "Error: Workflow task list unavailable. Repair the stage manifest before spawning."
        if assignments:
            if not isinstance(assignment, str) or assignment not in assignments:
                return f"Error: assignment is required. Valid assignments: {', '.join(assignments)}."
            options["assignment"] = assignments[assignment]
        elif assignment is not None:
            return "Error: No workflow assignment is active for this stage."
        if not self._is_team_mode():
            role = None
        else:
            role = (role or "").strip().lower() or None
            if role is not None and role not in DELEGATE_ROLES:
                return f"Error: unknown role '{role}'. Valid roles: {', '.join(DELEGATE_ROLES)}."
        return await self._manager.spawn(
            task=task,
            label=label,
            role=role,
            origin_channel=turn_value(self._runtime_origin_channel, self._origin_channel),
            origin_chat_id=turn_value(self._runtime_origin_chat_id, self._origin_chat_id),
            session_key=turn_value(self._runtime_session_key, self._session_key),
            workspace=turn_value(self._runtime_project_dir, self._project_dir),
            project_id=turn_value(self._runtime_project_id, self._project_id),
            **options,
        )
