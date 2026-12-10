import json
from pathlib import Path

import pytest

from mira_engine.config.loader import load_config
from mira_engine.config.schema import Config, ModelParamRule
from mira_engine.config.ui_runtime import (
    apply_ui_runtime_update,
    apply_ui_runtime_update_to_raw_data,
    build_ui_runtime_payload,
    save_ui_runtime_update,
)
from mira_engine.providers.registry import model_overrides_for, set_user_model_param_rules


def test_build_ui_runtime_payload_includes_dynamic_provider_metadata() -> None:
    cfg = Config()
    cfg.agents.defaults.provider = "deepseek"
    cfg.agents.defaults.model = "deepseek/deepseek-chat"
    cfg.providers.deepseek.api_key = "sk-deepseek"
    cfg.providers.proxy = "http://127.0.0.1:7890"

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )

    assert payload["runtime"]["setup_required"] is False
    assert payload["runtime"]["setup_message"] is None
    assert payload["runtime"]["setup_code"] is None
    assert payload["runtime"]["setup_subject"] is None
    assert payload["providers"]["auto"]["display_name"] == "Auto-detect"
    assert payload["providers"]["deepseek"]["display_name"] == "DeepSeek"
    assert payload["providers"]["deepseek"]["api_key_required"] is True
    assert payload["providers"]["deepseek"]["api_key_configured"] is True
    assert "proxy" not in payload["providers"]
    assert payload["provider_proxy"] == "http://127.0.0.1:7890"


def test_build_ui_runtime_payload_serializes_model_params() -> None:
    cfg = Config()
    cfg.providers.model_params = [
        ModelParamRule(pattern="*nemotron*", params={"temperature": 1.0}),
        ModelParamRule(pattern="*o1*", params={"temperature": None}),
    ]

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )

    assert payload["model_params"] == [
        {"pattern": "*nemotron*", "params": {"temperature": 1.0}},
        {"pattern": "*o1*", "params": {"temperature": None}},
    ]


def test_build_ui_runtime_payload_defaults_model_params_empty() -> None:
    payload = build_ui_runtime_payload(
        Config(),
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )

    assert payload["model_params"] == []


def test_apply_ui_runtime_update_sets_model_params_and_registry() -> None:
    set_user_model_param_rules(None)
    cfg = Config()

    _, changed = apply_ui_runtime_update(
        cfg,
        {
            "model_params": [
                {"pattern": "*my-model*", "params": {"temperature": 1.0}},
                {"pattern": "  ", "params": {"temperature": 0.5}},  # blank -> dropped
            ]
        },
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert [r.pattern for r in cfg.providers.model_params] == ["*my-model*"]
    # The rule is live in the registry immediately.
    assert model_overrides_for("custom/my-model-v2") == {"temperature": 1.0}
    set_user_model_param_rules(None)


def test_apply_ui_runtime_update_rejects_bad_model_params() -> None:
    cfg = Config()
    with pytest.raises(ValueError):
        apply_ui_runtime_update(
            cfg,
            {"model_params": [{"pattern": "x", "params": "nope"}]},
            current_projects_root=Path("/tmp/workspace"),
        )


def test_apply_ui_runtime_update_to_raw_data_writes_model_params() -> None:
    data: dict = {}
    apply_ui_runtime_update_to_raw_data(
        data,
        {"model_params": [{"pattern": "*gpt-5*", "params": {"temperature": None}}]},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert data["providers"]["modelParams"] == [
        {"pattern": "*gpt-5*", "params": {"temperature": None}}
    ]


def test_build_ui_runtime_payload_includes_nvidia_provider_metadata() -> None:
    cfg = Config()
    cfg.agents.defaults.provider = "nvidia"
    cfg.agents.defaults.model = "nvidia/deepseek-ai/deepseek-v4-pro"
    cfg.providers.nvidia.api_key = "nvapi-test-key"

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )

    assert payload["runtime"]["setup_required"] is False
    assert payload["providers"]["nvidia"]["display_name"] == "NVIDIA"
    assert payload["providers"]["nvidia"]["api_key_required"] is True
    assert payload["providers"]["nvidia"]["api_base_required"] is False
    assert payload["providers"]["nvidia"]["default_api_base"] == "https://inference-api.nvidia.com/v1"


def test_build_ui_runtime_payload_returns_raw_and_resolved_workspace(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    cfg = Config()
    cfg.agents.defaults.workspace = "~/.mira/workspace"

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=home / ".mira" / "workspace",
        config_path=home / ".mira" / "config.json",
        persisted=False,
    )

    assert payload["projects_root"] == str(home / ".mira" / "workspace")
    assert payload["runtime"]["workspace"] == "~/.mira/workspace"
    assert payload["runtime"]["workspace_resolved"] == str(home / ".mira" / "workspace")


def test_build_ui_runtime_payload_marks_missing_required_provider_config() -> None:
    cfg = Config()
    cfg.agents.defaults.provider = "azure_openai"
    cfg.agents.defaults.model = "gpt-4.1"

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )

    assert payload["runtime"]["setup_required"] is True
    assert "Azure OpenAI requires API Base" in payload["runtime"]["setup_message"]
    assert payload["runtime"]["setup_code"] == "missing_api_base"
    assert payload["runtime"]["setup_subject"] == "Azure OpenAI"


