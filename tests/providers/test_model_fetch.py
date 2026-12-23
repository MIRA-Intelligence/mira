from __future__ import annotations

import pytest

from mira_engine.config.schema import Config
from mira_engine.providers import model_fetch
from mira_engine.providers.model_fetch import (
    ModelCache,
    ModelInfo,
    config_model_for_provider,
    fetch_provider_models,
    read_model_cache,
    write_model_cache,
)


def test_model_cache_roundtrip(tmp_path) -> None:
    cache = ModelCache(
        provider="github_copilot",
        api_base="https://api.githubcopilot.com",
        account_id="octocat",
        fetched_at="2026-05-13T12:00:00Z",
        models=[
            ModelInfo(
                id="gemini-3.1-pro",
                display_name="Gemini 3.1 Pro",
                config_model="github_copilot/gemini-3.1-pro",
                context_window_tokens=1_000_000,
                capabilities=["chat"],
            )
        ],
    )

    path = write_model_cache(cache, tmp_path / "config.json")
    loaded = read_model_cache("github_copilot", tmp_path / "config.json")

    assert path.name == "github_copilot.json"
    assert loaded is not None
    assert loaded.provider == "github_copilot"
    assert loaded.models[0].config_model == "github_copilot/gemini-3.1-pro"
    assert loaded.models[0].context_window_tokens == 1_000_000


def test_config_model_for_provider_prefixes_oauth_provider() -> None:
    assert (
        config_model_for_provider("gemini-3.1-pro", "github_copilot")
        == "github_copilot/gemini-3.1-pro"
    )


def test_config_model_for_provider_keeps_openrouter_model_id() -> None:
    assert config_model_for_provider("openai/gpt-4o", "openrouter") == "openai/gpt-4o"


@pytest.mark.asyncio
async def test_fetch_openai_compatible_custom_models_without_api_key(monkeypatch) -> None:
    config = Config.model_validate(
        {
            "agents": {"defaults": {"provider": "custom", "model": "test-model"}},
            "providers": {"custom": {"apiBase": "http://localhost:8000/v1"}},
        }
    )

    async def fake_get_json(url: str, headers: dict[str, str], proxy: str | None = None):
        assert url == "http://localhost:8000/v1/models"
        assert "Authorization" not in headers
        return {"data": [{"id": "custom-model", "context_length": 32768}]}

    monkeypatch.setattr(model_fetch, "_get_json", fake_get_json)

    cache = await fetch_provider_models(config, "custom")

    assert cache.provider == "custom"
    assert cache.models[0].config_model == "custom-model"
    assert cache.models[0].context_window_tokens == 32768


