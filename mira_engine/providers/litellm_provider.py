"""LiteLLM provider implementation for multi-provider support."""

import asyncio
import hashlib
import os
import secrets
import string
from collections.abc import Awaitable, Callable
from functools import cached_property
from typing import Any

import json_repair
import litellm
from litellm import acompletion
from loguru import logger

from mira_engine.bus.activity import report_activity
from mira_engine.providers.anthropic_provider import AnthropicProvider
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from mira_engine.providers.registry import find_by_model, find_gateway, model_overrides_for
from mira_engine.providers.usage import extract_usage

# Standard chat-completion message keys.
_ALLOWED_MSG_KEYS = frozenset({"role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content"})
_ANTHROPIC_EXTRA_KEYS = frozenset({"thinking_blocks"})
_ALNUM = string.ascii_letters + string.digits
_DEFAULT_STREAM_IDLE_TIMEOUT_S = 90


def _stream_idle_timeout_seconds() -> float:
    try:
        return float(os.environ.get("MIRA_STREAM_IDLE_TIMEOUT_S", _DEFAULT_STREAM_IDLE_TIMEOUT_S))
    except (TypeError, ValueError):
        return float(_DEFAULT_STREAM_IDLE_TIMEOUT_S)

def _short_tool_id() -> str:
    """Generate a 9-char alphanumeric ID compatible with all providers (incl. Mistral)."""
    return "".join(secrets.choice(_ALNUM) for _ in range(9))


