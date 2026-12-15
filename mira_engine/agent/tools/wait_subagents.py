"""Tool that blocks until spawned subagents finish."""

import json
import re
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mira_engine.agent.tools.base import UNSET, Tool, turn_value

if TYPE_CHECKING:
    from mira_engine.agent.subagent import SubagentManager

DEFAULT_TIMEOUT_S = 1800
MAX_TIMEOUT_S = 4 * 3600
MAX_INLINE_RESULT_CHARS = 4_000
_HEAD_CHARS = 2_400
_TAIL_CHARS = 1_400


def compact_wait_for_history(content: str, cap: int) -> str | None:
    """Compact the payload, never cut a receipt or its JSON envelope in half.

    The character budget applies to previews; the bounded set of job ids,
    statuses and artifact references must survive even a very small budget.
    """
    try:
        rows = json.loads(content)["subagents"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        return None
    fields = ("id", "status", "role", "assignment", "stop_reason", "delivery", "full_result_path",
              "started_at", "finished_at", "duration_s", "iterations", "tool_attempts")
    summaries = [{key: row[key] for key in fields if key in row} for row in rows]
    payload = {"subagents": summaries}
    remaining = max(0, cap - len(json.dumps(payload, ensure_ascii=False))) // len(rows)
    for row, summary in zip(rows, summaries):
        if row.get("label"):
            summary["label"] = str(row["label"])[:80]
        # A successful structured job's result duplicates its delivery receipt.
        if not row.get("delivery") and isinstance(row.get("result"), str):
            summary["result"] = row["result"][:remaining]
            if row.get("result_truncated") or len(row["result"]) > remaining:
                summary["result_truncated"] = True
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _compact_subagent_record(
    record: dict[str, Any],
    *,
    workspace: Path | None,
    max_chars: int = MAX_INLINE_RESULT_CHARS,
) -> dict[str, Any]:
    """Keep coordinator context compact by capping oversized inline subagent results.

    When a subagent's report exceeds ``max_chars``, persist the full output under
    ``<workspace>/.mira/subagent-results/<id>.txt`` and return head + tail + file path.
    """
    item = dict(record)
    raw = item.get("result")
    if not isinstance(raw, str) or len(raw) <= max_chars:
        return item

    full_path: Path | None = None
    if workspace is not None:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(item.get("id") or "subagent")).strip("_") or "subagent"
        out_dir = workspace / ".mira" / "subagent-results"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            full_path = out_dir / f"{safe_id}.txt"
            full_path.write_text(raw, encoding="utf-8")
        except OSError:
            full_path = None

    omitted = len(raw) - (_HEAD_CHARS + _TAIL_CHARS)
    note = (
        f"\n\n[... {omitted} chars omitted; full subagent output saved to {full_path} — use read_file if needed ...]\n\n"
        if full_path is not None
        else f"\n\n[... {omitted} chars omitted ...]\n\n"
    )
    item["result"] = raw[:_HEAD_CHARS] + note + raw[-_TAIL_CHARS:]
    item["result_truncated"] = True
    item["full_result_chars"] = len(raw)
    if full_path is not None:
        item["full_result_path"] = str(full_path)
    return item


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
            "timed out), stop_reason, start and finish times, delivery receipt if submitted, "
            "and result summary (oversized results "
            "are persisted to disk with full_result_path). Use it as a barrier "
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
        workspace = getattr(self._manager, "workspace", None)
        compacted = [_compact_subagent_record(r, workspace=workspace) for r in results]
        return json.dumps({"subagents": compacted}, ensure_ascii=False, indent=2)