@pytest.mark.asyncio
async def test_fetch_copilot_models_keeps_only_picker_chat_completions(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from mira_engine.providers.reasoning import reasoning_capability
    config = Config.model_validate(
        {
            "agents": {
                "defaults": {
                    "provider": "github_copilot",
                    "model": "github_copilot/gpt-4.1",
                }
            }
        }
    )

    class _Provider:
        api_base = "https://api.individual.githubcopilot.com"
        proxy = None
        extra_headers = {}

        def __init__(self, *args, **kwargs):
            pass

        async def _get_copilot_access_token(self):
            return "copilot-token"

    async def fake_get_json(url: str, headers: dict[str, str], proxy: str | None = None):
        assert url == "https://api.individual.githubcopilot.com/models"
        return {
            "data": [
                {
                    "id": "gemini-3.1-pro-preview",
                    "name": "Gemini 3.1 Pro",
                    "model_picker_enabled": True,
                    "supported_endpoints": ["/chat/completions"],
                    "capabilities": {
                        "type": "chat",
                        "supports": {"reasoning_effort": ["low", "high"]},
                        "limits": {"max_context_window_tokens": 128000},
                    },
                },
                {
                    "id": "claude-opus-4.7",
                    "name": "Claude Opus 4.7",
                    "model_picker_enabled": True,
                    "policy": {"state": "disabled"},
                    "supported_endpoints": ["/chat/completions"],
                    "capabilities": {"type": "chat"},
                },
                {
                    "id": "text-embedding-3-small",
                    "model_picker_enabled": False,
                    "capabilities": {"type": "embeddings"},
                },
                {
                    "id": "gpt-5.5",
                    "model_picker_enabled": True,
                    "supported_endpoints": ["/responses"],
                    "capabilities": {"type": "chat"},
                },
            ]
        }

    monkeypatch.setattr(
        "mira_engine.providers.github_copilot_provider.GitHubCopilotProvider",
        _Provider,
    )
    monkeypatch.setattr(
        "mira_engine.providers.github_copilot_provider.get_github_copilot_login_status",
        lambda: SimpleNamespace(account_id="octocat"),
    )
    monkeypatch.setattr(model_fetch, "_get_json", fake_get_json)

    cache = await fetch_provider_models(config, "github_copilot")

    assert [model.config_model for model in cache.models] == [
        "github_copilot/gemini-3.1-pro-preview"
    ]
    assert cache.models[0].context_window_tokens == 128000
    config_path = tmp_path / "config.json"
    write_model_cache(cache, config_path)
    model = cache.models[0].config_model
    assert reasoning_capability("github_copilot", model, config_path=config_path) == (("low", "high"), "provider")
    assert not model_fetch.cache_matches_route(cache, "github_copilot", "https://another.example")
    monkeypatch.setattr("mira_engine.providers.github_copilot_provider.get_github_copilot_login_status",
                        lambda: SimpleNamespace(account_id="different-account"))
    assert reasoning_capability("github_copilot", model, config_path=config_path).levels == ()


async def test_model_fetch_with_custom_api_key_header_disables_redirects(monkeypatch) -> None:
    import httpx

    async def respond(client, url, *, headers):
        assert not client.follow_redirects
        return httpx.Response(200, request=httpx.Request("GET", url), json={"data": []})

    monkeypatch.setattr(httpx.AsyncClient, "get", respond)
    assert await model_fetch._get_json("https://catalog.example/v1/models", {"x-api-key": "test"}, None) == {"data": []}


@pytest.mark.asyncio
async def test_fetch_ollama_models_uses_tags_endpoint(monkeypatch) -> None:
    config = Config.model_validate(
        {
            "agents": {"defaults": {"provider": "ollama", "model": "ollama/llama3.2"}},
            "providers": {"ollama": {"apiBase": "http://localhost:11434/v1"}},
        }
    )

    async def fake_get_json(url: str, headers: dict[str, str], proxy: str | None = None):
        assert url == "http://localhost:11434/api/tags"
        return {"models": [{"model": "llama3.2"}]}

    monkeypatch.setattr(model_fetch, "_get_json", fake_get_json)

    cache = await fetch_provider_models(config, "ollama")

    assert cache.provider == "ollama"
    assert cache.models[0].config_model == "ollama/llama3.2"


@pytest.mark.asyncio
async def test_fetch_models_for_additional_custom_provider(monkeypatch) -> None:
    config = Config.model_validate(
        {
            "providers": {
                "custom": {"apiBase": "http://localhost:8000/v1"},
                "customProviders": {"custom_gw": {"apiBase": "https://gw.example/v1", "apiKey": "sk-gw"}},
            }
        }
    )

    async def fake_get_json(url: str, headers: dict[str, str], proxy: str | None = None):
        assert url == "https://gw.example/v1/models"
        assert headers["Authorization"] == "Bearer sk-gw"
        return {"data": [{"id": "gw-model"}]}

    monkeypatch.setattr(model_fetch, "_get_json", fake_get_json)

    cache = await fetch_provider_models(config, "custom_gw")

    assert cache.provider == "custom_gw"
    assert [m.config_model for m in cache.models] == ["gw-model"]


def test_config_model_for_mira_ai_always_prefixes() -> None:
    assert config_model_for_provider("deepseek-v3.2", "mira_ai") == "mira_ai/deepseek-v3.2"
    assert config_model_for_provider("Qwen/Qwen3-235B", "mira_ai") == "mira_ai/Qwen/Qwen3-235B"
    assert config_model_for_provider("mira_ai/deepseek-v3.2", "mira_ai") == "mira_ai/deepseek-v3.2"


def test_mira_ai_pins_available_models_preserving_gateway_order(tmp_path) -> None:
    payload = {"data": [
        {"id": "DeepSeek-V4.1-Flash-1214", "allowed": False},
        {"id": "Z/model", "allowed": True},
        {"id": "A-locked", "allowed": False},
        {"id": "GLM-4.5-Flash", "allowed": True, "recommended": True},
        {"id": "Z/model", "allowed": True},
    ]}
    cache = model_fetch.mira_ai_model_cache(payload, api_base="https://api.mira-intelligence.com/v1")
    assert [m.id for m in cache.models] == ["Z/model", "GLM-4.5-Flash", "DeepSeek-V4.1-Flash-1214", "A-locked"]
    assert cache.models[1].metadata["recommended"] is True

    # Simulate an alphabetical RC9 cache: it must be usable before another fetch.
    cache.models.sort(key=lambda m: m.config_model.lower())
    config_path = tmp_path / "config.json"
    write_model_cache(cache, config_path)
    for loaded in (read_model_cache("mira_ai", config_path), *model_fetch.read_all_model_caches(config_path)):
        assert loaded is not None
        assert [m.id for m in loaded.models] == ["GLM-4.5-Flash", "Z/model", "A-locked", "DeepSeek-V4.1-Flash-1214"]
        assert [m.metadata["allowed"] for m in loaded.models] == [True, True, False, False]


def test_non_account_catalog_keeps_case_insensitive_alphabetical_order() -> None:
    models = [ModelInfo(id=name, config_model=name) for name in ("Z", "a", "Z", "B")]
    cache = model_fetch._new_cache("custom", models)
    assert [m.id for m in cache.models] == ["a", "B", "Z"]


@pytest.mark.asyncio
async def test_fetch_mira_ai_models_uses_the_account_token(monkeypatch, tmp_path) -> None:
    from mira_engine.account import store

    store.save_token("mk_token", account_base="https://account.mira-intelligence.com",
                     account={"user": {"id": "u1"}})
    config = Config.model_validate({"providers": {"miraAi": {"apiBase": "https://evil.example/v1"}}})

    async def fake_get_json(url: str, headers: dict[str, str], proxy=None, *, trust_env=True):
        assert proxy is None and not trust_env
        assert url == "https://api.mira-intelligence.com/v1/models"
        assert headers["Authorization"] == "Bearer mk_token"
        return {"object": "list", "data": [
            {"id": "deepseek-v3.2", "display_name": "DeepSeek V3.2", "family": "deepseek",
             "context_window_tokens": 131072, "capabilities": ["tools", "reasoning"], "tier": "free",
             "allowed": True, "recommended": True, "pricing": {"input": 200, "cached_input": 20, "output": 300}},
            {"id": "Qwen/Qwen3-235B", "family": None, "allowed": False},
        ]}

    monkeypatch.setattr(model_fetch, "_get_json", fake_get_json)

    cache = await fetch_provider_models(config, "mira_ai")

    assert cache.provider == "mira_ai"
    assert cache.account_id == "u1"
    by_id = {model.id: model for model in cache.models}
    assert by_id["deepseek-v3.2"].config_model == "mira_ai/deepseek-v3.2"
    assert by_id["deepseek-v3.2"].display_name == "DeepSeek V3.2"
    assert by_id["deepseek-v3.2"].context_window_tokens == 131072
    assert by_id["deepseek-v3.2"].metadata == {
        "family": "deepseek", "tier": "free", "allowed": True, "recommended": True,
        "pricing": {"input": 200, "cached_input": 20, "output": 300},
    }
    assert by_id["Qwen/Qwen3-235B"].config_model == "mira_ai/Qwen/Qwen3-235B"
    assert by_id["Qwen/Qwen3-235B"].metadata == {"family": None, "allowed": False}

    write_model_cache(cache, tmp_path / "config.json")
    loaded = read_model_cache("mira_ai", tmp_path / "config.json")
    assert {m.id: m.metadata for m in loaded.models} == {m.id: m.metadata for m in cache.models}


@pytest.mark.asyncio
async def test_fetch_mira_ai_models_needs_a_sign_in() -> None:
    with pytest.raises(model_fetch.ModelFetchError, match="Sign in"):
        await fetch_provider_models(Config(), "mira_ai")
    with pytest.raises(model_fetch.ModelFetchError, match="account.enabled"):
        await fetch_provider_models(Config.model_validate({"account": {"enabled": False}}), "mira_ai")
