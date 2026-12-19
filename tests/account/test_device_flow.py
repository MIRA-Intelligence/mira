from __future__ import annotations

import json

import httpx
import pytest

from mira_engine.account import device_flow, store

BASE = "https://account.mira-intelligence.com"


def _transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def test_start_sends_device_info_and_parses_the_code() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={
            "device_code": "dev-123", "user_code": "ABCD-EFGH",
            "verification_uri": f"{BASE}/device",
            "verification_uri_complete": f"{BASE}/device?code=ABCD-EFGH",
            "interval": 5, "expires_in": 600,
        })

    code = await device_flow.start(BASE, transport=_transport(handler))

    assert str(seen[0].url) == f"{BASE}/api/device/code"
    body = json.loads(seen[0].content)
    assert body["client"] == "mira-engine"
    assert body["installation_id"] == store.installation_id()
    assert {"device_name", "hostname", "os", "engine_version"} <= set(body)
    assert code.device_code == "dev-123"
    assert code.user_code == "ABCD-EFGH"
    assert code.verification_uri_complete.endswith("?code=ABCD-EFGH")
    assert (code.interval, code.expires_in) == (5, 600)


async def test_start_reports_installation_storage_error(monkeypatch) -> None:
    def denied():
        raise PermissionError("read only")

    monkeypatch.setattr(store, "installation_id", denied)
    with pytest.raises(device_flow.DeviceFlowError, match="installation ID"):
        await device_flow.start(BASE)


async def test_start_reports_unreachable_and_refusals() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(device_flow.DeviceFlowError, match="cannot reach"):
        await device_flow.start(BASE, transport=_transport(down))
    with pytest.raises(device_flow.DeviceFlowError, match="HTTP 429"):
        await device_flow.start(BASE, transport=_transport(lambda r: httpx.Response(429, json={})))


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("authorization_pending", device_flow.PENDING),
        ("slow_down", device_flow.SLOW_DOWN),
        ("expired_token", device_flow.EXPIRED),
        ("access_denied", device_flow.DENIED),
        ("invalid_grant", device_flow.EXPIRED),
    ],
)
async def test_poll_maps_rfc8628_errors(error: str, status: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"device_code": "dev-123"}
        return httpx.Response(400, json={"error": error})

    result = await device_flow.poll(BASE, "dev-123", transport=_transport(handler))
    assert result.status == status
    assert result.access_token is None


async def test_poll_returns_the_token_and_account_once_authorized() -> None:
    me = {"user": {"id": "u1", "email": "a@b.com"}, "recommended_model": "deepseek-v3.2"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "mk_abc", "token_type": "bearer",
                                         "scope": "llm account:read", "account": me})

    result = await device_flow.poll(BASE, "dev-123", transport=_transport(handler))
    assert result.status == device_flow.AUTHORIZED
    assert result.access_token == "mk_abc"
    assert result.account == me


async def test_poll_rejects_unexpected_answers() -> None:
    with pytest.raises(device_flow.DeviceFlowError):
        await device_flow.poll(BASE, "d", transport=_transport(lambda r: httpx.Response(500, text="boom")))
    with pytest.raises(device_flow.DeviceFlowError):
        await device_flow.poll(BASE, "d", transport=_transport(lambda r: httpx.Response(400, json={"error": "?"})))
