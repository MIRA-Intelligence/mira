"""Optional UI manifests describe a server without hard-coding it in MIRA."""

from __future__ import annotations

import json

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