def test_build_ui_runtime_payload_marks_bundle_placeholder_as_setup_required() -> None:
    cfg = Config()
    cfg.agents.defaults.provider = "custom"
    cfg.agents.defaults.model = "custom/mira-ui-bundle-setup"
    cfg.providers.custom.api_base = "http://127.0.0.1:9/v1"

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )

    assert payload["runtime"]["setup_required"] is True
    assert "model access is still unconfigured" in payload["runtime"]["setup_message"]
    # Nothing is set up yet on a fresh desktop install: onboarding starts on this code.
    assert payload["runtime"]["setup_code"] == "missing_runtime"
    assert payload["runtime"]["setup_subject"] == "Custom"


def test_apply_ui_runtime_update_accepts_new_provider_names() -> None:
    cfg = Config()

    next_root, changed = apply_ui_runtime_update(
        cfg,
        {
            "runtime": {
                "provider": "deepseek",
                "model": "deepseek/deepseek-chat",
            },
            "providers": {
                "deepseek": {
                    "api_key": "sk-new-key",
                }
            },
        },
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert next_root == Path("/tmp/workspace").resolve()
    assert cfg.agents.defaults.provider == "deepseek"
    assert cfg.agents.defaults.model == "deepseek/deepseek-chat"
    assert cfg.providers.deepseek.api_key == "sk-new-key"


def test_apply_ui_runtime_update_noop_does_not_flag_changed() -> None:
    cfg = Config()
    defaults = cfg.agents.defaults

    # Re-post the runtime block with the values already in config (the shape the
    # UI sends when only a frontend-only preference was toggled).
    next_root, changed = apply_ui_runtime_update(
        cfg,
        {
            "runtime": {
                "workspace": defaults.workspace,
                "provider": defaults.provider,
                "model": defaults.model,
                "reasoning_effort": defaults.reasoning_effort,
                "max_tool_iterations": defaults.max_tool_iterations,
                "restrict_to_workspace": cfg.tools.restrict_to_workspace,
            },
            "providers": {},
        },
        current_projects_root=Path(defaults.workspace).expanduser(),
    )

    assert changed is False


def test_apply_ui_runtime_update_accepts_global_provider_proxy() -> None:
    cfg = Config()

    next_root, changed = apply_ui_runtime_update(
        cfg,
        {"providers": {"proxy": " http://127.0.0.1:7890 "}},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert next_root == Path("/tmp/workspace").resolve()
    assert cfg.providers.proxy == "http://127.0.0.1:7890"


def test_apply_ui_runtime_update_to_raw_data_preserves_routing_models() -> None:
    data = {
        "agents": {
            "defaults": {
                "workspace": "/tmp/old",
                "provider": "openrouter",
                "model": ["claude-3-opus", "anthropic/claude-sonnet-4-5"],
                "routeModel": ["openai/gpt-4.1-mini", "openai/gpt-4.1-nano"],
                "smallModel": ["deepseek/deepseek-chat", "openai/gpt-4.1-mini"],
                "mediumModel": "anthropic/claude-sonnet-4-5",
                "largeModel": "anthropic/claude-opus-4-5",
            }
        },
        "providers": {
            "openrouter": {
                "apiKey": "existing-key",
            }
        },
    }

    next_root, changed = apply_ui_runtime_update_to_raw_data(
        data,
        {
            "runtime": {
                "workspace": "/tmp/new",
                "provider": "openrouter",
                "model": "openrouter/claude-3-opus",
                "max_tool_iterations": 64,
            },
            "providers": {
                "openrouter": {
                    "api_base": "https://openrouter.ai/api/v1",
                }
            },
        },
        current_projects_root=Path("/tmp/old"),
    )

    defaults = data["agents"]["defaults"]
    assert changed is True
    assert next_root == Path("/tmp/new").resolve()
    assert defaults["workspace"] == "/tmp/new"
    assert defaults["model"] == ["claude-3-opus", "anthropic/claude-sonnet-4-5"]
    assert defaults["routeModel"] == ["openai/gpt-4.1-mini", "openai/gpt-4.1-nano"]
    assert defaults["smallModel"] == ["deepseek/deepseek-chat", "openai/gpt-4.1-mini"]
    assert defaults["mediumModel"] == "anthropic/claude-sonnet-4-5"
    assert defaults["largeModel"] == "anthropic/claude-opus-4-5"
    assert defaults["maxToolIterations"] == 64
    assert data["providers"]["openrouter"]["apiKey"] == "existing-key"
    assert data["providers"]["openrouter"]["apiBase"] == "https://openrouter.ai/api/v1"


def test_build_ui_runtime_payload_includes_temperature() -> None:
    cfg = Config()
    cfg.agents.defaults.temperature = 0.42

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=False,
    )

    assert payload["runtime"]["temperature"] == 0.42


def test_apply_ui_runtime_update_sets_temperature() -> None:
    cfg = Config()

    _, changed = apply_ui_runtime_update(
        cfg,
        {"runtime": {"temperature": 1}},
        current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
    )

    assert changed is True
    assert cfg.agents.defaults.temperature == 1.0


def test_apply_ui_runtime_update_clears_temperature_when_null() -> None:
    cfg = Config()
    cfg.agents.defaults.temperature = 0.7

    _, changed = apply_ui_runtime_update(
        cfg,
        {"runtime": {"temperature": None}},
        current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
    )

    assert changed is True
    assert cfg.agents.defaults.temperature is None


def test_apply_ui_runtime_update_clears_temperature_when_empty_string() -> None:
    cfg = Config()
    cfg.agents.defaults.temperature = 0.7

    _, changed = apply_ui_runtime_update(
        cfg,
        {"runtime": {"temperature": ""}},
        current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
    )

    assert changed is True
    assert cfg.agents.defaults.temperature is None


def test_apply_ui_runtime_update_rejects_out_of_range_temperature() -> None:
    cfg = Config()

    for bad in (-0.1, 2.1, "hot", True):
        try:
            apply_ui_runtime_update(
                cfg,
                {"runtime": {"temperature": bad}},
                current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
            )
        except ValueError:
            continue
        raise AssertionError(f"temperature {bad!r} should have been rejected")


def test_apply_ui_runtime_update_to_raw_data_sets_temperature() -> None:
    data: dict = {"agents": {"defaults": {}}}

    _, changed = apply_ui_runtime_update_to_raw_data(
        data,
        {"runtime": {"temperature": 0.9}},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert data["agents"]["defaults"]["temperature"] == 0.9


def test_build_ui_runtime_payload_exposes_auto_max_rounds() -> None:
    cfg = Config()
    cfg.agents.defaults.auto_max_rounds = 42

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=False,
    )

    assert payload["runtime"]["auto_max_rounds"] == 42


def test_apply_ui_runtime_update_sets_auto_max_rounds() -> None:
    cfg = Config()

    _, changed = apply_ui_runtime_update(
        cfg,
        {"runtime": {"auto_max_rounds": 250}},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert cfg.agents.defaults.auto_max_rounds == 250


def test_apply_ui_runtime_update_resyncs_model_candidates_on_model_switch() -> None:
    """A live model switch must clear the prior provider's stale candidates.

    Regression: switching provider->model to DeepSeek left ``model_candidates``
    at the previous ``openai/openai/gpt-5.5`` value, which the forced DeepSeek
    provider then rejected ("you passed gpt-5.5").
    """
    from mira_engine.config.schema import AgentDefaults

    cfg = Config()
    cfg.agents.defaults = AgentDefaults.model_validate(
        {"provider": "nvidia", "model": "openai/openai/gpt-5.5"}
    )
    assert cfg.agents.defaults.default_model_candidates == ["openai/openai/gpt-5.5"]

    _, changed = apply_ui_runtime_update(
        cfg,
        {"runtime": {"provider": "deepseek", "model": "deepseek/deepseek-v4-pro"}},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert cfg.agents.defaults.model == "deepseek/deepseek-v4-pro"
    assert cfg.agents.defaults.default_model_candidates == ["deepseek/deepseek-v4-pro"]


def test_apply_ui_runtime_update_resyncs_role_candidates_on_role_model_switch() -> None:
    from mira_engine.config.schema import AgentDefaults

    cfg = Config()
    cfg.agents.defaults = AgentDefaults.model_validate(
        {
            "provider": "deepseek",
            "model": "deepseek/deepseek-v4-pro",
            "supervisor_provider": "nvidia",
            "supervisor_model": "openai/openai/gpt-5.5",
        }
    )
    assert cfg.agents.defaults.role_model_candidates("supervisor") == [
        "openai/openai/gpt-5.5"
    ]

    _, changed = apply_ui_runtime_update(
        cfg,
        {"runtime": {"supervisor_model": "deepseek/deepseek-v4-flash"}},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert cfg.agents.defaults.role_model_candidates("supervisor") == [
        "deepseek/deepseek-v4-flash"
    ]


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "10"])
def test_apply_ui_runtime_update_rejects_invalid_auto_max_rounds(bad) -> None:
    cfg = Config()
    with pytest.raises(ValueError):
        apply_ui_runtime_update(
            cfg,
            {"runtime": {"auto_max_rounds": bad}},
            current_projects_root=Path("/tmp/workspace"),
        )


def test_apply_ui_runtime_update_to_raw_data_sets_auto_max_rounds() -> None:
    data: dict = {"agents": {"defaults": {}}}

    _, changed = apply_ui_runtime_update_to_raw_data(
        data,
        {"runtime": {"auto_max_rounds": 75}},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert data["agents"]["defaults"]["autoMaxRounds"] == 75


def test_build_ui_runtime_payload_exposes_models_and_configured() -> None:
    cfg = Config()
    cfg.providers.deepseek.api_key = "sk-deepseek"
    cfg.providers.deepseek.models = ["deepseek/deepseek-chat", "deepseek/deepseek-reasoner"]

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=False,
    )

    deepseek = payload["providers"]["deepseek"]
    assert deepseek["models"] == ["deepseek/deepseek-chat", "deepseek/deepseek-reasoner"]
    assert deepseek["configured"] is True
    # A provider with no key/base/models and not local/oauth is not "configured".
    assert payload["providers"]["openai"]["configured"] is False
    assert payload["providers"]["openai"]["models"] == []


def test_build_ui_runtime_payload_includes_team_role_bindings() -> None:
    cfg = Config()
    cfg.agents.defaults.supervisor_provider = "anthropic"
    cfg.agents.defaults.supervisor_model = "anthropic/claude-opus-4-5"
    cfg.agents.defaults.student_provider = "deepseek"
    cfg.agents.defaults.student_model = "deepseek/deepseek-chat"

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=False,
    )

    runtime = payload["runtime"]
    assert runtime["supervisor_provider"] == "anthropic"
    assert runtime["supervisor_model"] == "anthropic/claude-opus-4-5"
    assert runtime["student_provider"] == "deepseek"
    assert runtime["student_model"] == "deepseek/deepseek-chat"
    # Unset role inherits: provider "auto", model null.
    assert runtime["critic_provider"] == "auto"
    assert runtime["critic_model"] is None


def test_apply_ui_runtime_update_sets_provider_models() -> None:
    cfg = Config()

    _, changed = apply_ui_runtime_update(
        cfg,
        {"providers": {"deepseek": {"models": ["deepseek/deepseek-chat", "  ", "deepseek/deepseek-reasoner"]}}},
        current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
    )

    assert changed is True
    # Blank entries are dropped.
    assert cfg.providers.deepseek.models == ["deepseek/deepseek-chat", "deepseek/deepseek-reasoner"]


def test_apply_ui_runtime_update_sets_role_bindings() -> None:
    cfg = Config()

    _, changed = apply_ui_runtime_update(
        cfg,
        {
            "runtime": {
                "critic_provider": "anthropic",
                "critic_model": "anthropic/claude-opus-4-5",
                "student_model": "",
            }
        },
        current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
    )

    assert changed is True
    assert cfg.agents.defaults.critic_provider == "anthropic"
    assert cfg.agents.defaults.critic_model == "anthropic/claude-opus-4-5"
    assert cfg.agents.defaults.student_model is None


def test_apply_ui_runtime_update_rejects_unknown_role_provider() -> None:
    cfg = Config()

    try:
        apply_ui_runtime_update(
            cfg,
            {"runtime": {"supervisor_provider": "not-a-provider"}},
            current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
        )
    except ValueError as exc:
        assert "unsupported provider" in str(exc)
    else:
        raise AssertionError("unknown role provider should have been rejected")


def test_apply_ui_runtime_update_to_raw_data_sets_role_and_models() -> None:
    data: dict = {"agents": {"defaults": {}}, "providers": {}}

    _, changed = apply_ui_runtime_update_to_raw_data(
        data,
        {
            "runtime": {
                "supervisor_provider": "anthropic",
                "supervisor_model": "anthropic/claude-opus-4-5",
            },
            "providers": {"deepseek": {"models": ["deepseek/deepseek-chat"]}},
        },
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    defaults = data["agents"]["defaults"]
    assert defaults["supervisorProvider"] == "anthropic"
    assert defaults["supervisorModel"] == "anthropic/claude-opus-4-5"
    assert data["providers"]["deepseek"]["models"] == ["deepseek/deepseek-chat"]


def test_build_ui_runtime_payload_enabled_defaults_to_configured() -> None:
    cfg = Config()
    cfg.providers.deepseek.api_key = "sk-deepseek"

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=False,
    )

    # Unset enabled => follows the derived "configured" state.
    assert payload["providers"]["deepseek"]["enabled"] is True
    assert payload["providers"]["openai"]["enabled"] is False


def test_build_ui_runtime_payload_enabled_explicit_overrides_configured() -> None:
    cfg = Config()
    # Configured (has a key) but explicitly disabled.
    cfg.providers.deepseek.api_key = "sk-deepseek"
    cfg.providers.deepseek.enabled = False
    # Not configured but explicitly enabled.
    cfg.providers.openai.enabled = True

    payload = build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=False,
    )

    assert payload["providers"]["deepseek"]["configured"] is True
    assert payload["providers"]["deepseek"]["enabled"] is False
    assert payload["providers"]["openai"]["enabled"] is True