class LiteLLMProvider(LLMProvider):
    """
    LLM provider using LiteLLM for multi-provider support.

    Supports OpenRouter, Anthropic, OpenAI, Gemini, MiniMax, and many other providers through
    a unified interface.  Provider-specific logic is driven by the registry
    (see providers/registry.py) — no if-elif chains needed here.
    """

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        default_model: str = "anthropic/claude-opus-4-5",
        extra_headers: dict[str, str] | None = None,
        provider_name: str | None = None,
        proxy: str | None = None,
    ):
        super().__init__(api_key, api_base)
        self.default_model = default_model
        self.extra_headers = extra_headers or {}
        self._provider_name = provider_name
        self._proxy = proxy

        # Detect gateway / local deployment.
        # provider_name (from config key) is the primary signal;
        # api_key / api_base are fallback for auto-detection.
        self._gateway = find_gateway(provider_name, api_key, api_base)

        # Configure environment variables (non-destructive; per-request api_key & api_base
        # are passed directly in _build_request_kwargs to prevent cross-provider pollution).
        if api_key:
            self._setup_env(api_key, api_base, default_model)

        # Disable LiteLLM logging noise
        litellm.suppress_debug_info = True
        # Drop unsupported parameters for providers (e.g., gpt-5 rejects some params)
        litellm.drop_params = True

    @cached_property
    def _anthropic(self) -> AnthropicProvider:
        # LiteLLM drops or remaps effort using its bundled model table. For an
        # explicit Anthropic effort, send the Messages API parameter verbatim.
        provider = AnthropicProvider(
            api_key=self.api_key, api_base=self.api_base, default_model=self.default_model,
            extra_headers=self.extra_headers, proxy=self._proxy,
        )

        provider.reasoning_overrides = self.reasoning_overrides
        return provider

    def _setup_env(self, api_key: str, api_base: str | None, model: str) -> None:
        """Set fallback environment variables without clobbering existing keys."""
        spec = self._gateway or find_by_model(model)
        if not spec:
            return
        if not spec.env_key:
            # OAuth/provider-only specs (for example: openai_codex)
            return

        os.environ.setdefault(spec.env_key, api_key)

        # Resolve env_extras placeholders:
        #   {api_key}  → user's API key
        #   {api_base} → user's api_base, falling back to spec.default_api_base
        effective_base = api_base or spec.default_api_base
        for env_name, env_val in spec.env_extras:
            resolved = env_val.replace("{api_key}", api_key)
            resolved = resolved.replace("{api_base}", effective_base)
            os.environ.setdefault(env_name, resolved)

    def _resolve_model(self, model: str) -> str:
        """Resolve model name by applying provider/gateway prefixes."""
        if self._gateway:
            # Gateway mode: apply gateway prefix, skip provider-specific prefixes
            prefix = self._gateway.litellm_prefix
            if self._gateway.strip_model_prefix:
                model = model.split("/")[-1]
            if prefix and not model.startswith(f"{prefix}/"):
                model = f"{prefix}/{model}"
            return model

        # New OpenAI IDs can predate LiteLLM's model registry.
        if self._provider_name == "openai" and model.lower().startswith("gpt-6"):
            return f"openai/{model}"

        # Standard mode: auto-prefix for known providers
        spec = find_by_model(model)
        if spec and spec.litellm_prefix:
            model = self._canonicalize_explicit_prefix(model, spec.name, spec.litellm_prefix)
            if not any(model.startswith(s) for s in spec.skip_prefixes):
                model = f"{spec.litellm_prefix}/{model}"

        return model

    @staticmethod
    def _canonicalize_explicit_prefix(model: str, spec_name: str, canonical_prefix: str) -> str:
        """Normalize explicit provider prefixes like `github-copilot/...`."""
        if "/" not in model:
            return model
        prefix, remainder = model.split("/", 1)
        if prefix.lower().replace("-", "_") != spec_name:
            return model
        return f"{canonical_prefix}/{remainder}"

    def _supports_cache_control(self, model: str) -> bool:
        """Return True when the provider supports cache_control on content blocks."""
        if self._gateway is not None:
            return self._gateway.supports_prompt_caching
        spec = find_by_model(model)
        return spec is not None and spec.supports_prompt_caching

    def _apply_cache_control(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
        """Return copies of messages and tools with cache_control injected."""
        new_messages = []
        for msg in messages:
            if msg.get("role") == "system":
                content = msg["content"]
                if isinstance(content, str):
                    new_content = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
                else:
                    new_content = list(content)
                    new_content[-1] = {**new_content[-1], "cache_control": {"type": "ephemeral"}}
                new_messages.append({**msg, "content": new_content})
            else:
                new_messages.append(msg)

        new_tools = tools
        if tools:
            new_tools = list(tools)
            new_tools[-1] = {**new_tools[-1], "cache_control": {"type": "ephemeral"}}

        return new_messages, new_tools

    def _apply_model_overrides(self, model: str, kwargs: dict[str, Any]) -> None:
        """Apply model-specific parameter overrides from the registry."""
        self._apply_param_overrides(kwargs, model_overrides_for(model))

    @staticmethod
    def _extra_msg_keys(original_model: str, resolved_model: str) -> frozenset[str]:
        """Return provider-specific extra keys to preserve in request messages."""
        spec = find_by_model(original_model) or find_by_model(resolved_model)
        if (spec and spec.name == "anthropic") or "claude" in original_model.lower() or resolved_model.startswith("anthropic/"):
            return _ANTHROPIC_EXTRA_KEYS
        return frozenset()

    @staticmethod
    def _normalize_tool_call_id(tool_call_id: Any) -> Any:
        """Normalize tool_call_id to a provider-safe 9-char alphanumeric form."""
        if not isinstance(tool_call_id, str):
            return tool_call_id
        if len(tool_call_id) == 9 and tool_call_id.isalnum():
            return tool_call_id
        return hashlib.sha1(tool_call_id.encode()).hexdigest()[:9]

    @staticmethod
    def _sanitize_messages(messages: list[dict[str, Any]], extra_keys: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
        """Strip non-standard keys and ensure assistant messages have a content key."""
        allowed = _ALLOWED_MSG_KEYS | extra_keys
        sanitized = LLMProvider._sanitize_request_messages(messages, allowed)
        id_map: dict[str, str] = {}

        def map_id(value: Any) -> Any:
            if not isinstance(value, str):
                return value
            return id_map.setdefault(value, LiteLLMProvider._normalize_tool_call_id(value))

        for clean in sanitized:
            # Keep assistant tool_calls[].id and tool tool_call_id in sync after
            # shortening, otherwise strict providers reject the broken linkage.
            if isinstance(clean.get("tool_calls"), list):
                normalized_tool_calls = []
                for tc in clean["tool_calls"]:
                    if not isinstance(tc, dict):
                        normalized_tool_calls.append(tc)
                        continue
                    tc_clean = dict(tc)
                    tc_clean["id"] = map_id(tc_clean.get("id"))
                    normalized_tool_calls.append(tc_clean)
                clean["tool_calls"] = normalized_tool_calls

            if "tool_call_id" in clean and clean["tool_call_id"]:
                clean["tool_call_id"] = map_id(clean["tool_call_id"])
        return sanitized

    @staticmethod
    def _maybe_mapping(value: Any) -> dict[str, Any] | None:
        """Best-effort conversion for SDK/Pydantic response objects."""
        if value is None:
            return None
        if isinstance(value, dict):
            return value
        for method in ("model_dump", "dict", "to_dict", "json"):
            fn = getattr(value, method, None)
            if not callable(fn):
                continue
            try:
                dumped = fn()
            except TypeError:
                continue
            if isinstance(dumped, dict):
                return dumped
        return None

    @classmethod
    def _message_value(cls, message: Any, key: str) -> Any:
        """Read a message field from top level or provider-specific metadata.

        LiteLLM sometimes keeps provider-only fields such as DeepSeek
        ``reasoning_content`` under ``provider_specific_fields`` instead of
        exposing them as direct attributes.  The next DeepSeek thinking-mode
        request must pass that field back, so parse both locations.
        """
        message_map = cls._maybe_mapping(message)
        if message_map is not None and message_map.get(key) is not None:
            return message_map.get(key)

        value = getattr(message, key, None)
        if value is not None:
            return value

        for nested_key in (
            "provider_specific_fields",
            "model_extra",
            "additional_kwargs",
        ):
            nested = None
            if message_map is not None:
                nested = message_map.get(nested_key)
            if nested is None:
                nested = getattr(message, nested_key, None)
            nested_map = cls._maybe_mapping(nested)
            if nested_map is not None and nested_map.get(key) is not None:
                return nested_map.get(key)
        return None

    def _build_request_kwargs(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        tool_choice: Any | None,
        model: str | None,
        max_tokens: int,
        temperature: float,
        reasoning_effort: str | None,
    ) -> dict[str, Any]:
        original_model = model or self.default_model
        model = self._resolve_model(original_model)
        extra_msg_keys = self._extra_msg_keys(original_model, model)

        if self._supports_cache_control(original_model):
            messages, tools = self._apply_cache_control(messages, tools)

        # Clamp max_tokens to at least 1 — negative or zero values cause
        # LiteLLM to reject the request with "max_tokens must be at least 1".
        max_tokens = max(1, max_tokens)

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": self._sanitize_messages(self._sanitize_empty_content(messages), extra_keys=extra_msg_keys),
            "max_tokens": max_tokens,
        }
        # None => omit temperature entirely (let the model use its own default).
        if temperature is not None:
            kwargs["temperature"] = temperature

        # Apply model-specific overrides (e.g. kimi-k2.5 temperature) — these may
        # (re)introduce a required temperature even when the caller omitted one.
        self._apply_model_overrides(model, kwargs)

        # Pass api_key directly — more reliable than env vars alone
        if self.api_key:
            kwargs["api_key"] = self.api_key

        # Pass api_base for custom endpoints
        if self.api_base:
            kwargs["api_base"] = self.api_base

        # Pass extra headers (e.g. APP-Code for AiHubMix)
        if self.extra_headers:
            kwargs["extra_headers"] = self.extra_headers

        if reasoning_effort:
            # LiteLLM drops effort for IDs absent from its own model table.
            # For compatible routes, serialize the validated field verbatim.
            if self._gateway and self._gateway.name == "openrouter":
                kwargs["extra_body"] = {**kwargs.get("extra_body", {}), "reasoning": {"effort": reasoning_effort}}
            elif self._provider_name == "openai" or model.startswith("openai/"):
                kwargs["extra_body"] = {**kwargs.get("extra_body", {}), "reasoning_effort": reasoning_effort}
            else:
                kwargs["reasoning_effort"] = reasoning_effort
            kwargs["drop_params"] = True

        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice if tool_choice is not None else "auto"

        return kwargs

    @classmethod
    def _error_response(cls, exc: Exception) -> LLMResponse:
        status_code = getattr(exc, "status_code", None)
        response = getattr(exc, "response", None)
        if status_code is None and response is not None:
            status_code = getattr(response, "status_code", None)
        headers = getattr(response, "headers", None) if response is not None else None
        msg = f"Error calling LLM: {str(exc)}"
        retry_after = cls._extract_retry_after_from_headers(headers)
        if retry_after is None:
            retry_after = cls._extract_retry_after(msg)
        return LLMResponse(
            content=msg,
            finish_reason="error",
            error_status_code=status_code if isinstance(status_code, int) else None,
            error_retry_after_s=retry_after,
            retry_after=retry_after,
        )

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        """
        Send a chat completion request via LiteLLM.

        Args:
            messages: List of message dicts with 'role' and 'content'.
            tools: Optional list of tool definitions in OpenAI format.
            model: Model identifier (e.g., 'anthropic/claude-sonnet-4-5').
            max_tokens: Maximum tokens in response.
            temperature: Sampling temperature.

        Returns:
            LLMResponse with content and/or tool calls.
        """
        if self._provider_name == "anthropic" and reasoning_effort:
            return await self._anthropic.chat(messages, tools, model, max_tokens, temperature, reasoning_effort, tool_choice)
        kwargs = self._build_request_kwargs(
            messages, tools, tool_choice, model, max_tokens, temperature, reasoning_effort,
        )
        try:
            self._record_send(kwargs)
            response = await acompletion(**kwargs)
            return self._parse_response(response)
        except Exception as e:
            return self._error_response(e)

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: Any | None = None,
        on_content_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        """Stream the completion so the first token reaches the UI immediately.

        Chunks are re-assembled with LiteLLM's ``stream_chunk_builder`` and
        parsed exactly like a blocking response, so tool calls, usage and
        reasoning fields behave the same on both paths. If the stream cannot be
        opened, the blocking ``chat()`` request is used instead.
        """
        if self._provider_name == "anthropic" and reasoning_effort:
            return await self._anthropic.chat_stream(
                messages, tools, model, max_tokens, temperature, reasoning_effort, tool_choice, on_content_delta,
            )
        kwargs = self._build_request_kwargs(
            messages, tools, tool_choice, model, max_tokens, temperature, reasoning_effort,
        )
        kwargs["stream"] = True
        if self._supports_stream_usage(kwargs["model"]):
            kwargs["stream_options"] = {"include_usage": True}
        idle_timeout = _stream_idle_timeout_seconds()
        chunks: list[Any] = []
        try:
            self._record_send(kwargs)
            stream = await acompletion(**kwargs)
            stream_iter = stream.__aiter__()
            while True:
                try:
                    chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=idle_timeout)
                except StopAsyncIteration:
                    break
                chunks.append(chunk)
                if on_content_delta and getattr(chunk, "choices", None):
                    delta = getattr(chunk.choices[0], "delta", None)
                    text = getattr(delta, "content", None) if delta is not None else None
                    if isinstance(text, str) and text:
                        await on_content_delta(text)
                    elif any(getattr(delta, k, None) for k in ("reasoning_content", "reasoning", "tool_calls")):
                        await report_activity("receiving")
        except asyncio.TimeoutError:
            return LLMResponse(
                content=f"Error calling LLM: stream stalled for more than {int(idle_timeout)} seconds",
                finish_reason="error",
                error_kind="timeout",
            )
        except Exception as e:
            if not chunks:
                logger.debug("LiteLLM streaming unavailable ({}); using blocking request", e)
                return await self.chat(
                    messages, tools=tools, tool_choice=tool_choice, model=model,
                    max_tokens=max_tokens, temperature=temperature, reasoning_effort=reasoning_effort,
                )
            return self._error_response(e)
        if not chunks:
            return LLMResponse(content="Error calling LLM: empty stream", finish_reason="error")
        try:
            response = litellm.stream_chunk_builder(chunks, messages=kwargs["messages"])
            return self._parse_response(response)
        except Exception as e:
            return LLMResponse(content=f"Error calling LLM: {str(e)}", finish_reason="error")

    @staticmethod
    def _supports_stream_usage(model: str) -> bool:
        try:
            supported = litellm.get_supported_openai_params(model=model) or []
        except Exception:
            return False
        return "stream_options" in supported

    def _parse_response(self, response: Any) -> LLMResponse:
        """Parse LiteLLM response into our standard format."""
        choice = response.choices[0]
        message = choice.message
        content = message.content
        finish_reason = choice.finish_reason

        # Some providers (e.g. GitHub Copilot) split content and tool_calls
        # across multiple choices. Merge them so tool_calls are not lost.
        raw_tool_calls = []
        for ch in response.choices:
            msg = ch.message
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                raw_tool_calls.extend(msg.tool_calls)
                if ch.finish_reason in ("tool_calls", "stop"):
                    finish_reason = ch.finish_reason
            if not content and msg.content:
                content = msg.content

        if len(response.choices) > 1:
            logger.debug("LiteLLM response has {} choices, merged {} tool_calls",
                         len(response.choices), len(raw_tool_calls))

        tool_calls = []
        for tc in raw_tool_calls:
            # Parse arguments from JSON string if needed
            args = tc.function.arguments
            if isinstance(args, str):
                args = json_repair.loads(args)

            tool_calls.append(ToolCallRequest(
                id=_short_tool_id(),
                name=tc.function.name,
                arguments=args,
            ))

        usage = extract_usage(response)

        reasoning_content = self._message_value(message, "reasoning_content") or None
        if not reasoning_content:
            reasoning_content = self._message_value(message, "reasoning") or None
        thinking_blocks = self._message_value(message, "thinking_blocks") or None

        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason or "stop",
            usage=usage,
            reasoning_content=reasoning_content,
            thinking_blocks=thinking_blocks,
        )

    def get_default_model(self) -> str:
        """Get the default model."""
        return self.default_model
