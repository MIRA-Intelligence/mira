"""Resolve selectable reasoning effort for the actual model route."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import NamedTuple

from mira_engine.providers.nvidia_gateway import normalize_api_base

EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "adaptive")
_STANDARD = ("low", "medium", "high")
_EXTENDED = (*_STANDARD, "xhigh")
_ALL_CLAUDE = (*_EXTENDED, "max")

# Native model contracts for catalogues which only supply identifiers. A relay may
# narrow or override these levels in its own catalogue, including to an empty list.
_OPENAI = {
    **dict.fromkeys(("gpt-5", "gpt-5-mini", "gpt-5-nano"), ("minimal", *_STANDARD)),
    **dict.fromkeys(("o3", "o3-mini", "o4-mini"), _STANDARD),
    "gpt-5.1": ("none", *_STANDARD),
    **dict.fromkeys(("gpt-5.2", "gpt-5.4", "gpt-5.5"), ("none", *_EXTENDED)),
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
                     "claude-sonnet-5", "claude-sonnet-5-5", "claude-haiku-5-5"), _ALL_CLAUDE),
}
_DEEPSEEK = dict.fromkeys(
    ("deepseek-v4-flash", "deepseek-v4-pro", "deepseek-flash", "deepseek-pro"), ("low", "high", "max")
)
_MODELS = {"openai": _OPENAI, "openai_codex": _CODEX, "anthropic": _ANTHROPIC, "deepseek": _DEEPSEEK}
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


def _model_ids(provider: str, model: str) -> tuple[str, ...]:
    from mira_engine.config.schema import is_custom_provider_id

    if provider in _MODELS or is_custom_provider_id(provider):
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


def reasoning_capability(provider: str | None, model: str, api_base: str | None = None,
                         config_path: Path | None = None) -> ReasoningCapability:
    from mira_engine.config.team_layer import get_team_layer
    from mira_engine.providers.model_fetch import catalogue_base

    unknown = ReasoningCapability((), "unknown")
    if not provider:
        return unknown
    base = catalogue_base(provider, api_base)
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

    if team is not None and team.native:
        base = catalogue_base(provider, None)

    if provider == "nvidia" and base == normalize_api_base(None):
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
        if provider not in _MODELS:
            return unknown
        upstream = _catalogue_levels(provider, model, catalogue_base(provider, None), config_path)
        if upstream is not None:
            return ReasoningCapability(upstream, "model")
    elif provider not in _MODELS or (base and base not in _ENDPOINTS.get(provider, ())):
        return unknown
    else:
        model = model.removeprefix(provider.replace("_", "-") + "/")
    model = re.sub(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$", "", model)
    levels = _MODELS.get(provider, {}).get(model, ())
    return ReasoningCapability(levels, "model" if levels else "unknown")


def reasoning_options(provider: str | None, model: str, api_base: str | None = None) -> tuple[str, ...]:
    return reasoning_capability(provider, model, api_base).levels
