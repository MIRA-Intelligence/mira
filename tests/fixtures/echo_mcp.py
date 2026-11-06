"""Deterministic MCP server used to exercise MIRA's generic MCP channel.

Not shipped to users. Every tool is fast, deterministic and tiny, so tests can
assert on the transport rather than on a model or a dataset.
"""

from __future__ import annotations

import asyncio
import time

import base64

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations


server = FastMCP("echo-fixture")

#: 1x1 transparent PNG, so the image content path stays tiny and deterministic.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def echo(text: str) -> str:
    """Return the text unchanged."""
    return text


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def add(a: int, b: int) -> dict[str, int]:
    """Add two integers."""
    return {"sum": a + b}


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def slow_job(seconds: float = 2.0, steps: int = 3) -> str:
    """Sleep for ``seconds`` in ``steps`` chunks, then return done."""
    time.sleep(max(0.0, seconds))
    return f"done in {steps} steps"


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def big_output(size: int = 100_000) -> str:
    """Return ``size`` characters of deterministic text."""
    return ("x" * max(0, size))


@server.tool(annotations=ToolAnnotations(destructiveHint=True))
def fail(message: str = "boom") -> str:
    """Always raise, so the channel's error path is exercised."""
    raise RuntimeError(message)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def image() -> Image:
    """Return a 1x1 PNG so the image content path is exercised."""
    return Image(data=PNG_1X1, format="png")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def async_echo(text: str, delay_ms: int = 0) -> str:
    """Echo after an optional async delay."""
    if delay_ms:
        await asyncio.sleep(delay_ms / 1000)
    return text


if __name__ == "__main__":
    server.run()
