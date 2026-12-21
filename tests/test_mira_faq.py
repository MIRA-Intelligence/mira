"""The Engine FAQ stays available independently of the optional skill catalog."""

from pathlib import Path

import pytest

from mira_engine.agent import skill_plugins
from mira_engine.agent.skills import SkillsLoader, skill_access_dirs
from mira_engine.agent.tools.filesystem import ReadFileTool
from mira_engine.agent.tools.search import GrepTool
from mira_engine.agent.tools.skill import SkillTool

FAQ_DIR = skill_plugins.ENGINE_SKILLS_DIR / "tools" / "mira-faq"


@pytest.mark.asyncio
async def test_bundled_mira_faq(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    loader = SkillsLoader(workspace)
    assert loader.build_skills_listing().count("- mira-faq: ") == 1
    assert loader.load_skill("mira-faq") == (FAQ_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "mira-faq" in loader.suggest_skills("Mira AI 怎么登录？")
    assert "mira-faq" not in loader.suggest_skills("帮我分析这组 DICOM 影像")

    refs = FAQ_DIR / "references"
    body = await SkillTool(workspace).execute(skill="mira-faq")
    assert refs.as_posix() in body.replace("\\", "/")
    allowed = skill_access_dirs(workspace)
    assert skill_plugins.ENGINE_SKILLS_DIR.parent.resolve() not in allowed
    access = dict(workspace=workspace, allowed_dir=workspace, extra_allowed_dirs=allowed)
    account = await ReadFileTool(**access).execute(path=str(refs / "mira-ai.md"))
    assert "登录" in account and "https://mira-intelligence.github.io/docs/usage/ui/mira-ai" in account
    matches = await GrepTool(**access).execute(
        path=str(refs), pattern="gateway-token", fixed_strings=True, output_mode="content", head_limit=4,
    )
    assert "mira gateway-token" in matches


@pytest.mark.parametrize("old_copy", [False, True])
def test_engine_faq_without_catalog_or_with_legacy_copy(tmp_path, monkeypatch, old_copy):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    catalog = tmp_path / "catalog"
    if old_copy:
        old = catalog / "tools/mira-faq/SKILL.md"
        old.parent.mkdir(parents=True)
        old.write_text("# Legacy", encoding="utf-8")
    monkeypatch.setattr(skill_plugins, "BUILTIN_SKILLS_DIR", catalog)
    manager = skill_plugins.SkillPluginManager(tmp_path)
    matches = [s for s in manager.list_enabled_skills() if s["name"] == "mira-faq"]
    assert len(matches) == 1
    assert Path(matches[0]["path"]) == FAQ_DIR / "SKILL.md"
    manager.set_enabled(
        scope="global", plugin_id="builtin-skills", target_type="skill", target_id="mira-faq", enabled=False,
    )
    loader = SkillsLoader(tmp_path, builtin_skills_dir=catalog, plugin_manager=manager)
    assert loader.load_skill("mira-faq") is None


def test_mira_faq_workspace_override(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    skill = tmp_path / "skills/mira-faq/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Project FAQ", encoding="utf-8")
    assert SkillsLoader(tmp_path).load_skill("mira-faq") == "# Project FAQ"
