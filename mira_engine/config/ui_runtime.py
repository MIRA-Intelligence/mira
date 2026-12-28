"""UI-facing runtime config serialization and validation helpers."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from loguru import logger
from pydantic.alias_generators import to_camel

from mira_engine.config import team_layer
from mira_engine.config.schema import (
    CUSTOM_PROVIDER_ID_PATTERN,
    AgentDefaults,
    Config,
    ProviderConfig,
    ProvidersConfig,
    is_custom_provider_id,
)
from mira_engine.providers.model_fetch import cache_matches_route, catalogue_base, read_model_cache
from mira_engine.providers.reasoning import EFFORT_LEVELS, reasoning_capability, validate_levels
from mira_engine.providers.registry import find_by_name
from mira_engine.security.host_policy import RESTRICT_PATH, check_runtime_change

# ``team`` profile roles, each bindable to its own provider + model.
_TEAM_ROLES = ("supervisor", "student", "critic")
_BUNDLE_SETUP_PROVIDER = "custom"
_BUNDLE_SETUP_MODEL = "custom/mira-ui-bundle-setup"
_BUNDLE_SETUP_API_BASE = "http://127.0.0.1:9/v1"


def _mask_secret(value: str) -> str | None:
    text = value.strip()
    if not text:
        return None
    if len(text) <= 6:
        return "*" * len(text)
    return f"{text[:4]}...{text[-2:]}"


def _provider_field_names() -> tuple[str, ...]:
    # ProvidersConfig also contains global settings (`proxy`, `model_params`).
    # The UI provider map below only serializes concrete ProviderConfig entries.
    _non_provider = {"proxy", "model_params", "custom_providers"}
    return tuple(name for name in ProvidersConfig.model_fields.keys() if name not in _non_provider)


def _provider_entries(config: Config) -> list[tuple[str, ProviderConfig]]:
    """Every provider the UI can configure; additional custom providers follow ``custom``."""
    entries: list[tuple[str, ProviderConfig]] = []
    for provider_name in _provider_field_names():
        entries.append((provider_name, getattr(config.providers, provider_name)))
        if provider_name == "custom":
            entries.extend(config.providers.custom_providers.items())
    return entries


def _is_additional_custom_id(name: str) -> bool:
    return bool(CUSTOM_PROVIDER_ID_PATTERN.match(name))


def provider_test_config(config: Config, name: str, body: dict[str, Any]) -> tuple[Config, str]:
    """Resolve a single editor request without modifying a live or shared provider."""
    spec = find_by_name(name)
    if spec:
        name = spec.name
    elif not _is_additional_custom_id(name):
        raise ValueError(f"unknown provider: {name}")

    team_layer.check_provider_change(config, name, body)
    draft = config.model_copy(deep=True)
    provider = draft.providers.entry(name)
    if provider is None:
        if not _is_additional_custom_id(name) or "api_base" not in body:
            raise ValueError(f"unknown provider: {name}")
        # A new custom connection must never inherit the default custom provider's key.
        provider = ProviderConfig()
        draft.providers.custom_providers[name] = provider

    api_key = body.get("api_key")
    if api_key is not None and not isinstance(api_key, str):
        raise ValueError("api_key must be a string")
    if api_key and api_key.strip():
        provider.api_key = api_key.strip()
    if "api_base" in body:
        api_base = body["api_base"]
        if api_base is not None and not isinstance(api_base, str):
            raise ValueError("api_base must be a string or null")
        provider.api_base = (api_base or "").strip() or None
    return draft, name


def _clean_provider_display_name(value: Any, provider_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"providers.{provider_name}.name must be a string or null")
    return value.strip() or None


def _provider_display_name(provider_name: str) -> str:
    if provider_name == "auto":
        return "Auto-detect"
    spec = find_by_name(provider_name)
    if spec is not None:
        return spec.label
    return provider_name.replace("_", " ").replace("-", " ").title()


def _provider_metadata(provider_name: str) -> dict[str, Any]:
    if _is_additional_custom_id(provider_name):
        provider_name = "custom"
    if provider_name == "auto":
        return {
            "display_name": _provider_display_name(provider_name),
            "api_key_required": False,
            "api_base_required": False,
            "default_api_base": None,
            "is_oauth": False,
            "is_local": False,
            "is_subscription": False,
            "is_account": False,
        }

    spec = find_by_name(provider_name)
    if spec is None:
        return {
            "display_name": _provider_display_name(provider_name),
            "api_key_required": provider_name != "custom",
            "api_base_required": provider_name == "custom",
            "default_api_base": None,
            "is_oauth": False,
            "is_local": False,
            "is_subscription": False,
            "is_account": False,
        }

    api_key_required = not (spec.is_oauth or spec.is_local or provider_name == "custom")
    api_base_required = provider_name in {"custom", "azure_openai"} or (
        spec.is_local and not spec.default_api_base
    )
    return {
        "display_name": spec.label,
        "api_key_required": api_key_required,
        "api_base_required": api_base_required,
        "default_api_base": spec.default_api_base or None,
        "is_oauth": bool(spec.is_oauth),
        "is_local": bool(spec.is_local),
        "is_subscription": bool(spec.is_subscription),
        "is_account": bool(spec.is_account),
    }


def _ensure_json_record(parent: dict[str, Any], key: str) -> dict[str, Any]:
    value = parent.get(key)
    if isinstance(value, dict):
        return value
    record: dict[str, Any] = {}
    parent[key] = record
    return record


def _key_for_alias(record: dict[str, Any], field_name: str, alias: str | None = None) -> str:
    alias = alias or to_camel(field_name)
    if field_name in record and alias not in record:
        return field_name
    if alias in record:
        return alias
    return alias


def _set_alias_value(
    record: dict[str, Any],
    field_name: str,
    value: Any,
    *,
    alias: str | None = None,
) -> None:
    record[_key_for_alias(record, field_name, alias)] = value


def _raw_model_matches_runtime_value(
    raw_value: Any,
    *,
    provider: str,
    runtime_model: str,
) -> bool:
    try:
        defaults = AgentDefaults.model_validate({"provider": provider, "model": raw_value})
    except Exception:
        return raw_value == runtime_model
    return defaults.primary_model == runtime_model


def _set_model_preserving_candidates(
    defaults: dict[str, Any],
    model: str,
    *,
    provider: str,
) -> None:
    current = defaults.get("model")
    if _raw_model_matches_runtime_value(current, provider=provider, runtime_model=model):
        return
    defaults["model"] = model


def _provider_config_record(
    providers: dict[str, Any],
    provider_name: str,
) -> dict[str, Any]:
    key = _key_for_alias(providers, provider_name, to_camel(provider_name))
    value = providers.get(key)
    if isinstance(value, dict):
        return value
    record: dict[str, Any] = {}
    providers[key] = record
    return record


def _build_provider_payload(config: Config) -> dict[str, dict[str, Any]]:
    providers: dict[str, dict[str, Any]] = {
        "auto": {
            "api_key_configured": False,
            "api_key_preview": None,
            "api_base": None,
            "models": [],
            "configured": False,
            "enabled": False,
            **_provider_metadata("auto"),
        }
    }
    for provider_name, provider_cfg in _provider_entries(config):
        meta = _provider_metadata(provider_name)
        is_custom = is_custom_provider_id(provider_name)
        if is_custom and provider_cfg.name:
            meta["display_name"] = provider_cfg.name
        api_key_configured = bool(provider_cfg.api_key)
        models = list(provider_cfg.models)
        # "Configured" means the provider has enough to be usable: a
        # credential/endpoint, a local/OAuth backend, or a curated model list.
        configured = (
            api_key_configured
            or bool(provider_cfg.api_base)
            or bool(meta["is_local"])
            or bool(meta["is_oauth"])
            or bool(models)
        )
        # "Enabled" is the explicit on/off toggle. ``None`` (unset) falls back to
        # the derived ``configured`` state so existing configs keep working.
        explicit_enabled = provider_cfg.enabled
        enabled = configured if explicit_enabled is None else bool(explicit_enabled)
        providers[provider_name] = {
            "api_key_configured": api_key_configured,
            "api_key_preview": _mask_secret(provider_cfg.api_key),
            "api_base": provider_cfg.api_base,
            "models": models,
            "configured": configured,
            "enabled": enabled,
            "is_custom": is_custom,
            **meta,
        }
        if team_layer.managed_provider(config, provider_name):
            # The key is this engine's token for Mira Server's LLM proxy, not a team key.
            providers[provider_name]["api_key_preview"] = None
            providers[provider_name]["managed_by"] = "team"
        elif not meta["is_account"]:
            providers[provider_name]["reasoning_levels"] = provider_cfg.effort_overrides(provider_name)
        if meta["is_account"]:
            # Mira AI: configured means signed in (and Mira accounts allowed here).
            signed_in = _account_signed_in(config)
            providers[provider_name].update(
                configured=signed_in,
                enabled=signed_in if explicit_enabled is None else bool(explicit_enabled),
                managed_by="account",
            )
    return providers


def _account_signed_in(config: Config) -> bool:
    from mira_engine.account import store

    return store.account_enabled(config) and store.is_signed_in()


def _account_setup_status(config: Config) -> tuple[bool, str | None, str | None, str | None]:
    from mira_engine.account import store

    label = _provider_display_name("mira_ai")
    reason = store.disabled_reason(config)
    if reason is not None:
        return True, f"{reason} Choose another provider in Settings > Local Runtime Config.", "account_disabled", label
    return (
        True,
        f"{label} needs a Mira account. Sign in from Settings > Providers > {label} "
        "(or run `mira account login`).",
        "account_signed_out",
        label,
    )


def _data_terms(config: Config) -> dict[str, Any] | None:
    """The badge for the primary model's provider: what it does with what Mira sends."""
    from mira_engine.providers.data_terms import terms_for

    defaults = config.agents.defaults
    if not defaults.model:
        return None
    try:
        return terms_for(config, defaults.provider, defaults.model).to_dict()
    except Exception:  # noqa: BLE001 - a badge must never break the settings payload
        return None


