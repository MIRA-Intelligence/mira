"""Target-side sandboxed local tool and file-transfer executor for Mira LAN Mesh."""

from __future__ import annotations

import asyncio
import base64
import binascii
import platform
import socket
import time
from pathlib import Path
from typing import Any

from loguru import logger

from mira_engine import __version__
from mira_engine.agent.tools.bg import BackgroundJobRegistry, BgTool
from mira_engine.agent.tools.filesystem import (
    EditFileTool,
    ListDirTool,
    ReadFileTool,
    WriteFileTool,
    _is_engine_owned,
    _is_private_data,
    _private_data_error,
    _resolve_path,
)
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.search import GlobTool, GrepTool
from mira_engine.agent.tools.shell import ExecTool, private_sandbox_available
from mira_engine.agent.tools.vault import VaultTool
from mira_engine.config.schema import ExecToolConfig, MeshConfig
from mira_engine.mesh.protocol import (
    PeerCapabilities,
    make_error,
    truncate_tool_result,
)
from mira_engine.security import outbound
from mira_engine.security.host_policy import HostPolicy, load_host_policy

# Strict allowlist of local tools that may ever be exposed over LAN Mesh v1.
# Sensitive/control-plane tools (message, cron, hub_install, spawn) are never exposed.
# `vault` is only registered and exposed when `mesh.allow_vault_access` is explicitly enabled.
ALLOWED_MESH_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "exec",
        "bg",
        "read_file",
        "write_file",
        "edit_file",
        "list_dir",
        "grep",
        "glob",
    }
)


