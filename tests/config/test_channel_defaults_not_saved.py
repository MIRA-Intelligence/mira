"""Reading a missing channel section must not write its default back (#303)."""

from __future__ import annotations

import json
from pathlib import Path

from mira_engine.cli.commands import _ui_enabled_in_config_file
from mira_engine.config.loader import load_config, save_config


def _write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def test_reading_ui_does_not_save_enabled_false(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    _write(path, {"providers": {}})

    config = load_config(path)
    assert config.channels.ui.enabled is False  # the in-memory default
    save_config(config, path)

    assert "ui" not in json.loads(path.read_text(encoding="utf-8")).get("channels", {})
    # Absent means "on" to the gateway, so the UI stays reachable.
    assert _ui_enabled_in_config_file(path) is None


def test_changed_default_is_saved(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    _write(path, {"providers": {}})

    config = load_config(path)
    config.channels.ui.enabled = True
    config.channels.ui.allow_from = ["*"]
    save_config(config, path)
    save_config(load_config(path), path)

    ui = json.loads(path.read_text(encoding="utf-8"))["channels"]["ui"]
    assert ui["enabled"] is True
    assert ui["allowFrom"] == ["*"]


def test_explicit_section_is_kept_even_when_it_matches_the_default(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    _write(path, {"channels": {"ui": {"enabled": False}, "telegram": {"enabled": False}}})

    config = load_config(path)
    config.channels.ui
    save_config(config, path)

    channels = json.loads(path.read_text(encoding="utf-8"))["channels"]
    assert channels["ui"]["enabled"] is False
    assert channels["telegram"]["enabled"] is False
