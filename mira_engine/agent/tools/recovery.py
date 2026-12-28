"""Turn-scoped tools for the trusted recovery skill. No shell or external interpreter."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mira_engine import workspace_recovery as recovery
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.interactions import AskUserTool
from mira_engine.config.paths import get_runtime_dir
from mira_engine.security import outbound

if TYPE_CHECKING:
    from mira_engine.channels.ui import UiChannel


class RecoveryTool(Tool):
    def __init__(self, ui: UiChannel, *, single: bool):
        self.ui = ui
        self.single = single

    @property
    def name(self) -> str:
        return "restore_workspace_item" if self.single else "recover_workspace"

    @property
    def description(self) -> str:
        return (
            (
                "Recover one identified Mira project folder or quick-chat event log without batch discovery."
                if self.single
                else "Recover projects and chats from a legacy Mira workspace into the active workspace."
            )
            + " Preview is read-only. Restore asks the local user to select items. Never overwrite originals."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        props = {
            "source": {
                "type": "string",
                "description": "User-specified absolute path of the old workspace.",
            },
            "action": {"type": "string", "enum": ["preview", "restore"]},
        }
        if self.single:
            props["relative_path"] = {
                "type": "string",
                "description": "One relative project folder or session JSONL.",
            }
        return {
            "type": "object",
            "properties": props,
            "required": list(props),
            "additionalProperties": False,
        }

    def _scope(self, source: Path) -> Path:
        turn = outbound.get_turn()
        ui = self.ui
        if (
            turn.channel != "ui"
            or not turn.attended
            or not turn.chat_id
            or turn.sensitive
            or not ui._custom_project_dirs_allowed()
            or (turn.project_dir and ui.restrict_to_workspace)
        ):
            raise recovery.RecoveryError("requires_attended_local_non_private_chat")
        if (
            not source.is_absolute()
            or source == source.parent
            or source.anchor.startswith(("//", "\\\\"))
        ):
            raise recovery.RecoveryError("local_absolute_path_required")
        dest = ui.projects_root
        if (
            ui.workspace is None
            or ui.workspace.resolve() != dest
            or ui.project_registry.projects_root != dest
            or ui._runtime_update_lock.locked()
        ):
            raise recovery.RecoveryError("workspace_not_settled")
        resolved, err = ui._resolve_probe_path(str(source))
        if err or resolved != source:
            raise recovery.RecoveryError("outside_allowed_scope_or_link")
        for path in (source, dest):
            recovery._check(path)
            if not path.is_dir():
                raise recovery.RecoveryError("directory_unavailable")
        return dest

    async def _choose(
        self, source: Path, dest: Path, items: list[recovery.Item]
    ) -> list[recovery.Item]:
        # Only a user interaction response can authorize writes. No model-supplied 'confirm' parameter.
        ask = AskUserTool(self.ui.bus.publish_outbound)
        ask.set_context("ui", outbound.get_turn().chat_id)
        options = [{"label": "取消恢复", "value": "cancel"}]
        for i, item in enumerate(items):
            kind = "项目" if item.kind == "project" else "快速对话"
            label = f"{kind} · {item.ident} · {item.path.relative_to(source)}"
            options.append({"label": label, "value": str(i)})
        answer = await ask.execute(
            questions=[
                {
                    "id": "recover",
                    "kind": "multi",
                    "question": f"从 {source} 恢复到 {dest}，允许添加哪些条目？",
                    "options": options,
                    "allow_custom": False,
                }
            ],
            context="保留原件，仅添加勾选项。可能包含之前主动移除的对话，请核对来源。选择取消将不执行任何恢复。",
        )
        if answer.startswith("Error"):
            raise recovery.RecoveryError("confirmation_unavailable_or_expired")
        selected = json.loads(answer).get("answers", {}).get("recover")
        allowed = {o["value"] for o in options[1:]}
        if not isinstance(selected, list) or not all(
            isinstance(i, str) and i in allowed for i in selected
        ):
            return []
        chosen = set(selected)
        return [item for i, item in enumerate(items) if str(i) in chosen]

    async def execute(
        self, source: str, action: str, relative_path: str | None = None, **kwargs: Any
    ) -> str:
        if action not in ("preview", "restore") or self.single != bool(relative_path) or kwargs:
            return "Error: supply the original workspace and only the parameters of this recovery tool."
        root = Path(source)
        try:
            dest = self._scope(root)
            bindings = recovery.current_bindings(self.ui)
            if self.single:
                # Explicit mapping must still work if the batch scanner or planner failed.
                try:
                    item = await asyncio.to_thread(
                        recovery.map_item, root, dest, relative_path, *bindings
                    )
                    ready, skipped = [item], Counter()
                except recovery.RecoveryError as exc:
                    ready, skipped = [], Counter({str(exc): 1})
            else:
                ready, skipped = await asyncio.to_thread(recovery.plan, root, dest, *bindings)
            summary = {"eligible": Counter(i.kind for i in ready), "skipped": skipped}
            if action == "preview" or not ready:
                return json.dumps(
                    {"status": "preview" if action == "preview" else "nothing_to_add", **summary}
                )
            selected = await self._choose(root, dest, ready)
            if not selected:
                return json.dumps({"status": "cancelled", "restored": {}})
            restored, failed, unverified = Counter(), Counter(), Counter()
            project_histories = 0
            backup = get_runtime_dir() / "recovery" / uuid.uuid4().hex
            for item in selected:
                try:
                    if self._scope(root) != dest:
                        raise recovery.RecoveryError("workspace_changed")
                    scratch, staged = await asyncio.to_thread(
                        recovery.prepare_copy, item, root, dest
                    )
                    with scratch:
                        if self._scope(root) != dest:
                            raise recovery.RecoveryError("workspace_changed")
                        recovery.publish(self.ui, item, staged, backup)
                    index = (
                        self.ui.organization_store.path
                        if item.kind == "chat"
                        else self.ui.project_registry.workspace_path
                    )
                    try:
                        has_history = await asyncio.to_thread(recovery.verify_index, item, index)
                    except (OSError, KeyError, ValueError, TypeError, RuntimeError, OverflowError):
                        unverified[item.kind] += 1
                    else:
                        restored[item.kind] += 1
                        if item.kind == "project" and has_history:
                            project_histories += 1
                except recovery.RecoveryError as exc:
                    failed[str(exc)] += 1
                except (OSError, KeyError, ValueError, TypeError, RuntimeError, OverflowError):
                    failed["copy_or_index_failed"] += 1
            return json.dumps(
                {
                    "status": "incomplete" if failed or skipped or unverified else "complete",
                    "unverified": unverified,
                    "project_histories": project_histories,
                    "restored": restored,
                    "failed": failed,
                    "not_selected": len(ready) - len(selected),
                    "index_backup": backup.name if backup.exists() else None,
                    **summary,
                }
            )
        except recovery.RecoveryError as exc:
            return f"Error: {exc}. No permission to change scope. Check the workspace and previous results."
        except (OSError, KeyError, ValueError, TypeError, RuntimeError, OverflowError):
            return "Error: local recovery could not finish. Check results, then use the documented individual mapping."
