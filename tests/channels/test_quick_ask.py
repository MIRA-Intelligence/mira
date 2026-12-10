"""Tests for the isolated ephemeral quick-ask endpoint (POST /api/chat/quick-ask)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.bus.queue import MessageBus
from mira_engine.channels.ui import UiChannel
from mira_engine.config.schema import Config, UiChannelConfig
from mira_engine.providers.base import LLMProvider, LLMResponse


class _FakeQuickAskProvider(LLMProvider):
    def __init__(self, reply: str = "AUC 表示 ROC 曲线下面积。") -> None:
        super().__init__(api_key="test", api_base=None)
        self.reply = reply
        self.calls: list[list[dict[str, Any]]] = []

    def get_default_model(self) -> str:
        return "fake-model"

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
        self.calls.append(messages)
        return LLMResponse(content=self.reply)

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
        self.calls.append(messages)
        mid = len(self.reply) // 2
        if on_content_delta is not None:
            await on_content_delta(self.reply[:mid])
            await on_content_delta(self.reply[mid:])
        return LLMResponse(content=self.reply)


@pytest.mark.asyncio
async def test_quick_ask_streams_and_keeps_cors_without_touching_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Config()
    cfg.agents.defaults.model = "fake-model"
    fake = _FakeQuickAskProvider("AUC 是衡量二分类模型区分能力的指标。")

    monkeypatch.setattr("mira_engine.config.loader.get_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("mira_engine.config.loader.load_config", lambda _p=None: cfg)
    monkeypatch.setattr("mira_engine.providers.factory.make_provider", lambda *_a, **_kw: fake)

    ch = UiChannel(
        UiChannelConfig(enabled=True, cors_origins=["http://127.0.0.1:5176"]),
        MessageBus(),
        workspace=tmp_path,
        auth_token="tok-quick",
    )
    headers = {
        "Authorization": "Bearer tok-quick",
        "Origin": "http://127.0.0.1:5176",
    }

    async with TestClient(TestServer(ch._build_app())) as client:
        # Reject empty messages.
        bad = await client.post("/api/chat/quick-ask", headers=headers, json={"messages": []})
        assert bad.status == 400

        # Non-streaming mode.
        non_stream = await client.post(
            "/api/chat/quick-ask",
            headers=headers,
            json={
                "messages": [{"role": "user", "content": "解释「AUC」是什么意思？"}],
                "selected_text": "AUC",
                "context_excerpt": "验证集 AUC 为 0.912",
                "lang": "zh",
                "stream": False,
            },
        )
        assert non_stream.status == 200
        assert non_stream.headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:5176"
        data = await non_stream.json()
        assert data == {"ok": True, "content": fake.reply, "model": "fake-model"}
        assert "AUC" in fake.calls[-1][0]["content"]
        assert "验证集 AUC 为 0.912" in fake.calls[-1][0]["content"]

        # Streaming SSE mode.
        sse_resp = await client.post(
            "/api/chat/quick-ask",
            headers=headers,
            json={
                "messages": [{"role": "user", "content": "解释「AUC」是什么意思？"}],
                "selected_text": "AUC",
                "lang": "zh",
                "stream": True,
            },
        )
        assert sse_resp.status == 200
        assert sse_resp.headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:5176"
        assert "text/event-stream" in (sse_resp.headers.get("Content-Type") or "")
        body = await sse_resp.text()
        events = [
            json.loads(line[6:])
            for line in body.splitlines()
            if line.startswith("data: ")
        ]
        deltas = "".join(e.get("delta", "") for e in events if "delta" in e)
        done = [e for e in events if e.get("done") is True]
        assert deltas == fake.reply
        assert len(done) == 1 and done[0]["content"] == fake.reply

        # Main sessions list stays completely untouched.
        sessions = await client.get("/api/sessions", headers=headers)
        assert sessions.status == 200
        assert (await sessions.json()).get("sessions", []) == []
