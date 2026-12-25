"""Composer capabilities and the parameters used on real model routes must agree."""

import json
from unittest.mock import AsyncMock

import httpx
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
    ("openai", "gpt-5.5", "https://relay.example/v1", ("none", "low", "medium", "high", "xhigh")),
    ("custom", "openai/gpt-6.3-astra", "https://relay.example", ("low", "medium", "high", "xhigh", "max")),
    ("custom_lab", "lab/OpenAI/GPT-5.4-mini-2026-03-17", None, ("none", "low", "medium", "high", "xhigh")),
    ("custom", "openai/gpt-5.3-codex", None, ("low", "medium", "high", "xhigh")),
    ("openrouter", "deepseek/deepseek-v4-pro:free", None, ("low", "high", "max")),
    ("siliconflow", "Pro/deepseek-ai/DeepSeek-V4.1-Flash-1214", None, ("low", "high", "max")),
    ("mira_ai", "mira_ai/deepseek-ai/deepseek-v4-pro", None, ("low", "high", "max")),
    ("custom", "anthropic/claude-opus-4.6", None, ("low", "medium", "high", "max")),
    ("custom", "openai/gpt-4o", None, ()),
    ("custom", "not-gpt-6.3-astra", None, ()),
    ("custom", "deepseek-ai/DeepSeek-R1-Distill-Qwen-32B", None, ()),
    ("custom", "gpt-5.5/unknown", None, ()),
    ("custom", "gpt-5.5-chat-latest", None, ()),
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


@pytest.fixture
def captured_bodies(monkeypatch):
    bodies = []

    async def capture(_client, request, **kwargs):
        body = json.loads(request.content)
        bodies.append(body)
        reply = {"id": "test", "model": body["model"], "object": "chat.completion", "created": 1}
        message = {"role": "assistant", "content": "ok"}
        if body.get("stream"):
            reply.update(object="chat.completion.chunk", choices=[{"index": 0, "delta": message, "finish_reason": "stop"}])
            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  text=f"data: {json.dumps(reply)}\n\ndata: [DONE]\n\n")
        reply["choices"] = [{"index": 0, "message": message, "finish_reason": "stop"}]
        return httpx.Response(200, request=request, json=reply)

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    return bodies


@pytest.mark.parametrize(("name", "model", "level", "expected"), [
    ("openai", "gpt-5.5", "xhigh", "xhigh"),
    ("openai", "gpt-4o", "xhigh", None),
    ("deepseek", "deepseek-v4-pro", "max", "max"),
    ("deepseek", "deepseek-v4-pro", "xhigh", None),
])
async def test_provider_http_body(captured_bodies, name, model, level, expected):
    cfg = Config()
    cfg.agents.defaults.provider = name
    cfg.agents.defaults.model = model
    getattr(cfg.providers, name).api_key = "offline-test"
    provider = make_provider(cfg)
    bodies = captured_bodies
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
    assert reasoning_capability("custom", "relay/anthropic/claude-example-new") == (("high", "xhigh"), "model")
    assert reasoning_capability("custom", "unknown/claude-example-new").levels == ()
    assert reasoning_capability("custom", "anthropic/claude-example-new",
                                overrides={"anthropic/claude-example-new": ["low"]}) == (("low",), "user")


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