def test_apply_ui_runtime_update_sets_provider_enabled() -> None:
    cfg = Config()

    _, changed = apply_ui_runtime_update(
        cfg,
        {"providers": {"openai": {"enabled": True}, "deepseek": {"enabled": False}}},
        current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
    )

    assert changed is True
    assert cfg.providers.openai.enabled is True
    assert cfg.providers.deepseek.enabled is False


def test_apply_ui_runtime_update_rejects_non_boolean_enabled() -> None:
    cfg = Config()

    try:
        apply_ui_runtime_update(
            cfg,
            {"providers": {"openai": {"enabled": "yes"}}},
            current_projects_root=Path(cfg.agents.defaults.workspace).expanduser(),
        )
    except ValueError as exc:
        assert "enabled must be a boolean" in str(exc)
    else:
        raise AssertionError("non-boolean enabled should have been rejected")


def test_apply_ui_runtime_update_to_raw_data_sets_enabled() -> None:
    data: dict = {"agents": {"defaults": {}}, "providers": {}}

    _, changed = apply_ui_runtime_update_to_raw_data(
        data,
        {"providers": {"openai": {"enabled": True}}},
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert data["providers"]["openai"]["enabled"] is True


def test_save_ui_runtime_update_writes_full_config(tmp_path) -> None:
    """A UI save persists the fully-resolved config (defaults included)."""
    config_path = tmp_path / "config.json"
    # A sparse on-disk config, as produced by an older surgical-merge save.
    config_path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"provider": "nvidia", "model": "nvidia/foo"}},
                "providers": {"nvidia": {"apiKey": "sk-secret", "models": ["nvidia/foo"]}},
            }
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    save_ui_runtime_update(
        config,
        {"runtime": {"reasoning_effort": "high"}},
        current_projects_root=tmp_path,
        config_path=config_path,
    )

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    # Schema defaults that were absent on disk are now materialized.
    assert "gateway" in saved
    assert "api" in saved
    # User values are preserved.
    assert saved["providers"]["nvidia"]["apiKey"] == "sk-secret"
    assert saved["providers"]["nvidia"]["models"] == ["nvidia/foo"]
    assert saved["agents"]["defaults"]["reasoningEffort"] == "high"


