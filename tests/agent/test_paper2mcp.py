"""Exercise the shipped workflow without a model, network or paper repository."""

import json
from pathlib import Path

import pytest

from mira_engine.agent.harness import declarative, load_workflow_harness
from mira_engine.agent.skill_plugins import BUILTIN_SKILLS_DIR, SkillPluginManager
from mira_engine.agent.tools.hub import HubInstallTool
from mira_engine.runtime.python_env import UvBinary, detect_uv


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    if not BUILTIN_SKILLS_DIR.exists():
        pytest.skip("mira-skills submodule not initialized")
    manager = SkillPluginManager(tmp_path)
    matches = [s for s in manager.list_enabled_skills() if s["name"] == "paper2mcp"]
    assert len(matches) == 1 and matches[0]["source"] == "builtin"
    directory = Path(matches[0]["path"]).parent
    assert directory.parent.name == "research"
    harness = load_workflow_harness(directory, workspace=tmp_path)
    assert harness is not None
    return harness


async def test_paper2mcp_packaged_contract(workflow, tmp_path):
    assert workflow.current_stage().id == "bootstrap"
    assert [a.role for s in workflow.spec.stages for a in s.assignments] == ["scanner", "verifier"]
    assert {tool.name for tool in workflow.extra_tools()} == {
        "paper2mcp_bootstrap", "paper2mcp_extract_pdf", "paper2mcp_handoff",
    }
    root = workflow.spec.workflow_root
    for name in ("bootstrap", "extract_pdf", "handoff", "verify_mcp_server", "verify_workflow"):
        assert (root / "scripts" / f"{name}.py").is_file()
    assert (root / "LICENSE").is_file()
    result = json.loads(await HubInstallTool(workspace=tmp_path).execute(slug="paper2mcp"))
    assert "already built into" in result["error"]


async def test_local_bootstrap_and_handoff(workflow, tmp_path, monkeypatch):
    uv = detect_uv()
    if not uv:
        pytest.skip("uv unavailable")
    monkeypatch.setenv("UV_OFFLINE", "1")
    source = tmp_path / "local source"
    source.mkdir()
    (source / "demo.py").write_text("def twice(x): return 2*x\n", encoding="utf-8")
    tools = {t.name: t for t in workflow.extra_tools()}
    result = await tools["paper2mcp_bootstrap"].execute(
        repo_source=str(source), project_dir="project with spaces", skip_venv=True,
    )
    assert not result.startswith("Error:"), result
    project = tmp_path / "project with spaces"
    assert Path(json.loads(result)["project_root"]) == project.resolve()
    assert workflow.current_stage().id == "setup"
    report = {
        "scan_metadata": {"success": True, "evaluated_count": 1, "included_count": 1},
        "tutorials": [{"path": "demo.py", "include_in_tools": True,
                       "suggested_tools": [{"tool_name": "twice"}]}],
        "tool_review": [{"tool_name": "twice", "decision": "expose"}],
    }
    scanner = project / "reports/tutorial-scanner.json"
    scanner.write_text(json.dumps(report), encoding="utf-8")
    handoff = tools["paper2mcp_handoff"]
    assert json.loads(await handoff.execute(phase="scanner"))["included_sources"] == 1
    report["scan_metadata"]["included_count"] = 0
    scanner.write_text(json.dumps(report), encoding="utf-8")
    assert "counts disagree" in await handoff.execute(phase="scanner")
    passed, detail = await workflow._run_gate_command(workflow.spec.completion_gate)
    assert not passed and json.loads(detail)["phase"] == "complete"


async def test_uv_resolution_keeps_explicit_executables(monkeypatch, tmp_path):
    bundled = tmp_path / "app resources" / "uv"
    monkeypatch.setattr(declarative, "detect_uv", lambda: UvBinary(bundled, (0, 9, 1)))
    assert await declarative._workflow_argv(["uv", "run"]) == [str(bundled), "run"]
    assert await declarative._workflow_argv(["/custom/uv", "run"]) == ["/custom/uv", "run"]