def _runtime_setup_status(
    config: Config,
    providers_payload: dict[str, dict[str, Any]],
) -> tuple[bool, str | None, str | None, str | None]:
    defaults = config.agents.defaults
    provider_name = defaults.provider.strip() if isinstance(defaults.provider, str) else ""
    model = defaults.model.strip() if isinstance(defaults.model, str) else ""

    if not provider_name or not model:
        return (
            True,
            "Runtime provider/model is incomplete. Open Settings > Local Runtime Config and finish setup.",
            "missing_runtime",
            None,
        )

    provider_meta = providers_payload.get(provider_name)
    if provider_name != "auto" and provider_meta is None:
        return (
            True,
            f"Runtime provider '{provider_name}' is not recognized by this mira build.",
            "unknown_provider",
            provider_name,
        )

    if provider_name == "auto":
        # Auto-detection only counts when it finds a provider that can serve the
        # model; a fresh engine (default model, no keys) must not look set up.
        resolved = config.get_provider_name(model)
        if resolved is None:
            return (
                True,
                f"No configured provider serves the runtime model '{model}'. "
                "Open Settings > Local Runtime Config and choose a provider.",
                "missing_runtime",
                None,
            )
        resolved_meta = providers_payload.get(resolved) or {}
        if resolved_meta.get("is_account") and not resolved_meta.get("configured"):
            return _account_setup_status(config)

    if provider_meta and provider_meta.get("is_account") and not provider_meta.get("configured"):
        return _account_setup_status(config)

    if provider_name == _BUNDLE_SETUP_PROVIDER:
        custom_base = providers_payload.get("custom", {}).get("api_base")
        normalized_base = custom_base.rstrip("/") if isinstance(custom_base, str) else ""
        if model == _BUNDLE_SETUP_MODEL or normalized_base == _BUNDLE_SETUP_API_BASE.rstrip("/"):
            # The desktop bundle's placeholder runtime: nothing is set up yet.
            return (
                True,
                "Local engine is running, but model access is still unconfigured. Open Settings > Local Runtime Config and choose a provider before retrying.",
                "missing_runtime",
                "Custom",
            )
        if not isinstance(custom_base, str) or not custom_base.strip():
            return (
                True,
                "Custom provider API Base is empty. Open Settings > Local Runtime Config and set API Base.",
                "missing_api_base",
                "Custom",
            )

    if provider_meta and provider_meta.get("api_base_required"):
        api_base = provider_meta.get("api_base")
        if not isinstance(api_base, str) or not api_base.strip():
            label = str(provider_meta.get("display_name") or provider_name)
            return (
                True,
                f"{label} requires API Base. Open Settings > Local Runtime Config and update the endpoint.",
                "missing_api_base",
                label,
            )

    if provider_meta and provider_meta.get("api_key_required") and not provider_meta.get("api_key_configured"):
        label = str(provider_meta.get("display_name") or provider_name)
        return (
            True,
            f"{label} is missing its API key. Open Settings > Local Runtime Config and add the credential.",
            "missing_api_key",
            label,
        )

    return False, None, None, None