def test_save_ui_runtime_update_preserves_unknown_keys(tmp_path) -> None:
    """Legacy top-level keys the schema does not model survive a UI save."""
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"provider": "nvidia", "model": "nvidia/foo"}},
                "providers": {"nvidia": {"apiKey": "sk-secret"}},
                "legacySection": {"kept": True},
            }
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    save_ui_runtime_update(
        config,
        {"runtime": {"reasoning_effort": "low"}},
        current_projects_root=tmp_path,
        config_path=config_path,
    )

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["legacySection"] == {"kept": True}


def _payload(cfg: Config) -> dict:
    return build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )


def test_build_ui_runtime_payload_lists_additional_custom_providers_after_custom() -> None:
    cfg = Config.model_validate(
        {
            "providers": {
                "custom": {"name": "Lab vLLM", "apiBase": "http://lab:8000/v1"},
                "customProviders": {
                    "custom_a1": {"name": "Team gateway", "apiBase": "https://gw.example/v1", "apiKey": "sk-team-1234"},
                    "custom_b2": {"apiBase": "http://other:8000/v1"},
                },
            }
        }
    )

    providers = _payload(cfg)["providers"]
    names = list(providers)

    assert names.index("custom_a1") == names.index("custom") + 1
    assert names.index("custom_b2") == names.index("custom") + 2
    assert providers["custom"]["display_name"] == "Lab vLLM"
    assert providers["custom_a1"]["display_name"] == "Team gateway"
    assert providers["custom_b2"]["display_name"] == "Custom"
    assert providers["custom_a1"]["is_custom"] is True
    assert providers["custom_a1"]["api_base_required"] is True
    assert providers["custom_a1"]["api_key_required"] is False
    assert providers["custom_a1"]["api_key_preview"] == "sk-t...34"
    assert providers["deepseek"]["is_custom"] is False


