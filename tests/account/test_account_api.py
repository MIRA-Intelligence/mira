from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.account import client as account_client
from mira_engine.account import store
from mira_engine.account.api import AccountHttpApi
from mira_engine.config import loader as config_loader
from mira_engine.config.schema import DEFAULT_ACCOUNT_BASE
from mira_engine.config.ui_runtime import (
    apply_ui_runtime_update,
    build_ui_runtime_payload,
    save_ui_runtime_update,
)
from mira_engine.providers import model_fetch

ME = {
    "user": {"id": "u1", "email": "a@b.com", "display_name": "Ada", "avatar_url": None},
    "plan": {"id": "free", "name": "Free", "period_end": None},
    "entitlements": {"model_tiers": ["free"]},
    "balance": {"units": 50_000_000, "debt_units": 0},
    "recommended_model": "deepseek-v3.2",
}
MODELS = {"object": "list", "data": [
    {"id": "deepseek-v3.2", "family": "deepseek", "allowed": True, "recommended": True, "tier": "free"},
    {"id": "Qwen/Qwen3-235B", "family": "dashscope", "allowed": False, "tier": "pro"},
]}


class FakeCloud:
    """The account service of the contract, in memory."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_answers: list[tuple[int, dict]] = []
        self.redeem_answer: tuple[int, dict] = (200, {"kind": "credits", "credits_units": 1_000_000, "plan": None,
                                                      "balance": {"units": 51_000_000, "debt_units": 0}})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/device/code":
            return httpx.Response(200, json={
                "device_code": "secret-device-code", "user_code": "ABCD-EFGH",
                "verification_uri": f"{DEFAULT_ACCOUNT_BASE}/device",
                "verification_uri_complete": f"{DEFAULT_ACCOUNT_BASE}/device?code=ABCD-EFGH",
                "interval": 5, "expires_in": 600,
            })
        if path == "/api/device/token":
            status, body = self.token_answers.pop(0)
            return httpx.Response(status, json=body)
        if path == "/api/device/revoke":
            return httpx.Response(204)
        if path == "/api/me":
            return httpx.Response(200, json=ME)
        if path == "/api/me/usage":
            return httpx.Response(200, json={"days": [], "models": [], "totals": {"requests": 0},
                                             "asked_days": request.url.params.get("days")})
        if path == "/api/me/redeem":
            status, body = self.redeem_answer
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": {"code": "not_found"}})

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


@pytest.fixture
def cloud(monkeypatch) -> FakeCloud:
    fake = FakeCloud()

    async def fake_get_json(url: str, headers: dict[str, str], proxy=None, *, trust_env=True):
        assert proxy is None and not trust_env
        assert url == "https://api.mira-intelligence.com/v1/models"
        assert headers["Authorization"] == "Bearer mk_new"
        return MODELS

    monkeypatch.setattr(model_fetch, "_get_json", fake_get_json)
    return fake


@pytest.fixture
async def api(cloud, tmp_path) -> AsyncIterator[SimpleNamespace]:
    applied: list[dict] = []
    audit: list[tuple[str, dict]] = []

    async def apply_runtime(body: dict) -> tuple[dict, int]:
        """What UIChannel._apply_config_update does, minus the live agent."""
        path = config_loader.get_config_path()
        config = config_loader.load_config(path)
        try:
            _, changed = apply_ui_runtime_update(config, body, current_projects_root=tmp_path)
        except ValueError as exc:
            return {"error": str(exc)}, 400
        if changed:
            save_ui_runtime_update(config, body, current_projects_root=tmp_path, config_path=path)
        applied.append(body)
        return build_ui_runtime_payload(config, projects_root=tmp_path, config_path=path, persisted=changed), 200

    account_api = AccountHttpApi(apply_runtime=apply_runtime,
                                 audit=lambda action, details: audit.append((action, details)),
                                 transport=httpx.MockTransport(cloud))
    app = web.Application()
    account_api.add_routes(app)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield SimpleNamespace(client=client, api=account_api, applied=applied, audit=audit, cloud=cloud)
    finally:
        await client.close()


def _write_config(data: dict) -> Path:
    path = config_loader.get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


async def _start(client: TestClient) -> dict:
    response = await client.post("/api/account/login/start", json={})
    assert response.status == 200
    return await response.json()


async def test_get_account_signed_out(api) -> None:
    response = await api.client.get("/api/account")
    assert response.status == 200
    assert await response.json() == {"enabled": True, "signed_in": False, "account_base": DEFAULT_ACCOUNT_BASE,
                                     "me": None, "stale": False, "error": None}
    assert api.cloud.requests == []


async def test_login_keeps_the_device_code_on_the_engine(api) -> None:
    text = await (await api.client.post("/api/account/login/start", json={})).text()
    started = json.loads(text)
    assert "secret-device-code" not in text
    assert set(started) == {"flow_id", "user_code", "verification_uri", "verification_uri_complete",
                            "interval", "expires_in"}
    assert started["user_code"] == "ABCD-EFGH"

    api.cloud.token_answers.append((400, {"error": "authorization_pending"}))
    poll = await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})
    assert await poll.json() == {"status": "pending", "account": None, "runtime_switched": False, "runtime": None}
    sent = [r for r in api.cloud.requests if r.url.path == "/api/device/token"]
    assert json.loads(sent[0].content) == {"device_code": "secret-device-code"}

    # Polling faster than the service's interval is answered by the engine.
    again = await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})
    assert (await again.json())["status"] == "pending"
    assert api.cloud.paths().count("/api/device/token") == 1


@pytest.mark.parametrize("provider_proxy", ["http://127.0.0.1:6454", None])
async def test_account_and_mira_inference_bypass_proxies(monkeypatch, provider_proxy):
    """Use real loopback requests: MockTransport alone bypasses HTTPX's proxy selection."""
    from mira_engine.providers.factory import make_provider, resolve_provider_proxy

    web_proxy = "http://127.0.0.1:6543"
    _write_config({
        "providers": {"proxy": provider_proxy},
        "tools": {"web": {"proxy": web_proxy}},
        "agents": {"defaults": {"provider": "mira_ai", "model": "mira_ai/example"}},
    })
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
        monkeypatch.setenv(name.lower(), "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    seen = []

    async def cloud(request):
        seen.append(request.path)
        if request.path == "/api/device/code":
            return web.json_response({"device_code": "test", "user_code": "A",
                                      "verification_uri": "https://account.mira-intelligence.com/device"})
        if request.path == "/api/device/token":
            return web.json_response({"error": "authorization_pending"}, status=400)
        assert request.headers["Authorization"] == "Bearer test-token"
        if request.path == "/v1/models":
            return web.json_response(MODELS)
        if request.path == "/v1/chat/completions":
            body = await request.json()
            assert body["model"] == "example"
            if body.get("stream"):
                return web.Response(content_type="text/event-stream", text=(
                    'data: {"choices":[{"index":0,"delta":{"content":"streamed"},"finish_reason":"stop"}]}\n\n'
                    'data: [DONE]\n\n'
                ))
            return web.json_response({"choices": [{"index": 0, "finish_reason": "stop",
                                                   "message": {"role": "assistant", "content": "reply"}}]})
        return web.json_response(ME)

    upstream = web.Application()
    upstream.router.add_route("*", "/{path:.*}", cloud)
    local = web.Application()
    AccountHttpApi().add_routes(local)
    async with TestServer(upstream) as server, TestClient(TestServer(local)) as client:
        base = str(server.make_url("/")).rstrip("/")
        monkeypatch.setattr(store, "account_base", lambda _: base)
        flow = await _start(client)
        reply = await client.post("/api/account/login/poll", json={"flow_id": flow["flow_id"]})
        assert (await reply.json())["status"] == "pending"
        config = config_loader.load_config()
        account = account_client.client_for(config, "test-token")
        assert await account.me() == ME
        await account.usage()
        await account.redeem("test-code")
        await account.paratera_credential("example")
        monkeypatch.setattr(store, "gateway_base", lambda _: base + "/v1")
        store.save_token("test-token", account_base=base, account=ME)
        catalog = await model_fetch.fetch_provider_models(config, "mira_ai")
        assert any(model.id == "deepseek-v3.2" for model in catalog.models)
        provider = make_provider(config)
        messages = [{"role": "user", "content": "ping"}]
        try:
            assert (await provider.chat(messages)).content == "reply"
            assert (await provider.chat_stream(messages)).content == "streamed"
        finally:
            await provider._client.close()
        await account.revoke()
    assert seen == ["/api/device/code", "/api/device/token", "/api/me", "/api/me/usage",
                    "/api/me/redeem", "/api/device/paratera-credential", "/v1/models", "/v1/models",
                    "/v1/chat/completions", "/v1/chat/completions", "/api/device/revoke"]
    assert resolve_provider_proxy(config) == (provider_proxy or web_proxy)
    assert make_provider(config, "github-copilot/gpt-4.1", provider_override="github_copilot").proxy == (
        provider_proxy or web_proxy
    )


async def test_slow_down_and_denied(api) -> None:
    started = await _start(api.client)
    api.cloud.token_answers += [(400, {"error": "slow_down"}), (400, {"error": "access_denied"})]
    poll = await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})
    assert (await poll.json())["status"] == "slow_down"
    flow = api.api._flows[started["flow_id"]]
    assert flow.interval == 10
    flow.next_poll_at = 0
    poll = await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})
    assert (await poll.json())["status"] == "denied"
    assert store.load_token() is None
    gone = await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})
    assert gone.status == 404
    assert (await gone.json())["error"]["code"] == "unknown_flow"


