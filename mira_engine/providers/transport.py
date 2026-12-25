"""Shared limits for model HTTP requests and server-sent events."""

import asyncio
import math
import os
from collections.abc import AsyncIterator, Awaitable
from typing import Any

import httpx


def seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def request_timeout() -> httpx.Timeout:
    connect = seconds("MIRA_LLM_CONNECT_TIMEOUT_S", 30)
    read = seconds("MIRA_LLM_READ_TIMEOUT_S", 120)
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def transport_error(exc: Exception) -> str | None:
    name = type(exc).__name__.lower()
    if "timeout" in name or isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if "connection" in name or isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError)):
        return "connection"
    return None


async def model_events(request: Awaitable[Any]) -> AsyncIterator[Any]:
    """Bound the first event including headers, then reset on each SDK event."""
    first = request_timeout().read
    idle = seconds("MIRA_STREAM_IDLE_TIMEOUT_S", 90)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + first
    try:
        async with asyncio.timeout_at(deadline):
            stream = await request
    except TimeoutError as exc:
        raise httpx.ReadTimeout("Timed out waiting for model response headers") from exc
    iterator = aiter(stream)
    deadline = min(deadline, loop.time() + idle)
    while True:
        timeout = max(0, deadline - loop.time())
        try:
            event = await asyncio.wait_for(anext(iterator), timeout=timeout)
        except StopAsyncIteration:
            return
        except TimeoutError as exc:
            raise httpx.ReadTimeout(f"Model stream stalled for {timeout:g} seconds") from exc
        yield event
        # Some proxies send empty Chat Completions frames as keepalives.
        # They must not keep a dead generation alive. Responses API events
        # use a different schema and carry their own lifecycle transitions.
        choices = getattr(event, "choices", None)
        if choices is not None:
            choice = choices[0] if choices else None
            delta = getattr(choice, "delta", None)
            if not getattr(choice, "finish_reason", None) and not any(
                getattr(delta, key, None)
                for key in ("content", "reasoning", "reasoning_content", "tool_calls", "function_call", "refusal")
            ):
                continue
        elif getattr(event, "type", None) in {"ping", "response.in_progress", "response.queued"}:
            continue
        deadline = loop.time() + idle