def test_apply_ui_runtime_update_creates_renames_and_deletes_custom_providers() -> None:
    cfg = Config()
    cfg.providers.custom_providers["custom_old"] = cfg.providers.custom.model_copy()

    _, changed = apply_ui_runtime_update(
        cfg,
        {
            "providers": {
                "custom": {"name": "  Primary  "},
                "custom_new1": {"name": "Gateway", "api_base": "https://gw.example/v1", "models": ["m1"]},
                "custom_old": None,
            },
            "runtime": {"provider": "custom_new1", "model": "m1", "critic_provider": "custom_new1"},
        },
        current_projects_root=Path("/tmp/workspace"),
    )

    assert changed is True
    assert cfg.providers.custom.name == "Primary"
    assert set(cfg.providers.custom_providers) == {"custom_new1"}
    created = cfg.providers.custom_providers["custom_new1"]
    assert (created.name, created.api_base, created.models) == ("Gateway", "https://gw.example/v1", ["m1"])
    assert cfg.agents.defaults.critic_provider == "custom_new1"
    assert cfg.get_provider_name("m1") == "custom_new1"
    assert cfg.get_api_base("m1") == "https://gw.example/v1"


@pytest.mark.parametrize(
    "providers",
    [
        # Two custom providers with the same name (case and spaces ignored).
        {"custom": {"name": "Same"}, "custom_x": {"name": " same "}},
        # A custom provider named like a built-in provider.
        {"custom_x": {"name": "DeepSeek"}},
        # An unnamed additional custom provider would show as "Custom".
        {"custom_x": {"api_base": "http://x/v1"}},
    ],
)
def test_apply_ui_runtime_update_rejects_duplicate_provider_names(providers) -> None:
    with pytest.raises(ValueError, match="already in use"):
        apply_ui_runtime_update(Config(), {"providers": providers}, current_projects_root=Path("/tmp/workspace"))


def test_apply_ui_runtime_update_allows_swapping_custom_names() -> None:
    cfg = Config.model_validate(
        {"providers": {"custom": {"name": "A"}, "customProviders": {"custom_x": {"name": "B"}}}}
    )
    apply_ui_runtime_update(
        cfg,
        {"providers": {"custom": {"name": "B"}, "custom_x": {"name": "A"}}},
        current_projects_root=Path("/tmp/workspace"),
    )
    assert (cfg.providers.custom.name, cfg.providers.custom_providers["custom_x"].name) == ("B", "A")