def runtime_setup_required(config: Config) -> bool:
    """Whether the runtime still needs setup before a model can answer."""
    return _runtime_setup_status(config, _build_provider_payload(config))[0]


def _runtime_reasoning(config: Config, config_path: Path | None):
    model = config.agents.defaults.primary_model
    provider = config.get_provider_name(model)
    entry = config.get_provider(model)
    return reasoning_capability(
        provider, model, config.get_api_base(model), config_path,
        entry.effort_overrides(provider) if entry and provider else None,
    )


def build_ui_runtime_payload(
    config: Config,
    *,
    projects_root: Path,
    config_path: Path,
    persisted: bool,
) -> dict[str, Any]:
    defaults = config.agents.defaults
    providers = _build_provider_payload(config)
    setup_required, setup_message, setup_code, setup_subject = _runtime_setup_status(config, providers)
    resolved_projects_root = projects_root.expanduser().resolve(strict=False)
    raw_workspace = _workspace_payload_value(defaults.workspace, resolved_projects_root)

    capability = _runtime_reasoning(config, config_path)
    runtime: dict[str, Any] = {
        "workspace": raw_workspace,
        "workspace_resolved": str(resolved_projects_root),
        "provider": defaults.provider,
        "model": defaults.model,
        "reasoning_effort": defaults.reasoning_effort,
        "reasoning_effort_options": list(capability.levels),
        "reasoning_effort_source": capability.source,
        "temperature": defaults.temperature,
        "max_tool_iterations": defaults.max_tool_iterations,
        "auto_max_rounds": defaults.auto_max_rounds,
        "restrict_to_workspace": config.tools.restrict_to_workspace,
        "setup_required": setup_required,
        "setup_message": setup_message,
        "setup_code": setup_code,
        "setup_subject": setup_subject,
        "data_terms": _data_terms(config),
    }
    # Only the selected, configured route may trigger a background catalogue read.
    name = config.get_provider_name(defaults.primary_model)
    meta = providers.get(name or "")
    if (name and meta and meta["enabled"] and not setup_required and not meta.get("managed_by")
            and name not in {"openai_codex", "azure_openai"} and catalogue_base(name, meta["api_base"])):
        cache = read_model_cache(name, config_path)
        runtime["reasoning_catalogue"] = {
            "provider": name,
            "expires_at": cache.expires_at if cache_matches_route(cache, name, meta["api_base"]) else 0,
        }
    # ``team`` profile per-role bindings. ``*_provider`` is the explicit
    # provider override ("auto" to inherit), ``*_model`` is the raw configured
    # model (null inherits the primary model).
    for role in _TEAM_ROLES:
        runtime[f"{role}_provider"] = defaults.role_provider(role)
        runtime[f"{role}_model"] = getattr(defaults, f"{role}_model", None)

    payload: dict[str, Any] = {
        "projects_root": str(resolved_projects_root),
        "config_path": str(config_path),
        "persisted": persisted,
        "runtime": runtime,
        "providers": providers,
        "provider_proxy": config.providers.proxy,
        "model_params": [
            {"pattern": rule.pattern, "params": dict(rule.params)}
            for rule in config.providers.model_params
        ],
    }
    layer = team_layer.team_values(config).layer
    if not layer.empty:
        payload["team"] = layer.summary()
    return payload


