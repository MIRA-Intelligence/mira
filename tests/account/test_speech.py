from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from aiohttp import web

from mira_engine.account import speech
from mira_engine.account.speech import SpeechHttpApi
from mira_engine.config.schema import Config
from mira_engine.security import outbound
from mira_engine.security.host_policy import HostPolicy


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(speech.loader, "load_config", lambda: Config())
    monkeypatch.setattr(speech.store, "disabled_reason", lambda c: None)
    monkeypatch.setattr(
        speech.store, "load_token", lambda: SimpleNamespace(access_token="device-secret")
    )
    monkeypatch.setattr(speech, "load_host_policy", lambda: HostPolicy())
    return SpeechHttpApi(lambda s: Path("/project") if s == "project" else None)


def req(scope="chat", session="test", **extra):
    return SimpleNamespace(query={"scope": scope, "session_id": session, **extra})


def test_valid_context_does_not_require_mira_chat_model(api):
    config, token, base = api.context(req())
    assert token.access_token == "device-secret"
    assert base == "https://api.mira-intelligence.com/v1"


def test_signed_out_refused(api, monkeypatch):
    monkeypatch.setattr(speech.store, "load_token", lambda: None)
    with pytest.raises(web.HTTPUnauthorized):
        api.context(req())


@pytest.mark.parametrize("scope,session", [("chat", "test"), ("project", "project")])
def test_private_dictation_preserves_session_privacy(api, scope, session):
    project = api.resolve_project(session)
    outbound.mark_private(session_key=f"ui:{session}", project_dir=project)
    _, token, _ = api.context(req(scope, session, private="true"))
    assert token.access_token == "device-secret"
    assert outbound.is_marked(session_key=f"ui:{session}", project_dir=project)


def test_private_dictation_still_requires_account_and_network_access(api, monkeypatch):
    outbound.mark_private(session_key="ui:test")
    monkeypatch.setattr(speech, "load_host_policy", lambda: HostPolicy(network_disabled=True))
    with pytest.raises(web.HTTPForbidden, match="Forbidden"):
        api.context(req(private="true"))
    monkeypatch.setattr(speech, "load_host_policy", lambda: HostPolicy())
    monkeypatch.setattr(speech.store, "load_token", lambda: None)
    with pytest.raises(web.HTTPUnauthorized):
        api.context(req(private="true"))


def test_network_denial_and_unknown_project_fail_closed(api, monkeypatch):
    with pytest.raises(web.HTTPForbidden):
        api.context(req("project", "missing"))
    monkeypatch.setattr(speech, "load_host_policy", lambda: HostPolicy(network_disabled=True))
    with pytest.raises(web.HTTPForbidden):
        api.context(req())


@pytest.mark.asyncio
async def test_capabilities_disabled_does_not_contact_cloud(api, monkeypatch):
    monkeypatch.setattr(speech.store, "load_token", lambda: None)
    response = await api.capabilities(req())
    assert b"not_signed_in" in response.body


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_capabilities_use_direct_account_client_with_model_proxy(api, monkeypatch, private):
    if private:
        outbound.mark_private(session_key="ui:test")
    config = Config()
    config.providers.proxy = "socks5://127.0.0.1:1"
    monkeypatch.setattr(speech.loader, "load_config", lambda: config)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:2")
    actual_client = speech.http_client

    def respond(request):
        assert str(request.url) == "https://api.mira-intelligence.com/v1/speech/capabilities"
        assert request.headers["Authorization"] == "Bearer device-secret"
        return httpx.Response(200, json={"available": True})

    monkeypatch.setattr(
        speech, "http_client", lambda: actual_client(transport=httpx.MockTransport(respond))
    )
    response = await api.capabilities(req())
    assert response.status == 200
    assert b'"available": true' in response.body


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_stream_ignores_model_and_environment_proxies(api, monkeypatch, private):
    if private:
        outbound.mark_private(session_key="ui:test")
    config = Config()
    config.providers.proxy = "socks5://127.0.0.1:1"
    monkeypatch.setattr(speech.loader, "load_config", lambda: config)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:2")
    calls = []

    class DirectSession:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def ws_connect(self, url, **kwargs):
            assert "proxy" not in kwargs
            calls.append(url)
            raise speech.aiohttp.ClientConnectionError("test transport unavailable")

    monkeypatch.setattr(speech.aiohttp, "ClientSession", DirectSession)
    with pytest.raises(web.HTTPServiceUnavailable, match="Service Unavailable"):
        await api.stream(req())
    assert calls == ["wss://api.mira-intelligence.com/v1/speech/stream"]