@pytest.mark.parametrize(
    "providers",
    [
        {"deepseek": {"name": "Mine"}},
        {"custom_Bad!": {"name": "x"}},
        {"custom_x": {"name": 3}},
    ],
)
def test_apply_ui_runtime_update_rejects_invalid_custom_provider_updates(providers) -> None:
    with pytest.raises(ValueError):
        apply_ui_runtime_update(Config(), {"providers": providers}, current_projects_root=Path("/tmp/workspace"))


def test_apply_ui_runtime_update_rejects_role_bound_to_deleted_custom_provider() -> None:
    cfg = Config()
    cfg.providers.custom_providers["custom_gone"] = cfg.providers.custom.model_copy()
    with pytest.raises(ValueError, match="unsupported provider"):
        apply_ui_runtime_update(
            cfg,
            {"providers": {"custom_gone": None}, "runtime": {"critic_provider": "custom_gone"}},
            current_projects_root=Path("/tmp/workspace"),
        )


def test_save_ui_runtime_update_persists_custom_provider_changes(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "providers": {
                    "custom": {"apiBase": "http://lab:8000/v1"},
                    "customProviders": {"custom_old": {"name": "Old", "apiBase": "http://old/v1"}},
                }
            }
        ),
        encoding="utf-8",
    )
    payload = {
        "providers": {
            "custom": {"name": "Lab"},
            "custom_new": {"name": "New", "api_base": "http://new/v1", "api_key": "sk-new"},
            "custom_old": None,
        }
    }
    config = load_config(config_path)
    apply_ui_runtime_update(config, payload, current_projects_root=tmp_path)
    save_ui_runtime_update(config, payload, current_projects_root=tmp_path, config_path=config_path)

    saved = json.loads(config_path.read_text(encoding="utf-8"))["providers"]
    assert saved["custom"]["name"] == "Lab"
    assert set(saved["customProviders"]) == {"custom_new"}
    assert saved["customProviders"]["custom_new"]["apiBase"] == "http://new/v1"
    assert saved["customProviders"]["custom_new"]["apiKey"] == "sk-new"
    reloaded = load_config(config_path)
    assert reloaded.providers.custom_providers["custom_new"].name == "New"


def _runtime_payload(cfg: Config) -> dict:
    return build_ui_runtime_payload(
        cfg,
        projects_root=Path("/tmp/workspace"),
        config_path=Path("/tmp/config.json"),
        persisted=True,
    )


def test_fresh_engine_with_auto_provider_needs_setup() -> None:
    # Default model, no keys: auto-detection finds nothing, so nothing can answer.
    runtime = _runtime_payload(Config())["runtime"]
    assert runtime["setup_required"] is True
    assert runtime["setup_code"] == "missing_runtime"
    assert "anthropic/claude-opus-4-5" in runtime["setup_message"]


def test_auto_provider_that_finds_a_configured_provider_is_set_up() -> None:
    cfg = Config()
    cfg.agents.defaults.model = "deepseek/deepseek-chat"
    cfg.providers.deepseek.api_key = "sk-deepseek"
    assert _runtime_payload(cfg)["runtime"]["setup_required"] is False


def test_mira_ai_counts_as_configured_only_when_signed_in() -> None:
    from mira_engine.account import store

    cfg = Config()
    cfg.agents.defaults.provider = "mira_ai"
    cfg.agents.defaults.model = "mira_ai/deepseek-v3.2"

    payload = _runtime_payload(cfg)
    entry = payload["providers"]["mira_ai"]
    assert entry["display_name"] == "Mira AI"
    assert (entry["is_account"], entry["is_oauth"], entry["api_key_required"]) == (True, True, False)
    assert entry["managed_by"] == "account"
    assert (entry["configured"], entry["enabled"]) == (False, False)
    assert payload["providers"]["deepseek"]["is_account"] is False
    assert payload["runtime"]["setup_required"] is True
    assert payload["runtime"]["setup_code"] == "account_signed_out"
    assert payload["runtime"]["setup_subject"] == "Mira AI"

    store.save_token("mk_token", account_base="https://account.mira-intelligence.com")
    payload = _runtime_payload(cfg)
    assert (payload["providers"]["mira_ai"]["configured"], payload["providers"]["mira_ai"]["enabled"]) == (True, True)
    assert payload["runtime"]["setup_required"] is False
    cfg.agents.defaults.provider = "auto"  # the mira_ai/ prefix selects it
    assert _runtime_payload(cfg)["runtime"]["setup_required"] is False

    store.delete_token()
    assert _runtime_payload(cfg)["runtime"]["setup_code"] == "account_signed_out"


def test_signed_in_mira_ai_keeps_curated_models_separate_from_fetched_cache() -> None:
    from mira_engine.account import store
    from mira_engine.providers.model_fetch import mira_ai_model_cache, write_model_cache

    cfg = Config()
    store.save_token("mk_token", account_base="https://account.mira-intelligence.com")
    assert _runtime_payload(cfg)["providers"]["mira_ai"]["models"] == []  # nothing curated yet

    write_model_cache(mira_ai_model_cache({"data": [
        {"id": "deepseek-v3.2", "allowed": True},
        {"id": "qwen3-max", "allowed": False},
        {"id": "Qwen/Qwen3-8B", "allowed": True},
    ]}, api_base="https://api.mira-intelligence.com/v1"))
    # Fetching the upstream catalog must not auto-dump all models into the candidate list.
    assert _runtime_payload(cfg)["providers"]["mira_ai"]["models"] == []

    apply_ui_runtime_update(
        cfg,
        {"providers": {"mira_ai": {"models": ["mira_ai/deepseek-v3.2"]}}},
        current_projects_root=Path("/tmp"),
    )
    assert _runtime_payload(cfg)["providers"]["mira_ai"]["models"] == ["mira_ai/deepseek-v3.2"]

    store.delete_token()
    assert _runtime_payload(cfg)["providers"]["mira_ai"]["configured"] is False


