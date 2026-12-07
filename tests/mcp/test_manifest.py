"""Optional UI manifests describe a server without hard-coding it in MIRA."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mira_engine.mcp import servers


def test_bundled_segmentation_manifest_has_roles_and_labels() -> None:
    result = servers.ui_manifest("segmentation")

    assert result["ok"] is True
    manifest = result["manifest"]
    assert manifest["roles"]["inventory"]["tool"] == "discover_inputs"
    assert manifest["roles"]["prepare"]["tool"] == "prepare_inputs"
    assert manifest["roles"]["preview"]["primary_fields"]
    assert manifest["roles"]["execute"]["tool"] == "submit_batch"
    assert manifest["title"]["zh"]
    assert manifest["task_explanations"]["total_mr"]["en"]
    assert result["source"].endswith("mira.ui.json")


def test_unknown_server_raises_value_error() -> None:
    with pytest.raises(ValueError):
        servers.ui_manifest("missing")


def test_manifest_can_be_inline_or_a_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    entry = {"type": "stdio", "command": "fake", "manifest": {"schema_version": 1, "title": {"en": "Demo"}}}
    monkeypatch.setattr(servers, "_config_entry", lambda name: entry)

    result = servers.ui_manifest("demo")
    assert result["manifest"]["title"]["en"] == "Demo"

    path = tmp_path / "mira.ui.json"
    path.write_text(json.dumps({"schema_version": 1, "title": {"en": "From file"}}), encoding="utf-8")
    entry["manifest"] = str(path)
    result = servers.ui_manifest("demo")
    assert result["manifest"]["title"]["en"] == "From file"
    assert result["source"] == str(path)


def test_invalid_manifest_reports_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    entry = {"type": "stdio", "command": "fake", "manifest": str(tmp_path / "missing.json")}
    monkeypatch.setattr(servers, "_config_entry", lambda name: entry)

    result = servers.ui_manifest("demo")

    assert result["ok"] is False
    assert result["error"]


def test_list_servers_uses_manifest_metadata_and_user_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mira_engine.config.schema import MCPServerConfig

    demo = MCPServerConfig(command="npx", description="Browse DICOM and NIfTI folders")
    fake_config = SimpleNamespace(tools=SimpleNamespace(mcp_servers={"demo": demo}))
    monkeypatch.setattr("mira_engine.config.loader.load_config", lambda: fake_config)
    monkeypatch.setattr(servers, "_STATUS_PROVIDERS", {})

    rows = servers.list_servers()
    segmentation = next(row for row in rows if row["name"] == "segmentation")
    user = next(row for row in rows if row["name"] == "demo")

    assert segmentation["title"] == "TotalSegmentator"
    assert segmentation["title_i18n"]["zh"] == "TotalSegmentator"
    assert segmentation["description_i18n"]["zh"].startswith("TotalSegmentator 医学影像分割")
    assert user["description"] == "Browse DICOM and NIfTI folders"


def test_list_servers_can_skip_the_status_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_config = SimpleNamespace(tools=SimpleNamespace(mcp_servers={}))
    monkeypatch.setattr("mira_engine.config.loader.load_config", lambda: fake_config)
    calls: list[bool] = []

    def probe(refresh: bool = False) -> dict:
        calls.append(refresh)
        return {"available": True, "version": "2.18.0"}

    monkeypatch.setattr(servers, "_STATUS_PROVIDERS", {"segmentation": probe})

    fast = servers.list_servers(status=False)
    segmentation = next(row for row in fast if row["name"] == "segmentation")

    assert calls == []
    assert segmentation["status_pending"] is True
    assert segmentation["available"] is False

    full = servers.list_servers()
    segmentation = next(row for row in full if row["name"] == "segmentation")

    assert calls == [False]
    assert segmentation["status_pending"] is False
    assert segmentation["available"] is True
