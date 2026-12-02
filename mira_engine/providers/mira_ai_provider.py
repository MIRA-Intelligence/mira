"""Mira AI: Mira's own OpenAI-compatible gateway, used with a Mira Account sign-in.

The device token is read from the account store (account/store.py) before
every request, so signing in or out takes effect without a restart. Signed out,
a request fails at once with a 401 that is not retried and no network call.

Config holds models as ``mira_ai/<gateway id>``; only that prefix is stripped,
since gateway ids may contain ``/`` themselves (``Qwen/Qwen3-…``). The gateway
reports each model's ``family`` (``deepseek``, ``dashscope``, …): requests are
built with that provider's spec, so its quirks (DeepSeek thinking and
``reasoning_content`` backfill, DashScope ``enable_thinking``, per-provider
model overrides) apply as they would against the provider directly.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import httpx
from loguru import logger
from openai import DefaultAsyncHttpxClient

from mira_engine.account import client as account_client
from mira_engine.account import store
from mira_engine.config.schema import DEFAULT_GATEWAY_BASE
from mira_engine.providers import model_fetch
from mira_engine.providers.base import LLMResponse
from mira_engine.providers.openai_compat_provider import OpenAICompatProvider
from mira_engine.providers.registry import ProviderSpec, find_by_name

PROVIDER = "mira_ai"
MODEL_PREFIX = f"{PROVIDER}/"
NOT_SIGNED_IN_CODE = "mira_not_signed_in"
ACCOUNT_DISABLED_CODE = "mira_account_disabled"
NOT_SIGNED_IN_MESSAGE = (
    "Mira AI is not signed in. Sign in to your Mira account (Settings > Providers > Mira AI, "
    "or `mira account login`) and try again."
)
# A model the cached list does not know triggers at most one list fetch per this long.
_FAMILY_REFETCH_S = 300.0


def wire_model(model: str) -> str:
    """The gateway's id for a configured model: only a leading ``mira_ai/`` goes."""
    return model[len(MODEL_PREFIX):] if model.startswith(MODEL_PREFIX) else model


async def _record_gateway_headers(response: httpx.Response) -> None:
    account_client.record_gateway_headers(response.headers)
    if response.status_code == 401:
        # Revoked: the next account read asks the account service, which signs out.
        account_client.invalidate_me()


class MiraAIProvider(OpenAICompatProvider):
    """OpenAI-compatible calls to the Mira AI gateway with the account's device token."""

    def __init__(
        self,
        default_model: str = "mira_ai/deepseek-v3.2",
        api_base: str | None = None,
        proxy: str | None = None,
        disabled_reason: str | None = None,
    ):
        self.proxy = proxy or None
        self._disabled_reason = disabled_reason
        self._token: str | None = None
        self._families: dict[str, str | None] = {}
        self._families_source: tuple[int, int] | None = None  # model cache (mtime_ns, size)
        self._family_fetched_at = 0.0
        self._family_specs: dict[str, ProviderSpec] = {}
        client_kwargs: dict[str, Any] = {"event_hooks": {"response": [_record_gateway_headers]}}
        if self.proxy:
            client_kwargs["proxy"] = self.proxy
        super().__init__(
            api_key="no-key",
            api_base=api_base or DEFAULT_GATEWAY_BASE,
            default_model=default_model,
            spec=find_by_name(PROVIDER),
            http_client=DefaultAsyncHttpxClient(**client_kwargs),
        )

    # ── per-call state ───────────────────────────────────────────────

    @staticmethod
    def _refusal(message: str, status: int, code: str) -> LLMResponse:
        return LLMResponse(
            content=f"Error: {message}",
            finish_reason="error",
            error_status_code=status,
            error_type="authentication_error" if status == 401 else "permission_error",
            error_code=code,
            error_should_retry=False,
        )

    def _use_token(self) -> LLMResponse | None:
        """Load the current token into the client; a refusal when there is none."""
        if self._disabled_reason:
            return self._refusal(self._disabled_reason, 403, ACCOUNT_DISABLED_CODE)
        token = store.load_token()
        if token is None:
            return self._refusal(NOT_SIGNED_IN_MESSAGE, 401, NOT_SIGNED_IN_CODE)
        if token.access_token != self._token:
            self._token = token.access_token
            self.api_key = token.access_token
            self._client.api_key = token.access_token
        return None

    def _load_families(self) -> dict[str, str | None]:
        """Each gateway model's family, from the model cache (re-read when it changes)."""
        path = model_fetch.model_cache_path(PROVIDER)
        try:
            info = path.stat()
            source: tuple[int, int] | None = (info.st_mtime_ns, info.st_size)
        except OSError:
            source = None
        if source != self._families_source:
            cache = model_fetch.read_model_cache(PROVIDER) if source is not None else None
            self._families = {m.id: m.metadata.get("family") for m in cache.models} if cache else {}
            self._families_source = source
        return self._families

    async def _ensure_family(self, model: str) -> None:
        """Fetch the model list once in a while when it does not know ``model``."""
        if model in self._load_families():
            return
        now = time.monotonic()
        if self._family_fetched_at and now - self._family_fetched_at < _FAMILY_REFETCH_S:
            return
        self._family_fetched_at = now
        try:
            page = await self._client.models.list()
            payload = {"data": [item.model_dump() for item in page.data]}
            token = store.load_token()
            cache = model_fetch.mira_ai_model_cache(
                payload, api_base=str(self._effective_base), account=token.account if token else None)
            model_fetch.write_model_cache(cache)
        except Exception as exc:  # noqa: BLE001 - the request goes out without family quirks
            logger.debug("Could not fetch the Mira AI model list: {}", exc)
            return
        self._families = {m.id: m.metadata.get("family") for m in cache.models}

    def _request_spec(self, model: str) -> ProviderSpec | None:
        """The spec whose request quirks apply to ``model``: its family's, else Mira AI's."""
        family = self._families.get(model)
        if not isinstance(family, str) or not family:
            return self._spec
        if family not in self._family_specs:
            spec = find_by_name(family)
            if spec is None or spec.is_account:
                return self._spec
            # Keep the full gateway id: some families strip "vendor/" prefixes upstream.
            self._family_specs[family] = replace(spec, strip_model_prefix=False)
        return self._family_specs[family]

    def _build_kwargs(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        max_tokens: int,
        temperature: float,
        reasoning_effort: str | None,
        tool_choice: str | dict[str, Any] | None,
    ) -> dict[str, Any]:
        model_name = wire_model(model or self.default_model)
        account_spec = self._spec
        # _build_kwargs is synchronous, so no other request sees the swap.
        self._spec = self._request_spec(model_name)
        try:
            return super()._build_kwargs(
                messages, tools, model_name, max_tokens, temperature, reasoning_effort, tool_choice,
            )
        finally:
            self._spec = account_spec

    # ── public API ───────────────────────────────────────────────────

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        if (refusal := self._use_token()) is not None:
            return refusal
        await self._ensure_family(wire_model(model or self.default_model))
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
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        on_content_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        if (refusal := self._use_token()) is not None:
            return refusal
        await self._ensure_family(wire_model(model or self.default_model))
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
