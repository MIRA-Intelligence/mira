from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mira_engine.channels import ui as ui_mod
from tests.test_ui_channel import ui_channel  # noqa: F401 - fixture


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo_with_commits(project_dir: Path, commits: int = 5, *, include_snapshot_in_first: bool = False) -> None:
    _git(project_dir, "init")
    _git(project_dir, "config", "user.email", "qa@example.test")
    _git(project_dir, "config", "user.name", "QA")
    plan_path = project_dir / "task_plan.json"
    for i in range(commits):
        exp = {"id": "exp-1", "title": f"Iter {i}", "status": "completed"}
        if include_snapshot_in_first and i == 0:
            exp["results"] = {"metrics": {"auc": 0.91}}
            exp["conclusion"] = "strong"
        plan_path.write_text(
            json.dumps({"experiments": [exp, {"id": "exp-2", "title": f"Iter {i}", "status": "completed"}]}),
            encoding="utf-8",
        )
        _git(project_dir, "add", "task_plan.json")
        _git(project_dir, "commit", "-m", f"commit {i}")


@pytest.mark.asyncio
async def test_get_plan_batches_git_recovery_and_caches_miss_by_head(
    ui_channel, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    project_dir = ui_channel._resolve_project_dir("proj-git", create=True)
    assert project_dir is not None
    _init_git_repo_with_commits(project_dir, commits=6, include_snapshot_in_first=False)

    git_calls: list[list[str]] = []
    orig_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "git":
            git_calls.append(list(cmd))
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(ui_mod.subprocess, "run", spy_run)
    # Isolate snapshot recovery from guardrails git calls.
    monkeypatch.setattr(ui_channel, "_reconcile_plan_data", lambda _d, _p: False)

    req = SimpleNamespace(query={"session_id": "proj-git"})
    resp1 = await ui_channel._handle_plan(req)
    assert resp1.status == 200
    snapshot_calls_1 = [c for c in git_calls if "task_plan.json" in " ".join(c)]
    # Single-pass batching: 1 git log + 6 git show = 7 (not 2 * 7 = 14).
    assert len(snapshot_calls_1) <= 7, f"Expected single-pass batched git calls (<=7), got {len(snapshot_calls_1)}: {snapshot_calls_1}"

    git_calls.clear()
    resp2 = await ui_channel._handle_plan(req)
    assert resp2.status == 200
    snapshot_calls_2 = [c for c in git_calls if "task_plan.json" in " ".join(c)]
    assert snapshot_calls_2 == [], f"Expected 0 git snapshot calls on second GET /api/plan, got {snapshot_calls_2}"

    # Adding a new commit with a real snapshot invalidates the negative cache automatically.
    plan_path = project_dir / "task_plan.json"
    plan_path.write_text(
        json.dumps({
            "experiments": [
                {
                    "id": "exp-1",
                    "title": "Recovered",
                    "status": "completed",
                    "results": {"metrics": {"auc": 0.95}},
                    "conclusion": "confirmed",
                },
            ]
        }),
        encoding="utf-8",
    )
    _git(project_dir, "add", "task_plan.json")
    _git(project_dir, "commit", "-m", "add snapshot")
    # Strip results in working tree so recovery must look at the new HEAD commit.
    plan_path.write_text(
        json.dumps({"experiments": [{"id": "exp-1", "title": "After", "status": "completed"}]}),
        encoding="utf-8",
    )

    resp3 = await ui_channel._handle_plan(req)
    assert resp3.status == 200
    body3 = json.loads(resp3.text)
    assert body3["experiments"][0]["snapshot"]["results"]["metrics"]["auc"] == 0.95


@pytest.mark.asyncio
async def test_get_plan_does_not_cache_transient_git_timeout(
    ui_channel, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    project_dir = ui_channel._resolve_project_dir("proj-timeout", create=True)
    assert project_dir is not None
    _init_git_repo_with_commits(project_dir, commits=3, include_snapshot_in_first=True)
    monkeypatch.setattr(ui_channel, "_reconcile_plan_data", lambda _d, _p: False)

    orig_run = subprocess.run
    fail_once = {"should_fail": True}

    def flaky_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "git" and fail_once["should_fail"]:
            fail_once["should_fail"] = False
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=6)
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(ui_mod.subprocess, "run", flaky_run)
    req = SimpleNamespace(query={"session_id": "proj-timeout"})

    resp1 = await ui_channel._handle_plan(req)
    assert resp1.status == 200
    assert "snapshot" not in json.loads(resp1.text)["experiments"][0]

    # Next request must NOT treat the prior timeout as a permanent miss.
    resp2 = await ui_channel._handle_plan(req)
    assert resp2.status == 200
    body2 = json.loads(resp2.text)
    assert body2["experiments"][0]["snapshot"]["results"]["metrics"]["auc"] == 0.91