def _normalize_model_param_rules(raw: Any) -> list[dict[str, Any]]:
    """Validate + normalize an incoming ``model_params`` payload to JSON records.

    Each rule must be ``{"pattern": str, "params": object}``. ``params`` values
    are passed through verbatim (``null`` is allowed and means "drop the param").
    Rules with a blank pattern are dropped.
    """
    if not isinstance(raw, list):
        raise ValueError("model_params must be a list")
    rules: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"model_params[{index}] must be an object")
        pattern = item.get("pattern")
        if not isinstance(pattern, str):
            raise ValueError(f"model_params[{index}].pattern must be a string")
        pattern = pattern.strip()
        if not pattern:
            continue
        params = item.get("params", {})
        if not isinstance(params, dict):
            raise ValueError(f"model_params[{index}].params must be an object")
        rules.append({"pattern": pattern, "params": dict(params)})
    return rules


def _provider_label(provider_name: str, provider_cfg: ProviderConfig) -> str:
    if is_custom_provider_id(provider_name) and provider_cfg.name:
        return provider_cfg.name
    return str(_provider_metadata(provider_name)["display_name"])


def _check_unique_provider_names(config: Config, touched: list[str]) -> None:
    """Reject an update that leaves a created or renamed custom provider sharing a name."""
    if not touched:
        return
    owners: dict[str, list[str]] = {}
    for name, provider_cfg in _provider_entries(config):
        owners.setdefault(_provider_label(name, provider_cfg).strip().lower(), []).append(name)
    for name in touched:
        provider_cfg = config.providers.entry(name)
        if provider_cfg is None:
            continue
        label = _provider_label(name, provider_cfg)
        if len(owners[label.strip().lower()]) > 1:
            raise ValueError(f'provider name "{label}" is already in use; choose a different name')


def _known_provider_names(config: Config, payload: dict[str, Any]) -> set[str]:
    """Provider ids a runtime binding may reference, counting custom providers this update creates."""
    names = {name for name, _ in _provider_entries(config)}
    providers_payload = payload.get("providers")
    if isinstance(providers_payload, dict):
        for name, update in providers_payload.items():
            if not _is_additional_custom_id(str(name)):
                continue
            if update is None:
                names.discard(str(name))
            else:
                names.add(str(name))
    return names


def _workspace_payload_value(raw_workspace: str, projects_root: Path) -> str:
    """Expose the configured workspace when it resolves to the active projects root."""
    if not isinstance(raw_workspace, str) or not raw_workspace.strip():
        return str(projects_root)

    try:
        configured = Path(raw_workspace).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return str(projects_root)

    if configured == projects_root.expanduser().resolve(strict=False):
        return raw_workspace
    return str(projects_root)


def _update_effort_levels(records: dict, provider: str, base: str | None, patch: Any) -> bool:
    if not isinstance(patch, dict):
        raise ValueError("reasoning_levels must map model IDs to levels")
    route = catalogue_base(provider, base)
    current = records.get(route, {})
    updated = dict(current)
    for model, levels in patch.items():
        if not isinstance(model, str) or not model.strip():
            raise ValueError("reasoning_levels requires a model ID")
        if levels is None:
            updated.pop(model, None)
        else:
            updated[model] = validate_levels(levels)
    if updated == current:
        return False
    if updated:
        records[route] = updated
    else:
        records.pop(route, None)
    return True


