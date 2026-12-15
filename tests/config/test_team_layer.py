"""The Mira Server team layer applied to an engine's config (config/team_layer.py)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from mira_engine.config import team_layer
from mira_engine.config.loader import load_config, save_config
from mira_engine.config.ui_runtime import (
    apply_ui_runtime_update,
    build_ui_runtime_payload,
    save_ui_runtime_update,
)

TOKEN = "engine-token-123"
PROXY = "http://127.0.0.1:8740/llm"


def _layer(**overrides) -> team_layer.TeamLayer:
    data = {
        "revision": "r1",
        "providers": {"openai": {"api_key": TOKEN, "api_base": f"{PROXY}/openai", "models": ["gpt-5"],
                                 "enabled": True}},
        "defaults": {"provider": "openai", "model": "gpt-5", "temperature": 0.3},
    }
    data.update(overrides)
    return team_layer.parse_layer(data)


@pytest.fixture(autouse=True)
def _clear_layer():
    team_layer.clear_team_layer()
    yield
    team_layer.clear_team_layer()


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MIRA_HOME", str(tmp_path))
    path = tmp_path / "config.json"
    monkeypatch.setenv("MIRA_CONFIG_PATH", str(path))
    return path


def _write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_no_layer_changes_nothing(config_path: Path) -> None:
    _write(config_path, {"providers": {"openai": {"apiKey": "sk-user"}}})
    config = load_config(config_path)
    assert config.providers.openai.api_key == "sk-user"
    assert "team" not in build_ui_runtime_payload(config, projects_root=config_path.parent,
                                                  config_path=config_path, persisted=False)


def test_team_provider_replaces_the_users_and_is_never_saved(config_path: Path) -> None:
    _write(config_path, {"providers": {"openai": {"apiKey": "sk-user", "models": ["mine"]},
                                       "deepseek": {"apiKey": "sk-deep"}}})
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    assert config.providers.openai.api_key == TOKEN
    assert config.providers.openai.api_base == f"{PROXY}/openai"
    assert config.providers.deepseek.api_key == "sk-deep"  # not a team provider

    save_config(config, config_path)
    saved = _read(config_path)
    assert saved["providers"]["openai"]["apiKey"] == "sk-user"
    assert saved["providers"]["openai"]["models"] == ["mine"]
    assert TOKEN not in config_path.read_text(encoding="utf-8")


def test_team_provider_absent_for_the_user_is_not_saved(config_path: Path) -> None:
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    save_config(config, config_path)
    saved = _read(config_path)
    assert "openai" not in saved["providers"]
    assert TOKEN not in config_path.read_text(encoding="utf-8")


def test_defaults_fill_only_what_the_user_has_not_set(config_path: Path) -> None:
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    assert config.agents.defaults.provider == "openai"
    assert config.agents.defaults.model == "gpt-5"
    assert config.agents.defaults.temperature == 0.3

    _write(config_path, {"agents": {"defaults": {"model": "deepseek/deepseek-chat", "temperature": 0.9}}})
    config = load_config(config_path)
    # The user picked a model, so the team's provider/model pair stays out.
    assert config.agents.defaults.model == "deepseek/deepseek-chat"
    assert config.agents.defaults.provider != "openai"
    assert config.agents.defaults.temperature == 0.9


def test_builtin_defaults_written_at_first_start_do_not_count_as_choices(config_path: Path) -> None:
    from mira_engine.config.schema import Config

    # What an engine writes the first time it starts, before Mira Server pushes the layer.
    save_config(Config(), config_path)
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    assert (config.agents.defaults.provider, config.agents.defaults.model) == ("openai", "gpt-5")
    assert config.agents.defaults.temperature == 0.3


def test_defaults_left_at_the_team_value_keep_following_the_team(config_path: Path) -> None:
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    save_config(config, config_path)
    defaults = _read(config_path)["agents"]["defaults"]
    assert "model" not in defaults and "provider" not in defaults and "temperature" not in defaults

    team_layer.set_team_layer(_layer(defaults={"provider": "openai", "model": "gpt-5-mini"}))
    assert load_config(config_path).agents.defaults.model == "gpt-5-mini"


def test_ui_save_keeps_the_layer_out_and_keeps_user_choices(config_path: Path) -> None:
    _write(config_path, {"providers": {"openai": {"apiKey": "sk-user"}}})
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    body = {
        "runtime": {"provider": "openai", "model": "gpt-5", "temperature": 0.7},
        "providers": {"openai": {"api_base": f"{PROXY}/openai"}, "deepseek": {"api_key": "sk-deep"}},
    }
    apply_ui_runtime_update(config, body, current_projects_root=config_path.parent)
    save_ui_runtime_update(config, body, current_projects_root=config_path.parent, config_path=config_path)

    saved = _read(config_path)
    assert TOKEN not in config_path.read_text(encoding="utf-8")
    assert saved["providers"]["openai"]["apiKey"] == "sk-user"
    assert saved["providers"]["deepseek"]["apiKey"] == "sk-deep"
    defaults = saved["agents"]["defaults"]
    assert defaults["temperature"] == 0.7  # changed by the user
    assert "model" not in defaults and "provider" not in defaults  # still the team's


@pytest.mark.parametrize("update", [
    {"api_key": "sk-other"},
    {"api_base": "https://example.com/v1"},
    {"models": ["other"]},
    {"enabled": False},
])
def test_team_provider_changes_are_locked(config_path: Path, update: dict) -> None:
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    with pytest.raises(team_layer.TeamLockedError) as info:
        apply_ui_runtime_update(config, {"providers": {"openai": update}}, current_projects_root=config_path.parent)
    assert info.value.code == "locked_by_team"


def test_resending_team_provider_values_is_allowed(config_path: Path) -> None:
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    _, changed = apply_ui_runtime_update(
        config,
        {"providers": {"openai": {"api_key": "", "api_base": f"{PROXY}/openai", "models": ["gpt-5"],
                                  "enabled": True}}},
        current_projects_root=config_path.parent,
    )
    assert changed is False


def test_team_model_params_are_enforced_and_locked(config_path: Path) -> None:
    _write(config_path, {"providers": {"modelParams": [{"pattern": "mine", "params": {}}]}})
    rules = [{"pattern": "gpt-5*", "params": {"temperature": None}}]
    team_layer.set_team_layer(_layer(model_params=rules))
    config = load_config(config_path)
    assert [rule.pattern for rule in config.providers.model_params] == ["gpt-5*"]
    with pytest.raises(team_layer.TeamLockedError):
        apply_ui_runtime_update(config, {"model_params": []}, current_projects_root=config_path.parent)
    save_config(config, config_path)
    assert _read(config_path)["providers"]["modelParams"] == [{"pattern": "mine", "params": {}}]


def test_payload_marks_team_providers_and_hides_the_engine_token(config_path: Path) -> None:
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    payload = build_ui_runtime_payload(config, projects_root=config_path.parent, config_path=config_path,
                                       persisted=False)
    openai = payload["providers"]["openai"]
    assert openai["managed_by"] == "team" and openai["api_key_configured"] is True
    assert openai["api_key_preview"] is None
    assert "managed_by" not in payload["providers"]["deepseek"]
    assert payload["team"] == {"revision": "r1", "providers": ["openai"], "model_params": False,
                               "defaults": ["model", "provider", "temperature"], "subscription_quota": {}}
    assert TOKEN not in json.dumps(payload)


def test_team_named_custom_provider_is_added_locked_and_never_saved(config_path: Path) -> None:
    _write(config_path, {"providers": {"customProviders": {"custom_mine": {"apiKey": "sk-mine", "apiBase": "https://mine/v1",
                                                                           "name": "Mine"}}}})
    team_layer.set_team_layer(_layer(providers={"custom_corp": {
        "api_key": TOKEN, "api_base": f"{PROXY}/custom_corp", "models": ["corp-model"], "enabled": True,
        "name": "Corp LLM"}}))
    config = load_config(config_path)
    corp = config.providers.custom_providers["custom_corp"]
    assert (corp.api_key, corp.api_base, corp.name) == (TOKEN, f"{PROXY}/custom_corp", "Corp LLM")
    assert config.providers.custom_providers["custom_mine"].api_key == "sk-mine"
    payload = build_ui_runtime_payload(config, projects_root=config_path.parent, config_path=config_path,
                                       persisted=False)
    assert payload["providers"]["custom_corp"]["managed_by"] == "team"
    for update in ({"api_key": "sk-x"}, {"name": "Renamed"}):
        with pytest.raises(team_layer.TeamLockedError):
            apply_ui_runtime_update(config, {"providers": {"custom_corp": update}},
                                    current_projects_root=config_path.parent)
    with pytest.raises(team_layer.TeamLockedError):
        apply_ui_runtime_update(config, {"providers": {"custom_corp": None}}, current_projects_root=config_path.parent)
    save_config(config, config_path)
    saved = _read(config_path)["providers"]["customProviders"]
    assert list(saved) == ["custom_mine"] and TOKEN not in config_path.read_text(encoding="utf-8")


def test_team_name_of_the_first_custom_provider_replaces_the_users(config_path: Path) -> None:
    _write(config_path, {"providers": {"custom": {"apiKey": "sk-mine", "name": "Mine"}}})
    team_layer.set_team_layer(_layer(providers={"custom": {
        "api_key": TOKEN, "api_base": f"{PROXY}/custom", "models": [], "enabled": None, "name": "Corp LLM"}}))
    config = load_config(config_path)
    assert config.providers.custom.name == "Corp LLM"
    payload = build_ui_runtime_payload(config, projects_root=config_path.parent, config_path=config_path,
                                       persisted=False)
    assert payload["providers"]["custom"]["display_name"] == "Corp LLM"
    with pytest.raises(team_layer.TeamLockedError):
        apply_ui_runtime_update(config, {"providers": {"custom": {"name": "Renamed"}}},
                                current_projects_root=config_path.parent)
    save_config(config, config_path)
    assert _read(config_path)["providers"]["custom"] == {"apiKey": "sk-mine", "name": "Mine"}


def test_users_add_their_own_custom_providers_next_to_the_teams(config_path: Path) -> None:
    team_layer.set_team_layer(_layer(providers={"custom": {
        "api_key": TOKEN, "api_base": f"{PROXY}/custom", "models": [], "enabled": True, "name": "ECNU"}}))
    config = load_config(config_path)
    apply_ui_runtime_update(config, {"providers": {"custom_mine": {
        "api_key": "sk-mine", "api_base": "https://mine/v1", "enabled": True, "name": "My gateway"}}},
        current_projects_root=config_path.parent)
    save_config(config, config_path)
    config = load_config(config_path)
    payload = build_ui_runtime_payload(config, projects_root=config_path.parent, config_path=config_path,
                                       persisted=False)
    assert payload["providers"]["custom"]["managed_by"] == "team"
    assert "managed_by" not in payload["providers"]["custom_mine"]
    assert payload["providers"]["custom_mine"]["display_name"] == "My gateway"
    saved = _read(config_path)["providers"]
    assert saved["customProviders"]["custom_mine"]["apiKey"] == "sk-mine"
    assert TOKEN not in config_path.read_text(encoding="utf-8")


def test_the_apps_setup_placeholder_does_not_block_team_defaults(config_path: Path) -> None:
    _write(config_path, {"agents": {"defaults": {"provider": "custom", "model": "custom/mira-ui-bundle-setup"}},
                         "providers": {"custom": {"apiBase": "http://127.0.0.1:9/v1"}}})
    team_layer.set_team_layer(_layer())
    config = load_config(config_path)
    assert (config.agents.defaults.provider, config.agents.defaults.model) == ("openai", "gpt-5")


def test_providers_the_team_does_not_configure_stay_the_users(config_path: Path) -> None:
    # An earlier Mira Server also sent the providers administrators turned off; that is ignored.
    _write(config_path, {"providers": {"deepseek": {"apiKey": "sk-deep", "enabled": True}}})
    team_layer.set_team_layer(team_layer.parse_layer({"revision": "r1", "providers": {},
                                                      "disabled": ["deepseek", "ollama"]}))
    config = load_config(config_path)
    assert (config.providers.deepseek.api_key, config.providers.deepseek.enabled) == ("sk-deep", True)
    payload = build_ui_runtime_payload(config, projects_root=config_path.parent, config_path=config_path,
                                       persisted=False)
    assert "managed_by" not in payload["providers"]["deepseek"]
    assert "managed_by" not in payload["providers"]["ollama"]
    apply_ui_runtime_update(config, {"providers": {"ollama": {"enabled": True, "api_base": "http://localhost:11434"}}},
                            current_projects_root=config_path.parent)
    assert config.providers.ollama.enabled is True


@pytest.mark.parametrize("data, message", [
    ([], "object or null"),
    ({"providers": {"openai": "x"}}, "must be an object"),
    ({"providers": {"openai": {"api_key": 1}}}, "must be strings"),
    ({"providers": {"custom_x": {"name": 3}}}, "name must be a string"),
    ({"defaults": {"workspace": "/tmp"}}, "unknown default"),
    ({"model_params": [{"pattern": 1}]}, "pattern"),
])
def test_parse_layer_rejects_malformed_layers(data, message: str) -> None:
    with pytest.raises(team_layer.TeamLayerError, match=message):
        team_layer.parse_layer(data)


def test_parse_layer_skips_what_a_newer_server_adds() -> None:
    layer = team_layer.parse_layer({
        "revision": "r9", "future_setting": {"x": 1},
        "providers": {"openai": {"api_key": TOKEN, "api_base": f"{PROXY}/openai", "models": [], "enabled": None,
                                 "future_field": 1},
                      "provider_from_the_future": {"api_key": TOKEN}},
    })
    assert list(layer.providers) == ["openai"]


def test_parse_layer_null_clears() -> None:
    assert team_layer.parse_layer(None).empty
    assert team_layer.parse_layer({}).empty


def test_only_matching_team_proxy_uses_native_upstream_model_levels(tmp_path: Path) -> None:
    from mira_engine.providers.reasoning import reasoning_capability
    from mira_server.team import TeamConfig

    team = TeamConfig(tmp_path / "server" / "team-config.json")
    team.update({"providers": {"nvidia": {"api_key": "secret"}}})
    layer = team_layer.parse_layer(team.layer_for(TOKEN, PROXY))
    team_layer.set_team_layer(layer)
    model = "azure/openai/gpt-5.5"
    expected = reasoning_capability("nvidia", model)
    assert expected.source == "model" and "xhigh" in expected.levels
    assert reasoning_capability("nvidia", model, f"{PROXY}/nvidia") == expected
    assert reasoning_capability("nvidia", model, "https://other.example/v1").source == "unknown"
    # Learning new capabilities should update a pending request without restarting the agent.
    refreshed = team.layer_for(TOKEN, PROXY)
    refreshed["reasoning"]["nvidia"].update(levels={model: []}, expires_at=4_000_000_000)
    assert not team_layer.set_team_layer(team_layer.parse_layer(refreshed))
    assert reasoning_capability("nvidia", model, f"{PROXY}/nvidia") == ((), "provider")


# ── the engine endpoint ──────────────────────────────────────────────


def _channel(updated: AsyncMock):
    from mira_engine.channels.ui import UiChannel

    channel = UiChannel.__new__(UiChannel)
    channel._on_runtime_config_updated = updated
    channel.projects_root = Path("/tmp/projects")
    channel._audit = MagicMock()
    return channel


def _request(body) -> MagicMock:
    request = MagicMock(spec=web.Request)
    request.json = AsyncMock(return_value=body)
    return request


async def test_endpoint_sets_the_layer_and_reconfigures(config_path: Path) -> None:
    updated = AsyncMock()
    channel = _channel(updated)
    layer = {"revision": "r2", "providers": {"openai": {"api_key": TOKEN, "api_base": f"{PROXY}/openai",
                                                         "models": [], "enabled": None}}}
    response = await channel._handle_team_layer(_request({"layer": layer}))
    assert response.status == 200 and json.loads(response.text) == {"ok": True, "revision": "r2"}
    assert team_layer.get_team_layer().revision == "r2"
    config = updated.await_args.args[0]
    assert config.providers.openai.api_key == TOKEN
    # The audit entry names what the layer manages, never the token.
    assert TOKEN not in json.dumps(channel._audit.call_args.kwargs, default=str)

    # The same layer again: nothing to reconfigure.
    await channel._handle_team_layer(_request({"layer": layer}))
    assert updated.await_count == 1


@pytest.mark.parametrize("body", [[], {}, {"layer": []}, {"layer": {"providers": {"openai": 1}}}])
async def test_endpoint_rejects_bad_bodies(body) -> None:
    channel = _channel(AsyncMock())
    response = await channel._handle_team_layer(_request(body))
    assert response.status == 400
    assert team_layer.get_team_layer().empty


async def test_endpoint_takes_subscription_caps_and_reports_them(config_path: Path) -> None:
    channel = _channel(AsyncMock())
    layer = {"revision": "r3", "subscription_quota": {"openai_codex": {"five_hour": 80, "weekly": 90}}}
    response = await channel._handle_team_layer(_request({"layer": layer}))
    assert response.status == 200
    assert team_layer.get_team_layer().subscription_quota == {"openai_codex": {"five_hour": 80, "weekly": 90}}
    response = await channel._handle_subscription_usage(_request(None))
    assert json.loads(response.text)["providers"]["openai_codex"]["limits"] == {"five_hour": 80, "weekly": 90}


def test_the_team_layer_never_reaches_the_users_mira_account() -> None:
    layer = team_layer.parse_layer({"revision": "r1", "providers": {
        "mira_ai": {"api_key": "proxy-token", "api_base": "https://team.example/v1"}}})
    assert "mira_ai" not in layer.providers
