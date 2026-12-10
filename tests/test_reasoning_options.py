"""Composer capabilities and the parameters used on real model routes must agree."""

from unittest.mock import AsyncMock

import pytest

from mira_engine.agent.routing import RoutedModel, RoutedProviderManager
from mira_engine.config.schema import Config
from mira_engine.config.ui_runtime import apply_ui_runtime_update, build_ui_runtime_payload
from mira_engine.providers.base import LLMResponse
from mira_engine.providers.factory import make_provider
from mira_engine.providers.reasoning import reasoning_options


@pytest.mark.parametrize(("provider", "model", "base", "levels"), [
    ("openai", "openai/gpt-5.5-2026-04-23", None, ("none", "low", "medium", "high", "xhigh")),
    ("openai", "gpt-5.5-pro", None, ("medium", "high", "xhigh")),
    ("anthropic", "claude-opus-4-6", None, ("low", "medium", "high", "max")),
    ("deepseek", "deepseek/deepseek-v4-pro", None, ("low", "high", "max")),
    ("openai", "gpt-5.5", "https://relay.example/v1", ()),
    ("nvidia", "openai/openai/gpt-5.5", None, ("none", "low", "medium", "high", "xhigh")),
    ("nvidia", "aws/anthropic/bedrock-claude-sonnet-5-5", "https://inference-api.nvidia.com",
     ("low", "medium", "high", "xhigh", "max")),
    ("nvidia", "aws/anthropic/bedrock-claude-sonnet-5-5", "https://relay.example/v1", ()),
    ("openai", "gpt-4o", None, ()),
    ("openai", "unlisted", None, ()),
])
def test_advertised_effort_levels(provider, model, base, levels):
    assert reasoning_options(provider, model, base) == levels


@pytest.mark.parametrize("stream", [True, False])
async def test_xhigh_on_primary_and_model_default_on_fallback(stream, tmp_path):
    cfg = Config()
    cfg.agents.defaults.provider = "openai"
    cfg.agents.defaults.model = "gpt-5.5"
    cfg.providers.openai.api_key = "test"
    apply_ui_runtime_update(cfg, {"runtime": {"reasoning_effort": "xhigh"}}, current_projects_root=tmp_path)
    runtime = build_ui_runtime_payload(cfg, projects_root=tmp_path, config_path=tmp_path / "config.json",
                                       persisted=False)["runtime"]
    assert runtime["reasoning_effort"] == "xhigh"
    assert "xhigh" in runtime["reasoning_effort_options"]
    primary = make_provider(cfg)
    fallback = make_provider(cfg, "gpt-4o")
    method = "chat_stream" if stream else "chat"
    first = AsyncMock(return_value=LLMResponse(content="rate limit", finish_reason="error", error_status_code=429))
    second = AsyncMock(return_value=LLMResponse(content="ok"))
    setattr(primary, method, first)
    setattr(fallback, method, second)
    primary._CHAT_RETRY_DELAYS = ()
    manager = RoutedProviderManager(primary, "gpt-5.5", lambda _: fallback)
    route = RoutedModel("default", "gpt-5.5", ("gpt-5.5", "gpt-4o"))
    call = manager.chat_stream_with_retry if stream else manager.chat
    reply, actual = await call(route, [{"role": "user", "content": "test"}], reasoning_effort="xhigh")
    assert (reply.content, actual.model) == ("ok", "gpt-4o")
    assert first.await_args.kwargs["reasoning_effort"] == "xhigh"
    assert second.await_args.kwargs["reasoning_effort"] is None
    assert primary.effective_reasoning_effort(None, "adaptive") is None


@pytest.mark.parametrize(("name", "model", "level", "expected"), [
    ("openai", "gpt-5.5", "xhigh", "xhigh"),
    ("openai", "gpt-4o", "xhigh", None),
    ("deepseek", "deepseek-v4-pro", "max", "max"),
    ("deepseek", "deepseek-v4-pro", "xhigh", None),
])
async def test_provider_http_body(monkeypatch, name, model, level, expected):
    import json

    import httpx

    cfg = Config()
    cfg.agents.defaults.provider = name
    cfg.agents.defaults.model = model
    getattr(cfg.providers, name).api_key = "offline-test"
    provider = make_provider(cfg)
    bodies = []

    async def capture(_client, request, **kwargs):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, request=request, json={
            "id": "test", "model": model, "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    response = await provider.chat_with_retry(messages=[{"role": "user", "content": "test"}],
                                               temperature=None, reasoning_effort=level)
    assert response.content == "ok"
    assert len(bodies) == 1
    assert bodies[0].get("reasoning_effort") == expected
    if name == "deepseek" and expected:
        assert bodies[0]["thinking"] == {"type": "enabled"}