def apply_ui_runtime_update_to_raw_data(
    data: dict[str, Any],
    payload: dict[str, Any],
    *,
    current_projects_root: Path,
) -> tuple[Path, bool]:
    """Patch UI-owned config fields without normalizing unrelated user config."""
    changed = False
    projects_root = current_projects_root.expanduser().resolve()
    agents = _ensure_json_record(data, "agents")
    defaults = _ensure_json_record(agents, "defaults")

    raw_projects_root = payload.get("projects_root")
    if raw_projects_root is not None:
        raw_workspace = str(raw_projects_root)
        projects_root = Path(raw_workspace).expanduser().resolve()
        defaults["workspace"] = raw_workspace
        changed = True

    runtime_payload = payload.get("runtime")
    if isinstance(runtime_payload, dict):
        if "workspace" in runtime_payload:
            raw_workspace = str(runtime_payload["workspace"])
            projects_root = Path(raw_workspace).expanduser().resolve()
            defaults["workspace"] = raw_workspace
            changed = True

        if "provider" in runtime_payload:
            provider = str(runtime_payload["provider"]).strip()
            defaults["provider"] = provider
            changed = True

        provider_for_model = str(defaults.get("provider") or "auto").strip() or "auto"

        if "model" in runtime_payload:
            model = str(runtime_payload["model"]).strip()
            _set_model_preserving_candidates(defaults, model, provider=provider_for_model)
            changed = True

        if "reasoning_effort" in runtime_payload:
            reasoning_effort = runtime_payload["reasoning_effort"]
            value = None if reasoning_effort is None or reasoning_effort == "" else str(reasoning_effort)
            _set_alias_value(defaults, "reasoning_effort", value, alias="reasoningEffort")
            changed = True

        if "temperature" in runtime_payload:
            raw_temperature = runtime_payload["temperature"]
            value = None if raw_temperature in (None, "") else raw_temperature
            _set_alias_value(defaults, "temperature", value)
            changed = True

        if "max_tool_iterations" in runtime_payload:
            _set_alias_value(
                defaults,
                "max_tool_iterations",
                runtime_payload["max_tool_iterations"],
                alias="maxToolIterations",
            )
            changed = True

        if "auto_max_rounds" in runtime_payload:
            _set_alias_value(
                defaults,
                "auto_max_rounds",
                runtime_payload["auto_max_rounds"],
                alias="autoMaxRounds",
            )
            changed = True

        if "restrict_to_workspace" in runtime_payload:
            tools = _ensure_json_record(data, "tools")
            _set_alias_value(
                tools,
                "restrict_to_workspace",
                runtime_payload["restrict_to_workspace"],
                alias="restrictToWorkspace",
            )
            changed = True

        for role in _TEAM_ROLES:
            provider_key = f"{role}_provider"
            model_key = f"{role}_model"
            if provider_key in runtime_payload:
                _set_alias_value(
                    defaults,
                    provider_key,
                    str(runtime_payload[provider_key]).strip(),
                    alias=to_camel(provider_key),
                )
                changed = True
            if model_key in runtime_payload:
                raw_model = runtime_payload[model_key]
                value = None if raw_model in (None, "") else str(raw_model).strip()
                _set_alias_value(defaults, model_key, value, alias=to_camel(model_key))
                changed = True

    if "model_params" in payload:
        rules = _normalize_model_param_rules(payload.get("model_params"))
        providers = _ensure_json_record(data, "providers")
        _set_alias_value(providers, "model_params", rules, alias="modelParams")
        changed = True

    providers_payload = payload.get("providers")
    if isinstance(providers_payload, dict):
        providers = _ensure_json_record(data, "providers")
        for provider_name, provider_update in providers_payload.items():
            if provider_name == "proxy":
                providers["proxy"] = None if provider_update in (None, "") else str(provider_update).strip()
                changed = True
                continue

            provider_name = str(provider_name)
            if _is_additional_custom_id(provider_name):
                custom_records = _provider_config_record(providers, "custom_providers")
                if provider_update is None:
                    if custom_records.pop(provider_name, None) is not None:
                        changed = True
                    continue
                if not isinstance(provider_update, dict):
                    continue
                provider_cfg = custom_records.get(provider_name)
                if not isinstance(provider_cfg, dict):
                    provider_cfg = {}
                    custom_records[provider_name] = provider_cfg
                    changed = True
            else:
                if not isinstance(provider_update, dict):
                    continue
                provider_cfg = _provider_config_record(providers, provider_name)
            if "name" in provider_update and is_custom_provider_id(provider_name):
                _set_alias_value(provider_cfg, "name", _clean_provider_display_name(provider_update["name"], provider_name))
                changed = True
            if "api_key" in provider_update:
                _set_alias_value(provider_cfg, "api_key", str(provider_update["api_key"]).strip(), alias="apiKey")
                changed = True
            if "api_base" in provider_update:
                api_base = provider_update["api_base"]
                value = None if api_base in (None, "") else str(api_base).strip()
                _set_alias_value(provider_cfg, "api_base", value, alias="apiBase")
                changed = True
            if "reasoning_levels" in provider_update:
                key = _key_for_alias(provider_cfg, "reasoning_levels")
                records = _ensure_json_record(provider_cfg, key)
                base = provider_cfg.get(_key_for_alias(provider_cfg, "api_base"))
                changed |= _update_effort_levels(records, provider_name, base, provider_update["reasoning_levels"])
            if "models" in provider_update and isinstance(provider_update["models"], list):
                cleaned = [str(m).strip() for m in provider_update["models"] if str(m).strip()]
                _set_alias_value(provider_cfg, "models", cleaned)
                changed = True
            if "enabled" in provider_update:
                enabled = provider_update["enabled"]
                _set_alias_value(provider_cfg, "enabled", None if enabled is None else bool(enabled))
                changed = True

    return projects_root, changed