@pytest.mark.parametrize("stream", [True, False])
async def test_codex_effort_from_ui_to_responses_body(tmp_path, monkeypatch, stream):
    from types import SimpleNamespace

    from mira_engine.providers import openai_codex_provider as codex

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    cfg = Config()
    cfg.agents.defaults.provider = "openai_codex"
    cfg.agents.defaults.model = "openai-codex/gpt-6.3-astra"
    apply_ui_runtime_update(cfg, {"runtime": {"reasoning_effort": "high"}}, current_projects_root=tmp_path)
    runtime = build_ui_runtime_payload(cfg, projects_root=tmp_path, config_path=tmp_path / "config.json",
                                       persisted=False)["runtime"]
    assert "high" in runtime["reasoning_effort_options"]
    monkeypatch.setattr(codex, "get_codex_token", lambda: SimpleNamespace(access="fake", account_id="test"))
    request = AsyncMock(return_value=("ok", [], "stop", {}))
    monkeypatch.setattr(codex, "_request_codex", request)
    provider = make_provider(cfg)
    call = provider.chat_stream_with_retry if stream else provider.chat_with_retry
    answer = await call(messages=[{"role": "user", "content": "test"}],
                        reasoning_effort=runtime["reasoning_effort"])
    assert answer.content == "ok"
    body = request.await_args.args[2]
    assert body["model"] == "gpt-6.3-astra"
    assert body["reasoning"] == {"effort": "high"}


