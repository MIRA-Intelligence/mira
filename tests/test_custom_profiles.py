"""Tests for custom AGENTS.md profiles: storage, ContextBuilder, ModuleRun, and /api/profiles."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.agent.context import ContextBuilder
from mira_engine.bus.queue import MessageBus
from mira_engine.channels.ui import UiChannel
from mira_engine.config.schema import UiChannelConfig
from mira_engine.modules.profiles import normalize_agent_profile, profile_system_instructions
from mira_engine.profiles import (
    delete_custom_profile,
    list_custom_profiles,
    resolve_agents_source,
    save_custom_profile,
)


def test_custom_profile_storage_context_and_module_instructions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "mira-home"
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    monkeypatch.setenv("MIRA_HOME", str(home))

    # Chinese display name produces a valid safe slug and writes AGENTS.md + profile.json.
    created = save_custom_profile(
        name="放射科论文审稿",
        description="专注医学影像方法学与统计审稿",
        content="# 审稿规则\n- 每次都检查 ROC 置信区间与外部验证队列。",
    )
    assert created["id"].startswith("custom:")
    assert Path(created["path"]).is_file()
    assert normalize_agent_profile(created["id"]) == created["id"]

    # Built-in names and path traversal are rejected as custom slugs.
    with pytest.raises(ValueError):
        save_custom_profile(name="Bad", description="Invalid slug", content="# x", slug="team")
    with pytest.raises(ValueError):
        save_custom_profile(name="Bad", description="Invalid slug", content="# x", slug="../escape")

    # resolve_agents_source returns custom AGENTS.md content for ContextBuilder.
    filename, override = resolve_agents_source(created["id"])
    assert filename == "AGENTS.md"
    assert override is not None and "ROC 置信区间" in override

    ctx = ContextBuilder(ws)
    prompt = ctx.build_system_prompt(agents_filename=filename, agents_override=override)
    assert "ROC 置信区间" in prompt

    # ModuleRun profile_system_instructions also loads the custom AGENTS.md dynamically.
    mod_instructions = profile_system_instructions(created["id"])
    assert "ROC 置信区间" in mod_instructions
    assert f"Active agent profile: {created['id']}." in mod_instructions

    # Updating custom profile immediately changes instructions (no stale cache).
    updated = save_custom_profile(
        name="放射科论文审稿 v2", description="审核临床研究",
        slug=created["slug"],
        content="# 审稿规则 v2\n- 必须检查 TRIPOD+AI 清单。",
    )
    assert "TRIPOD+AI" in profile_system_instructions(updated["id"])

    # Deleting removes it and falls back cleanly.
    assert delete_custom_profile(created["slug"]) is True
    assert list_custom_profiles() == []
    assert resolve_agents_source(created["id"], default_filename="AGENTS_RS.md") == ("AGENTS_RS.md", None)


@pytest.mark.asyncio
async def test_profiles_http_crud_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "mira-home"
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    monkeypatch.setenv("MIRA_HOME", str(home))

    ch = UiChannel(
        UiChannelConfig(enabled=True),
        MessageBus(),
        workspace=ws,
        auth_token="tok-prof",
    )
    headers = {"Authorization": "Bearer tok-prof"}

    async with TestClient(TestServer(ch._build_app())) as client:
        # Initially empty custom list + starter templates.
        r0 = await client.get("/api/profiles", headers=headers)
        assert r0.status == 200
        d0 = await r0.json()
        assert d0["builtin"] == ["normal", "engineer", "research", "team"]
        assert d0["auto_profiles"] == ["normal", "research", "engineer"]
        assert d0["auto_profile_scope"] == "session"
        assert all(d0["builtin_descriptions"][key] for key in d0["builtin"])
        for invalid in (None, "", "   ", "x" * 241):
            body = {"name": "Bad", "content": "body"}
            if invalid is not None:
                body["description"] = invalid
            res = await client.post("/api/profiles", headers=headers, json=body)
            assert res.status == 400
        assert d0["custom"] == []
        assert "zh" in d0["templates"] and "en" in d0["templates"]

        # Create a custom profile.
        r1 = await client.post(
            "/api/profiles",
            headers=headers,
            json={
                "name": "Code Reviewer",
                "description": "Strict PR audits",
                "content": "# Code Reviewer\nAlways check race conditions.",
            },
        )
        assert r1.status == 201
        prof = (await r1.json())["profile"]
        assert prof["id"] == "custom:code-reviewer"
        assert prof["slug"] == "code-reviewer"

        catalog = await (await client.get("/api/profiles", headers=headers)).json()
        assert prof["id"] in catalog["auto_profiles"]
        blank = await client.put("/api/profiles/code-reviewer", headers=headers, json={"description": " "})
        assert blank.status == 400

        # Duplicate explicit slug -> 409.
        r_dup = await client.post(
            "/api/profiles",
            headers=headers,
            json={"name": "Dup", "description": "Review", "slug": "code-reviewer", "content": "# dup"},
        )
        assert r_dup.status == 409

        # Update custom profile.
        r2 = await client.put(
            "/api/profiles/code-reviewer",
            headers=headers,
            json={"name": "Strict Reviewer", "content": "# Strict Reviewer\nCheck SQL & auth."},
        )
        assert r2.status == 200
        assert (await r2.json())["profile"]["name"] == "Strict Reviewer"

        # List reflects updated profile.
        r3 = await client.get("/api/profiles", headers=headers)
        listed = (await r3.json())["custom"]
        assert len(listed) == 1 and listed[0]["name"] == "Strict Reviewer"

        # Delete custom profile.
        r4 = await client.delete("/api/profiles/code-reviewer", headers=headers)
        assert r4.status == 200
        assert (await r4.json()) == {"ok": True, "id": "custom:code-reviewer"}

        r5 = await client.get("/api/profiles", headers=headers)
        assert (await r5.json())["custom"] == []


def test_deleted_profile_falls_back_without_invalidating_historical_attempt(tmp_path, monkeypatch):
    from pydantic import ValidationError

    from mira_engine.channels.ui import _normalize_agent_profile
    from mira_engine.workflows.models import AttemptRecord

    monkeypatch.setenv("MIRA_HOME", str(tmp_path))
    saved = save_custom_profile(name="Reviewer", description="Review citations", content="Review each cited result.")
    profile = saved["id"]
    attempt = dict(attempt_id="try-1", number=1, lease_owner="qa", started_at="now")
    record = AttemptRecord(**attempt, agent_profile=profile)
    assert _normalize_agent_profile(profile) == profile
    folder = Path(saved["path"]).parent
    (folder / "notes.txt").write_text("Keep this note.", encoding="utf-8")
    assert delete_custom_profile(profile)
    assert (folder / "notes.txt").read_text(encoding="utf-8") == "Keep this note."
    assert not delete_custom_profile(profile)
    assert _normalize_agent_profile(profile) == "research"
    assert profile_system_instructions(profile) == profile_system_instructions("research")
    assert AttemptRecord.model_validate_json(record.model_dump_json()).agent_profile == profile
    for bad in ("custom:team", "custom:", "custom:../reviewer", "unknown"):
        with pytest.raises(ValidationError):
            AttemptRecord(**attempt, agent_profile=bad)


def test_invalid_local_profile_does_not_break_other_profiles(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path))
    saved = save_custom_profile(name="Working", description="Standard tasks", content="Keep this profile")
    broken = Path(saved["path"]).parent.parent / "broken"
    broken.mkdir()
    (broken / "AGENTS.md").write_bytes(b"\xff")
    assert list_custom_profiles() == [saved]
    assert resolve_agents_source("custom:broken") == ("AGENTS_RS.md", None)
