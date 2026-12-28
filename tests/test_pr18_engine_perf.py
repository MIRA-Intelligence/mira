"""PR-18 Wave 3 regression tests: hot-path async I/O, caching, pruning, and query batching."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from mira_engine.agent.base_loop import _IncrementalThinkStripper
from mira_engine.agent.skill_plugins import SkillPluginManager
from mira_engine.agent.tools.filesystem import ListDirTool
from mira_engine.channels.registry import discover_enabled
from mira_engine.cli.commands import MiraCompleter
from mira_engine.session.manager import SessionManager
from mira_engine.task_plan import guardrails
from mira_engine.workflows.models import WorkflowEvent
from mira_engine.workflows.repository import JsonWorkflowRepository
from mira_server.store import Store


def test_incremental_think_stripper_cross_chunk_reset_and_finalize() -> None:
    stripper = _IncrementalThinkStripper()
    chunks = ["  <thi", "nk>secret ", "reasoning</th", "ink>  Hello ", "<think>hidden</think>", "world <", " 10"]
    emitted = "".join(stripper.feed(c) for c in chunks)
    trailing, full = stripper.finalize()
    assert emitted + trailing == "Hello world < 10"
    assert full == "Hello world < 10"

    # Reset cleanly discards prior state on provider retry.
    stripper.reset()
    assert stripper.feed("<think>retry</think>clean") == "clean"
    trailing2, full2 = stripper.finalize()
    assert trailing2 == ""
    assert full2 == "clean"


@pytest.mark.asyncio
async def test_list_dir_prunes_ignored_dirs_and_filters_private_non_recursive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
    private_dir = tmp_path / "private_secret"
    private_dir.mkdir()
    (private_dir / "patient.txt").write_text("phi", encoding="utf-8")

    monkeypatch.setattr(
        "mira_engine.agent.tools.filesystem._is_private_data",
        lambda p: p.name == "private_secret" or private_dir.resolve() in p.parents,
    )

    tool = ListDirTool(workspace=tmp_path)
    non_rec = await tool.execute(path=".", recursive=False)
    assert "src" in non_rec
    assert "node_modules" not in non_rec
    assert "private_secret" not in non_rec

    rec = await tool.execute(path=".", recursive=True)
    assert "src/app.py" in rec or "src\\app.py" in rec
    assert "node_modules" not in rec
    assert "private_secret" not in rec


def test_mira_completer_prunes_ignored_directories(tmp_path: Path) -> None:
    (tmp_path / "visible.py").write_text("x", encoding="utf-8")
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "objects" / "abc").write_text("x", encoding="utf-8")
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)
    (tmp_path / "node_modules" / "dep" / "a.js").write_text("x", encoding="utf-8")

    files = MiraCompleter(tmp_path)._scan_files()
    assert files == ["visible.py"]


def test_empty_plan_never_scans_the_workspace(tmp_path: Path) -> None:
    with patch.object(guardrails, "_iter_project_json_paths") as scan:
        guardrails.reconcile_task_plan_data({"experiments": []}, tmp_path)
    scan.assert_not_called()


def test_guardrails_walks_project_json_once_and_writes_once(tmp_path: Path) -> None:
    plan_path = tmp_path / "task_plan.json"
    plan_path.write_text(
        json.dumps({
            "experiments": [
                {"id": "Exp001", "title": "first", "status": "pending"},
                {"id": "Exp002", "title": "second", "status": "pending"},
                {"id": "Exp003", "title": "third", "status": "pending"},
            ],
        }),
        encoding="utf-8",
    )

    orig_iter = guardrails._iter_project_json_paths
    walk_calls = 0

    def counting_iter(project_dir: Path):
        nonlocal walk_calls
        walk_calls += 1
        return orig_iter(project_dir)

    orig_write = Path.write_text
    plan_writes = 0

    def counting_write(self: Path, *args, **kwargs):
        nonlocal plan_writes
        if self == plan_path:
            plan_writes += 1
        return orig_write(self, *args, **kwargs)

    with (
        patch.object(guardrails, "_iter_project_json_paths", side_effect=counting_iter),
        patch.object(Path, "write_text", counting_write),
    ):
        guardrails.guard_task_plan_file(tmp_path, auto_fix=True)

    assert walk_calls == 1
    assert plan_writes <= 1


def test_workflow_repository_ensure_skips_redundant_write_and_finds_command(tmp_path: Path) -> None:
    repo = JsonWorkflowRepository(tmp_path, "proj-perf")
    repo.ensure_workflow()
    repo.append_event(
        WorkflowEvent(
            event_id="evt-1",
            project_id="proj-perf",
            project_sequence=1,
            run_id="run-1",
            run_sequence=1,
            event_type="run.created",
            occurred_at="2026-12-09T00:00:00Z",
            project_revision=1,
            run_revision=1,
            command_id="cmd-target-42",
            payload={},
        )
    )
    repo.ensure_workflow()

    # Second idempotent ensure_workflow should not invoke _atomic_json or scan runs twice.
    with (
        patch("mira_engine.workflows.repository._atomic_json") as mock_write,
        patch.object(repo, "list_runs", wraps=repo.list_runs) as mock_list,
    ):
        repo.ensure_workflow()
    assert mock_list.call_count == 1
    assert mock_write.call_count == 0

    found = repo.find_command_event("cmd-target-42")
    assert found is not None and found.event_id == "evt-1"
    assert repo.find_command_event("cmd-missing") is None


def test_skill_plugin_manager_shares_module_builtin_cache_and_avoids_deepcopy(tmp_path: Path) -> None:
    mgr1 = SkillPluginManager(tmp_path)
    mgr1.warm_builtin_manifest_cache()
    mgr2 = SkillPluginManager(tmp_path)
    with patch("os.walk") as mock_walk:
        mgr2.warm_builtin_manifest_cache()
    assert mock_walk.call_count == 0

    with patch("copy.deepcopy") as mock_dc:
        mgr2.list_enabled_skills()
        mgr2.get_managed_skill_names()
    assert mock_dc.call_count == 0


def test_discover_enabled_lazy_loads_only_requested_channels() -> None:
    loaded: list[str] = []

    def fake_load(name: str):
        loaded.append(name)
        return type(f"Fake_{name}", (), {})

    with patch("mira_engine.channels.registry.load_channel_class", side_effect=fake_load):
        result = discover_enabled({"ui"})
    assert list(result.keys()) == ["ui"]
    assert loaded == ["ui"]


def test_store_batch_usage_audit_pagination_and_session_cache_bound(tmp_path: Path) -> None:
    # Query and pagination behavior do not depend on POSIX file ownership.
    store = Store(":memory:")
    try:
        store.record_usage("alice", "2026-12-09", "custom", "m1", type("C", (), {
            "input_tokens": 10, "output_tokens": 5, "cached_tokens": 0, "total_tokens": 15,
        })())
        store.record_usage("bob", "2026-12-09", "custom", "m1", type("C", (), {
            "input_tokens": 20, "output_tokens": 10, "cached_tokens": 0, "total_tokens": 30,
        })())
        by_user = store.tokens_used_by_user("2026-12-01")
        assert by_user == {"alice": 15, "bob": 30}

        for i in range(5):
            store.audit("test.evt", username=f"u{i}")
        page = store.audit_events("test.evt", limit=2, offset=2)
        assert [e["username"] for e in page] == ["u2", "u3"]
    finally:
        store.close()

    mgr = SessionManager(tmp_path)
    for i in range(SessionManager._CACHE_MAX + 15):
        mgr.get_or_create(f"ui:sess-{i}")
    assert len(mgr._cache) == SessionManager._CACHE_MAX
