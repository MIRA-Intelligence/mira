"""aiohttp routes for Mira Account in the desktop UI (``/api/account``).

The shapes are those of the interface contract (mira-account
``docs/contract.md``, section 5). Sign-in runs the device flow on the engine:
``login/start`` keeps the device code in memory under a ``flow_id`` and only
hands the user code and the approval URL to the UI, which opens the URL in the
browser and calls ``login/poll`` until it reports an outcome. The token itself
never leaves the engine.

Signing in on an engine that still needs setup switches the runtime to Mira AI
with the account's recommended model, through the same path as a settings save
(``apply_runtime``), so host policy and team locks apply.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from aiohttp import web
from loguru import logger

from mira_engine.account import client as account_client
from mira_engine.account import device_flow, store
from mira_engine.config import loader as config_loader
from mira_engine.config.schema import Config

AuditFn = Callable[[str, dict[str, Any]], None]
# Applies a ``POST /api/config`` body; returns (``GET /api/config`` payload or error body, HTTP status).
ApplyRuntimeFn = Callable[[dict[str, Any]], Awaitable[tuple[dict[str, Any], int]]]

PROVIDER = "mira_ai"
_MAX_FLOWS = 8
_REVOKE_TIMEOUT_S = 5.0
_PREFETCH_TIMEOUT_S = 10.0


def _error(code: str, message: str, status: int) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status)


def _error_body(payload: dict[str, Any]) -> dict[str, Any]:
    """A settings-save error (``{"error": str, "code"?: str}``) in this API's error shape."""
    error = payload.get("error")
    if isinstance(error, dict):
        return payload
    return {"error": {"code": str(payload.get("code") or "runtime_update_failed"),
                      "message": str(error or "the runtime could not be switched to Mira AI")}}


def config_model(model_id: str) -> str:
    """The config.json form of a gateway model id: always ``mira_ai/<id>``."""
    model_id = model_id.strip()
    return model_id if model_id.startswith(f"{PROVIDER}/") else f"{PROVIDER}/{model_id}"


@dataclass
class _Flow:
    device_code: str
    account_base: str
    interval: int
    expires_at: float  # time.monotonic()
    next_poll_at: float = 0.0


