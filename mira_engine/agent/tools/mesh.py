"""Agent tools for discovering and invoking tools on remote LAN Mesh peers."""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mira_engine.agent.tools.base import UNSET, Tool, turn_value
from mira_engine.agent.tools.filesystem import (
    _is_engine_owned,
    _is_private_data,
    _private_data_error,
    _resolve_path,
)
from mira_engine.mesh.client import MeshCallError
from mira_engine.security import outbound
from mira_engine.security.outbound import OutboundRequest

if TYPE_CHECKING:
    from mira_engine.mesh.runtime import MeshRuntime

MESH_TOOL_NAMES: frozenset[str] = frozenset({"mesh_peers", "mesh_call", "mesh_transfer"})


class MeshPeersTool(Tool):
    """List online peers in the Mira LAN Mesh and their advertised capabilities."""

    def __init__(self, runtime: "MeshRuntime") -> None:
        self._runtime = runtime

    @property
    def name(self) -> str:
        return "mesh_peers"

    @property
    def description(self) -> str:
        return (
            "List online peers in the connected Mira LAN Mesh, including each peer's "
            "node_id, display_name, OS platform, workspace path, sandbox mode, tags, "
            "and which tools it exposes for remote execution."
        )

    @property
    def read_only(self) -> bool:
        return True

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "include_self": {
                    "type": "boolean",
                    "description": "Include this local Mira node in the listing (default false).",
                }
            },
        }

    async def execute(self, include_self: bool = False, **kwargs: Any) -> str:
        if not self._runtime.active:
            return "Error: LAN Mesh is not currently connected."
        self_id = self._runtime.node_id
        peers_with_transport = self._runtime.list_peers_with_transport(
            include_self=bool(include_self)
        )
        payload = {
            "self_node_id": self_id,
            "connected": bool(self._runtime.status().get("connected")),
            "peers": [
                {
                    "node_id": p.node_id,
                    "display_name": p.display_name,
                    "is_self": p.node_id == self_id,
                    "transport": transport,
                    "e2ee": bool(p.capabilities.e2ee_pubkey),
                    "accept_inbound": p.capabilities.accept_inbound,
                    "allow_vault": p.capabilities.allow_vault,
                    "offline_sandbox_available": p.capabilities.offline_sandbox_available,
                    "tools": list(p.capabilities.tools),
                    "platform": p.capabilities.platform,
                    "hostname": p.capabilities.hostname,
                    "workspace": p.capabilities.workspace,
                    "sandbox": p.capabilities.sandbox,
                    "restrict_to_workspace": p.capabilities.restrict_to_workspace,
                    "tags": list(p.capabilities.tags),
                    "max_transfer_mb": p.capabilities.max_transfer_mb,
                }
                for p, transport in peers_with_transport
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)


class MeshCallTool(Tool):
    """Invoke an exposed tool on a remote peer node in the Mira LAN Mesh."""

    def __init__(self, runtime: "MeshRuntime") -> None:
        self._runtime = runtime

    @property
    def name(self) -> str:
        return "mesh_call"

    @property
    def description(self) -> str:
        return (
            "Execute an exposed tool (such as exec, bg, read_file, write_file, edit_file, "
            "list_dir, grep, glob, and optionally vault when the peer enables remote Vault access) "
            "on a remote peer node in the Mira LAN Mesh. "
            "Call mesh_peers first if you are unsure of the target node_id or exposed tools. "
            "Tool parameters match Mira's standard local tool schemas. "
            "Accessing a peer's vault automatically upgrades this conversation to private and "
            "runs subsequent analysis commands on that peer inside its offline sandbox."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": "Target peer node_id (or unique display_name) from mesh_peers.",
                },
                "tool": {
                    "type": "string",
                    "description": (
                        "Tool name to execute on the target peer (e.g. exec, bg, read_file, "
                        "write_file, edit_file, list_dir, grep, glob)."
                    ),
                },
                "params": {
                    "type": "object",
                    "description": "Arguments dictionary matching the target tool's parameters.",
                },
                "timeout_s": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": 3600,
                    "description": "Optional timeout override in seconds.",
                },
            },
            "required": ["node_id", "tool", "params"],
        }

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest | None:
        node = str(params.get("node_id") or "").strip()
        tool = str(params.get("tool") or "").strip()
        args = params.get("params")
        try:
            summary = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            summary = str(args)
        return OutboundRequest(
            tool=self.name,
            kind="network",
            target=f"mesh://{node}/{tool}",
            summary=summary,
        )

    async def execute(
        self,
        node_id: str,
        tool: str,
        params: dict[str, Any],
        timeout_s: int | None = None,
        **kwargs: Any,
    ) -> Any:
        if not self._runtime.active:
            return "Error: LAN Mesh is not currently connected."
        turn = outbound.get_turn()
        was_private = turn.sensitive
        caller_context = {
            "session_key": turn.session_key,
            "sensitivity": turn.sensitivity,
        }
        try:
            result, meta = await self._runtime.call_tool_with_meta(
                node_id=node_id,
                tool=tool,
                params=params,
                timeout_s=float(timeout_s) if timeout_s is not None else None,
                caller_context=caller_context,
            )
        except MeshCallError as exc:
            online = [p.node_id for p in self._runtime.online_remote_peers()]
            hint = f" Online peers: {', '.join(online) or '(none)'}." if exc.code == "peer_offline" else ""
            return f"Error ({exc.code}): {exc.message}{hint}"

        if meta.get("upgraded_private") and not was_private:
            outbound.upgrade_turn(f"accessed private/Vault data on mesh peer {node_id}")
            if isinstance(result, str) and "conversation is now private" not in result:
                result += (
                    "\n\n[This conversation is now private because it accessed Vault data on "
                    f"mesh peer '{node_id}'. Subsequent commands on '{node_id}' run inside its "
                    "offline sandbox in an isolated private folder.]"
                )
        return result