def _fill_missing_defaults(base: Any, overlay: Any) -> Any:
    """Deep-merge ``overlay`` over ``base`` with ``overlay`` taking precedence.

    ``base`` supplies default values for any key the ``overlay`` omits, while
    ``overlay`` (the user's raw on-disk JSON) wins wherever it defines a value.
    This materializes schema defaults for full visibility without normalizing
    away authored forms the schema can't round-trip (e.g. model candidate
    lists) or dropping legacy/unknown keys.
    """
    if isinstance(base, dict) and isinstance(overlay, dict):
        merged = dict(base)
        for key, value in overlay.items():
            merged[key] = _fill_missing_defaults(base.get(key), value) if key in base else value
        return merged
    return overlay


def save_ui_runtime_update(
    config: Config,
    payload: dict[str, Any],
    *,
    current_projects_root: Path,
    config_path: Path,
) -> None:
    """Persist a UI settings update as a fully-resolved config under one cross-process lock.

    The base is the complete ``model_dump`` of the loaded config (minus
    unchanged default channel stubs and policy overrides), so every parameter
    is visible on disk while existing raw JSON keys (candidate model lists,
    ``${VAR}`` expressions, legacy/unknown keys, explicit channel sections, and
    concurrent edits from other writers) are preserved verbatim.
    """
    from mira_engine.config.loader import _migrate_config, locked_update_config_data
    from mira_engine.security.host_policy import restore_user_values

    def _mutate(existing: dict[str, Any]) -> dict[str, Any]:
        base = restore_user_values(config, config.model_dump(by_alias=True))
        channels = base.get("channels")
        if isinstance(channels, dict):
            for name in config.channels.unchanged_defaults():
                channels.pop(name, None)

        data = _fill_missing_defaults(base, existing) if existing else copy.deepcopy(base)
        apply_ui_runtime_update_to_raw_data(
            data,
            payload,
            current_projects_root=current_projects_root,
        )
        restore_user_values(config, data)
        team_layer.restore_team_values(config, data)
        try:
            Config.model_validate(_migrate_config(copy.deepcopy(data)))
        except ValueError as exc:
            # Existing on-disk JSON carried an invalid field that would cause
            # load_config() to fall back to defaults on reload; rewrite cleanly
            # from the validated base + update so saved UI settings persist.
            logger.warning(
                "Merged config for {} failed schema validation ({}); rewriting from validated base",
                config_path,
                exc,
            )
            data = copy.deepcopy(base)
            apply_ui_runtime_update_to_raw_data(
                data,
                payload,
                current_projects_root=current_projects_root,
            )
            restore_user_values(config, data)
            team_layer.restore_team_values(config, data)
        return data

    locked_update_config_data(
        config_path,
        _mutate,
        allow_invalid_existing=True,
    )