class AccountHttpApi:
    def __init__(
        self,
        *,
        apply_runtime: ApplyRuntimeFn | None = None,
        audit: AuditFn | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._apply_runtime = apply_runtime
        self._audit = audit or (lambda action, details: None)
        self._transport = transport  # tests swap the network for an httpx.MockTransport
        self._flows: dict[str, _Flow] = {}

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/api/account", self.get_account)
        app.router.add_post("/api/account/login/start", self.login_start)
        app.router.add_post("/api/account/login/poll", self.login_poll)
        app.router.add_post("/api/account/login/cancel", self.login_cancel)
        app.router.add_post("/api/account/logout", self.logout)
        app.router.add_get("/api/account/usage", self.usage)
        app.router.add_post("/api/account/redeem", self.redeem)
        app.router.add_post("/api/account/use-mira-ai", self.use_mira_ai)

    @staticmethod
    def _config() -> Config:
        return config_loader.load_config(config_loader.get_config_path().expanduser().resolve())

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        if not request.can_read_body:
            return {}
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError, ValueError):
            raise web.HTTPBadRequest(
                text=json.dumps({"error": {"code": "invalid_request", "message": "invalid JSON"}}),
                content_type="application/json",
            )
        if body is None:
            return {}
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(
                text=json.dumps({"error": {"code": "invalid_request", "message": "JSON body must be an object"}}),
                content_type="application/json",
            )
        return body

    @staticmethod
    def _disabled(config: Config) -> web.Response | None:
        reason = store.disabled_reason(config)
        return _error("account_disabled", reason, 403) if reason else None

    def _proxy(self, config: Config) -> str | None:
        from mira_engine.providers.factory import resolve_provider_proxy

        return resolve_provider_proxy(config)

    # ── account ──────────────────────────────────────────────────────

    async def get_account(self, request: web.Request) -> web.Response:
        refresh = request.query.get("refresh", "").lower() in {"1", "true", "yes"}
        state = await account_client.account_state(self._config(), refresh=refresh, transport=self._transport)
        return web.json_response(state)

    # ── sign-in ──────────────────────────────────────────────────────

    def _prune_flows(self) -> None:
        now = time.monotonic()
        for flow_id in [key for key, flow in self._flows.items() if flow.expires_at <= now]:
            del self._flows[flow_id]
        while len(self._flows) >= _MAX_FLOWS:
            del self._flows[next(iter(self._flows))]

    async def login_start(self, request: web.Request) -> web.Response:
        await self._json(request)
        config = self._config()
        if (refused := self._disabled(config)) is not None:
            return refused
        base = store.account_base(config)
        try:
            code = await device_flow.start(base, proxy=self._proxy(config), transport=self._transport)
        except device_flow.DeviceFlowError as exc:
            return _error("unreachable", str(exc), 502)
        self._prune_flows()
        flow_id = secrets.token_urlsafe(16)
        self._flows[flow_id] = _Flow(
            device_code=code.device_code,
            account_base=base,
            interval=code.interval,
            expires_at=time.monotonic() + code.expires_in,
        )
        self._audit("api_account_login_started", {"account_base": base})
        return web.json_response({
            "flow_id": flow_id,
            "user_code": code.user_code,
            "verification_uri": code.verification_uri,
            "verification_uri_complete": code.verification_uri_complete,
            "interval": code.interval,
            "expires_in": code.expires_in,
        })

    @staticmethod
    def _poll_response(status: str, **extra: Any) -> web.Response:
        return web.json_response({"status": status, "account": None, "runtime_switched": False,
                                  "runtime": None, **extra})

    async def login_poll(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        flow_id = body.get("flow_id")
        flow = self._flows.get(flow_id) if isinstance(flow_id, str) else None
        if flow is None:
            return _error("unknown_flow", "no sign-in is in progress with this flow_id", 404)
        now = time.monotonic()
        if now >= flow.expires_at:
            self._flows.pop(flow_id, None)
            return self._poll_response(device_flow.EXPIRED)
        if now < flow.next_poll_at:
            # The UI polls faster than the service allows: answer for it.
            return self._poll_response(device_flow.PENDING)
        config = self._config()
        if (refused := self._disabled(config)) is not None:
            self._flows.pop(flow_id, None)
            return refused
        # Set before asking, so a concurrent poll does not consume the token twice.
        flow.next_poll_at = now + flow.interval
        try:
            result = await device_flow.poll(flow.account_base, flow.device_code, proxy=self._proxy(config),
                                            transport=self._transport)
        except device_flow.DeviceFlowError as exc:
            return _error("unreachable", str(exc), 502)
        if result.status == device_flow.SLOW_DOWN:
            flow.interval += 5
            flow.next_poll_at = time.monotonic() + flow.interval
        if result.status in {device_flow.PENDING, device_flow.SLOW_DOWN}:
            return self._poll_response(result.status)
        self._flows.pop(flow_id, None)
        if result.status != device_flow.AUTHORIZED or not result.access_token:
            self._audit("api_account_login_failed", {"status": result.status})
            return self._poll_response(result.status)

        store.save_token(result.access_token, account_base=flow.account_base, account=result.account)
        account_client.forget_me()
        if result.account:
            account_client.remember_me(result.access_token, result.account)
        account_client.clear_model_cache()
        self._audit("api_account_signed_in", {"account_base": flow.account_base})
        await self._prefetch_models(config)

        runtime_switched, runtime = False, None
        if _setup_required(self._config()):
            model = self._recommended_model(result.account)
            if model:
                payload, status = await self._switch_runtime(model)
                if status == 200:
                    runtime_switched, runtime = True, payload
                else:
                    logger.warning("Signed in to Mira but could not switch the runtime to Mira AI: {}", payload)
        state = await account_client.account_state(self._config(), transport=self._transport)
        return self._poll_response(device_flow.AUTHORIZED, account=state, runtime_switched=runtime_switched,
                                   runtime=runtime)

    async def login_cancel(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        flow_id = body.get("flow_id")
        if isinstance(flow_id, str):
            self._flows.pop(flow_id, None)
        return web.Response(status=204)

    async def logout(self, request: web.Request) -> web.Response:
        await self._json(request)
        config = self._config()
        token = store.load_token()
        if token is not None:
            try:
                await account_client.client_for(config, token.access_token, transport=self._transport).revoke(
                    timeout=_REVOKE_TIMEOUT_S)
            except account_client.AccountApiError as exc:
                logger.info("Mira account token not revoked remotely ({}); deleting it locally", exc.code)
        account_client.signed_out_locally()
        self._audit("api_account_signed_out", {})
        return web.json_response(await account_client.account_state(config, transport=self._transport))

    # ── account API pass-through ─────────────────────────────────────

    def _signed_in(self, config: Config) -> tuple[store.AccountToken | None, web.Response | None]:
        if (refused := self._disabled(config)) is not None:
            return None, refused
        token = store.load_token()
        if token is None:
            return None, _error("not_signed_in", "sign in to your Mira account first", 409)
        return token, None

    async def usage(self, request: web.Request) -> web.Response:
        config = self._config()
        token, refused = self._signed_in(config)
        if refused is not None:
            return refused
        try:
            days = min(max(int(request.query.get("days", "30")), 1), 366)
        except ValueError:
            return _error("invalid_request", "days must be a number", 400)
        try:
            payload = await account_client.client_for(config, token.access_token, transport=self._transport).usage(days)
        except account_client.AccountApiError as exc:
            return self._cloud_error(exc)
        return web.json_response(payload)

    async def redeem(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            return _error("invalid_request", "code is required", 400)
        config = self._config()
        token, refused = self._signed_in(config)
        if refused is not None:
            return refused
        try:
            payload = await account_client.client_for(config, token.access_token, transport=self._transport).redeem(
                code.strip())
        except account_client.AccountApiError as exc:
            self._audit("api_account_redeem_failed", {"code": exc.code})
            return self._cloud_error(exc)
        self._audit("api_account_redeemed", {"kind": payload.get("kind")})
        account_client.clear_model_cache()
        try:
            await account_client.get_me(config, token, refresh=True, transport=self._transport)
        except account_client.AccountApiError:
            account_client.invalidate_me()
        # Plan time can unlock models: list them now, not on the next miss.
        await self._prefetch_models(config)
        return web.json_response(payload)

    def _cloud_error(self, exc: account_client.AccountApiError) -> web.Response:
        if exc.status == 401:
            account_client.signed_out_locally()
        if exc.status == 0:
            return _error(exc.code, exc.message, 502)
        return web.json_response(exc.body(), status=exc.status)

    # ── runtime ──────────────────────────────────────────────────────

    async def use_mira_ai(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        requested = body.get("model")
        if requested is not None and (not isinstance(requested, str) or not requested.strip()):
            return _error("invalid_request", "model must be a non-empty string", 400)
        config = self._config()
        token, refused = self._signed_in(config)
        if refused is not None:
            return refused
        model = requested.strip() if isinstance(requested, str) else None
        if model is None:
            me = account_client.cached_me(token.access_token) or token.account
            model = self._recommended_model(me)
        if not model:
            return _error("no_model", "the Mira account has no recommended model; pass one", 409)
        payload, status = await self._switch_runtime(model)
        if status != 200:
            return web.json_response(_error_body(payload), status=status)
        self._audit("api_account_use_mira_ai", {"model": config_model(model)})
        return web.json_response(payload)

    async def _switch_runtime(self, model: str) -> tuple[dict[str, Any], int]:
        if self._apply_runtime is None:
            return {"error": "runtime updates are not available on this engine",
                    "code": "runtime_unavailable"}, 503
        target = config_model(model)
        existing = list(self._config().providers.mira_ai.models)
        update: dict[str, Any] = {"runtime": {"provider": PROVIDER, "model": target}}
        if target not in existing:
            update["providers"] = {PROVIDER: {"models": [*existing, target]}}
        return await self._apply_runtime(update)

    @staticmethod
    def _recommended_model(me: dict[str, Any] | None) -> str | None:
        """The account's recommended model, else the first allowed one the gateway lists."""
        recommended = me.get("recommended_model") if isinstance(me, dict) else None
        if isinstance(recommended, str) and recommended.strip():
            return recommended.strip()
        from mira_engine.providers.model_fetch import read_model_cache

        cache = read_model_cache(PROVIDER)
        if cache is None:
            return None
        allowed = [m for m in cache.models if m.metadata.get("allowed") is not False]
        preferred = [m for m in allowed if m.metadata.get("recommended")] or allowed
        return preferred[0].id if preferred else None

    async def _prefetch_models(self, config: Config) -> None:
        """Fill the model cache (with each model's family) after sign-in or a redeem; best effort."""
        from mira_engine.providers.model_fetch import fetch_models_to_cache

        try:
            await asyncio.wait_for(fetch_models_to_cache(config, PROVIDER), _PREFETCH_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - the provider fetches again on demand
            logger.info("Could not fetch the Mira AI model list after sign-in: {}", exc)


def _setup_required(config: Config) -> bool:
    from mira_engine.config.ui_runtime import runtime_setup_required

    return runtime_setup_required(config)
