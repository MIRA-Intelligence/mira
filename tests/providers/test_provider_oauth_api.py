"""Exercise browser authorization against local callbacks and simulated providers."""

import asyncio
import base64
import json
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import aiohttp
import httpx
import oauth_cli_kit
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.providers import github_copilot_provider as github
from mira_engine.providers import oauth_api
from mira_engine.providers.oauth_api import ProviderOAuthApi

CODEX = "/api/providers/openai_codex/oauth"
GITHUB = "/api/providers/github_copilot/oauth"


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OAUTH_CLI_KIT_TOKEN_PATH", str(tmp_path / "test-token.json"))
    monkeypatch.setenv("HOME", str(tmp_path))
    app = web.Application()
    api = ProviderOAuthApi()
    api.add_routes(app)
    async with TestClient(TestServer(app)) as session:
        yield session
    assert not api.flows


def simulate(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler)))


async def post(client, path, **body):
    response = await client.post(path, json=body)
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    return await response.json()


async def result(client, base, flow_id):
    async with asyncio.timeout(5):
        while True:
            response = await post(client, base + "/poll", flow_id=flow_id)
            if response["status"] != "pending":
                return response
            await asyncio.sleep(.03)


@pytest.mark.parametrize("manual", [True, False])
async def test_codex_sign_in(client, monkeypatch, unused_tcp_port, manual):
    original = oauth_cli_kit.OPENAI_CODEX_PROVIDER
    redirect = f"http://127.0.0.1:{unused_tcp_port}/auth/callback"
    monkeypatch.setattr(oauth_cli_kit, "OPENAI_CODEX_PROVIDER", replace(original, redirect_uri=redirect))
    claims = {original.jwt_claim_path: {original.account_id_claim: "example-account"}}
    jwt = "header." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode() + ".signature"
    exchanges = []

    def exchange(request):
        assert str(request.url) == original.token_url
        form = parse_qs(request.content.decode())
        assert form["code"] == ["code+value"] and form["code_verifier"]
        assert form["redirect_uri"] == [redirect]
        exchanges.append(form)
        return httpx.Response(200, json={"access_token": jwt, "refresh_token": "private", "expires_in": 3600})

    simulate(monkeypatch, exchange)
    assert await (await client.get(CODEX)).json() == {"status": "signed_out"}
    started = await post(client, CODEX + "/start", manual=manual)
    assert started["manual"] == manual
    flow = started["flow_id"]
    params = parse_qs(urlsplit(started["url"]).query)
    assert params["code_challenge_method"] == ["S256"] and "code_verifier" not in params
    url = redirect + "?code=code%2Bvalue&state="
    state = params["state"][0]
    if manual:
        for invalid in ["code", url + "unrelated", url.replace("127.0.0.1", "example.com") + state]:
            assert await post(client, CODEX + "/callback", flow_id=flow, url=invalid) == {"status": "invalid_callback"}
        await post(client, CODEX + "/callback", flow_id=flow, url=url + state)
    else:
        async with aiohttp.ClientSession() as browser:
            assert (await browser.get(url + "unrelated")).status == 400
            assert (await browser.get(url + state)).status == 200
    assert await result(client, CODEX, flow) == {"status": "authenticated"}
    assert await (await client.get(CODEX)).json() == {"status": "authenticated"}
    assert oauth_cli_kit.get_token().access == jwt
    assert len(exchanges) == 1


async def test_github_authentication(client, monkeypatch):
    def respond(request):
        if str(request.url) == github.DEFAULT_GITHUB_DEVICE_CODE_URL:
            return httpx.Response(200, json={
                "device_code": "hidden-device", "user_code": "ABCD-EFGH",
                "verification_uri": "https://github.com/login/device", "interval": 1,
            })
        if str(request.url) == github.DEFAULT_GITHUB_ACCESS_TOKEN_URL:
            assert b"hidden-device" in request.content
            return httpx.Response(200, json={"access_token": "hidden-token"})
        assert str(request.url) == github.DEFAULT_GITHUB_USER_URL
        assert request.headers["Authorization"] == "Bearer hidden-token"
        return httpx.Response(200, json={"login": "example"})

    simulate(monkeypatch, respond)
    started = await post(client, GITHUB + "/start")
    assert started["user_code"] == "ABCD-EFGH" and "hidden" not in str(started)
    assert await result(client, GITHUB, started["flow_id"]) == {"status": "authenticated"}
    assert github.get_github_copilot_login_status().access == "hidden-token"
    assert await (await client.get(GITHUB)).json() == {"status": "authenticated"}


async def test_denial_cancel_restart_and_errors(client, monkeypatch):
    first = await post(client, CODEX + "/start", manual=True)
    second = await post(client, CODEX + "/start", manual=True)
    assert await post(client, CODEX + "/cancel", flow_id=first["flow_id"]) == {"status": "expired"}
    assert await post(client, CODEX + "/cancel", flow_id=second["flow_id"]) == {"status": "cancelled"}
    assert await result(client, CODEX, second["flow_id"]) == {"status": "expired"}
    third = await post(client, CODEX + "/start", manual=True)
    state = parse_qs(urlsplit(third["url"]).query)["state"][0]
    denied = oauth_cli_kit.OPENAI_CODEX_PROVIDER.redirect_uri + "?error=access_denied&state=" + state
    await post(client, CODEX + "/callback", flow_id=third["flow_id"], url=denied)
    assert await result(client, CODEX, third["flow_id"]) == {"status": "denied"}
    assert await (await client.get(CODEX)).json() == {"status": "signed_out"}
    simulate(monkeypatch, lambda req: httpx.Response(500, text="sensitive"))
    assert await post(client, GITHUB + "/start") == {"status": "failed"}


async def test_team_and_provider_boundaries(client, monkeypatch):
    for provider in ("mira_ai", "custom", "deepseek"):
        assert (await client.post(f"/api/providers/{provider}/oauth/start", json={})).status == 404
    monkeypatch.setattr(oauth_api.team_layer, "managed_provider", lambda *_: True)
    assert (await client.post(CODEX + "/start", json={})).status == 403
    assert (await client.get(GITHUB)).status == 403


async def test_copilot_reauthorization_drops_cached_session(monkeypatch):
    from unittest.mock import patch

    token = oauth_cli_kit.OAuthToken(access="first", refresh="", expires=9999999999999)
    monkeypatch.setattr(github, "_load_github_token", lambda: token)
    calls = []

    def exchange(request):
        calls.append(request.headers["Authorization"])
        data = {"token": f"session-{len(calls)}", "refresh_in": 1500}
        if len(calls) == 1:
            data["endpoints"] = {"api": "https://api.individual.githubcopilot.com"}
        return httpx.Response(200, json=data)

    simulate(monkeypatch, exchange)
    with patch("mira_engine.providers.openai_compat_provider.AsyncOpenAI"):
        provider = github.GitHubCopilotProvider()
    assert await provider._get_copilot_access_token() == "session-1"
    assert await provider._get_copilot_access_token() == "session-1"
    token.access = "second"
    assert await provider._get_copilot_access_token() == "session-2"
    assert calls == ["token first", "token second"]
    assert provider.api_base == github.DEFAULT_COPILOT_BASE_URL