def test_codex_cli_levels_are_local_fresh_and_optional(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    cache = tmp_path / "models_cache.json"
    slug = "gpt-future-test"
    cache.write_text(json.dumps({"models": [
        {"slug": slug, "supported_reasoning_levels": [{"effort": "ultra"}, {"effort": "high"}]},
        {"slug": "gpt-6.3-astra", "supported_reasoning_levels": []},
    ]}))
    assert reasoning_options("openai_codex", "openai_codex/" + slug) == ("high", "ultra")
    assert reasoning_options("openai_codex", "gpt-6.3-astra") == ()
    assert reasoning_options("custom", slug, "https://relay.example") == ()
    os.utime(cache, (0, 0))
    assert reasoning_options("openai_codex", slug) == ()
    cache.write_text("{")
    assert "high" in reasoning_options("openai_codex", "gpt-6.3-astra")


@pytest.mark.parametrize(("name", "model", "level"), [
    ("custom", "tenant/openai/gpt-6.3-astra", "high"),
    ("custom_lab", "deepseek-ai/DeepSeek-V4-Pro", "max"),
    ("custom", "DeepSeek-AI/DeepSeek-V4.1-Flash", "max"),
    ("openai", "gpt-6.3-astra", "high"),
    ("siliconflow", "deepseek-ai/DeepSeek-V4.1-Flash", "max"),
    ("openrouter", "openai/gpt-6.3-astra", "high"),
    ("openrouter", "deepseek/deepseek-v4-pro", "max"),
])
@pytest.mark.parametrize("stream", [True, False])
async def test_relay_effort_reaches_http_without_rewriting_id(captured_bodies, tmp_path, name, model, level, stream):
    from mira_engine.config.schema import ProviderConfig

    cfg = Config()
    cfg.agents.defaults.provider = name
    cfg.agents.defaults.model = model
    if name == "custom_lab":
        cfg.providers.custom_providers[name] = ProviderConfig(name="Test Relay")
    route = cfg.providers.entry(name)
    route.api_base = "https://relay.example/v1"
    route.api_key = "offline-test"
    apply_ui_runtime_update(cfg, {"runtime": {"reasoning_effort": level}}, current_projects_root=tmp_path)
    runtime = build_ui_runtime_payload(cfg, projects_root=tmp_path, config_path=tmp_path / "config.json",
                                       persisted=False)["runtime"]
    assert runtime["reasoning_effort_source"] == ("inferred" if "gpt-6" in model else "model")
    assert level in runtime["reasoning_effort_options"]
    provider = make_provider(cfg)
    bodies = captured_bodies
    call = provider.chat_stream_with_retry if stream else provider.chat_with_retry
    response = await call(messages=[{"role": "user", "content": "test"}],
                          reasoning_effort=runtime["reasoning_effort"])
    assert response.content == "ok"
    body, = bodies
    assert body["model"] == model
    if name == "openrouter":
        assert body["reasoning"] == {"effort": level}
    else:
        assert body["reasoning_effort"] == level


async def test_relay_explicit_options_override_model_inference(monkeypatch):
    from mira_engine.providers import model_fetch
    from mira_engine.providers.reasoning import reasoning_capability

    cfg = Config()
    cfg.agents.defaults.provider = "custom"
    base = cfg.providers.custom.api_base = "https://relay.example/v1"
    cfg.agents.defaults.model = "openai/gpt-6.3-astra"
    monkeypatch.setattr(model_fetch, "_get_json", AsyncMock(return_value={"data": [
        {"id": "openai/gpt-6.3-astra", "reasoning": {"supported_efforts": ["high", "none"], "mandatory": True}},
        {"id": "gpt-5.5", "reasoning_effort_options": []},
        {"id": "deepseek-v4-pro", "capabilities": {"supports": {"reasoning_effort": False}}},
        {"id": "lab-01", "effort": {"supported_levels": ["low", "high"], "default_level": "high"}},
        {"id": "lab-02", "settings": {"reasoningEffort": {"levels": ["none", "high"]}}},
        {"id": "deepseek-v4-flash", "effort": {"supported_levels": []}},
        {"id": "openai/gpt-5.4"},
    ]}))
    await model_fetch.fetch_models_to_cache(cfg, "custom")
    assert reasoning_capability("custom", cfg.agents.defaults.model, base) == (("high",), "provider")
    p = make_provider(cfg)
    assert p.effective_reasoning_effort(None, "max") is None
    assert p.effective_reasoning_effort("gpt-5.5", "high") is None
    assert p.effective_reasoning_effort("deepseek-v4-pro", "high") is None
    assert reasoning_capability("custom", "lab-01", base) == (("low", "high"), "provider")
    assert reasoning_capability("custom", "lab-02", base) == (("none", "high"), "provider")
    assert p.effective_reasoning_effort("lab-01", "high") == "high"
    assert p.effective_reasoning_effort("lab-01", "max") is None
    assert p.effective_reasoning_effort("deepseek-v4-flash", "high") is None
    assert p.effective_reasoning_effort("openai/gpt-5.4", "high") == "high"
    assert "max" in reasoning_options("custom", cfg.agents.defaults.model, "https://different.example/v1")


def test_send_log_exposes_wire_effort_but_not_gateway_secrets():
    from mira_engine.security.send_log import describe_body

    payload, _ = describe_body({"output_config": {"secret": "must not appear", "effort": "low"}})
    assert payload == {"output_config": {"effort": "low"}}
    for field in ({"reasoning_effort": "high"}, {"reasoning": {"effort": "max"}}):
        payload, _ = describe_body({"extra_body": {"secret": "must not appear", **field}})
        assert payload == field


@pytest.mark.parametrize(("metadata", "expected"), [
    ({"supported_efforts": ["high", "low", "none"], "mandatory": True}, ["high", "low"]),
    ({"supported_efforts": None}, ["none", "minimal", "low", "medium", "high", "xhigh", "max"]),
    ({"supports_max_tokens": True}, []),
    ({"supported": False}, []),
])
def test_openrouter_effort_catalogue(metadata, expected):
    from mira_engine.providers.model_fetch import _model_from_payload_item

    entry = _model_from_payload_item({"id": "openai/gpt-5.5", "reasoning": metadata}, "openrouter")
    assert entry.reasoning_effort_options == expected


def _relay_config(model="lab-01"):
    cfg = Config()
    cfg.agents.defaults.provider = "custom"
    cfg.agents.defaults.model = model
    cfg.providers.custom.api_base = "https://relay.example/v1"
    cfg.providers.custom.models = [model]
    return cfg


def _runtime(cfg):
    from mira_engine.config.loader import get_config_path

    path = get_config_path()
    return build_ui_runtime_payload(cfg, projects_root=path.parent, config_path=path, persisted=False)["runtime"]


async def test_route_overrides_survive_save_and_never_supersede_provider(captured_bodies, monkeypatch):
    from mira_engine.config.loader import get_config_path, load_config
    from mira_engine.config.ui_runtime import save_ui_runtime_update
    from mira_engine.providers import model_fetch

    cfg = _relay_config()
    path = get_config_path()
    assert _runtime(cfg)["reasoning_catalogue"] == {"provider": "custom", "expires_at": 0}

    def save(cfg, levels):
        patch = {"providers": {"custom": {"reasoning_levels": {"lab-01": levels}}}}
        apply_ui_runtime_update(cfg, patch, current_projects_root=path.parent)
        save_ui_runtime_update(cfg, patch, current_projects_root=path.parent, config_path=path)
        return load_config(path)

    cfg = save(cfg, ["low", "ultra", "low"])
    runtime = _runtime(cfg)
    assert runtime["reasoning_effort_options"] == ["low", "ultra"]
    assert runtime["reasoning_effort_source"] == "user"
    apply_ui_runtime_update(cfg, {"runtime": {"reasoning_effort": "ultra"}}, current_projects_root=path.parent)
    provider = make_provider(cfg)
    await provider.chat_with_retry(messages=[{"role": "user", "content": "test"}], reasoning_effort="ultra")
    assert captured_bodies[0]["reasoning_effort"] == "ultra"
    assert captured_bodies[0]["model"] == "lab-01"
    cfg.providers.custom.api_base = "https://other.example/v1"
    assert _runtime(cfg)["reasoning_effort_options"] == []
    assert make_provider(cfg).effective_reasoning_effort(None, "ultra") is None
    cfg.providers.custom.api_base = "https://relay.example/v1/"
    assert _runtime(cfg)["reasoning_effort_source"] == "user"
    monkeypatch.setattr(model_fetch, "_get_json", AsyncMock(return_value={"data": [
        {"id": "lab-01", "effort": {"supported_levels": []}},
    ]}))
    await model_fetch.fetch_models_to_cache(cfg, "custom")
    runtime = _runtime(cfg)
    assert runtime["reasoning_catalogue"]["expires_at"] > 0
    assert runtime["reasoning_effort_source"] == "provider"
    assert runtime["reasoning_effort_options"] == []
    assert provider.effective_reasoning_effort(None, "ultra") is None
    model_fetch.clear_model_cache("custom")
    assert _runtime(save(cfg, None))["reasoning_effort_source"] == "unknown"


def test_independent_model_bank_and_family_order(tmp_path):
    from mira_engine.config.loader import get_config_path

    cfg = _relay_config("vendor/gpt-6.9")
    bank = get_config_path().with_name("reasoning_models.json")
    bank.parent.mkdir(exist_ok=True)
    assert _runtime(cfg)["reasoning_effort_source"] == "inferred"
    bank.write_text('{"gpt-6.9":["low"],"vendor/gpt-6.9":["high"]}')
    assert _runtime(cfg)["reasoning_effort_source"] == "model"
    assert _runtime(cfg)["reasoning_effort_options"] == ["high"]
    bank.write_text('{"gpt-6.9":["max"]}')
    assert _runtime(cfg)["reasoning_effort_options"] == ["max"]
    bank.write_text('{"gpt-6.9":"bad data"}')
    assert _runtime(cfg)["reasoning_effort_source"] == "inferred"
    apply_ui_runtime_update(cfg, {"providers": {"custom": {"reasoning_levels": {"vendor/gpt-6.9": []}}}},
                            current_projects_root=tmp_path)
    assert _runtime(cfg)["reasoning_effort_options"] == []
    with pytest.raises(ValueError, match="reasoning levels"):
        apply_ui_runtime_update(cfg, {"providers": {"custom": {"reasoning_levels": {"x": ["bad input"]}}}},
                                current_projects_root=tmp_path)


@pytest.mark.parametrize("stream", [True, False])
async def test_explicit_effort_rejection_filters_only_the_same_route_and_expires(monkeypatch, stream):
    from mira_engine.providers import reasoning

    cfg = _relay_config("gpt-5.5")
    provider = make_provider(cfg)
    failure = LLMResponse(content="Unsupported value: 'reasoning_effort' does not support 'xhigh'",
                          finish_reason="error", error_status_code=400, error_code="unsupported_value")
    request = AsyncMock(return_value=failure)
    setattr(provider, "chat_stream" if stream else "chat", request)
    call = provider.chat_stream_with_retry if stream else provider.chat_with_retry
    assert await call(messages=[{"role": "user", "content": "test"}], reasoning_effort="xhigh") is failure
    request.assert_awaited_once()
    assert _runtime(cfg)["reasoning_effort_source"] == "rejected"
    assert provider.effective_reasoning_effort(None, "xhigh") is None
    assert provider.effective_reasoning_effort(None, "high") == "high"
    assert provider.effective_reasoning_effort("gpt-5.4", "xhigh") == "xhigh"
    assert "xhigh" in reasoning_options("custom", "gpt-5.5", "https://other.example/v1")
    assert "xhigh" in reasoning_options("openai", "gpt-5.5", cfg.providers.custom.api_base)
    from types import SimpleNamespace
    later = reasoning.time.monotonic() + 3601
    monkeypatch.setattr(reasoning, "time", SimpleNamespace(monotonic=lambda: later))
    assert provider.effective_reasoning_effort(None, "xhigh") == "xhigh"


def test_only_explicit_parameter_errors_disable_all_levels():
    from mira_engine.providers.reasoning import record_effort_rejection

    cfg = _relay_config("gpt-5.5")
    def reject(status, message, code=None):
        return record_effort_rejection("custom", "gpt-5.5", cfg.providers.custom.api_base,
                                       "high", status, message, code)
    assert not reject(429, "Unsupported parameter reasoning_effort")
    assert not reject(400, "Unsupported parameter temperature", "unsupported_parameter")
    assert not reject(400, "temperature is not supported with reasoning_effort", "unsupported_parameter")
    assert not reject(400, "invalid value for max_tokens when reasoning_effort is high")
    assert not reject(400, "Model is busy. reasoning_effort=high")
    assert reject(422, "Unknown parameter: 'reasoning.effort'")
    assert _runtime(cfg)["reasoning_effort_options"] == []


async def test_relay_catalogue_and_explicit_rejection_over_http():
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from mira_engine.providers.model_fetch import fetch_models_to_cache

    requests = []

    async def catalogue(request):
        requests.append("models")
        return web.json_response({"data": [{"id": "lab-01", "effort": {"supported_levels": ["low", "high"]}}]})

    async def chat(request):
        body = await request.json()
        requests.append((body["model"], body.get("reasoning_effort")))
        if body.get("reasoning_effort") == "high":
            return web.json_response({"error": {"param": "reasoning_effort", "code": "unsupported_value",
                                                 "message": "Unsupported value: 'high'"}}, status=400)
        return web.json_response({"id": "reply", "created": 1, "model": body["model"], "object": "chat.completion",
                                  "choices": [{"index": 0, "finish_reason": "stop",
                                               "message": {"role": "assistant", "content": "ok"}}]})

    app = web.Application()
    app.router.add_get("/v1/models", catalogue)
    app.router.add_post("/v1/chat/completions", chat)
    async with TestServer(app) as server:
        cfg = _relay_config()
        cfg.providers.custom.api_base = str(server.make_url("/v1"))
        await fetch_models_to_cache(cfg)
        assert _runtime(cfg)["reasoning_effort_options"] == ["low", "high"]
        provider = make_provider(cfg)
        messages = [{"role": "user", "content": "test"}]
        response = await provider.chat_with_retry(messages, reasoning_effort="high")
        assert response.error_status_code == 400
        assert _runtime(cfg)["reasoning_effort_options"] == ["low"]
        assert (await provider.chat_with_retry(messages, reasoning_effort="high")).content == "ok"
        assert (await provider.chat_with_retry(messages, reasoning_effort="low")).content == "ok"
        assert requests == ["models", ("lab-01", "high"), ("lab-01", None), ("lab-01", "low")]
