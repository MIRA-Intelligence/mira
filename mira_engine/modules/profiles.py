"""Composable agent-profile policies for native ModuleRun executors."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from mira_engine.profiles import is_custom_profile_id, normalize_agent_profile_id, resolve_agents_source

AgentProfile = str

# These sections implement the legacy linear ResearchAgentLoop workflow or
# out-of-band scheduling. Native executors replace them with ModuleRun
# interactions, checkpoints, completion, and explicit handoffs.
_LEGACY_SECTION_PREFIXES = (
    "interactive plan mode",
    "scheduled reminders",
)


def normalize_agent_profile(value: object) -> AgentProfile:
    # Entering a scientific module is itself an explicit research request.
    selected = normalize_agent_profile_id(value, default="research")
    return "research" if selected == "auto" else selected


def _without_legacy_sections(markdown: str) -> str:
    kept: list[str] = []
    skip = False
    for line in markdown.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip().lower()
            skip = heading.startswith(_LEGACY_SECTION_PREFIXES)
        if not skip:
            kept.append(line)
    return "\n".join(kept).strip()


def _wrap_profile_policy(profile: str, raw_markdown: str) -> str:
    policy = _without_legacy_sections(raw_markdown)
    return (
        f"Active agent profile: {profile}.\n"
        "Apply the following profile as scientific/engineering/team policy inside "
        "this ModuleRun only. Its rigor, review, audit-record, reproducibility, and "
        "delegation rules remain mandatory. Any legacy cross-module ordering, "
        "set_plan/task_plan workflow, scheduled-job instruction, or instruction to "
        "start another stage is superseded by the native executor contract. Treat "
        "cycle steps outside the current module as review criteria or suggested "
        "handoffs, never as permission to execute another module. Persist profile "
        "record formats as Run-local files/Artifacts instead of shared MEMORY.md or "
        "task_plan.json. Perform Git operations only when the current executor "
        "capabilities and user-approved scope permit them.\n\n"
        f"{policy}"
    )


@lru_cache(maxsize=4)
def _builtin_profile_instructions(profile: str) -> str:
    templates_dir = Path(__file__).resolve().parents[1] / "templates"
    filename, _ = resolve_agents_source(profile)
    source = (templates_dir / filename).read_text(encoding="utf-8")
    return _wrap_profile_policy(profile, source)


def profile_system_instructions(profile: AgentProfile) -> str:
    normalized = normalize_agent_profile(profile)
    if is_custom_profile_id(normalized):
        _, custom_md = resolve_agents_source(normalized)
        if custom_md:
            return _wrap_profile_policy(normalized, custom_md)
        return _builtin_profile_instructions("research")
    return _builtin_profile_instructions(normalized)


def profile_allows_team_tools(profile: AgentProfile) -> bool:
    return profile == "team"
