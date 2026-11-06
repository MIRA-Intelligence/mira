"""The agent-facing skill that points at the server's workflow prompt."""

from __future__ import annotations

from pathlib import Path

from mira_engine.agent.skills import SkillsLoader


def test_the_segmentation_skill_is_discoverable(tmp_path: Path) -> None:
    loader = SkillsLoader(tmp_path)

    skills = {entry["name"]: entry for entry in loader.list_skills()}

    assert "segmentation" in skills
    body = Path(skills["segmentation"]["path"]).read_text(encoding="utf-8")
    # the skill must send the agent to the canonical, versioned workflow
    assert "segmentation_workflow" in body
    assert "recommend_task" in body
    assert "prepare_inputs" in body