def apply_ui_runtime_update(
    config: Config,
    payload: dict[str, Any],
    *,
    current_projects_root: Path,
    config_path: Path | None = None,
) -> tuple[Path, bool]:
    changed = False
    projects_root = current_projects_root.expanduser().resolve()

    # Only flag ``changed`` when a value actually differs from the live config.
    # A no-op save (e.g. the UI re-posting the runtime block while the user only
    # toggled a frontend-only preference) must not trigger an expensive agent
    # ``reconfigure_runtime`` or a config rewrite.
    raw_projects_root = payload.get("projects_root")
    if raw_projects_root is not None:
        if not isinstance(raw_projects_root, str):
            raise ValueError("projects_root must be a string")
        projects_root = Path(raw_projects_root).expanduser().resolve()
        if config.agents.defaults.workspace != raw_projects_root:
            config.agents.defaults.workspace = raw_projects_root
            changed = True

    runtime_payload = payload.get("runtime")
    if runtime_payload is not None:
        if not isinstance(runtime_payload, dict):
            raise ValueError("runtime must be an object")

        if "workspace" in runtime_payload:
            raw_workspace = runtime_payload["workspace"]
            if not isinstance(raw_workspace, str):
                raise ValueError("runtime.workspace must be a string")
            projects_root = Path(raw_workspace).expanduser().resolve()
            if config.agents.defaults.workspace != raw_workspace:
                config.agents.defaults.workspace = raw_workspace
                changed = True

        if "provider" in runtime_payload:
            provider = runtime_payload["provider"]
            if not isinstance(provider, str) or not provider.strip():
                raise ValueError("runtime.provider must be a non-empty string")
            provider = provider.strip()
            if config.agents.defaults.provider != provider:
                spec = find_by_name(provider)
                if spec is not None and spec.is_account:
                    from mira_engine.account import store

                    if (reason := store.disabled_reason(config)) is not None:
                        raise ValueError(reason)
                config.agents.defaults.provider = provider
                changed = True

        if "model" in runtime_payload:
            model = runtime_payload["model"]
            if not isinstance(model, str) or not model.strip():
                raise ValueError("runtime.model must be a non-empty string")
            model = model.strip()
            if config.agents.defaults.model != model:
                config.agents.defaults.model = model
                # ``model_candidates`` is only derived by the validator at
                # construction, so a live model switch would otherwise keep the
                # previous provider's candidates around. Left stale, those
                # fallbacks get routed through the *new* forced provider (e.g. a
                # leftover ``gpt-5.5`` sent to DeepSeek), which the API rejects.
                config.agents.defaults.model_candidates = [model]
                changed = True

        if "reasoning_effort" in runtime_payload:
            reasoning_effort = runtime_payload["reasoning_effort"]
            if reasoning_effort is None or reasoning_effort == "":
                next_effort = None
            else:
                allowed = _runtime_reasoning(config, config_path).levels
                if not isinstance(reasoning_effort, str) or reasoning_effort not in (*EFFORT_LEVELS, *allowed):
                    raise ValueError(f"Unknown runtime.reasoning_effort: {reasoning_effort!r}")
                next_effort = reasoning_effort
            if config.agents.defaults.reasoning_effort != next_effort:
                config.agents.defaults.reasoning_effort = next_effort
                changed = True

        if "temperature" in runtime_payload:
            temperature = runtime_payload["temperature"]
            if temperature is None or temperature == "":
                next_temperature: float | None = None
            elif isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
                raise ValueError("runtime.temperature must be a number or null")
            else:
                next_temperature = float(temperature)
                if not 0.0 <= next_temperature <= 2.0:
                    raise ValueError("runtime.temperature must be between 0 and 2")
            if config.agents.defaults.temperature != next_temperature:
                config.agents.defaults.temperature = next_temperature
                changed = True

        if "max_tool_iterations" in runtime_payload:
            max_tool_iterations = runtime_payload["max_tool_iterations"]
            if isinstance(max_tool_iterations, bool) or not isinstance(max_tool_iterations, int) or max_tool_iterations < 1:
                raise ValueError("runtime.max_tool_iterations must be a positive integer")
            if config.agents.defaults.max_tool_iterations != max_tool_iterations:
                config.agents.defaults.max_tool_iterations = max_tool_iterations
                changed = True

        if "auto_max_rounds" in runtime_payload:
            auto_max_rounds = runtime_payload["auto_max_rounds"]
            if isinstance(auto_max_rounds, bool) or not isinstance(auto_max_rounds, int):
                raise ValueError("runtime.auto_max_rounds must be a positive integer")
            if auto_max_rounds < 1:
                raise ValueError("runtime.auto_max_rounds must be a positive integer")
            if config.agents.defaults.auto_max_rounds != auto_max_rounds:
                config.agents.defaults.auto_max_rounds = auto_max_rounds
                changed = True

        if "restrict_to_workspace" in runtime_payload:
            restrict_to_workspace = runtime_payload["restrict_to_workspace"]
            if not isinstance(restrict_to_workspace, bool):
                raise ValueError("runtime.restrict_to_workspace must be a boolean")
            check_runtime_change(RESTRICT_PATH, config.tools.restrict_to_workspace, restrict_to_workspace)
            if config.tools.restrict_to_workspace != restrict_to_workspace:
                config.tools.restrict_to_workspace = restrict_to_workspace
                changed = True

        for role in _TEAM_ROLES:
            provider_key = f"{role}_provider"
            model_key = f"{role}_model"
            if provider_key in runtime_payload:
                provider = runtime_payload[provider_key]
                if not isinstance(provider, str) or not provider.strip():
                    raise ValueError(f"runtime.{provider_key} must be a non-empty string")
                provider = provider.strip()
                if provider != "auto" and provider not in _known_provider_names(config, payload):
                    raise ValueError(f"unsupported provider: {provider}")
                if getattr(config.agents.defaults, provider_key) != provider:
                    setattr(config.agents.defaults, provider_key, provider)
                    changed = True
            if model_key in runtime_payload:
                raw_model = runtime_payload[model_key]
                if raw_model is None or raw_model == "":
                    next_model: str | None = None
                elif isinstance(raw_model, str):
                    next_model = raw_model.strip() or None
                else:
                    raise ValueError(f"runtime.{model_key} must be a string or null")
                if getattr(config.agents.defaults, model_key) != next_model:
                    setattr(config.agents.defaults, model_key, next_model)
                    # Keep the role's candidate list in sync (see the primary
                    # ``model`` handling above): a live role-model switch must
                    # not leave the prior model as a stale routing fallback.
                    setattr(
                        config.agents.defaults,
                        f"{role}_model_candidates",
                        [next_model] if next_model else [],
                    )
                    changed = True

    if "model_params" in payload:
        from mira_engine.config.schema import ModelParamRule
        from mira_engine.providers.registry import set_user_model_param_rules

        rules = _normalize_model_param_rules(payload.get("model_params"))
        team_layer.check_model_params_change(config, rules)
        next_rules = [ModelParamRule(pattern=r["pattern"], params=r["params"]) for r in rules]
        current = [
            {"pattern": r.pattern, "params": dict(r.params)}
            for r in config.providers.model_params
        ]
        if current != rules:
            config.providers.model_params = next_rules
            set_user_model_param_rules([(r["pattern"], r["params"]) for r in rules])
            changed = True

    providers_payload = payload.get("providers")
    if providers_payload is not None:
        if not isinstance(providers_payload, dict):
            raise ValueError("providers must be an object")
        for provider_name, provider_update in providers_payload.items():
            if provider_name == "proxy":
                if provider_update is None or provider_update == "":
                    next_proxy = None
                elif isinstance(provider_update, str):
                    next_proxy = provider_update.strip()
                else:
                    raise ValueError("providers.proxy must be a string or null")
                if config.providers.proxy != next_proxy:
                    config.providers.proxy = next_proxy
                    changed = True
                continue

            if _is_additional_custom_id(provider_name):
                custom_providers = config.providers.custom_providers
                if provider_update is None:
                    if team_layer.managed_provider(config, provider_name):
                        raise team_layer.TeamLockedError(
                            f"providers.{provider_name} is managed by the Team Server administrators "
                            "and cannot be deleted here")
                    if custom_providers.pop(provider_name, None) is not None:
                        changed = True
                    continue
                if not isinstance(provider_update, dict):
                    raise ValueError(f"providers.{provider_name} must be an object")
                team_layer.check_provider_change(config, provider_name, provider_update)
                if team_layer.managed_provider(config, provider_name):
                    continue  # unchanged (checked above); an empty api_key must not clear the proxy token
                if provider_name not in custom_providers:
                    custom_providers[provider_name] = ProviderConfig()
                    changed = True
                provider_cfg = custom_providers[provider_name]
            else:
                if provider_name not in _provider_field_names():
                    raise ValueError(f"unsupported provider: {provider_name}")
                if not isinstance(provider_update, dict):
                    raise ValueError(f"providers.{provider_name} must be an object")
                team_layer.check_provider_change(config, provider_name, provider_update)
                if team_layer.managed_provider(config, provider_name):
                    continue  # unchanged (checked above); an empty api_key must not clear the proxy token
                provider_cfg = getattr(config.providers, provider_name)

            if "name" in provider_update:
                if not is_custom_provider_id(provider_name):
                    raise ValueError(f"providers.{provider_name}.name is only supported for custom providers")
                next_name = _clean_provider_display_name(provider_update["name"], provider_name)
                if provider_cfg.name != next_name:
                    provider_cfg.name = next_name
                    changed = True
            if "api_key" in provider_update:
                api_key = provider_update["api_key"]
                if not isinstance(api_key, str):
                    raise ValueError(f"providers.{provider_name}.api_key must be a string")
                api_key = api_key.strip()
                if provider_cfg.api_key != api_key:
                    provider_cfg.api_key = api_key
                    changed = True

            if "api_base" in provider_update:
                api_base = provider_update["api_base"]
                if api_base is None or api_base == "":
                    next_api_base = None
                elif isinstance(api_base, str):
                    next_api_base = api_base.strip()
                else:
                    raise ValueError(f"providers.{provider_name}.api_base must be a string or null")
                if provider_cfg.api_base != next_api_base:
                    provider_cfg.api_base = next_api_base
                    changed = True

            if "reasoning_levels" in provider_update:
                changed |= _update_effort_levels(provider_cfg.reasoning_levels, provider_name, provider_cfg.api_base,
                                                 provider_update["reasoning_levels"])

            if "models" in provider_update:
                models = provider_update["models"]
                if not isinstance(models, list):
                    raise ValueError(f"providers.{provider_name}.models must be a list")
                next_models = [str(m).strip() for m in models if str(m).strip()]
                if provider_cfg.models != next_models:
                    provider_cfg.models = next_models
                    changed = True

            if "enabled" in provider_update:
                enabled = provider_update["enabled"]
                if enabled is not None and not isinstance(enabled, bool):
                    raise ValueError(f"providers.{provider_name}.enabled must be a boolean or null")
                if provider_cfg.enabled != enabled:
                    provider_cfg.enabled = enabled
                    changed = True

        _check_unique_provider_names(
            config,
            [str(name) for name, update in providers_payload.items()
             if update is not None and is_custom_provider_id(str(name))],
        )

    return projects_root, changed