def test_mira_ai_turned_off_reports_why_and_cannot_be_selected() -> None:
    from mira_engine.account import store

    store.save_token("mk_token", account_base="https://account.mira-intelligence.com")
    cfg = Config.model_validate({
        "agents": {"defaults": {"provider": "mira_ai", "model": "mira_ai/deepseek-v3.2"}},
        "account": {"enabled": False},
    })
    payload = _runtime_payload(cfg)
    assert payload["providers"]["mira_ai"]["configured"] is False
    assert payload["runtime"]["setup_code"] == "account_disabled"

    other = Config.model_validate({"account": {"enabled": False}})
    with pytest.raises(ValueError, match="account.enabled"):
        apply_ui_runtime_update(other, {"runtime": {"provider": "mira_ai"}},
                                current_projects_root=Path("/tmp/workspace"))
    assert other.agents.defaults.provider == "auto"


def test_save_ui_runtime_update_does_not_write_default_ui_disabled(tmp_path) -> None:
    """Saving UI settings on a minimal config must not write channels.ui.enabled=false."""
    from mira_engine.cli.commands import _ui_enabled_in_config_file

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"provider": "nvidia", "model": "nvidia/foo"}},
                "providers": {"nvidia": {"apiKey": "${NVIDIA_API_KEY}"}},
            }
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = {"runtime": {"reasoning_effort": "high"}}
    apply_ui_runtime_update(config, payload, current_projects_root=tmp_path)
    save_ui_runtime_update(config, payload, current_projects_root=tmp_path, config_path=config_path)

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert "ui" not in (saved.get("channels") or {})
    assert _ui_enabled_in_config_file(config_path) is None
    assert saved["providers"]["nvidia"]["apiKey"] == "${NVIDIA_API_KEY}"


@pytest.mark.parametrize(
    ("channels_in", "expected_enabled"),
    [
        ({"ui": {"enabled": False}}, False),
        ({"ui": {"enabled": True}}, True),
        ({"web": {"enabled": False}}, False),
        ({"web": {"enabled": True}}, True),
    ],
)
def test_save_ui_runtime_update_preserves_explicit_ui_or_legacy_web_channel(
    tmp_path, channels_in: dict, expected_enabled: bool
) -> None:
    from mira_engine.cli.commands import _ui_enabled_in_config_file

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"channels": channels_in}),
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = {"runtime": {"reasoning_effort": "medium"}}
    apply_ui_runtime_update(config, payload, current_projects_root=tmp_path)
    save_ui_runtime_update(config, payload, current_projects_root=tmp_path, config_path=config_path)

    assert _ui_enabled_in_config_file(config_path) is expected_enabled


def test_save_ui_runtime_update_does_not_persist_host_policy_overrides(tmp_path) -> None:
    """Host-policy-enforced settings must never be baked into the user's config.json."""
    from mira_engine.security import host_policy

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"agents": {"defaults": {"provider": "nvidia", "model": "nvidia/foo"}}}),
        encoding="utf-8",
    )
    host_policy.POLICY_PATH.parent.mkdir(parents=True, exist_ok=True)
    host_policy.POLICY_PATH.write_text(
        '[tools]\nrestrict_to_workspace = true\n[sandbox]\nmode = "seatbelt"\nnetwork = "proxy"\n',
        encoding="utf-8",
    )
    host_policy.reset_cache()
    try:
        config = load_config(config_path)
        assert config.tools.restrict_to_workspace is True
        assert config.tools.exec.sandbox == "seatbelt"
        assert config.tools.exec.sandbox_network == "proxy"

        # UI echoes the policy-enforced restrict_to_workspace=True while editing another field.
        payload = {"runtime": {"reasoning_effort": "high", "restrict_to_workspace": True}}
        apply_ui_runtime_update(config, payload, current_projects_root=tmp_path)
        save_ui_runtime_update(config, payload, current_projects_root=tmp_path, config_path=config_path)
    finally:
        host_policy.POLICY_PATH.unlink(missing_ok=True)
        host_policy.reset_cache()

    reloaded = load_config(config_path)
    assert reloaded.agents.defaults.reasoning_effort == "high"
    assert reloaded.tools.restrict_to_workspace is False
    assert reloaded.tools.exec.sandbox == ""
    assert reloaded.tools.exec.sandbox_network == "full"