async def test_sign_in_on_a_fresh_engine_switches_to_mira_ai(api) -> None:
    started = await _start(api.client)
    api.cloud.token_answers.append((200, {"access_token": "mk_new", "token_type": "bearer", "account": ME}))

    poll = await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})
    body = await poll.json()

    assert body["status"] == "authorized"
    assert body["account"]["signed_in"] is True
    assert body["account"]["me"] == ME
    assert body["runtime_switched"] is True
    assert body["runtime"]["runtime"]["provider"] == "mira_ai"
    assert body["runtime"]["runtime"]["model"] == "mira_ai/deepseek-v3.2"
    assert body["runtime"]["runtime"]["setup_required"] is False
    assert body["runtime"]["providers"]["mira_ai"]["configured"] is True
    assert api.applied == [{
        "runtime": {"provider": "mira_ai", "model": "mira_ai/deepseek-v3.2"},
        "providers": {"mira_ai": {"models": ["mira_ai/deepseek-v3.2"]}},
    }]

    token = store.load_token()
    assert token.access_token == "mk_new"
    assert token.account_base == DEFAULT_ACCOUNT_BASE
    saved = json.loads(config_loader.get_config_path().read_text())
    assert saved["agents"]["defaults"]["provider"] == "mira_ai"
    assert "mk_new" not in config_loader.get_config_path().read_text()
    # The model list (with each model's family) is fetched right away.
    cache = model_fetch.read_model_cache("mira_ai")
    assert {m.config_model: m.metadata.get("family") for m in cache.models} == {
        "mira_ai/deepseek-v3.2": "deepseek", "mira_ai/Qwen/Qwen3-235B": "dashscope"}
    assert all("mk_new" not in json.dumps(details) for _, details in api.audit)


