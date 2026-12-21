"""The built-in FAQ works with the standard read-only skill tools."""

import pytest

from mira_engine.agent.skills import BUILTIN_SKILLS_DIR, SkillsLoader, skill_access_dirs
from mira_engine.agent.tools.filesystem import ReadFileTool
from mira_engine.agent.tools.search import GrepTool
from mira_engine.agent.tools.skill import SkillTool


@pytest.mark.skipif(not BUILTIN_SKILLS_DIR.is_dir(), reason="mira-skills submodule not checked out")
@pytest.mark.asyncio
async def test_bundled_mira_faq(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    loader = SkillsLoader(workspace)
    assert "mira-faq" in loader.build_skills_listing()
    assert "mira-faq" in loader.suggest_skills("Mira AI 怎么登录？")
    assert "mira-faq" not in loader.suggest_skills("帮我分析这组 DICOM 影像")

    refs = BUILTIN_SKILLS_DIR / "tools" / "mira-faq" / "references"
    body = await SkillTool(workspace).execute(skill="mira-faq")
    assert refs.as_posix() in body.replace("\\", "/")
    access = dict(workspace=workspace, allowed_dir=workspace, extra_allowed_dirs=skill_access_dirs(workspace))
    account = await ReadFileTool(**access).execute(path=str(refs / "mira-ai.md"))
    assert "登录" in account and "https://mira-intelligence.github.io/docs/usage/ui/mira-ai" in account
    matches = await GrepTool(**access).execute(
        path=str(refs), pattern="gateway-token", fixed_strings=True, output_mode="content", head_limit=4,
    )
    assert "mira gateway-token" in matches
