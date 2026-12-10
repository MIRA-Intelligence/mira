from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest

from mira_engine.providers.azure_openai_provider import AzureOpenAIProvider
from mira_engine.providers.base import LLMProvider, LLMResponse
from mira_engine.providers.litellm_provider import LiteLLMProvider
from mira_engine.providers.nvidia_provider import _curl_escape, _secure_temp_file
from mira_engine.providers.openai_compat_provider import OpenAICompatProvider
from mira_engine.providers.registry import find_by_name


def test_litellm_provider_does_not_mutate_global_api_base_or_clobber_openai_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-original-user-key")
    monkeypatch.setattr(litellm, "api_base", None)

    LiteLLMProvider(
        api_key="sk-gateway-key",
        api_base="https://gateway.example.test/v1",
        default_model="openai/gpt-4o",
        provider_name="siliconflow",
    )

    assert litellm.api_base is None
    assert os.environ["OPENAI_API_KEY"] == "sk-original-user-key"


def test_openai_compat_provider_does_not_clobber_openai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-original-user-key")

    OpenAICompatProvider(
        api_key="sk-siliconflow-key",
        api_base="https://api.siliconflow.cn/v1",
        default_model="deepseek-chat",
        spec=find_by_name("siliconflow"),
    )

    assert os.environ["OPENAI_API_KEY"] == "sk-original-user-key"


def test_non_429_4xx_errors_and_quota_exhausted_429_are_never_retried() -> None:
    # 400 error whose message happens to contain "500" must NOT be treated as transient.
    bad_req = LLMResponse(
        content="Error 400: max_tokens 500000 exceeds limit 500",
        finish_reason="error",
        error_status_code=400,
    )
    assert LLMProvider._is_transient_response(bad_req) is False

    # 401/403/404 with "timeout" or "429" text must NOT be retried.
    auth_err = LLMResponse(
        content="Unauthorized request id 429-timeout",
        finish_reason="error",
        error_status_code=401,
    )
    assert LLMProvider._is_transient_response(auth_err) is False

    # Quota-exhausted 429 even when status_code is None must NOT be retried.
    quota_err = LLMResponse(
        content="Error calling LLM: 429 insufficient_quota - You exceeded your current quota",
        finish_reason="error",
        error_status_code=None,
    )
    assert LLMProvider._is_transient_response(quota_err) is False


@pytest.mark.asyncio
async def test_azure_provider_populates_structured_error_metadata_from_handle_error() -> None:
    provider = AzureOpenAIProvider(
        api_key="k",
        api_base="https://demo.openai.azure.com",
        default_model="gpt-4.1",
    )

    class _FakeErr(Exception):
        status_code = 429
        response = SimpleNamespace(headers={"retry-after": "7"}, text="rate limited")

    provider._client = SimpleNamespace(
        responses=SimpleNamespace(create=AsyncMock(side_effect=_FakeErr("rate limited")))
    )
    resp = await provider.chat([{"role": "user", "content": "hi"}])
    assert resp.finish_reason == "error"
    assert resp.error_status_code == 429
    assert resp.error_retry_after_s == 7.0


def test_openai_compat_does_not_leak_reasoning_into_content_on_non_stepfun_tool_call() -> None:
    provider = OpenAICompatProvider(
        api_key="k",
        api_base="https://api.deepseek.com/v1",
        default_model="deepseek-reasoner",
        spec=find_by_name("deepseek"),
    )
    raw_resp = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning": "private internal chain of thought",
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "list_dir", "arguments": "{}"}}
                    ],
                },
            }
        ]
    }
    parsed = provider._parse(raw_resp)
    assert not parsed.content
    assert parsed.reasoning_content == "private internal chain of thought"


def test_nvidia_curl_escape_and_secure_temp_file_no_double_close(monkeypatch: pytest.MonkeyPatch) -> None:
    escaped = _curl_escape('abc"def\r\nurl = "https://evil.test')
    assert "\n" not in escaped and "\r" not in escaped
    assert '\\"' in escaped

    # Ensure _secure_temp_file does not double-close fd on write failure.
    closed_fds: list[int] = []
    orig_close = os.close

    def spy_close(fd: int) -> None:
        closed_fds.append(fd)
        orig_close(fd)

    class _FailHandle:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, _data):
            raise OSError("disk full")

    monkeypatch.setattr(os, "close", spy_close)
    monkeypatch.setattr(os, "fdopen", lambda fd, mode: (orig_close(fd), _FailHandle())[1])
    with pytest.raises(OSError, match="disk full"):
        _secure_temp_file(b"hello")
    assert closed_fds == []


def test_routed_provider_manager_does_not_fallback_on_400_containing_500() -> None:
    from mira_engine.agent.routing import RoutedProviderManager

    assert (
        RoutedProviderManager._should_retry_with_fallback(
            "Error: max_tokens 500000 exceeds limit 500",
            status_code=400,
        )
        is False
    )
    assert (
        RoutedProviderManager._should_retry_with_fallback(
            "Error: bad gateway",
            status_code=502,
        )
        is True
    )

