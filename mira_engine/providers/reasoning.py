"""Resolve selectable reasoning effort for the actual model route."""

from __future__ import annotations

import json
import os
import re
import time
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from mira_engine.providers.nvidia_gateway import normalize_api_base

EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "adaptive")
_STANDARD = ("low", "medium", "high")
_EXTENDED = (*_STANDARD, "xhigh")
_WITH_MAX = (*_EXTENDED, "max")

# Native model contracts for catalogues which only supply identifiers. A relay may
# narrow or override these levels in its own catalogue, including to an empty list.
_OPENAI = {
    **dict.fromkeys(("gpt-5", "gpt-5-mini", "gpt-5-nano"), ("minimal", *_STANDARD)),
    **dict.fromkeys(("o3", "o3-mini", "o4-mini"), _STANDARD),
    "gpt-5.1": ("none", *_STANDARD),
    **dict.fromkeys(("gpt-5.2", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.5"), ("none", *_EXTENDED)),
    "gpt-5.5-pro": ("medium", "high", "xhigh"),
}
_CODEX = {
    **dict.fromkeys(("gpt-5.2", "gpt-5.2-codex", "gpt-5.3-codex", "gpt-5.4", "gpt-5.5"), _EXTENDED),
    "gpt-5.1-codex": _STANDARD,
}
_ANTHROPIC = {
    "claude-opus-4-5": _STANDARD,
    **dict.fromkeys(("claude-opus-4-6", "claude-sonnet-4-6"), (*_STANDARD, "max")),
    **dict.fromkeys(("claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-opus-5-5",
                     "claude-sonnet-5", "claude-sonnet-5-5", "claude-haiku-5-5"), _WITH_MAX),
}
_DEEPSEEK = ("low", "high", "max")
_ENDPOINTS = {
    "openai": ("https://api.openai.com/v1",),
    "openai_codex": ("https://chatgpt.com/backend-api",),
    "deepseek": ("https://api.deepseek.com", "https://api.deepseek.com/v1"),
    "anthropic": ("https://api.anthropic.com/v1",),
}


class ReasoningCapability(NamedTuple):
    levels: tuple[str, ...]
    source: str


def uses_native_reasoning(provider: str, api_base: str | None) -> bool:
    from mira_engine.providers.model_fetch import catalogue_base

    base = catalogue_base(provider, api_base)
    return base == normalize_api_base(None) if provider == "nvidia" else base in _ENDPOINTS.get(provider, ())


def _ordered_levels(advertised: list[str]) -> tuple[str, ...]:
    known = (v for v in EFFORT_LEVELS if v in advertised)
    additional = (v for v in advertised if v and v not in EFFORT_LEVELS)
    return (*known, *additional)


@lru_cache(maxsize=2)
def _codex_levels(path: Path, mtime_ns: int) -> dict[str, tuple[str, ...]]:
    """Only reuse the local CLI's advertised model levels, never its login state."""
    from mira_engine.providers.model_fetch import _effort_options

    data = json.loads(path.read_text(encoding="utf-8"))
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return {}
    return {
        item["slug"]: _ordered_levels(levels)
        for item in models
        if isinstance(item, dict) and isinstance(item.get("slug"), str)
        and (levels := _effort_options(item)) is not None
    }


def _local_codex_levels(model: str) -> tuple[str, ...] | None:
    from mira_engine.providers.model_fetch import DEFAULT_MODEL_CACHE_TTL_SECONDS

    try:
        home = os.environ.get("CODEX_HOME")
        path = (Path(home).expanduser() if home else Path.home() / ".codex") / "models_cache.json"
        stat = path.stat()
        if 0 <= time.time() - stat.st_mtime <= DEFAULT_MODEL_CACHE_TTL_SECONDS:
            return _codex_levels(path, stat.st_mtime_ns).get(model)
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def validate_levels(values: object) -> list[str]:
    if not isinstance(values, list) or len(values) > 32 or any(
        not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}", v) for v in values
    ):
        raise ValueError("Expected a list of reasoning levels such as low, high, max")
    return list(dict.fromkeys(values))


@lru_cache(maxsize=4)
def _read_bank(path: Path, mtime_ns: int) -> dict[str, list[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    return {key.lower(): levels for key, levels in data.items()}


def _bank_levels(model: str, key: str, config_path: Path | None) -> tuple[str, ...] | None:
    """Optional exact model cards, updatable separately from the application."""
    from mira_engine.config.loader import get_config_path

    path = (config_path or get_config_path()).with_name("reasoning_models.json")
    try:
        cards = _read_bank(path, path.stat().st_mtime_ns)
        for candidate in (model.lower(), key):
            if candidate in cards:
                return _ordered_levels(validate_levels(cards[candidate]))
    except (OSError, ValueError):
        pass
    return None


def _model_capability(model: str, family: str | None, config_path: Path | None) -> ReasoningCapability:
    # Normalize only the lookup key. Preserve the entire wire model ID.
    key = model.strip().rsplit("/", 1)[-1].lower().replace("_", "-")
    key = re.sub(r":(?:free|online|nitro|floor|exacto)$", "", key)
    key = re.sub(r"-(?:\d{4}-\d{2}-\d{2}|\d{8}|latest)$", "", key)
    if key.startswith("claude-"):
        key = key.replace(".", "-")
    card = _bank_levels(model, key, config_path)
    if card is not None:
        return ReasoningCapability(card, "model")
    if family in (None, "openai", "openai_codex"):
        if key in _CODEX and (family == "openai_codex" or "-codex" in key):
            return ReasoningCapability(_CODEX[key], "model")
        if key in _OPENAI:
            return ReasoningCapability(_OPENAI[key], "model")
        if re.fullmatch(r"gpt-6(?:\.\d+)?(?:-(?:astra|sol|terra|luna))?", key):
            return ReasoningCapability(_WITH_MAX, "inferred")
        if re.fullmatch(r"gpt-5(?:\.\d+)?-codex(?:-mini|-max)?|gpt-5\.\d+(?:-mini|-nano|-sol|-luna)?", key):
            return ReasoningCapability(_EXTENDED, "inferred")
    if family in (None, "deepseek"):
        if key in {"deepseek-flash", "deepseek-pro", "deepseek-v4-flash", "deepseek-v4-pro",
                   "deepseek-v4.1-flash", "deepseek-v4.1-pro"}:
            return ReasoningCapability(_DEEPSEEK, "model")
        if re.fullmatch(r"deepseek-v4(?:[.-]?\d)?(?:-(?:flash|pro))?(?:-\d{4})?", key):
            return ReasoningCapability(_DEEPSEEK, "inferred")
    if family in (None, "anthropic") and key in _ANTHROPIC:
        return ReasoningCapability(_ANTHROPIC[key], "model")
    return ReasoningCapability((), "unknown")


def _model_ids(provider: str, model: str) -> tuple[str, ...]:
    from mira_engine.config.schema import is_custom_provider_id

    if provider in _ENDPOINTS or is_custom_provider_id(provider):
        prefix = provider.replace("_", "-") + "/"
        if model.startswith(prefix):
            bare = model.removeprefix(prefix)
        elif model.startswith(provider + "/"):
            bare = model.removeprefix(provider + "/")
        else:
            bare = model
    else:
        bare = model
    return (model, bare) if bare != model else (model,)


def _catalogue_levels(provider: str, model: str, base: str, config_path: Path | None) -> tuple[str, ...] | None:
    from mira_engine.providers.model_fetch import cache_matches_route, read_model_cache

    cache = read_model_cache(provider, config_path)
    if not cache_matches_route(cache, provider, base):
        return None
    # Native providers accept both the bare ID and its provider-qualified spelling.
    # Relay-owned identifiers (including NVIDIA's slash-delimited IDs) stay opaque.
    for candidate in _model_ids(provider, model):
        for item in cache.models:
            if candidate in (item.config_model, item.id) and item.reasoning_effort_options is not None:
                return _ordered_levels(item.reasoning_effort_options)
    return None


# Short-lived negative feedback, scoped to this engine and the exact request route.
_rejected: OrderedDict[tuple, dict[str, float]] = OrderedDict()


def _route(provider: str, model: str, base: str, config_path: Path | None) -> tuple:
    from mira_engine.config.loader import get_config_path

    return (config_path or get_config_path(), provider, base, _model_ids(provider, model)[-1])


def record_effort_rejection(provider: str, model: str, api_base: str | None, effort: str,
                            status: int | None, message: str, code: str | None) -> bool:
    """Learn only from explicit parameter/value errors. Never replay a failed turn."""
    from mira_engine.providers.model_fetch import catalogue_base

    if status not in (400, 422) or not provider or not effort:
        return False
    text = message.lower()
    field = r"\b(?:reasoning_effort|reasoning\.effort|output_config\.effort)\b"
    if not re.search(field, text):
        return False
    # A different parameter can be invalid *with* reasoning_effort. Require a
    # direct reference to the offending field, not just its name in the message.
    param = re.search(r"""['"]param['"]\s*:\s*['"]([^'"]+)['"]""", text)
    if param and not re.fullmatch(field, param[1]):
        return False
    unsupported = (param and code in ("unsupported_parameter", "unknown_parameter")) or re.search(
        rf"(?:unsupported|unknown|unrecognized) (?:parameter|field|argument)[: '\"]+{field}"
        rf"|{field}['\"]? (?:is )?(?:not supported|unsupported|not allowed)\b", text,
    )
    if not unsupported:
        value = re.escape(effort.lower())
        explicit = re.search(
            rf"(?:invalid|unsupported) value(?: for)?[: '\"]+{field}"
            rf"|{field}['\"]? (?:does not support|must be one of|must be|has invalid value)"
            rf"|{field}[: ='\" ]+{value}['\"]? (?:is )?(?:not supported|unsupported|invalid)", text,
        )
        if not explicit and not (param and code in ("unsupported_value", "invalid_value")):
            return False
        if not re.search(rf"(?<![\w.-]){value}(?![\w-])", text.split("supported values")[0]):
            return False
    route = _route(provider, model, catalogue_base(provider, api_base), None)
    _rejected.setdefault(route, {})["*" if unsupported else effort] = time.monotonic() + 3600
    _rejected.move_to_end(route)
    if len(_rejected) > 256:
        _rejected.popitem(last=False)
    return True


def reasoning_capability(provider: str | None, model: str, api_base: str | None = None,
                         config_path: Path | None = None, overrides: dict[str, list[str]] | None = None,
                         ) -> ReasoningCapability:
    from mira_engine.providers.model_fetch import catalogue_base

    if not provider:
        return ReasoningCapability((), "unknown")
    base = catalogue_base(provider, api_base)
    result = _resolve(provider, model, base, config_path, overrides)
    denied = _rejected.get(_route(provider, model, base, config_path))
    if denied:
        now = time.monotonic()
        levels = tuple(v for v in result.levels if max(denied.get("*", 0), denied.get(v, 0)) <= now)
        if levels != result.levels:
            return ReasoningCapability(levels, "rejected")
    return result


def _resolve(provider: str, model: str, base: str, config_path: Path | None,
             overrides: dict[str, list[str]] | None) -> ReasoningCapability:
    from mira_engine.config.team_layer import get_team_layer
    from mira_engine.providers.model_fetch import catalogue_base

    unknown = ReasoningCapability((), "unknown")
    layer = get_team_layer()
    team = layer.reasoning.get(provider)
    if team is not None and catalogue_base(provider, layer.providers[provider]["api_base"]) == base:
        if team.expires_at > time.time():
            for candidate in _model_ids(provider, model):
                if candidate in team.levels:
                    return ReasoningCapability(_ordered_levels(team.levels[candidate]), "provider")
    else:
        team = None
    advertised = _catalogue_levels(provider, model, base, config_path)
    if advertised is not None:
        return ReasoningCapability(advertised, "provider")

    if provider == "openai_codex" and (not base or base in _ENDPOINTS[provider]):
        local = _local_codex_levels(_model_ids(provider, model)[-1])
        if local is not None:
            return ReasoningCapability(local, "provider")
    if overrides and not layer.manages(provider):
        for candidate in _model_ids(provider, model):
            if candidate in overrides:
                return ReasoningCapability(_ordered_levels(overrides[candidate]), "user")

    if team is not None and team.native:
        base = catalogue_base(provider, None)

    family = None
    if provider == "nvidia":
        if base != normalize_api_base(None):
            return unknown
        # NVIDIA wire IDs encode the host and publisher, e.g. aws/anthropic/bedrock-...
        # A region may precede them. Never change the model ID sent on the wire.
        parts = model.split("/")
        if len(parts) < 2:
            return unknown
        provider, model = parts[-2:]
        if provider == "anthropic" and "aws" in parts[:-2]:
            model = model.removeprefix("bedrock-")
        elif provider == "deepseek-ai":
            provider = "deepseek"
        if provider not in _ENDPOINTS:
            return unknown
        upstream = _catalogue_levels(provider, model, catalogue_base(provider, None), config_path)
        if upstream is not None:
            return ReasoningCapability(upstream, "model")
        family = provider
    elif provider == "openai_codex":
        family = provider
    elif provider in _ENDPOINTS and base in _ENDPOINTS[provider]:
        family = provider
    elif "/" in model:
        # A publisher-qualified relay ID can inherit a fresh, exact *official*
        # model card. Never copy another relay's settings or user overrides.
        publisher, slug = model.lower().split("/")[-2:]
        if publisher == "deepseek-ai":
            publisher = "deepseek"
        if publisher in {"openai", "deepseek", "anthropic"}:
            upstream = _catalogue_levels(publisher, slug, catalogue_base(publisher, None), config_path)
            if upstream is not None:
                return ReasoningCapability(upstream, "model")
    # A compatible relay often lists only IDs. Infer from the model only after
    # checking this route's metadata (including explicit denial) above.
    return _model_capability(model, family, config_path)


def reasoning_options(provider: str | None, model: str, api_base: str | None = None,
                      overrides: dict[str, list[str]] | None = None) -> tuple[str, ...]:
    return reasoning_capability(provider, model, api_base, overrides=overrides).levels
