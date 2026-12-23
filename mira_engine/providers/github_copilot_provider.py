"""GitHub Copilot OAuth-backed provider."""

from __future__ import annotations

import asyncio
import hashlib
import time
import webbrowser
from collections.abc import Callable
from typing import Any

import httpx
from oauth_cli_kit.models import OAuthToken
from oauth_cli_kit.storage import FileTokenStorage

from mira_engine.providers.openai_compat_provider import OpenAICompatProvider
from mira_engine.providers.oauth_state import ensure_oauth_state_dirs_for_runtime

DEFAULT_GITHUB_DEVICE_CODE_URL = "https://github.com/login/device/code"
DEFAULT_GITHUB_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
DEFAULT_GITHUB_USER_URL = "https://api.github.com/user"
DEFAULT_COPILOT_TOKEN_URL = "https://api.github.com/copilot_internal/v2/token"
DEFAULT_COPILOT_BASE_URL = "https://api.githubcopilot.com"
GITHUB_COPILOT_CLIENT_ID = "Iv1.b507a08c87ecfe98"
GITHUB_COPILOT_SCOPE = "read:user"
TOKEN_FILENAME = "github-copilot.json"
TOKEN_APP_NAME = "mira"
USER_AGENT = "GitHubCopilotChat/0.28.0"
EDITOR_VERSION = "vscode/1.115.0"
EDITOR_PLUGIN_VERSION = "copilot-chat/0.28.0"
COPILOT_INTEGRATION_ID = "vscode-chat"
_EXPIRY_SKEW_SECONDS = 60
_LONG_LIVED_TOKEN_SECONDS = 315360000

def _storage() -> FileTokenStorage:
    ensure_oauth_state_dirs_for_runtime()
    return FileTokenStorage(
        token_filename=TOKEN_FILENAME,
        app_name=TOKEN_APP_NAME,
        import_codex_cli=False,
    )


def _copilot_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Editor-Version": EDITOR_VERSION,
        "Editor-Plugin-Version": EDITOR_PLUGIN_VERSION,
        "Copilot-Integration-Id": COPILOT_INTEGRATION_ID,
    }


