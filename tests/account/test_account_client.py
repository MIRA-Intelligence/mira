from __future__ import annotations

import httpx

from mira_engine.account import client as account_client
from mira_engine.account import store
from mira_engine.config.schema import DEFAULT_ACCOUNT_BASE, Config
from mira_engine.providers.model_fetch import (
    ModelCache,
    ModelInfo,
    read_model_cache,
    write_model_cache,
)

ME = {
    "user": {"id": "u1", "email": "a@b.com", "display_name": "Ada", "avatar_url": None},
    "plan": {"id": "free", "name": "Free", "period_end": None},
    "balance": {"units": 50_000_000, "debt_units": 0},
    "recommended_model": "deepseek-v3.2",
}


class _Account:
    """A fake account service counting ``/api/me`` calls."""

    def __init__(self, status: int = 200, me: dict | None = None):
        self.status = status
        self.me = me or ME
        self.calls: list[httpx.Request] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.down:
            raise httpx.ConnectError("offline", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": "unauthorized", "message": "no"}})
        return httpx.Response(200, json=self.me)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request {request.url}")


async def test_signed_out_state_makes_no_network_call() -> None:
    state = await account_client.account_state(Config(), transport=httpx.MockTransport(_never))
    assert state == {"enabled": True, "signed_in": False, "account_base": DEFAULT_ACCOUNT_BASE,
                     "me": None, "stale": False, "error": None}


async def test_disabled_accounts_report_disabled_without_reading_the_token() -> None:
    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE)
    config = Config.model_validate({"account": {"enabled": False}})
    state = await account_client.account_state(config, transport=httpx.MockTransport(_never))
    assert state["enabled"] is False
    assert state["signed_in"] is False


async def test_me_is_cached_for_a_minute_and_refresh_bypasses_it() -> None:
    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE)
    account = _Account()

    first = await account_client.account_state(Config(), transport=account.transport)
    second = await account_client.account_state(Config(), transport=account.transport)
    assert first["signed_in"] is True and first["me"] == ME and first["stale"] is False
    assert second["me"] == ME
    assert len(account.calls) == 1
    assert account.calls[0].headers["authorization"] == "Bearer mk_one"
    assert str(account.calls[0].url) == f"{DEFAULT_ACCOUNT_BASE}/api/me"

    await account_client.account_state(Config(), refresh=True, transport=account.transport)
    assert len(account.calls) == 2
    # The last Me is kept next to the token for offline display.
    assert store.load_token().account == ME


async def test_unreachable_cloud_serves_the_last_me_as_stale() -> None:
    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE, account=ME)
    account = _Account()
    account.down = True

    state = await account_client.account_state(Config(), transport=account.transport)
    assert state["signed_in"] is True
    assert state["me"] == ME
    assert state["stale"] is True
    assert "cannot reach" in state["error"]


async def test_revoked_token_signs_out_locally() -> None:
    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE, account=ME)
    state = await account_client.account_state(Config(), transport=_Account(status=401).transport)
    assert state["signed_in"] is False
    assert state["error"]
    assert store.load_token() is None


async def test_gateway_headers_expire_me_and_a_plan_change_drops_the_model_list() -> None:
    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE)
    account = _Account()
    await account_client.account_state(Config(), transport=account.transport)
    write_model_cache(ModelCache(provider="mira_ai", fetched_at="2026-12-03T00:00:00Z",
                                 models=[ModelInfo(id="m", config_model="mira_ai/m")]))

    account_client.record_gateway_headers(httpx.Headers({"x-mira-balance-units": "123", "x-mira-plan": "free"}))
    assert read_model_cache("mira_ai") is not None  # same plan: the list still holds
    await account_client.account_state(Config(), transport=account.transport)
    assert len(account.calls) == 2  # the balance moved: Me was fetched again

    account_client.record_gateway_headers(httpx.Headers({"x-mira-plan": "pro"}))
    assert read_model_cache("mira_ai") is None

    account_client.record_gateway_headers(httpx.Headers({"content-type": "application/json"}))
    await account_client.account_state(Config(), transport=account.transport)
    assert len(account.calls) == 3


async def test_client_errors_carry_the_cloud_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/me/redeem"
        return httpx.Response(409, json={"error": {"code": "already_redeemed", "message": "used"}})

    client = account_client.AccountClient(DEFAULT_ACCOUNT_BASE, "mk_one", transport=httpx.MockTransport(handler))
    try:
        await client.redeem("MIRA-1")
    except account_client.AccountApiError as exc:
        assert (exc.status, exc.code, exc.message) == (409, "already_redeemed", "used")
        assert exc.body() == {"error": {"code": "already_redeemed", "message": "used"}}
    else:  # pragma: no cover
        raise AssertionError("redeem should fail")
