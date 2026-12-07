"""Bundled servers keep user-set tool policies across re-registration."""

from __future__ import annotations

import pytest

from mira_engine.mcp import servers as mcp_servers


def test_description_is_accepted_on_user_servers() -> None:
    entry = mcp_servers._validated_entry(
        {
            "type": "stdio",
            "command": "npx",
            "description": "Browse DICOM and NIfTI folders",
        }
    )

    assert entry.description == "Browse DICOM and NIfTI folders"


def test_bundled_update_forwards_permission_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(mcp_servers, "_bundled_spec", lambda _name: {"name": "segmentation"})

    def fake_register(name: str, **kwargs):
        captured.update({"name": name, **kwargs})
        return {"name": name, "changed": True}

    monkeypatch.setattr(mcp_servers, "register", fake_register)

    mcp_servers.update_server(
        "segmentation",
        {
            "env": {"A": "1"},
            "tool_timeout": 120,
            "permission": "confirm",
            "permission_overrides": {"submit_batch": "auto"},
            "enabled_tools": ["submit_batch"],
            "manifest": {"schema_version": 1},
        },
    )

    assert captured["name"] == "segmentation"
    assert captured["permission"] == "confirm"
    assert captured["permission_overrides"] == {"submit_batch": "auto"}
    assert captured["enabled_tools"] == ["submit_batch"]
    assert captured["manifest"] == {"schema_version": 1}


def test_entry_for_keeps_existing_policy_when_none_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_servers,
        "_config_entry",
        lambda _name: {
            "permission": "confirm",
            "permissionOverrides": {"submit_batch": "auto"},
            "enabledTools": ["submit_batch"],
        },
    )
    monkeypatch.setattr(mcp_servers, "server_command", lambda _name: ("python", ["-m", "server"]))
    monkeypatch.setattr(
        "mira_mcps.segmentation.environment.scan", lambda: {}, raising=True
    )
    monkeypatch.setattr(
        "mira_mcps.segmentation.environment.install_home", lambda _scan: "/tmp/home", raising=True
    )

    payload = mcp_servers._entry_for("segmentation", force=True)
    entry = payload["entry"]

    assert entry["permission"] == "confirm"
    assert entry["permission_overrides"] == {"submit_batch": "auto"}
    assert entry["enabled_tools"] == ["submit_batch"]


def test_entry_for_applies_explicit_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_servers, "_config_entry", lambda _name: {"permission": "auto"})
    monkeypatch.setattr(mcp_servers, "server_command", lambda _name: ("python", ["-m", "server"]))
    monkeypatch.setattr("mira_mcps.segmentation.environment.scan", lambda: {})
    monkeypatch.setattr(
        "mira_mcps.segmentation.environment.install_home", lambda _scan: "/tmp/home"
    )

    payload = mcp_servers._entry_for(
        "segmentation",
        force=True,
        permission="blocked",
        permission_overrides={"submit_batch": "confirm"},
        enabled_tools=["list_tasks"],
    )

    assert payload["entry"]["permission"] == "blocked"
    assert payload["entry"]["permission_overrides"] == {"submit_batch": "confirm"}
    assert payload["entry"]["enabled_tools"] == ["list_tasks"]


def test_bundled_policy_round_trips_through_config(fake_tool_env) -> None:  # noqa: ANN001
    mcp_servers.register("segmentation", force=True)
    mcp_servers.update_server(
        "segmentation",
        {
            "permission": "confirm",
            "permission_overrides": {"submit_batch": "auto"},
            "enabled_tools": ["submit_batch", "list_tasks"],
        },
    )

    entry = mcp_servers._config_entry("segmentation")

    assert entry is not None
    assert entry["permission"] == "confirm"
    assert entry["permissionOverrides"] == {"submit_batch": "auto"}
    assert entry["enabledTools"] == ["submit_batch", "list_tasks"]

    # A later install/register call must not wipe the user's policy.
    mcp_servers.register("segmentation", force=True)
    entry = mcp_servers._config_entry("segmentation")
    assert entry is not None
    assert entry["permission"] == "confirm"
    assert entry["permissionOverrides"] == {"submit_batch": "auto"}
