"""Offline copies of local MCP servers for private sessions.

A server installed from a bundle (``mcp_hub/bundle.py``) runs from its own
folder under ``MIRA_HOME/mcp``. In a private session its tools are called on a
separate copy started in the offline sandbox: no network, the bundle folder
read-only, and only the session's own folder readable and writable. Nothing it
is given can leave the machine, so those calls need no confirmation (the shared
copy, which normal sessions use, keeps its network and is never handed private
data).

One copy runs per server and folder; it stops after ``IDLE_SECONDS`` without a
call, and all of them stop when the MCP servers are reconnected or the agent
shuts down.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from mira_engine.agent.tools.sandbox import (
    BWRAP,
    SEATBELT,
    SandboxBackend,
    SandboxSpec,
    get_backend,
)
from mira_engine.security import outbound

if TYPE_CHECKING:
    from mcp import ClientSession

    from mira_engine.config.schema import MCPServerConfig

IDLE_SECONDS = 600
# A copy's first start imports the whole scientific stack from a read-only folder.
MIN_START_SECONDS = 120
_PLATFORM_SANDBOX = SEATBELT if sys.platform == "darwin" else BWRAP

# What a tool prints when the sandbox, not the tool, made it fail.
_DENIAL_RE = re.compile(
    r"read-only file system|operation not permitted|permission denied|\[errno (?:1|13|30)\]"
    r"|could not resolve host|temporary failure in name resolution|nodename nor servname"
    r"|name or service not known|network is unreachable|failed to establish a new connection",
    re.IGNORECASE,
)

_sandbox_mode = ""


def configure(sandbox_mode: str | None) -> None:
    """``tools.exec.sandbox``; without one the platform's sandbox is used, as for commands."""
    global _sandbox_mode
    _sandbox_mode = sandbox_mode or ""


def _backend() -> SandboxBackend | None:
    if os.name == "nt":
        return None
    return get_backend(_sandbox_mode or _PLATFORM_SANDBOX)


def runs_offline(cfg: "MCPServerConfig | None") -> bool:
    """Whether the current turn calls this server on an offline copy.

    Only private turns, only servers installed from a bundle (their files are
    all in one folder Mira knows), and only where the offline sandbox works.
    """
    if cfg is None or not cfg.bundle or not cfg.cwd or not cfg.command:
        return False
    turn = outbound.get_turn()
    if not turn.sensitive or not turn.write_root:
        return False
    backend = _backend()
    if backend is None:
        return False
    if backend.name == BWRAP:
        # Looked up in shell so tests replace one probe for commands and servers.
        from mira_engine.agent.tools.shell import _available

        return _available(backend, False)[0]
    return backend.available(False)[0]


def denial_note(result: str, write_root: str) -> str:
    """A hint for the model when the sandbox made a tool fail; empty otherwise."""
    if not _DENIAL_RE.search(result):
        return ""
    return ("\n\n[Mira: in this private conversation the MCP server runs offline in the sandbox. "
            f"It has no network and can only read and write inside {write_root}. "
            "Pass input files and output folders there.]")


def _server_env(cfg: "MCPServerConfig", workspace: Path) -> dict[str, str]:
    from mcp.client.stdio import get_default_environment

    env = {**get_default_environment(), **cfg.env}
    # A bundle's PYTHONPATH is relative to its folder; the copy starts in the session's.
    if path := env.get("PYTHONPATH"):
        root = Path(cfg.cwd)
        env["PYTHONPATH"] = os.pathsep.join(
            str(root / part) if part and not os.path.isabs(part) else part for part in path.split(os.pathsep))
    # Paper2Agent tools use <REPO>_MCP_OUTPUT_DIR, then fall back to the
    # read-only package. The entry point keeps its name even after a user
    # renames the server during installation.
    entry = Path(cfg.args[0]).stem if cfg.args else ""
    repo = re.sub(r"[-_]mcp$", "", entry, flags=re.IGNORECASE)
    if repo == entry or not repo:
        repo = cfg.bundle
    prefix = re.sub(r"[^A-Z0-9_]", "_", repo.upper())
    output_keys = {key for key in cfg.env if key.endswith("_MCP_OUTPUT_DIR")}
    output_keys.add(f"{prefix}_MCP_OUTPUT_DIR")
    for key in output_keys:
        env[key] = str(workspace / "outputs")

    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _spec(workspace: Path, bundle_dir: Path) -> SandboxSpec:
    spec = SandboxSpec.build(workspace, network="none", extra_read_only=[bundle_dir])
    protect = outbound.engine_state_in(spec.workspace)
    for path in protect:
        # Mounted read-only, so they must exist: the server must not create them.
        if path.suffix:
            path.touch(exist_ok=True)
        else:
            path.mkdir(exist_ok=True)
    return replace(spec, private=True, protect=protect)