def test_save_ui_runtime_update_uses_lock_and_atomic_write(tmp_path, monkeypatch) -> None:
    """UI config saves must synchronize with other config.json writers and replace atomically."""
    from mira_engine.utils import locks

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"agents": {"defaults": {"provider": "nvidia", "model": "nvidia/foo"}}}),
        encoding="utf-8",
    )

    locked_paths: list[Path] = []
    atomic_paths: list[Path] = []
    orig_lock = locks.interprocess_lock
    orig_atomic = locks.atomic_write_text

    from contextlib import contextmanager

    @contextmanager
    def spy_lock(target: Path, *, timeout: float = 10.0):
        locked_paths.append(Path(target))
        with orig_lock(target, timeout=timeout) as ok:
            yield ok

    def spy_atomic(path: Path, content: str) -> None:
        atomic_paths.append(Path(path))
        orig_atomic(path, content)

    monkeypatch.setattr(locks, "interprocess_lock", spy_lock)
    monkeypatch.setattr(locks, "atomic_write_text", spy_atomic)

    config = load_config(config_path)
    payload = {"runtime": {"reasoning_effort": "high"}}
    apply_ui_runtime_update(config, payload, current_projects_root=tmp_path)
    save_ui_runtime_update(config, payload, current_projects_root=tmp_path, config_path=config_path)

    assert config_path in locked_paths
    assert config_path in atomic_paths


def test_save_ui_runtime_update_persists_mira_ai_with_legacy_top_level_keys(tmp_path) -> None:
    """Legacy/unknown top-level keys in config.json must not make load_config revert saves."""
    config_path = tmp_path / "config.json"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path.write_text(
        json.dumps(
            {
                "agents": {
                    "defaults": {
                        "workspace": str(workspace),
                        "provider": "custom",
                        "model": "custom/mira-ui-bundle-setup",
                    }
                },
                "providers": {"custom": {"apiBase": "http://127.0.0.1:9/v1"}},
                "channels": {"ui": {"enabled": True, "allowFrom": ["*"]}},
                "community": {"enabled": True},
                "profile": {"onboarded": True},
                "plugins": {"registryUrl": "https://example.invalid"},
            }
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    assert config.agents.defaults.provider == "custom"

    payload = {
        "runtime": {"provider": "mira_ai", "model": "mira_ai/deepseek-v3.2"},
        "providers": {"mira_ai": {"api_base": None, "models": ["mira_ai/deepseek-v3.2"]}},
    }
    _, changed = apply_ui_runtime_update(config, payload, current_projects_root=workspace)
    assert changed is True
    save_ui_runtime_update(config, payload, current_projects_root=workspace, config_path=config_path)

    reloaded = load_config(config_path)
    assert reloaded.agents.defaults.provider == "mira_ai"
    assert reloaded.agents.defaults.model == "mira_ai/deepseek-v3.2"
    assert reloaded.providers.mira_ai.models == ["mira_ai/deepseek-v3.2"]

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    assert raw["community"] == {"enabled": True}
    assert raw["profile"] == {"onboarded": True}
    assert raw["plugins"] == {"registryUrl": "https://example.invalid"}


def test_save_config_and_resolve_env_vars_preserve_curated_mira_ai_models(tmp_path) -> None:
    """save_config (MCP/Mesh/CLI) and resolve_config_env_vars must keep curated Mira AI models."""
    from mira_engine.config.loader import resolve_config_env_vars, save_config

    assert "miraAi" not in Config().model_dump(by_alias=True)["providers"]

    config_path = tmp_path / "config.json"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg = Config()
    cfg.agents.defaults.workspace = str(workspace)
    cfg.agents.defaults.provider = "mira_ai"
    cfg.agents.defaults.model = "mira_ai/Qwen/Qwen3-235B"
    cfg.providers.mira_ai.models = ["mira_ai/deepseek-v3.2", "mira_ai/Qwen/Qwen3-235B"]
    cfg.providers.mira_ai.enabled = True

    save_config(cfg, config_path)
    reloaded = load_config(config_path)
    assert reloaded.providers.mira_ai.models == ["mira_ai/deepseek-v3.2", "mira_ai/Qwen/Qwen3-235B"]
    assert reloaded.providers.mira_ai.enabled is True

    resolved = resolve_config_env_vars(reloaded)
    assert resolved.providers.mira_ai.models == ["mira_ai/deepseek-v3.2", "mira_ai/Qwen/Qwen3-235B"]
    assert resolved.providers.mira_ai.enabled is True


def test_save_ui_runtime_update_recovers_from_invalid_unrelated_field(tmp_path) -> None:
    """If an existing config.json has an invalid unrelated field, saving still produces a loadable config."""
    config_path = tmp_path / "config.json"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path.write_text(
        json.dumps(
            {
                "agents": {
                    "defaults": {
                        "workspace": str(workspace),
                        "provider": "custom",
                        "model": "custom/mira-ui-bundle-setup",
                    }
                },
                "tools": {"exec": {"sandboxNetwork": "removed_legacy_mode"}},
            }
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = {
        "runtime": {"provider": "mira_ai", "model": "mira_ai/deepseek-v3.2"},
        "providers": {"mira_ai": {"api_base": None, "models": ["mira_ai/deepseek-v3.2"]}},
    }
    apply_ui_runtime_update(config, payload, current_projects_root=workspace)
    save_ui_runtime_update(config, payload, current_projects_root=workspace, config_path=config_path)

    reloaded = load_config(config_path)
    assert reloaded.agents.defaults.provider == "mira_ai"
    assert reloaded.agents.defaults.model == "mira_ai/deepseek-v3.2"
    assert reloaded.providers.mira_ai.models == ["mira_ai/deepseek-v3.2"]