class MeshToolExecutor:
    """Executes authorized inbound mesh tool and file-transfer calls on this node."""

    def __init__(
        self,
        *,
        workspace: Path,
        mesh_config: MeshConfig,
        exec_config: ExecToolConfig | None = None,
        restrict_to_workspace: bool = False,
        host_policy: HostPolicy | None = None,
    ) -> None:
        self.workspace = workspace.expanduser().resolve()
        self.mesh_config = mesh_config
        self.exec_config = exec_config or ExecToolConfig()
        self._policy = host_policy if host_policy is not None else load_host_policy()

        self.restrict_to_workspace = bool(
            restrict_to_workspace or self._policy.restrict_to_workspace
        )
        self._bg_registry = BackgroundJobRegistry()
        self._registry = ToolRegistry()
        self._semaphore = asyncio.Semaphore(max(1, int(mesh_config.max_concurrent_calls)))
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._build_tools()

    @property
    def allow_inbound(self) -> bool:
        if self._policy.mesh_disabled or self._policy.mesh_inbound_disabled:
            return False
        return bool(self.mesh_config.allow_inbound_tools)

    @property
    def allow_vault(self) -> bool:
        if not self.allow_inbound or self._policy.mesh_vault_disabled:
            return False
        return bool(self.mesh_config.allow_vault_access)

    @property
    def offline_sandbox_status(self) -> tuple[bool, str]:
        sandbox_mode = self._policy.sandbox or (self.exec_config.sandbox or None)
        return private_sandbox_available(sandbox_mode)

    @property
    def exposed_tool_names(self) -> tuple[str, ...]:
        if not self.allow_inbound:
            return ()
        requested = [
            name.strip()
            for name in self.mesh_config.exposed_tools
            if isinstance(name, str) and name.strip()
        ]
        exposed = [
            name
            for name in dict.fromkeys(requested)
            if name in ALLOWED_MESH_TOOL_NAMES and self._registry.has(name)
        ]
        if self.allow_vault and self._registry.has("vault") and "vault" not in exposed:
            exposed.append("vault")
        return tuple(exposed)

    @property
    def allowed_dir(self) -> Path | None:
        return self.workspace if self.restrict_to_workspace else None

    def _build_tools(self) -> None:
        allowed_dir = self.allowed_dir
        self._registry.register(
            ReadFileTool(workspace=self.workspace, allowed_dir=allowed_dir, supports_vision=True)
        )
        self._registry.register(WriteFileTool(workspace=self.workspace, allowed_dir=allowed_dir))
        self._registry.register(EditFileTool(workspace=self.workspace, allowed_dir=allowed_dir))
        self._registry.register(ListDirTool(workspace=self.workspace, allowed_dir=allowed_dir))
        self._registry.register(GrepTool(workspace=self.workspace, allowed_dir=allowed_dir))
        self._registry.register(GlobTool(workspace=self.workspace, allowed_dir=allowed_dir))

        exec_allowed = bool(self.exec_config.enable) and not self._policy.exec_disabled
        if exec_allowed:
            sandbox_mode = self._policy.sandbox or (self.exec_config.sandbox or None)
            sandbox_net = (
                "none"
                if self._policy.network_disabled
                else (
                    "proxy"
                    if self._policy.network_proxy and self.exec_config.sandbox_network == "full"
                    else self.exec_config.sandbox_network
                )
            )
            self._registry.register(
                ExecTool(
                    working_dir=str(self.workspace),
                    timeout=self.exec_config.timeout,
                    restrict_to_workspace=self.restrict_to_workspace,
                    path_append=self.exec_config.path_append,
                    sandbox=sandbox_mode,
                    sandbox_network=sandbox_net,
                    sandbox_read_only_paths=self.exec_config.sandbox_read_only_paths,
                    sandbox_ask_outside=False,
                    background_registry=self._bg_registry,
                    enable_background=True,
                    python_runtime=self.exec_config.python,
                )
            )
            self._registry.register(BgTool(registry=self._bg_registry))
        if self.allow_vault:
            self._registry.register(VaultTool())

    def capabilities(self) -> PeerCapabilities:
        sandbox_mode = self._policy.sandbox or (self.exec_config.sandbox or "")
        sandbox_ok, _ = self.offline_sandbox_status
        return PeerCapabilities(
            tools=self.exposed_tool_names,
            accept_inbound=self.allow_inbound,
            allow_vault=self.allow_vault,
            offline_sandbox_available=sandbox_ok,
            platform=f"{platform.system()} {platform.machine()}",
            hostname=socket.gethostname(),
            workspace=str(self.workspace),
            sandbox=sandbox_mode,
            restrict_to_workspace=self.restrict_to_workspace,
            mira_version=__version__,
            tags=tuple(t.strip() for t in self.mesh_config.tags if isinstance(t, str) and t.strip()),
            max_transfer_mb=int(self.mesh_config.max_transfer_mb),
        )

    def _authorize_caller(self, from_node: str) -> dict[str, str] | None:
        if not self.allow_inbound:
            return make_error(
                "forbidden",
                "This node does not accept inbound mesh tool requests (allowInboundTools=false)",
            )
        allowed = {
            n.strip()
            for n in self.mesh_config.allowed_callers
            if isinstance(n, str) and n.strip()
        }
        if allowed and from_node not in allowed:
            return make_error(
                "forbidden",
                f"Caller '{from_node}' is not in this node's allowedCallers list",
            )
        return None

    async def execute_tool_request(
        self,
        *,
        request_id: str,
        from_node: str,
        tool_name: str,
        params: dict[str, Any],
        timeout_s: float | None = None,
        caller_context: dict[str, Any] | None = None,
    ) -> tuple[bool, Any, dict[str, str] | None, int]:
        """Run an inbound tool call and return ``(ok, result, error, duration_ms)``."""
        ok, result, error, duration_ms, _meta = await self.execute_tool_request_with_meta(
            request_id=request_id,
            from_node=from_node,
            tool_name=tool_name,
            params=params,
            timeout_s=timeout_s,
            caller_context=caller_context,
        )
        return ok, result, error, duration_ms

    async def execute_tool_request_with_meta(
        self,
        *,
        request_id: str,
        from_node: str,
        tool_name: str,
        params: dict[str, Any],
        timeout_s: float | None = None,
        caller_context: dict[str, Any] | None = None,
    ) -> tuple[bool, Any, dict[str, str] | None, int, dict[str, Any]]:
        """Run an inbound tool call and return ``(ok, result, error, duration_ms, meta)``."""
        started = time.monotonic()
        denied = self._authorize_caller(from_node)
        if denied is not None:
            return False, None, denied, 0, {}

        if tool_name not in self.exposed_tool_names:
            return (
                False,
                None,
                make_error(
                    "tool_not_exposed",
                    f"Tool '{tool_name}' is not exposed on this node. "
                    f"Exposed: {', '.join(self.exposed_tool_names) or '(none)'}",
                ),
                0,
                {},
            )

        if not isinstance(params, dict):
            return (
                False,
                None,
                make_error("invalid_frame", "Tool params must be a JSON object"),
                0,
                {},
            )

        ctx = caller_context if isinstance(caller_context, dict) else {}
        caller_session = str(ctx.get("session_key") or "").strip() or "default"
        caller_sensitivity = outbound.normalize_sensitivity(ctx.get("sensitivity"))
        remote_session_key = f"mesh:{from_node}:{caller_session}"
        already_private = caller_sensitivity == outbound.SENSITIVE or outbound.is_marked(
            session_key=remote_session_key
        )

        # Require an offline OS sandbox before copying Vault files for remote analysis.
        if tool_name == "vault" and str(params.get("action") or "").strip() == "copy":
            sandbox_ok, sandbox_reason = self.offline_sandbox_status
            if not sandbox_ok:
                return (
                    False,
                    None,
                    make_error(
                        "forbidden",
                        "Remote Vault copy requires an offline OS sandbox on this node "
                        f"({sandbox_reason})",
                    ),
                    0,
                    {},
                )

        max_timeout = float(max(5, int(self.mesh_config.default_tool_timeout_s)))
        effective_timeout = max_timeout
        if isinstance(timeout_s, (int, float)) and timeout_s > 0:
            effective_timeout = min(float(timeout_s), max_timeout)

        meta: dict[str, Any] = {"upgraded_private": already_private, "private_write_root": ""}

        async def _run() -> Any:
            write_root = ""
            if already_private:
                from mira_engine.chats import ensure_private_channel_workdir

                write_root = str(ensure_private_channel_workdir(remote_session_key))
            turn = outbound.TurnScope(
                session_key=remote_session_key,
                channel="mesh",
                chat_id=from_node,
                sensitivity=outbound.SENSITIVE if already_private else "normal",
                attended=False,
                write_root=write_root,
            )
            token = outbound.set_turn(turn)
            try:
                if already_private and write_root:
                    private_dir = Path(write_root)
                    for tool in getattr(self._registry, "_tools", {}).values():
                        if hasattr(tool, "set_runtime_context"):
                            tool.set_runtime_context(
                                workspace=private_dir,
                                allowed_dir=private_dir,
                            )
                        if hasattr(tool, "set_default_cwd"):
                            tool.set_default_cwd(private_dir)
                async with self._semaphore:
                    res = await asyncio.wait_for(
                        self._registry.execute(tool_name, params),
                        timeout=effective_timeout,
                    )
                after = outbound.get_turn()
                meta["upgraded_private"] = bool(after.sensitive)
                meta["private_write_root"] = after.write_root or write_root
                return res
            finally:
                for tool in getattr(self._registry, "_tools", {}).values():
                    if hasattr(tool, "clear_runtime_context"):
                        tool.clear_runtime_context()
                    if hasattr(tool, "set_default_cwd"):
                        tool.set_default_cwd(None)
                outbound.current_turn.reset(token)

        task = asyncio.create_task(_run())
        self._inflight[request_id] = task
        try:
            raw_result = await task
            duration_ms = int((time.monotonic() - started) * 1000)
            return True, truncate_tool_result(raw_result), None, duration_ms, meta
        except asyncio.TimeoutError:
            duration_ms = int((time.monotonic() - started) * 1000)
            return (
                False,
                None,
                make_error(
                    "timeout",
                    f"Remote tool '{tool_name}' timed out after {effective_timeout:.0f}s",
                ),
                duration_ms,
                meta,
            )
        except asyncio.CancelledError:
            duration_ms = int((time.monotonic() - started) * 1000)
            return (
                False,
                None,
                make_error("cancelled", f"Remote tool '{tool_name}' was cancelled"),
                duration_ms,
                meta,
            )
        except Exception as exc:
            logger.exception("Mesh tool '{}' execution failed", tool_name)
            duration_ms = int((time.monotonic() - started) * 1000)
            return (
                False,
                None,
                make_error("execution_error", f"Tool '{tool_name}' failed: {exc}"),
                duration_ms,
                meta,
            )
        finally:
            self._inflight.pop(request_id, None)

    def cancel_request(self, request_id: str) -> bool:
        task = self._inflight.get(request_id)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    async def handle_file_push(
        self,
        *,
        from_node: str,
        remote_path: str,
        content_b64: str,
        overwrite: bool = True,
    ) -> tuple[bool, dict[str, Any] | None, dict[str, str] | None]:
        denied = self._authorize_caller(from_node)
        if denied is not None:
            return False, None, denied
        if "write_file" not in self.exposed_tool_names:
            return (
                False,
                None,
                make_error("tool_not_exposed", "File push requires 'write_file' to be exposed"),
            )

        max_bytes = int(self.mesh_config.max_transfer_mb) * 1024 * 1024
        if not isinstance(content_b64, str):
            return False, None, make_error("invalid_frame", "content_b64 must be a string")
        # Quick pre-check before base64 decoding.
        if len(content_b64) > ((max_bytes * 4) // 3) + 16:
            return (
                False,
                None,
                make_error(
                    "transfer_too_large",
                    f"Transfer exceeds max_transfer_mb ({self.mesh_config.max_transfer_mb} MB)",
                ),
            )
        try:
            payload = base64.b64decode(content_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            return False, None, make_error("invalid_frame", f"Invalid base64 payload: {exc}")
        if len(payload) > max_bytes:
            return (
                False,
                None,
                make_error(
                    "transfer_too_large",
                    f"Decoded file ({len(payload)} bytes) exceeds max_transfer_mb "
                    f"({self.mesh_config.max_transfer_mb} MB)",
                ),
            )

        try:
            target = _resolve_path(
                remote_path,
                workspace=self.workspace,
                allowed_dir=self.allowed_dir,
            )
        except PermissionError as exc:
            return False, None, make_error("forbidden", str(exc))

        if _is_engine_owned(target) or _is_private_data(target):
            return (
                False,
                None,
                make_error("forbidden", f"Refusing to write protected path: {remote_path}"),
            )
        if target.exists() and not overwrite:
            return (
                False,
                None,
                make_error("execution_error", f"Destination already exists: {target}"),
            )

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)

        try:
            await asyncio.to_thread(_write)
        except OSError as exc:
            return False, None, make_error("execution_error", f"Failed to write file: {exc}")

        return True, {"path": str(target), "bytes": len(payload)}, None

    async def handle_file_pull(
        self,
        *,
        from_node: str,
        remote_path: str,
    ) -> tuple[bool, dict[str, Any] | None, dict[str, str] | None]:
        denied = self._authorize_caller(from_node)
        if denied is not None:
            return False, None, denied
        if "read_file" not in self.exposed_tool_names:
            return (
                False,
                None,
                make_error("tool_not_exposed", "File pull requires 'read_file' to be exposed"),
            )

        try:
            target = _resolve_path(
                remote_path,
                workspace=self.workspace,
                allowed_dir=self.allowed_dir,
            )
        except PermissionError as exc:
            return False, None, make_error("forbidden", str(exc))

        if _is_private_data(target) or _is_engine_owned(target):
            return False, None, make_error("forbidden", _private_data_error(target))
        if not target.exists():
            return False, None, make_error("execution_error", f"File not found: {remote_path}")
        if not target.is_file():
            return False, None, make_error("execution_error", f"Not a regular file: {remote_path}")

        max_bytes = int(self.mesh_config.max_transfer_mb) * 1024 * 1024
        try:
            size = target.stat().st_size
        except OSError as exc:
            return False, None, make_error("execution_error", f"Cannot stat file: {exc}")
        if size > max_bytes:
            return (
                False,
                None,
                make_error(
                    "transfer_too_large",
                    f"File ({size} bytes) exceeds max_transfer_mb ({self.mesh_config.max_transfer_mb} MB)",
                ),
            )

        try:
            raw = await asyncio.to_thread(target.read_bytes)
        except OSError as exc:
            return False, None, make_error("execution_error", f"Failed to read file: {exc}")

        encoded = base64.b64encode(raw).decode("ascii")
        return True, {"path": str(target), "bytes": len(raw), "content_b64": encoded}, None

    async def shutdown(self) -> None:
        tasks = list(self._inflight.values())
        self._inflight.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._bg_registry.shutdown()
