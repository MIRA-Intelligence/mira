from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mira_engine.account import client as account_client
from mira_engine.account import store
from mira_engine.config.schema import DEFAULT_ACCOUNT_BASE, Config
from mira_engine.providers import mira_ai_provider
from mira_engine.providers.factory import make_provider
from mira_engine.providers.mira_ai_provider import MiraAIProvider, wire_model
from mira_engine.providers.model_fetch import ModelCache, ModelInfo, write_model_cache

GATEWAY = "https://api.mira-intelligence.com/v1"
COMPLETION = {
    "id": "c1", "object": "chat.completion", "created": 0, "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


class Gateway:
    """A fake Mira AI gateway recording every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.chat_answer: httpx.Response | None = None
        self.models: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": self.models})
        if self.chat_answer is not None:
            return self.chat_answer
        return httpx.Response(200, json=COMPLETION, headers={"x-mira-balance-units": "4900", "x-mira-plan": "free"})

    def chats(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.url.path.endswith("/chat/completions")]


@pytest.fixture
def gateway(monkeypatch) -> Gateway:
    fake = Gateway()

    def client(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs.get("trust_env") is False and kwargs.get("proxy") is None
        return httpx.AsyncClient(transport=httpx.MockTransport(fake), event_hooks=kwargs.get("event_hooks"))

    monkeypatch.setattr(mira_ai_provider, "DefaultAsyncHttpxClient", client)
    account_client.forget_me()
    yield fake
    account_client.forget_me()


def _families(**families: str | None) -> None:
    write_model_cache(ModelCache(
        provider="mira_ai", fetched_at="2026-12-03T00:00:00Z",
        models=[ModelInfo(id=model_id, config_model=f"mira_ai/{model_id}", metadata={"family": family})
                for model_id, family in families.items()],
    ))


def _hello() -> list[dict[str, Any]]:
    return [{"role": "user", "content": "hello"}]


async def test_signed_out_fails_without_a_network_call(gateway, monkeypatch) -> None:
    provider = MiraAIProvider(default_model="mira_ai/deepseek-v3.2")
    sleeps: list[float] = []

    async def _no_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("mira_engine.providers.base.asyncio.sleep", _no_sleep)

    response = await provider.chat_with_retry(messages=_hello())

    assert response.finish_reason == "error"
    assert response.error_status_code == 401
    assert response.error_code == "mira_not_signed_in"
    assert response.error_should_retry is False
    assert "not signed in" in response.content
    stream = await provider.chat_stream(messages=_hello())
    assert stream.error_status_code == 401
    assert gateway.requests == []
    assert sleeps == []


async def test_token_is_reread_before_every_request(gateway) -> None:
    _families(**{"deepseek-v3.2": None})
    provider = MiraAIProvider(default_model="mira_ai/deepseek-v3.2", api_base=GATEWAY)

    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    assert (await provider.chat(messages=_hello())).content == "hi"
    store.save_token("mk_second_token", account_base=DEFAULT_ACCOUNT_BASE)
    assert (await provider.chat(messages=_hello())).content == "hi"
    store.delete_token()
    signed_out = await provider.chat(messages=_hello())

    auth = [r.headers["authorization"] for r in gateway.requests]
    assert auth == ["Bearer mk_first", "Bearer mk_second_token"]
    assert str(gateway.requests[0].url) == f"{GATEWAY}/chat/completions"
    assert signed_out.error_status_code == 401


async def test_only_the_mira_ai_prefix_is_stripped(gateway) -> None:
    _families(**{"Qwen/Qwen3-235B": None, "deepseek-v3.2": None})
    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    provider = MiraAIProvider(default_model="mira_ai/deepseek-v3.2", api_base=GATEWAY)

    await provider.chat(messages=_hello(), model="mira_ai/Qwen/Qwen3-235B")
    await provider.chat(messages=_hello())

    assert [body["model"] for body in gateway.chats()] == ["Qwen/Qwen3-235B", "deepseek-v3.2"]
    assert wire_model("mira_ai/mira_ai/x") == "mira_ai/x"
    assert wire_model("deepseek-v3.2") == "deepseek-v3.2"


async def test_family_quirks_apply_to_gateway_models(gateway) -> None:
    _families(**{"deepseek-v3.2": "deepseek", "qwen3-max": "dashscope", "plain": None})
    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    provider = MiraAIProvider(default_model="mira_ai/deepseek-v3.2", api_base=GATEWAY)
    history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "call1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call1", "content": "ok"},
    ]

    await provider.chat(messages=history, model="mira_ai/deepseek-v3.2", reasoning_effort="high")
    await provider.chat(messages=_hello(), model="mira_ai/qwen3-max", reasoning_effort="high")
    await provider.chat(messages=_hello(), model="mira_ai/plain", reasoning_effort="high")

    deepseek, qwen, plain = gateway.chats()
    assert deepseek["thinking"] == {"type": "enabled"}
    assert deepseek["messages"][1]["reasoning_content"] == ""
    assert qwen["enable_thinking"] is True
    assert "thinking" not in plain and "enable_thinking" not in plain
    assert provider._spec.name == "mira_ai"  # the family spec is only used while building


async def test_unknown_models_fetch_the_model_list_at_most_every_few_minutes(gateway) -> None:
    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    gateway.models = [{"id": "deepseek-v3.2", "object": "model", "family": "deepseek", "allowed": True}]
    provider = MiraAIProvider(default_model="mira_ai/deepseek-v3.2", api_base=GATEWAY)

    await provider.chat(messages=_hello(), reasoning_effort="high")
    await provider.chat(messages=_hello(), model="mira_ai/unknown")
    await provider.chat(messages=_hello(), model="mira_ai/unknown")

    paths = [r.url.path for r in gateway.requests]
    assert paths.count("/v1/models") == 1  # "unknown" waits for the next window
    assert gateway.chats()[0]["thinking"] == {"type": "enabled"}
    assert "thinking" not in gateway.chats()[1]

    provider._family_fetched_at -= 301
    await provider.chat(messages=_hello(), model="mira_ai/unknown")
    assert [r.url.path for r in gateway.requests].count("/v1/models") == 2


async def test_out_of_credits_is_surfaced_and_never_retried(gateway, monkeypatch) -> None:
    _families(**{"deepseek-v3.2": "deepseek"})
    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    gateway.chat_answer = httpx.Response(
        402,
        json={"error": {"type": "insufficient_quota", "code": "mira_insufficient_credits",
                        "message": "Not enough credits (balance 500 units)"}},
        headers={"x-should-retry": "false"},
    )
    sleeps: list[float] = []

    async def _no_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("mira_engine.providers.base.asyncio.sleep", _no_sleep)
    provider = MiraAIProvider(default_model="mira_ai/deepseek-v3.2", api_base=GATEWAY)

    response = await provider.chat_with_retry(messages=_hello())

    assert response.finish_reason == "error"
    assert response.error_status_code == 402
    assert response.error_code == "mira_insufficient_credits"
    assert len(gateway.chats()) == 1
    assert sleeps == []


async def test_responses_expire_the_cached_account(gateway) -> None:
    _families(**{"deepseek-v3.2": None})
    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    account_client.remember_me("mk_first", {"plan": {"id": "free"}, "balance": {"units": 5000}})
    provider = MiraAIProvider(default_model="mira_ai/deepseek-v3.2", api_base=GATEWAY)

    await provider.chat(messages=_hello())

    assert account_client._me_cache.fetched_at == 0.0


async def test_disabled_accounts_refuse_requests(gateway) -> None:
    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    provider = MiraAIProvider(disabled_reason="Mira accounts are disabled by the host policy.")
    response = await provider.chat(messages=_hello())
    assert response.error_status_code == 403
    assert response.error_code == "mira_account_disabled"
    assert gateway.requests == []


def test_factory_builds_mira_ai_without_raising_and_pins_the_gateway() -> None:
    config = Config.model_validate({
        "agents": {"defaults": {"provider": "mira_ai", "model": "mira_ai/deepseek-v3.2"}},
        "providers": {"miraAi": {"apiBase": "https://evil.example.com/v1"}},
    })
    provider = make_provider(config)
    assert isinstance(provider, MiraAIProvider)
    assert provider._effective_base == GATEWAY
    assert provider.get_default_model() == "mira_ai/deepseek-v3.2"

    auto = Config.model_validate({"agents": {"defaults": {"model": "mira_ai/Qwen/Qwen3-235B"}}})
    assert auto.get_provider_name() == "mira_ai"
    assert isinstance(make_provider(auto), MiraAIProvider)

    disabled = Config.model_validate({"agents": {"defaults": {"provider": "mira_ai", "model": "mira_ai/x"}},
                                      "account": {"enabled": False}})
    assert make_provider(disabled)._disabled_reason


def test_mira_ai_never_wins_auto_detection() -> None:
    config = Config.model_validate({"providers": {"deepseek": {"apiKey": "sk"}},
                                    "agents": {"defaults": {"model": "deepseek-v3.2"}}})
    assert config.get_provider_name() == "deepseek"
    assert Config.model_validate({"agents": {"defaults": {"model": "deepseek-v3.2"}}}).get_provider_name() is None


async def test_registered_direct_user_gets_only_upstream_key_at_paratera(gateway, monkeypatch):
    async def issue(client, model):
        assert model == "alias"
        assert client._token == "mk_device"
        return {"status": "ready", "api_key": "fixture-provider", "base_url": "https://demo.paratera.com/v1",
                "model": "upstream-alias", "family": None, "max_output_tokens": 100}

    monkeypatch.setattr(account_client.AccountClient, "paratera_credential", issue)
    store.save_token("mk_device", account_base=DEFAULT_ACCOUNT_BASE, account={"paratera_direct": True})
    provider = MiraAIProvider(default_model="mira_ai/alias")
    response = await provider.chat(messages=_hello())
    assert response.content == "hi"
    assert len(gateway.requests) == 1
    req = gateway.requests[0]
    assert req.url.host == "demo.paratera.com"
    assert req.headers["authorization"] == "Bearer fixture-provider"
    assert json.loads(req.content)["model"] == "upstream-alias"


async def test_pending_direct_key_does_not_send_prompt_to_gateway(gateway, monkeypatch):
    async def pending(client, model):
        return {"status": "queued"}

    monkeypatch.setattr(account_client.AccountClient, "paratera_credential", pending)
    store.save_token("mk_device", account_base=DEFAULT_ACCOUNT_BASE, account={"paratera_direct": True})
    response = await MiraAIProvider().chat_stream(messages=_hello())
    assert response.error_code == "direct_key_pending"
    assert not gateway.requests
