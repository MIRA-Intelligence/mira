"""Model I/O deadlines and optional live controls for one generation attempt."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import httpx

from mira_engine.bus.activity import report_activity
from mira_engine.bus.recovery import foreground_recovery

if TYPE_CHECKING:
    from mira_engine.config.schema import ProviderTimeouts
    from mira_engine.providers.base import LLMResponse


def seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


class Timeouts:
    """Resolve a route once per request. Legacy environment values remain hard limits."""

    def __init__(self, settings: ProviderTimeouts | None = None):
        self.connect = (settings and settings.connect) or seconds("MIRA_LLM_CONNECT_TIMEOUT_S", 30)
        self.first_soft = (settings and settings.first_response_soft) or seconds("MIRA_LLM_FIRST_SOFT_TIMEOUT_S", 120)
        self.first = (settings and settings.first_response_hard) or seconds("MIRA_LLM_READ_TIMEOUT_S", 600)
        self.idle_soft = (settings and settings.stream_idle_soft) or seconds("MIRA_STREAM_IDLE_SOFT_TIMEOUT_S", 90)
        self.idle = (settings and settings.stream_idle_hard) or seconds("MIRA_STREAM_IDLE_TIMEOUT_S", 600)

    def http(self, *, stream: bool = False) -> httpx.Timeout:
        # Streaming may have two different deadlines. The progress clock applies
        # the tighter one for each phase, including time spent opening the stream.
        read = max(self.first, self.idle) if stream else self.first
        return httpx.Timeout(connect=self.connect, read=read, write=self.first, pool=self.connect)


def request_timeout() -> httpx.Timeout:
    return Timeouts().http()


def transport_error(exc: Exception) -> str | None:
    name = type(exc).__name__.lower()
    if "timeout" in name or isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if "connection" in name or isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError)):
        return "connection"
    return None


_current: ContextVar[ModelRequest | None] = ContextVar("model_request", default=None)


class ModelRequest:
    """One attempt, on the writer task. Only a hard limit or explicit retry cancels it."""

    def __init__(self, model: str, limits: Timeouts):
        self.model = model
        self.limits = limits
        self.owner = asyncio.current_task()
        self.recovery = foreground_recovery()
        self.retry_now = False
        self.replay_safe = True
        self.timer = asyncio.timeout(None)
        self._soft: asyncio.TimerHandle | None = None
        self._notice: asyncio.Task | None = None

    def _arm(self, soft: float, hard: float) -> None:
        loop = asyncio.get_running_loop()
        self.timer.reschedule(loop.time() + hard)
        if self._soft:
            self._soft.cancel()
        if self.recovery and soft < hard:
            self._soft = loop.call_later(soft, self._notify)

    def _notify(self) -> None:
        self._notice = asyncio.create_task(self._wait_for_retry())

    async def _wait_for_retry(self) -> None:
        assert self.recovery
        await self.recovery.wait(model=self.model, waiting=True)
        # End this particular request before starting another one. The timeout
        # context distinguishes our cancellation from a concurrent user stop.
        if not self.timer.expired():
            self.retry_now = True
            self.timer.reschedule(asyncio.get_running_loop().time())

    async def _dismiss(self) -> None:
        if self._soft:
            self._soft.cancel()
            self._soft = None
        if self._notice:
            self._notice.cancel()
            await asyncio.gather(self._notice, return_exceptions=True)
            self._notice = None
            await report_activity("model")

    async def run(self, call: Callable[..., Awaitable[LLMResponse]], **kwargs: Any) -> LLMResponse:
        token = _current.set(self)
        try:
            async with self.timer:
                self._arm(self.limits.first_soft, self.limits.first)
                return await call(**kwargs)
        finally:
            _current.reset(token)
            await self._dismiss()

    async def progress(self) -> None:
        if self.retry_now or self.timer.expired():
            return
        if self._notice:
            await self._dismiss()
        self._arm(self.limits.idle_soft, self.limits.idle)


def current_request() -> ModelRequest | None:
    request = _current.get()
    if request and request.owner is asyncio.current_task():
        return request
    return None


async def model_progress() -> None:
    if request := current_request():
        await request.progress()


def has_progress(event: Any) -> bool:
    """Empty SSE frames and queue notifications say nothing about generation progress."""
    def field(obj: Any, key: str) -> Any:
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    def function_progress(function: Any) -> bool:
        return bool(field(function, "name") or field(function, "arguments"))

    choices = field(event, "choices")
    if choices is not None:
        for choice in choices:
            delta = field(choice, "delta")
            if field(choice, "finish_reason") or any(
                field(delta, key)
                for key in ("content", "reasoning", "reasoning_content", "refusal")
            ):
                return True
            if function_progress(field(delta, "function_call")) or any(
                field(tool, "id") or function_progress(field(tool, "function"))
                for tool in field(delta, "tool_calls") or ()
            ):
                return True
        return False
    kind = field(event, "type")
    if kind == "text":
        return bool(field(event, "text"))
    if kind == "content_block_delta":
        return any(field(field(event, "delta"), key) for key in ("text", "thinking", "partial_json"))
    if isinstance(kind, str) and kind.endswith(".delta"):
        return bool(field(event, "delta"))
    if kind in {"response.output_item.added", "response.output_item.done"}:
        return bool(field(event, "item"))
    return kind in {
        "response.completed",
        "response.incomplete", "response.function_call_arguments.done", "response.output_text.done",
    }


async def model_events(request: Awaitable[Any], limits: Timeouts | None = None) -> AsyncIterator[Any]:
    """Headers and keepalives do not end the wait for the first useful event."""
    clock = current_request()
    limits = clock.limits if clock else limits or Timeouts()
    loop = asyncio.get_running_loop()
    # Direct SDK calls outside chat_with_retry also need bounded reads.
    deadline = None if clock else loop.time() + limits.first
    try:
        async with asyncio.timeout_at(deadline):
            stream = await request
    except TimeoutError as exc:
        raise httpx.ReadTimeout("Timed out waiting for model response headers") from exc
    async for event in stream_events(stream, limits, deadline):
        yield event


async def stream_events(stream: AsyncIterable[Any], limits: Timeouts,
                        deadline: float | None = None) -> AsyncIterator[Any]:
    """Only model progress starts a fresh idle interval, never a keepalive."""
    clock = current_request()
    loop = asyncio.get_running_loop()
    if not clock and deadline is None:
        deadline = loop.time() + limits.first
    iterator = aiter(stream)
    while True:
        try:
            remaining = None if deadline is None else max(0, deadline - loop.time())
            event = await asyncio.wait_for(anext(iterator), timeout=remaining)
        except StopAsyncIteration:
            return
        except TimeoutError as exc:
            raise httpx.ReadTimeout("Model stream stalled while waiting for progress") from exc
        if has_progress(event):
            if clock:
                await clock.progress()
            else:
                deadline = loop.time() + limits.idle
        yield event
