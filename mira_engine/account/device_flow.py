"""Device authorization flow (RFC 8628) against the Mira account service.

The engine asks for a device code, the user approves its user code in a
browser, and the engine polls until the service hands out the device token
(exactly once). The desktop UI drives the flow through ``/api/account/login/*``
(account/api.py), the CLI through :func:`login`.
"""

from __future__ import annotations

import asyncio
import platform
import socket
import sys
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

PENDING = "pending"
SLOW_DOWN = "slow_down"
EXPIRED = "expired"
DENIED = "denied"
AUTHORIZED = "authorized"

_POLL_ERRORS = {
    "authorization_pending": PENDING,
    "slow_down": SLOW_DOWN,
    "expired_token": EXPIRED,
    "access_denied": DENIED,
    # Unknown or already consumed: this flow cannot succeed any more.
    "invalid_grant": EXPIRED,
}
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)


class DeviceFlowError(RuntimeError):
    """The account service could not be reached or answered unexpectedly."""


@dataclass(frozen=True)
class DeviceCode:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    interval: int
    expires_in: int


@dataclass(frozen=True)
class PollResult:
    status: str
    access_token: str | None = None
    account: dict[str, Any] | None = None


def device_info() -> dict[str, str]:
    """How this engine introduces itself on the approval page and the devices list."""
    from mira_engine import __version__

    hostname = platform.node() or socket.gethostname() or "unknown"
    return {
        "client": "mira-engine",
        "device_name": hostname,
        "hostname": hostname,
        "os": sys.platform,
        "engine_version": __version__,
    }


def http_client(
    proxy: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """An httpx client for the account service, through the provider proxy if one is set."""
    kwargs: dict[str, Any] = {"timeout": _TIMEOUT, "follow_redirects": False, "trust_env": True}
    if transport is not None:
        kwargs["transport"] = transport
    elif proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


async def start(
    account_base: str, *, proxy: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
) -> DeviceCode:
    """Ask the account service for a device code and the user code to approve."""
    try:
        async with http_client(proxy, transport) as client:
            response = await client.post(f"{account_base}/api/device/code", json=device_info())
    except httpx.HTTPError as exc:
        raise DeviceFlowError(f"cannot reach the Mira account service: {exc}") from exc
    payload = _json(response)
    if response.status_code != 200 or not payload.get("device_code") or not payload.get("user_code"):
        raise DeviceFlowError(f"the Mira account service refused to start sign-in (HTTP {response.status_code})")
    verification_uri = str(payload.get("verification_uri") or f"{account_base}/device")
    return DeviceCode(
        device_code=str(payload["device_code"]),
        user_code=str(payload["user_code"]),
        verification_uri=verification_uri,
        verification_uri_complete=str(payload.get("verification_uri_complete") or verification_uri),
        interval=max(1, int(payload.get("interval") or 5)),
        expires_in=max(1, int(payload.get("expires_in") or 600)),
    )


async def poll(
    account_base: str,
    device_code: str,
    *,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> PollResult:
    """Ask once whether the user approved the device."""
    try:
        async with http_client(proxy, transport) as client:
            response = await client.post(f"{account_base}/api/device/token", json={"device_code": device_code})
    except httpx.HTTPError as exc:
        raise DeviceFlowError(f"cannot reach the Mira account service: {exc}") from exc
    payload = _json(response)
    if response.status_code == 200:
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise DeviceFlowError("the Mira account service returned no token")
        account = payload.get("account")
        return PollResult(AUTHORIZED, access_token=token, account=account if isinstance(account, dict) else None)
    error = payload.get("error")
    if response.status_code == 400 and isinstance(error, str) and error in _POLL_ERRORS:
        return PollResult(_POLL_ERRORS[error])
    raise DeviceFlowError(f"unexpected answer from the Mira account service (HTTP {response.status_code})")


def login(
    account_base: str,
    *,
    proxy: str | None = None,
    print_fn: Callable[[str], None] = print,
    open_browser: bool = True,
) -> PollResult:
    """Run the whole flow in a terminal: show the code, open the browser, poll until done."""
    return asyncio.run(_login(account_base, proxy=proxy, print_fn=print_fn, open_browser=open_browser))


async def _login(
    account_base: str, *, proxy: str | None, print_fn: Callable[[str], None], open_browser: bool,
) -> PollResult:
    code = await start(account_base, proxy=proxy)
    print_fn(f"Open: {code.verification_uri}")
    print_fn(f"Code: {code.user_code}")
    if open_browser:
        try:
            webbrowser.open(code.verification_uri_complete)
        except Exception:
            pass
    interval = code.interval
    deadline = time.monotonic() + code.expires_in
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        result = await poll(account_base, code.device_code, proxy=proxy)
        if result.status == SLOW_DOWN:
            interval += 5
        elif result.status != PENDING:
            return result
    return PollResult(EXPIRED)