async def test_sign_in_leaves_a_working_runtime_alone(api) -> None:
    _write_config({"agents": {"defaults": {"provider": "deepseek", "model": "deepseek/deepseek-chat"}},
                   "providers": {"deepseek": {"apiKey": "sk-ds"}}})
    started = await _start(api.client)
    api.cloud.token_answers.append((200, {"access_token": "mk_new", "account": ME}))

    body = await (await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})).json()

    assert body["status"] == "authorized"
    assert body["runtime_switched"] is False
    assert body["runtime"] is None
    assert api.applied == []
    assert config_loader.load_config().agents.defaults.provider == "deepseek"


async def test_cancel_forgets_the_flow(api) -> None:
    started = await _start(api.client)
    cancel = await api.client.post("/api/account/login/cancel", json={"flow_id": started["flow_id"]})
    assert cancel.status == 204
    poll = await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})
    assert poll.status == 404


async def test_logout_revokes_then_deletes(api) -> None:
    store.save_token("mk_old", account_base=DEFAULT_ACCOUNT_BASE, account=ME)
    response = await api.client.post("/api/account/logout")
    assert response.status == 200
    body = await response.json()
    assert body["signed_in"] is False and body["me"] is None
    revoke = [r for r in api.cloud.requests if r.url.path == "/api/device/revoke"]
    assert revoke[0].headers["authorization"] == "Bearer mk_old"
    assert store.load_token() is None


