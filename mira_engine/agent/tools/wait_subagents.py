"""Tool that blocks until spawned subagents finish."""

import json
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from mira_engine.agent.tools.base import UNSET, Tool, turn_value

if TYPE_CHECKING:
    from mira_engine.agent.subagent import SubagentManager

DEFAULT_TIMEOUT_S = 1800
MAX_TIMEOUT_S = 4 * 3600


class WaitSubagentsTool(Tool):
    """Wait for subagents started with ``spawn`` and return their results."""

    def __init__(self, manager: "SubagentManager"):
        self._manager = manager
        self._session_key = "cli:direct"
        self._runtime_session_key: ContextVar[str | None] = ContextVar(
            "wait_subagents_session_key",
            default=UNSET,
        )

    def set_context(self, channel: str, chat_id: str) -> None:
        self.set_session_key(f"{channel}:{chat_id}")

    def set_session_key(self, session_key: str) -> None:
        self._session_key = session_key
        self._runtime_session_key.set(session_key)

    @property
    def name(self) -> str:
        return "wait_subagents"

    @property
    def description(self) -> str:
        return (
            "Wait until subagents started with spawn finish, then return each one's id, "
            "label, role, status (ok, error, stopped, cancelled, or running if the wait "
            "timed out), start and finish times, and full result. Use it as a barrier "
            "between phases: spawn several subagents in parallel, then wait for all of "
            "them before the next step. Results returned here are not reported again. "
            "Omit ids to wait for every subagent of this conversation not yet collected."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Subagent ids returned by spawn. Omit to wait for all.",
                },
                "timeout": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT_S,
                    "description": (
                        f"Seconds to wait at most (default {DEFAULT_TIMEOUT_S}). Subagents "
                        "still running then keep running and report when done."
                    ),
                },
            },
        }

    async def execute(
        self, ids: list[str] | None = None, timeout: int | None = None, **kwargs: Any
    ) -> str:
        session_key = turn_value(self._runtime_session_key, self._session_key)
        wait_s = min(max(int(timeout or DEFAULT_TIMEOUT_S), 1), MAX_TIMEOUT_S)
        results = await self._manager.wait(
            [str(i).strip() for i in ids or [] if str(i).strip()],
            session_key,
            wait_s,
        )
        if not results:
            return "No subagents to wait for in this conversation."
        return json.dumps({"subagents": results}, ensure_ascii=False, indent=2)
