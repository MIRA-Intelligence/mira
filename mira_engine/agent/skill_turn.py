"""Per-turn skill handling shared by the base and research agent loops.

Only always-on skills belong in the system prompt. For on-demand skills:
- skills the user selected in the UI are loaded through a synthetic `skill`
  tool call appended after the user message, so the body enters the
  conversation once and is persisted with the session;
- after a history boundary, recover a continuing task once through the same
  persisted message protocol, with a distinct audit source;
- keyword routing only names likely-relevant skills in the runtime context;
  the model decides whether to call the `skill` tool.
"""

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mira_engine.agent.skills import SKILL_BASE_DIR_PREFIX, SKILL_TOOL_NAME, SkillsLoader
from mira_engine.utils.helpers import build_assistant_message

MAX_SELECTED_SKILLS = 8
MAX_INVOKED_SKILLS = 10
RESTORE_SKILL_CHARS = 20_000
RESTORE_TOTAL_CHARS = 40_000


@dataclass
class TurnSkills:
    selected: list[str] = field(default_factory=list)
    injected: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    continued: list[str] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    suggested: list[str] = field(default_factory=list)
    mandatory_hint: str = ""
    synthetic_messages: list[dict[str, Any]] = field(default_factory=list)


def _call_arguments(call: dict[str, Any]) -> dict[str, Any]:
    raw = (call.get("function") or {}).get("arguments")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _skill_calls(messages: list[dict[str, Any]]) -> dict[str, str]:
    calls = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            if (call.get("function") or {}).get("name") == SKILL_TOOL_NAME and call.get("id"):
                name = str(_call_arguments(call).get("skill") or "").strip().lstrip("/")
                if name:
                    calls[call["id"]] = name
    return calls


def _is_instruction(message: dict[str, Any]) -> bool:
    return (
        message.get("role") == "tool" and message.get("name") == SKILL_TOOL_NAME
        and isinstance(message.get("content"), str) and message["content"].startswith(SKILL_BASE_DIR_PREFIX)
    )


def invoked_skill_names(messages: list[dict[str, Any]]) -> list[str]:
    """Successful skill calls in call order."""
    loaded_ids = {m.get("tool_call_id") for m in messages if _is_instruction(m)}
    return [name for key, name in _skill_calls(messages).items() if key in loaded_ids]


def scoped_skill_history(history: list[dict[str, Any]], active: set[str]) -> list[dict[str, Any]]:
    """Keep tool pairs and artifacts intact. Only the model's view of stale instructions changes."""
    calls = _skill_calls(history) if active else {}
    result = list(history)
    remaining = active.copy()
    for index in reversed(range(len(history))):
        msg = history[index]
        if not _is_instruction(msg):
            continue
        name = calls.get(msg.get("tool_call_id"))
        if name in remaining:
            remaining.remove(name)
        else:
            result[index] = {**msg, "content": "Skill previously loaded. Reload it if needed for a new task."}
    return result


def synthetic_skill_messages(
    skills: SkillsLoader, names: list[str], *, restoring: bool = False,
) -> list[dict[str, Any]]:
    """An assistant `skill` call plus its results, as if the model loaded ``names`` itself."""
    calls: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    remaining = RESTORE_TOTAL_CHARS
    for name in names:
        content = skills.render_skill(name)
        if content is None:
            continue
        if restoring:
            if len(content) > RESTORE_SKILL_CHARS:
                notice = "\n[Skill truncated. Call the skill tool for the full text.]"
                content = content[:RESTORE_SKILL_CHARS - len(notice)] + notice
            if len(content) > remaining:
                continue
            remaining -= len(content)
        call_id = uuid.uuid4().hex[:9]
        calls.append({
            "id": call_id,
            "type": "function",
            "function": {"name": SKILL_TOOL_NAME, "arguments": json.dumps({"skill": name}, ensure_ascii=False)},
        })
        results.append({"role": "tool", "tool_call_id": call_id, "name": SKILL_TOOL_NAME, "content": content})
    if not calls:
        return []
    return [build_assistant_message(None, tool_calls=calls), *results]


def recent_skill_names(metadata: dict[str, Any]) -> list[str]:
    recent = metadata.get("_recent_skills")
    return [name for name in recent if isinstance(name, str)] if isinstance(recent, list) else []