def _normalize_copilot_api_base(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    base = value.strip()
    if not base:
        return None
    if not base.startswith(("http://", "https://")):
        base = f"https://{base}"
    try:
        url = httpx.URL(base)
    except httpx.InvalidURL:
        return None
    host = url.host or ""
    if host != "githubcopilot.com" and not host.endswith(".githubcopilot.com"):
        return None
    if host.startswith(("telemetry.", "origin-tracker.")):
        return None
    netloc = host
    if url.port is not None:
        netloc = f"{netloc}:{url.port}"
    path = url.path.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    return f"{url.scheme}://{netloc}{path}".rstrip("/")


def _extract_copilot_api_base(payload: dict[str, Any]) -> str | None:
    endpoints = payload.get("endpoints")
    if not isinstance(endpoints, dict):
        return None

    for key in ("api", "chat", "proxy", "completions", "copilot_api"):
        base = _normalize_copilot_api_base(endpoints.get(key))
        if base:
            return base

    for value in endpoints.values():
        base = _normalize_copilot_api_base(value)
        if base:
            return base
    return None


def _normalize_copilot_model_name(model: str) -> str:
    return model.split("/")[-1]


def _load_github_token() -> OAuthToken | None:
    token = _storage().load()
    if not token or not token.access:
        return None
    return token


def get_github_copilot_login_status() -> OAuthToken | None:
    """Return the persisted GitHub OAuth token if available."""
    return _load_github_token()


def login_github_copilot(
    print_fn: Callable[[str], None] | None = None,
    prompt_fn: Callable[[str], str] | None = None,
) -> OAuthToken:
    """Run GitHub device flow and persist the GitHub OAuth token used for Copilot."""
    del prompt_fn
    printer = print_fn or print

    def show_device(url: str, code: str) -> None:
        printer(f"Open: {url}")
        printer(f"Code: {code}")
        try:
            webbrowser.open(url)
        except Exception:
            pass

    token = asyncio.run(authorize_github_copilot(show_device))
    _storage().save(token)
    return token


async def authorize_github_copilot(
    on_device: Callable[[str, str], None], proxy: str | None = None,
) -> OAuthToken:
    """Share the device flow between the CLI and the cancellable UI session."""
    timeout = httpx.Timeout(20.0, connect=20.0)

    async with httpx.AsyncClient(timeout=timeout, proxy=proxy, trust_env=not proxy) as client:
        response = await client.post(
            DEFAULT_GITHUB_DEVICE_CODE_URL,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            data={"client_id": GITHUB_COPILOT_CLIENT_ID, "scope": GITHUB_COPILOT_SCOPE},
        )
        response.raise_for_status()
        payload = response.json()

        device_code = str(payload["device_code"])
        user_code = str(payload["user_code"])
        verify_url = str(payload.get("verification_uri") or payload.get("verification_uri_complete") or "")
        verify_complete = str(payload.get("verification_uri_complete") or verify_url)
        interval = max(1, int(payload.get("interval") or 5))
        expires_in = int(payload.get("expires_in") or 900)

        on_device(verify_complete, user_code)

        deadline = time.monotonic() + expires_in
        current_interval = interval
        access_token = None
        token_expires_in = _LONG_LIVED_TOKEN_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(current_interval)
            if time.monotonic() >= deadline:
                raise TimeoutError("GitHub device code expired")
            poll = await client.post(
                DEFAULT_GITHUB_ACCESS_TOKEN_URL,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
                data={
                    "client_id": GITHUB_COPILOT_CLIENT_ID,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
            poll.raise_for_status()
            poll_payload = poll.json()

            access_token = poll_payload.get("access_token")
            if access_token:
                token_expires_in = int(poll_payload.get("expires_in") or _LONG_LIVED_TOKEN_SECONDS)
                break

            error = poll_payload.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                current_interval += 5
                continue
            if error == "expired_token":
                raise TimeoutError("GitHub device code expired. Please run login again.")
            if error == "access_denied":
                raise PermissionError("GitHub device flow was denied.")
            if error:
                desc = poll_payload.get("error_description") or error
                raise RuntimeError(str(desc))
        else:
            raise TimeoutError("GitHub device flow timed out.")

        user = await client.get(
            DEFAULT_GITHUB_USER_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,
            },
        )
        user.raise_for_status()
        user_payload = user.json()
        account_id = user_payload.get("login") or str(user_payload.get("id") or "") or None

    expires_ms = int((time.time() + token_expires_in) * 1000)
    return OAuthToken(
        access=str(access_token),
        refresh="",
        expires=expires_ms,
        account_id=str(account_id) if account_id else None,
    )


class GitHubCopilotProvider(OpenAICompatProvider):
    """Provider that exchanges a stored GitHub OAuth token for Copilot access tokens."""

    def __init__(
        self,
        default_model: str = "github-copilot/gpt-4.1",
        api_base: str | None = None,
        proxy: str | None = None,
    ):
        from mira_engine.providers.registry import find_by_name

        self._github_credential: bytes | None = None
        self._copilot_access_token: str | None = None
        self._copilot_expires_at: float = 0.0
        self._configured_api_base = _normalize_copilot_api_base(api_base)
        self._copilot_api_base = self._configured_api_base or DEFAULT_COPILOT_BASE_URL
        self.proxy = proxy or None
        self._openai_http_client = (
            httpx.AsyncClient(proxy=self.proxy, trust_env=True) if self.proxy else None
        )
        super().__init__(
            api_key="no-key",
            api_base=self._copilot_api_base,
            default_model=default_model,
            extra_headers={
                "Editor-Version": EDITOR_VERSION,
                "Editor-Plugin-Version": EDITOR_PLUGIN_VERSION,
                "Copilot-Integration-Id": COPILOT_INTEGRATION_ID,
                "OpenAI-Intent": "conversation-panel",
                "User-Agent": USER_AGENT,
            },
            spec=find_by_name("github_copilot"),
            http_client=self._openai_http_client,
        )

    def _set_copilot_api_base(self, api_base: str) -> None:
        if api_base == self._copilot_api_base:
            return
        self._copilot_api_base = api_base
        self.api_base = api_base
        self._effective_base = api_base
        try:
            self._client.base_url = api_base
        except Exception:
            pass

    def _build_kwargs(self, *args, **kwargs) -> dict[str, Any]:
        request = super()._build_kwargs(*args, **kwargs)
        model = request.get("model")
        if isinstance(model, str):
            request["model"] = _normalize_copilot_model_name(model)
        return request

    async def _get_copilot_access_token(self) -> str:
        github_token = _load_github_token()
        if not github_token or not github_token.access:
            raise RuntimeError("Sign in to GitHub Copilot under Providers or run mira onboard.")

        # A browser sign-in can change accounts without restarting this provider.
        credential = hashlib.sha256(github_token.access.encode()).digest()
        if (self._github_credential == credential and self._copilot_access_token
                and time.time() < self._copilot_expires_at - _EXPIRY_SKEW_SECONDS):
            return self._copilot_access_token

        timeout = httpx.Timeout(20.0, connect=20.0)
        client_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "follow_redirects": True,
            "trust_env": True,
        }
        if self.proxy:
            client_kwargs["proxy"] = self.proxy
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.get(
                DEFAULT_COPILOT_TOKEN_URL,
                headers=_copilot_headers(github_token.access),
            )
            response.raise_for_status()
            payload = response.json()

        if not self._configured_api_base:
            self._set_copilot_api_base(_extract_copilot_api_base(payload) or DEFAULT_COPILOT_BASE_URL)

        token = payload.get("token")
        if not token:
            raise RuntimeError("GitHub Copilot token exchange returned no token.")

        expires_at = payload.get("expires_at")
        if isinstance(expires_at, (int, float)):
            self._copilot_expires_at = float(expires_at)
        else:
            refresh_in = payload.get("refresh_in") or 1500
            self._copilot_expires_at = time.time() + int(refresh_in)
        self._github_credential = credential
        self._copilot_access_token = str(token)
        return self._copilot_access_token

    async def _refresh_client_api_key(self) -> str:
        token = await self._get_copilot_access_token()
        self.api_key = token
        self._client.api_key = token
        return token

    async def chat(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, object] | None = None,
    ):
        await self._refresh_client_api_key()
        return await super().chat(
            messages=messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            tool_choice=tool_choice,
        )

    async def chat_stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, object] | None = None,
        on_content_delta: Callable[[str], None] | None = None,
    ):
        await self._refresh_client_api_key()
        return await super().chat_stream(
            messages=messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            tool_choice=tool_choice,
            on_content_delta=on_content_delta,
        )
