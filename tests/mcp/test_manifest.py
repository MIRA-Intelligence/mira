"""Optional UI manifests describe a server without hard-coding it in MIRA."""

from __future__ import annotations

import json

import pytest

from mira_engine.config.schema import MCPServerConfig
from mira_engine.mcp_hub import tools as servers


def test_unknown_server_raises_value_error() -> None:
    with pytest.raises(ValueError):
        servers.ui_manifest("missing")


def test_manifest_can_be_inline_or_a_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    entry = MCPServerConfig(command="fake", manifest={"schema_version": 1, "title": {"en": "Demo"}})
    monkeypatch.setattr(servers, "_connection", lambda name: entry)

    result = servers.ui_manifest("demo")
    assert result["manifest"]["title"]["en"] == "Demo"

    path = tmp_path / "mira.ui.json"
    path.write_text(json.dumps({"schema_version": 1, "title": {"en": "From file"}}), encoding="utf-8")
    entry.manifest = str(path)
    result = servers.ui_manifest("demo")
    assert result["manifest"]["title"]["en"] == "From file"
    assert result["source"] == str(path)


def test_invalid_manifest_reports_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    entry = MCPServerConfig(command="fake", manifest=str(tmp_path / "missing.json"))
    monkeypatch.setattr(servers, "_connection", lambda name: entry)

    result = servers.ui_manifest("demo")

    assert result["ok"] is False
    assert result["error"]