@dataclass
class _Copy:
    ready: asyncio.Future
    release: asyncio.Event
    task: asyncio.Task | None = None
    session: "ClientSession | None" = None
    last_used: float = field(default_factory=time.monotonic)
    calls: int = 0


class OfflinePool:
    """The running offline copies, keyed by server, folder and configuration."""

    def __init__(self) -> None:
        self._copies: dict[tuple[str, str, str], _Copy] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _key(name: str, cfg: "MCPServerConfig", write_root: str) -> tuple[str, str, str]:
        return name, write_root, cfg.model_dump_json()

    async def call(self, name: str, cfg: "MCPServerConfig", write_root: str, tool: str,
                   arguments: dict[str, Any], timeout: float) -> Any:
        copy = await self._get(name, cfg, write_root)
        copy.calls += 1
        try:
            assert copy.session is not None
            return await asyncio.wait_for(copy.session.call_tool(tool, arguments=arguments), timeout=timeout)
        finally:
            copy.calls -= 1
            copy.last_used = time.monotonic()

    async def _get(self, name: str, cfg: "MCPServerConfig", write_root: str) -> _Copy:
        key = self._key(name, cfg, write_root)
        async with self._lock:
            copy = self._copies.get(key)
            if copy is None or (copy.task is not None and copy.task.done()):
                loop = asyncio.get_running_loop()
                copy = _Copy(ready=loop.create_future(), release=asyncio.Event())
                copy.task = asyncio.create_task(self._hold(key, name, cfg, write_root, copy),
                                                name=f"mcp-offline-{name}")
                self._copies[key] = copy
        await asyncio.wait_for(asyncio.shield(copy.ready), timeout=max(MIN_START_SECONDS, cfg.tool_timeout))
        return copy

    async def _hold(self, key: tuple[str, str, str], name: str, cfg: "MCPServerConfig",
                    write_root: str, copy: _Copy) -> None:
        # The stdio transport's task group must be closed by the task that opened it.
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        try:
            async with AsyncExitStack() as stack:
                try:
                    backend = _backend()
                    if backend is None:
                        raise RuntimeError("no sandbox on this platform")
                    spec = _spec(Path(write_root), Path(cfg.cwd))
                    prefix, env = backend.argv(spec, spec.workspace, _server_env(cfg, spec.workspace))
                    params = StdioServerParameters(command=prefix[0], args=[*prefix[1:], cfg.command, *cfg.args],
                                                   env=env, cwd=spec.workspace)
                    read, write = await stack.enter_async_context(stdio_client(params))
                    session = await stack.enter_async_context(ClientSession(read, write))
                    await session.initialize()
                except Exception as exc:  # noqa: BLE001 - reported to the waiting call
                    logger.warning("Offline copy of MCP server '{}' did not start: {}", name, exc)
                    if not copy.ready.done():
                        copy.ready.set_exception(exc)
                    return
                copy.session = session
                copy.ready.set_result(None)
                logger.info("MCP server '{}' started offline for {}", name, write_root)
                while True:
                    idle = time.monotonic() - copy.last_used
                    wait = IDLE_SECONDS - idle if copy.calls == 0 else IDLE_SECONDS
                    if wait <= 0:
                        break
                    try:
                        await asyncio.wait_for(copy.release.wait(), timeout=wait)
                        break
                    except asyncio.TimeoutError:
                        continue
        except (RuntimeError, BaseExceptionGroup):
            pass  # MCP SDK cancel scope cleanup is noisy but harmless
        finally:
            if not copy.ready.done():
                copy.ready.cancel()
            if self._copies.get(key) is copy:
                del self._copies[key]
            logger.debug("Offline copy of MCP server '{}' stopped", name)

    async def close_all(self) -> None:
        async with self._lock:
            copies, self._copies = list(self._copies.values()), {}
        for copy in copies:
            copy.release.set()
        tasks = {c.task for c in copies if c.task is not None and not c.task.done()}
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=10)
        for stuck in pending:
            stuck.cancel()

    def running(self) -> list[tuple[str, str]]:
        return [(name, root) for name, root, _ in self._copies]


pool = OfflinePool()