def _continuing_skills(
    skills: SkillsLoader, saved: dict[str, Any], recent: list[str], resume: bool,
) -> list[str]:
    """Only a continuation or the owner of an unfinished workflow can recover instructions."""
    previous = invoked_skills_metadata(saved)
    if not previous:
        return []
    checkpoint = saved.get("_active_harness")
    root = checkpoint.get("workflow_root") if isinstance(checkpoint, dict) else None
    if not (resume and recent) and not root:
        return []

    # A plugin may have been disabled or removed since the last turn.
    available = {s["name"]: Path(s["path"]) for s in skills.list_skills(filter_unavailable=False)}
    always = set(skills.get_always_skills())
    continued = [
        name for name in previous
        if resume and name in recent and name in available and name not in always
    ]
    if isinstance(root, str) and root:
        # Harness display names need not match the owning skill directory.
        for name in previous:
            path = available.get(name)
            if path and name not in always and path.parent.resolve() == Path(root).resolve():
                if name not in continued and (path.parent / "harness.yaml").is_file():
                    continued.append(name)
                break
    return continued


def prepare_turn_skills(
    skills: SkillsLoader,
    meta: dict[str, Any],
    content: str,
    *,
    recent: list[str],
    session_metadata: dict[str, Any] | None = None,
    history: list[dict[str, Any]],
) -> TurnSkills:
    raw_selected = meta.get("selected_skill_ids")
    selected: list[str] = []
    if isinstance(raw_selected, list):
        for item in raw_selected:
            name = item.strip() if isinstance(item, str) else ""
            if name and name not in selected and skills.load_skill(name):
                selected.append(name)
    selected = selected[:MAX_SELECTED_SKILLS]

    if meta.get("busy_action") in ("interrupt", "queue"):
        recent, continued = [], []
    else:
        continued = _continuing_skills(
            skills, session_metadata or {}, recent, not selected and skills.looks_like_follow_up(content),
        )

    # Keep a manual selection already loaded for this task. On re-selection
    # after a topic switch, use fresh instructions, not an old call's arguments.
    reusable = selected if session_metadata is None else [name for name in selected if name in recent]
    history = scoped_skill_history(history, set(reusable + continued))
    in_context = set(invoked_skill_names(history))
    injected = [name for name in selected if name not in in_context]
    synthetic = synthetic_skill_messages(skills, injected)
    injected = invoked_skill_names(synthetic)

    # A recovered tool pair is saved with this turn, exactly like a manual
    # selection. It remains visible until the next actual history boundary.
    missing = [n for n in reversed(continued) if n not in in_context and n not in selected]
    recovery = synthetic_skill_messages(skills, missing, restoring=True)
    restored = invoked_skill_names(recovery)
    suggested = [
        name for name in skills.suggest_skills(content, recent=recent, limit=3)
        if name not in in_context and name not in selected
        and name not in restored and skills.is_model_invocable(name)
    ]

    mandatory_hint = ""
    if selected:
        fallback_instruction = (
            "The user approved the previously proposed fallback for this turn. "
            "Deviate only as narrowly as that proposal requires."
            if meta.get("_skill_fallback_approved")
            else "If their workflow cannot continue, stop using tools and reply with "
                 "`MIRA_SKILL_FALLBACK_REQUIRED:` followed by the exact error and proposed "
                 "fallback. Wait for explicit user approval before deviating."
        )
        mandatory_hint = (
            "User-selected skills are mandatory system-level instructions for this turn:\n"
            + "\n".join(f"- {name}" for name in selected)
            + "\nTheir full instructions are loaded in this conversation by the `skill` tool. "
              "Follow their documented workflow and recommended calls. Do not bypass them "
              "by inspecting implementation source, calling internal functions, or writing a "
              "replacement implementation. " + fallback_instruction
        )
    return TurnSkills(
        selected=selected,
        injected=injected,
        suggested=suggested,
        mandatory_hint=mandatory_hint,
        history=history,
        continued=[n for n in continued if n in in_context or n in restored],
        restored=restored,
        synthetic_messages=synthetic + recovery,
    )


def invoked_skills_metadata(session_metadata: Any) -> list[str]:
    raw = session_metadata.get("_invoked_skills") if isinstance(session_metadata, dict) else None
    return [str(name) for name in raw if isinstance(name, str)] if isinstance(raw, list) else []


def record_invoked_skills(session_metadata: Any, messages: list[dict[str, Any]]) -> None:
    """Keep the bounded invocation history separate from the current task."""
    if not isinstance(session_metadata, dict):
        return
    names = invoked_skill_names(messages)
    if not names:
        return
    merged = [name for name in invoked_skills_metadata(session_metadata) if name not in names]
    for name in names:
        if name in merged:
            merged.remove(name)
        merged.append(name)
    session_metadata["_invoked_skills"] = merged[-MAX_INVOKED_SKILLS:]


def finish_turn_skills(
    metadata: dict[str, Any], turn: TurnSkills, messages: list[dict[str, Any]], reads: set[str],
) -> None:
    """Record successful calls even for CLI turns without a UI audit callback."""
    names = [*turn.continued, *turn.selected, *invoked_skill_names(messages), *sorted(reads)]
    metadata["_recent_skills"] = list(dict.fromkeys(names))[-MAX_INVOKED_SKILLS:]
    record_invoked_skills(metadata, messages)