async def test_fetched_catalogue_controls_composer_and_wire_on_the_same_route(monkeypatch):
    from mira_engine.config.loader import get_config_path
    from mira_engine.providers import model_fetch
    from mira_engine.providers.reasoning import reasoning_capability

    cfg = Config()
    cfg.providers.nvidia.api_key = "test"
    cfg.agents.defaults.provider = "nvidia"
    model = "aws/anthropic/bedrock-claude-sonnet-5-5"
    cfg.agents.defaults.model = model
    get_models = AsyncMock(return_value={"data": [
        {"id": model, "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "ultra"}]},
        {"id": "azure/openai/gpt-5.5", "reasoning_effort_options": []},
        {"id": "other/new-model", "capabilities": {"effort": {
            "supported": True, "max": {"supported": True}, "high": {"supported": False}}}},
    ]})
    monkeypatch.setattr(model_fetch, "_get_json", get_models)
    await model_fetch.fetch_models_to_cache(cfg, "nvidia")
    path = get_config_path()
    runtime = build_ui_runtime_payload(cfg, projects_root=path.parent, config_path=path, persisted=False)["runtime"]
    assert runtime["reasoning_effort_options"] == ["low", "high", "ultra"]
    assert runtime["reasoning_effort_source"] == "provider"

    provider = make_provider(cfg)
    def payload(model, level):
        return provider._build_payload([], None, None, model, 64, 0.25, level)

    apply_ui_runtime_update(cfg, {"runtime": {"reasoning_effort": "ultra"}}, current_projects_root=path.parent)
    assert payload(model, cfg.agents.defaults.reasoning_effort)["reasoning_effort"] == "ultra"
    assert "reasoning_effort" not in payload("other/new-model", "ultra")
    with pytest.raises(ValueError, match="Unknown runtime.reasoning_effort"):
        apply_ui_runtime_update(cfg, {"runtime": {"reasoning_effort": "made-up"}}, current_projects_root=path.parent)
    assert payload(model, "high")["reasoning_effort"] == "high"
    assert "reasoning_effort" not in payload(model, "max")
    assert "reasoning_effort" not in payload("azure/openai/gpt-5.5", "high")
    assert payload("other/new-model", "max")["reasoning_effort"] == "max"
    assert reasoning_capability("nvidia", model, "https://relay.example/v1").levels == ()
    assert reasoning_capability("openai", "other/new-model").levels == ()
    # Do not trust stale advertised levels on a different endpoint or after expiry.
    cache = model_fetch.read_model_cache("nvidia")
    cache.fetched_at = "2000-01-01T00:00:00Z"
    model_fetch.write_model_cache(cache)
    assert reasoning_capability("nvidia", "other/new-model").levels == ()
    assert reasoning_capability("nvidia", model).source == "model"
    get_models.assert_awaited_once()


async def test_native_catalogue_can_describe_a_new_underlying_model(monkeypatch):
    from mira_engine.providers import model_fetch
    from mira_engine.providers.reasoning import reasoning_capability

    cfg = Config()
    cfg.providers.anthropic.api_key = "test"
    async def list_models(url, headers, proxy):
        assert url == "https://api.anthropic.com/v1/models"
        assert headers["x-api-key"] == "test" and "anthropic-version" in headers
        return {"data": [{"id": "claude-example-new", "capabilities": {"effort": {
            "low": {"supported": False}, "xhigh": {"supported": True}, "high": {"supported": True}}}}]}

    monkeypatch.setattr(model_fetch, "_get_json", list_models)
    await model_fetch.fetch_models_to_cache(cfg, "anthropic")
    assert reasoning_capability("anthropic", "claude-example-new") == (("high", "xhigh"), "provider")
    assert reasoning_capability("anthropic", "anthropic/claude-example-new") == (("high", "xhigh"), "provider")
    assert reasoning_capability("nvidia", "aws/anthropic/bedrock-claude-example-new") == (("high", "xhigh"), "model")
    assert reasoning_capability("nvidia", "aws/other/bedrock-claude-example-new").levels == ()


async def test_custom_provider_prefixed_model_matches_advertised_catalogue_levels(monkeypatch):
    from mira_engine.providers import model_fetch
    from mira_engine.providers.reasoning import reasoning_capability

    cfg = Config()
    cfg.providers.custom.api_key = "test"
    cfg.providers.custom.api_base = "https://gateway.example/v1"

    async def list_models(url, headers, proxy):
        return {"data": [{"id": "reasoning-model", "reasoning_effort_options": ["low", "medium", "high"]}]}

    monkeypatch.setattr(model_fetch, "_get_json", list_models)
    await model_fetch.fetch_models_to_cache(cfg, "custom")
    assert reasoning_capability("custom", "custom/reasoning-model", "https://gateway.example/v1") == (
        ("low", "medium", "high"),
        "provider",
    )
