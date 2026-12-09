"""Account API calls with the device token, and the engine's view of the account.

``GET /api/me`` is cached for :data:`ME_TTL_S`. When the account service
cannot be reached, the last ``Me`` (from memory, else the copy kept next to the
token) is returned as stale, so the UI keeps showing the account offline. A 401
means the token was revoked (from the account site's device list, say): it is
deleted, so the engine reads as signed out.

Every Mira AI response carries the balance and plan at admission time
(``x-mira-balance-units``, ``x-mira-plan``); :func:`record_gateway_headers`
expires the cached ``Me`` so the next read shows the new balance, and drops the
cached model list when the plan changed (its ``allowed`` flags did too).
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from loguru import logger

from mira_engine.account import store
from mira_engine.account.device_flow import http_client

if TYPE_CHECKING:
    from mira_engine.config.schema import Config

ME_TTL_S = 60.0
MODEL_CACHE_PROVIDER = "mira_ai"
BALANCE_HEADER = "x-mira-balance-units"
PLAN_HEADER = "x-mira-plan"


class AccountApiError(Exception):
    """The account service answered with an error, or could not be reached (``status`` 0)."""

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code

    def body(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}


def _api_error(response: httpx.Response) -> AccountApiError:
    code, message = f"http_{response.status_code}", ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code") or code)
        message = str(error.get("message") or "")
    elif isinstance(error, str):
        code = error
    return AccountApiError(response.status_code, code, message)


class AccountClient:
    """``/api/me``, usage, redeem and revoke, authenticated with the device token."""

    def __init__(
        self,
        account_base: str,
        token: str,
        *,
        proxy: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._base = account_base.rstrip("/")
        self._token = token
        self._proxy = proxy
        self._transport = transport

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        try:
            async with http_client(self._proxy, self._transport) as client:
                response = await client.request(method, f"{self._base}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise AccountApiError(0, "unreachable", f"cannot reach the Mira account service: {exc}") from exc
        if response.status_code >= 400:
            raise _api_error(response)
        return response

    async def _json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = await self._request(method, path, **kwargs)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise AccountApiError(502, "invalid_response", "the Mira account service returned an invalid answer")
        return payload

    async def paratera_credential(self, model: str) -> dict[str, Any]:
        return await self._json("POST", "/api/device/paratera-credential", json={"model": model})

    async def me(self) -> dict[str, Any]:
        return await self._json("GET", "/api/me")

    async def usage(self, days: int = 30) -> dict[str, Any]:
        return await self._json("GET", "/api/me/usage", params={"days": days})

    async def redeem(self, code: str) -> dict[str, Any]:
        return await self._json("POST", "/api/me/redeem", json={"code": code})

    async def revoke(self, timeout: float | None = None) -> None:
        kwargs: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
        await self._request("POST", "/api/device/revoke", **kwargs)


def client_for(
    config: "Config", token: str, *, transport: httpx.AsyncBaseTransport | None = None,
) -> AccountClient:
    from mira_engine.providers.factory import resolve_provider_proxy

    return AccountClient(store.account_base(config), token, proxy=resolve_provider_proxy(config),
                         transport=transport)


# ── cached Me ─────────────────────────────────────────────────────────


@dataclass
class _MeCache:
    token_id: str
    me: dict[str, Any]
    fetched_at: float  # time.monotonic(); 0 expires it


_lock = threading.Lock()
_me_cache: _MeCache | None = None
_last_plan: str | None = None


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def remember_me(token: str, me: dict[str, Any]) -> None:
    """Cache a fresh ``Me`` and keep a copy next to the token for offline display."""
    global _me_cache, _last_plan
    with _lock:
        _me_cache = _MeCache(_token_id(token), me, time.monotonic())
        _last_plan = _plan_id(me)
    try:
        store.update_account(token, me)
    except Exception as exc:  # noqa: BLE001 - the cache in memory is enough
        logger.warning("Could not save the Mira account snapshot: {}", exc)


def forget_me() -> None:
    global _me_cache, _last_plan
    with _lock:
        _me_cache = None
        _last_plan = None


def invalidate_me() -> None:
    with _lock:
        if _me_cache is not None:
            _me_cache.fetched_at = 0.0


def cached_me(token: str) -> dict[str, Any] | None:
    with _lock:
        cache = _me_cache
    return cache.me if cache is not None and cache.token_id == _token_id(token) else None


def _plan_id(me: dict[str, Any] | None) -> str | None:
    plan = me.get("plan") if isinstance(me, dict) else None
    plan_id = plan.get("id") if isinstance(plan, dict) else None
    return str(plan_id) if plan_id else None


def clear_model_cache() -> None:
    from mira_engine.providers.model_fetch import clear_model_cache as clear

    try:
        clear(MODEL_CACHE_PROVIDER)
    except OSError as exc:
        logger.warning("Could not clear the Mira AI model cache: {}", exc)


def signed_out_locally() -> None:
    """Forget everything about the account: token, cached ``Me`` and model list."""
    store.delete_token()
    forget_me()
    clear_model_cache()


def record_gateway_headers(headers: Any) -> None:
    """Note the balance and plan a Mira AI response reported (see the module docstring)."""
    global _last_plan
    balance = headers.get(BALANCE_HEADER)
    plan = (headers.get(PLAN_HEADER) or "").strip() or None
    if balance is None and plan is None:
        return
    with _lock:
        plan_changed = plan is not None and _last_plan is not None and plan != _last_plan
        if plan is not None:
            _last_plan = plan
        if _me_cache is not None:
            _me_cache.fetched_at = 0.0
    if plan_changed:
        clear_model_cache()


async def get_me(
    config: "Config",
    token: store.AccountToken,
    *,
    refresh: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, Any] | None, bool, str | None]:
    """``(me, stale, error)``; raises :class:`AccountApiError` (401) when the token is dead."""
    with _lock:
        cache = _me_cache if _me_cache is not None and _me_cache.token_id == _token_id(token.access_token) else None
        fresh = cache is not None and cache.fetched_at and time.monotonic() - cache.fetched_at < ME_TTL_S
    if cache is not None and fresh and not refresh:
        return cache.me, False, None
    try:
        me = await client_for(config, token.access_token, transport=transport).me()
    except AccountApiError as exc:
        if exc.status == 401:
            raise
        fallback = cache.me if cache is not None else token.account
        return fallback, fallback is not None, exc.message
    remember_me(token.access_token, me)
    return me, False, None


async def account_state(
    config: "Config", *, refresh: bool = False, transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """The ``EngineAccount`` object of the contract (engine local API)."""
    state: dict[str, Any] = {
        "enabled": store.account_enabled(config),
        "signed_in": False,
        "account_base": store.account_base(config),
        "me": None,
        "stale": False,
        "error": None,
    }
    if not state["enabled"]:
        return state
    token = store.load_token()
    if token is None:
        return state
    try:
        me, stale, error = await get_me(config, token, refresh=refresh, transport=transport)
    except AccountApiError:
        logger.info("The Mira account token was rejected; signing out locally")
        signed_out_locally()
        state["error"] = "Your Mira account session has ended. Sign in again."
        return state
    state.update(signed_in=True, me=me, stale=stale, error=error)
    return state
