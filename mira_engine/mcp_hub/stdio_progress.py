"""Report structured uv startup events without forwarding raw stderr to the UI."""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Thread


def uses_uv(command: str) -> bool:
    return Path(command).name.lower() in {"uv", "uv.exe", "uvx", "uvx.exe"}


# uv prints one line per transfer when stderr is a pipe. Match complete
# records only. A URL, path, diagnostic or ANSI sequence must never reach the UI.
_TRANSFER = re.compile(
    rb"(Downloading|Downloaded) ([A-Za-z0-9][A-Za-z0-9_.-]{0,127})"
    rb"(?: \(download\))?(?: \(([0-9.]{1,12} ?[KMGT]?i?B)\))?"
)
_PACKAGES = re.compile(rb"(Resolved|Prepared|Installed) (\d{1,6}) packages?(?: in [0-9a-z .\xc2\xb5]+)?")


def uv_progress(line: bytes) -> dict[str, str] | None:
    if match := _TRANSFER.fullmatch(line.strip()):
        action, package, size = match.groups()
        stage = action.decode().lower()
        if package.startswith(b"cpython-"):
            stage = "python_" + stage
        return {"stage": stage, "package": package.decode(), "size": (size or b"").decode()}
    if match := _PACKAGES.fullmatch(line.strip()):
        action, count = match.groups()
        return {"stage": action.decode().lower(), "count": count.decode()}
    return None


@contextmanager
def startup_stderr(progress: Callable[[dict[str, str]], None] | None = None):
    """Drain stderr for the process lifetime, keeping only a bounded startup tail."""
    reader, writer = os.pipe()
    tail = bytearray()

    def drain():
        partial = False
        pending = 0
        with os.fdopen(reader, "rb") as stream:
            while chunk := stream.readline(8192):
                tail.extend(chunk)
                del tail[:-32768]
                if progress and not partial and chunk.endswith(b"\n"):
                    if event := uv_progress(chunk):
                        if event["stage"] in ("downloading", "downloaded"):
                            pending = max(0, pending + (1 if event["stage"] == "downloading" else -1))
                            event["pending"] = str(pending)
                        progress(event)
                partial = not chunk.endswith(b"\n")
                # Preserve the SDK's original stderr destination for the engine log.
                if sys.stderr is not None:
                    with suppress(OSError, ValueError, AttributeError):
                        sys.stderr.buffer.write(chunk)
                        sys.stderr.buffer.flush()

    thread = Thread(target=drain, name="mcp-startup-stderr", daemon=True)

    async def read_tail() -> bytes:
        # The child normally closes both streams on exit. A descendant might keep one open.
        await asyncio.to_thread(thread.join, 0.25)
        return bytes(tail)

    with os.fdopen(writer, "w", encoding="utf-8") as stream:
        thread.start()
        yield stream, read_tail