async def test_usage_and_redeem_pass_through(api) -> None:
    signed_out = await api.client.get("/api/account/usage")
    assert signed_out.status == 409
    assert (await signed_out.json())["error"]["code"] == "not_signed_in"

    store.save_token("mk_old", account_base=DEFAULT_ACCOUNT_BASE, account=ME)
    usage = await api.client.get("/api/account/usage?days=7")
    assert usage.status == 200
    assert (await usage.json())["asked_days"] == "7"

    redeemed = await api.client.post("/api/account/redeem", json={"code": "MIRA-AAAA-BBBB-CCCC-DDDD"})
    assert redeemed.status == 200
    assert (await redeemed.json())["credits_units"] == 1_000_000
    redeem_request = next(r for r in api.cloud.requests if r.url.path == "/api/me/redeem")
    assert json.loads(redeem_request.content) == {"code": "MIRA-AAAA-BBBB-CCCC-DDDD"}
    assert api.cloud.paths()[-1] == "/api/me"  # Me refreshed after redeeming

    api.cloud.redeem_answer = (400, {"error": {"code": "invalid_code", "message": "Invalid code"}})
    refused = await api.client.post("/api/account/redeem", json={"code": "nope"})
    assert refused.status == 400
    assert await refused.json() == {"error": {"code": "invalid_code", "message": "Invalid code"}}

    missing = await api.client.post("/api/account/redeem", json={})
    assert missing.status == 400


async def test_use_mira_ai(api) -> None:
    refused = await api.client.post("/api/account/use-mira-ai", json={})
    assert refused.status == 409
    assert (await refused.json())["error"]["code"] == "not_signed_in"

    store.save_token("mk_old", account_base=DEFAULT_ACCOUNT_BASE, account=ME)
    recommended = await api.client.post("/api/account/use-mira-ai", json={})
    assert recommended.status == 200
    assert (await recommended.json())["runtime"]["model"] == "mira_ai/deepseek-v3.2"

    chosen = await api.client.post("/api/account/use-mira-ai", json={"model": "Qwen/Qwen3-235B"})
    payload = await chosen.json()
    assert payload["runtime"]["provider"] == "mira_ai"
    assert payload["runtime"]["model"] == "mira_ai/Qwen/Qwen3-235B"

    bad = await api.client.post("/api/account/use-mira-ai", json={"model": 3})
    assert bad.status == 400


async def test_disabled_accounts_refuse_sign_in(api) -> None:
    _write_config({"account": {"enabled": False}})
    account = await (await api.client.get("/api/account")).json()
    assert account["enabled"] is False
    start = await api.client.post("/api/account/login/start", json={})
    assert start.status == 403
    assert (await start.json())["error"]["code"] == "account_disabled"
    assert api.cloud.requests == []


async def test_sign_in_on_the_desktop_placeholder_runtime_switches_to_mira_ai(api) -> None:
    # What a fresh desktop-bundle install runs until something is set up.
    _write_config({"agents": {"defaults": {"provider": "custom", "model": "custom/mira-ui-bundle-setup"}},
                   "providers": {"custom": {"apiBase": "http://127.0.0.1:9/v1"}}})
    started = await _start(api.client)
    api.cloud.token_answers.append((200, {"access_token": "mk_new", "account": ME}))

    body = await (await api.client.post("/api/account/login/poll", json={"flow_id": started["flow_id"]})).json()

    assert body["status"] == "authorized"
    assert body["runtime_switched"] is True
    assert body["runtime"]["runtime"]["provider"] == "mira_ai"
    assert body["runtime"]["runtime"]["model"] == "mira_ai/deepseek-v3.2"
    assert body["runtime"]["runtime"]["setup_required"] is False


async def test_runtime_switch_errors_use_the_account_error_shape(tmp_path) -> None:
    async def locked(body: dict) -> tuple[dict, int]:
        return {"error": "runtime is set by the host policy", "code": "locked_by_policy"}, 403

    app = web.Application()
    AccountHttpApi(apply_runtime=locked, transport=httpx.MockTransport(FakeCloud())).add_routes(app)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        store.save_token("mk_old", account_base=DEFAULT_ACCOUNT_BASE, account=ME)
        response = await client.post("/api/account/use-mira-ai", json={})
        assert response.status == 403
        assert await response.json() == {"error": {"code": "locked_by_policy",
                                                   "message": "runtime is set by the host policy"}}
    finally:
        await client.close()