class MeshTransferTool(Tool):
    """Push a local file to a remote mesh peer or pull a remote file back locally."""

    def __init__(
        self,
        runtime: "MeshRuntime",
        *,
        workspace: Path,
        allowed_dir: Path | None = None,
        max_transfer_mb: int = 20,
    ) -> None:
        self._runtime = runtime
        self._default_workspace = workspace
        self._default_allowed_dir = allowed_dir
        self._max_transfer_mb = max_transfer_mb
        self._turn_workspace: ContextVar[Any] = ContextVar(
            f"mesh_transfer_ws_{id(self)}", default=UNSET
        )
        self._turn_allowed_dir: ContextVar[Any] = ContextVar(
            f"mesh_transfer_allowed_{id(self)}", default=UNSET
        )

    def set_runtime_context(
        self,
        workspace: Path | None = None,
        allowed_dir: Path | None = None,
        extra_allowed_dirs: list[Path] | None = None,
    ) -> None:
        self._turn_workspace.set(workspace)
        self._turn_allowed_dir.set(allowed_dir)

    def clear_runtime_context(self) -> None:
        self._turn_workspace.set(UNSET)
        self._turn_allowed_dir.set(UNSET)

    @property
    def _workspace(self) -> Path:
        return turn_value(self._turn_workspace, self._default_workspace)

    @property
    def _allowed_dir(self) -> Path | None:
        return turn_value(self._turn_allowed_dir, self._default_allowed_dir)

    @property
    def name(self) -> str:
        return "mesh_transfer"

    @property
    def description(self) -> str:
        return (
            "Transfer a file between this machine and a remote peer in the Mira LAN Mesh "
            "(direction='push' sends local_path -> remote_path on the peer; "
            "direction='pull' downloads remote_path from the peer -> local_path)."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "enum": ["push", "pull"],
                    "description": "'push' (local -> remote) or 'pull' (remote -> local).",
                },
                "node_id": {
                    "type": "string",
                    "description": "Target peer node_id (or unique display_name).",
                },
                "local_path": {
                    "type": "string",
                    "description": "Path on this local machine.",
                },
                "remote_path": {
                    "type": "string",
                    "description": "Path on the remote peer machine.",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Whether to overwrite an existing destination file (default true).",
                },
            },
            "required": ["direction", "node_id", "local_path", "remote_path"],
        }

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest | None:
        direction = str(params.get("direction") or "").strip().lower()
        node = str(params.get("node_id") or "").strip()
        local_raw = str(params.get("local_path") or "").strip()
        remote_raw = str(params.get("remote_path") or "").strip()
        attachments: tuple[str, ...] = ()
        if direction == "push" and local_raw:
            try:
                resolved = _resolve_path(local_raw, workspace=self._workspace)
                attachments = (str(resolved),)
            except Exception:
                attachments = (local_raw,)
        return OutboundRequest(
            tool=self.name,
            kind="network",
            target=f"mesh://{node}/{direction}",
            summary=f"{direction} local={local_raw} remote={remote_raw}",
            attachments=attachments,
        )

    async def execute(
        self,
        direction: str,
        node_id: str,
        local_path: str,
        remote_path: str,
        overwrite: bool = True,
        **kwargs: Any,
    ) -> str:
        if not self._runtime.active:
            return "Error: LAN Mesh is not currently connected."

        max_bytes = max(1, int(self._max_transfer_mb)) * 1024 * 1024
        try:
            resolved_local = _resolve_path(
                local_path,
                workspace=self._workspace,
                allowed_dir=self._allowed_dir,
            )
        except PermissionError as exc:
            return f"Error: {exc}"

        if direction == "push":
            if _is_private_data(resolved_local) or _is_engine_owned(resolved_local):
                return f"Error: {_private_data_error(resolved_local)}"
            if not resolved_local.exists() or not resolved_local.is_file():
                return f"Error: Local file not found: {local_path}"
            size = resolved_local.stat().st_size
            if size > max_bytes:
                return (
                    f"Error: Local file ({size} bytes) exceeds max_transfer_mb "
                    f"({self._max_transfer_mb} MB)"
                )
            data = await asyncio.to_thread(resolved_local.read_bytes)
            try:
                meta = await self._runtime.push_file(
                    node_id=node_id,
                    remote_path=remote_path,
                    data=data,
                    overwrite=bool(overwrite),
                )
            except MeshCallError as exc:
                return f"Error ({exc.code}): {exc.message}"
            return (
                f"Pushed {len(data)} bytes from {resolved_local} to "
                f"{node_id}:{meta.get('path', remote_path)}"
            )

        if direction == "pull":
            if _is_engine_owned(resolved_local) or _is_private_data(resolved_local):
                return f"Error: Refusing to write protected local path: {local_path}"
            if resolved_local.exists() and not overwrite:
                return f"Error: Local destination already exists: {resolved_local}"
            try:
                raw, meta = await self._runtime.pull_file(
                    node_id=node_id,
                    remote_path=remote_path,
                )
            except MeshCallError as exc:
                return f"Error ({exc.code}): {exc.message}"
            if len(raw) > max_bytes:
                return (
                    f"Error: Downloaded file ({len(raw)} bytes) exceeds local max_transfer_mb "
                    f"({self._max_transfer_mb} MB)"
                )

            def _write() -> None:
                resolved_local.parent.mkdir(parents=True, exist_ok=True)
                resolved_local.write_bytes(raw)

            await asyncio.to_thread(_write)
            return (
                f"Pulled {len(raw)} bytes from {node_id}:{meta.get('path', remote_path)} "
                f"to {resolved_local}"
            )

        return f"Error: Unsupported direction {direction!r}; expected 'push' or 'pull'."
