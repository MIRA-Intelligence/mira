"""Unified lifecycle manager coordinating LAN Mesh Hub/Client and MIRA Account CVM Relay."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

from loguru import logger

from mira_engine.config.schema import Config
from mira_engine.mesh.account_bridge import load_account_relay_credentials
from mira_engine.mesh.auth import (
    MeshCredentialStore,
    ensure_node_id,
    normalize_hub_url,
    resolve_node_token,
)
from mira_engine.mesh.client import MeshCallError, MeshNodeClient, pair_with_hub
from mira_engine.mesh.crypto import MeshIdentity
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.hub import MeshHub
from mira_engine.mesh.protocol import PeerInfo
from mira_engine.security.host_policy import HostPolicy, load_host_policy


class MeshRuntime:
    """Manages optional embedded LAN MeshHub, LAN MeshNodeClient, and MIRA Account Relay client."""

    def __init__(
        self,
        config: Config,
        *,
        home: Path | None = None,
        host_policy: HostPolicy | None = None,
    ) -> None:
        self._config = config
        self._home = home
        self._policy = host_policy
        self._hub: MeshHub | None = None
        self._client: MeshNodeClient | None = None  # LAN Hub / manual pair client
        self._relay_client: MeshNodeClient | None = None  # MIRA Account CVM Relay client
        self._account_email: str = ""
        self._lock = asyncio.Lock()
        self._started = False

    def _effective_policy(self) -> HostPolicy:
        return self._policy if self._policy is not None else load_host_policy()

    def _account_creds(self):
        mesh_cfg = self._config.mesh
        if not mesh_cfg.account_auto_join:
            return None
        return load_account_relay_credentials(
            configured_relay_url=mesh_cfg.relay_url,
            home=self._home,
        )

    @property
    def enabled(self) -> bool:
        policy = self._effective_policy()
        if policy.mesh_disabled:
            return False
        mesh = self._config.mesh
        return bool(mesh.enabled or mesh.hub.enabled or self._account_creds() is not None)

    @property
    def hub(self) -> MeshHub | None:
        return self._hub

    @property
    def client(self) -> MeshNodeClient | None:
        return self._client or self._relay_client

    @property
    def lan_client(self) -> MeshNodeClient | None:
        return self._client

    @property
    def relay_client(self) -> MeshNodeClient | None:
        return self._relay_client

    @property
    def active(self) -> bool:
        return self._started and (self._client is not None or self._relay_client is not None)

    @property
    def node_id(self) -> str:
        if self._client is not None:
            return self._client.node_id
        if self._relay_client is not None:
            return self._relay_client.node_id
        return ensure_node_id(self._config.mesh.node_id, home=self._home)

    async def start(self) -> None:
        async with self._lock:
            await self._start_locked()

    async def _start_locked(self) -> None:
        if self._started:
            return
        policy = self._effective_policy()
        if policy.mesh_disabled:
            logger.info("Mesh runtime disabled by host policy")
            return

        mesh_cfg = self._config.mesh
        acct_creds = self._account_creds()
        self._account_email = acct_creds.account_email if acct_creds is not None else ""

        if not (mesh_cfg.enabled or mesh_cfg.hub.enabled or acct_creds is not None):
            return

        identity = MeshIdentity.load_or_create(home=self._home)
        node_id = ensure_node_id(mesh_cfg.node_id, home=self._home)
        display_name = (mesh_cfg.display_name or socket.gethostname()).strip() or node_id

        # 1. Optional embedded LAN Hub (for LAN direct + offline servers).
        if mesh_cfg.hub.enabled:
            self._hub = MeshHub(
                host=mesh_cfg.hub.host,
                port=mesh_cfg.hub.port,
                home=self._home,
                static_token=mesh_cfg.token,
                tls_cert=mesh_cfg.hub.tls_cert,
                tls_key=mesh_cfg.hub.tls_key,
                pair_code_ttl_s=mesh_cfg.hub.pair_code_ttl_s,
            )
            await self._hub.start()

        # 2. Optional LAN / manual-pair client.
        hub_url = (mesh_cfg.hub_url or "").strip()
        using_local_hub = False
        if not hub_url and self._hub is not None:
            hub_url = self._hub.local_ws_url
            using_local_hub = True

        if hub_url and (mesh_cfg.enabled or mesh_cfg.hub.enabled):
            token = (
                self._hub.auth.static_token
                if using_local_hub and self._hub is not None
                else resolve_node_token(
                    configured=mesh_cfg.token,
                    hub_url=hub_url,
                    home=self._home,
                    local_hub_fallback=using_local_hub,
                )
            )
            if not token:
                logger.warning(
                    "Mesh enabled for hub {} but no token/credentials found; run `mira mesh join`",
                    hub_url,
                )
            else:
                executor = MeshToolExecutor(
                    workspace=self._config.workspace_path,
                    mesh_config=mesh_cfg,
                    exec_config=self._config.tools.exec,
                    restrict_to_workspace=self._config.tools.restrict_to_workspace,
                    host_policy=policy,
                )
                self._client = MeshNodeClient(
                    hub_url=hub_url,
                    node_id=node_id,
                    display_name=display_name,
                    token=token,
                    executor=executor,
                    home=self._home,
                    identity=identity,
                    require_e2ee=False,
                    use_bearer_header=False,
                    transport_label="lan",
                    tls_ca=mesh_cfg.tls_ca,
                    default_timeout_s=float(mesh_cfg.default_tool_timeout_s),
                )
                await self._client.start()
                if using_local_hub:
                    await self._client.wait_connected(timeout_s=5.0)

        # 3. Automatic MIRA Account CVM Relay client (E2EE blind relay).
        if acct_creds is not None:
            relay_executor = MeshToolExecutor(
                workspace=self._config.workspace_path,
                mesh_config=mesh_cfg,
                exec_config=self._config.tools.exec,
                restrict_to_workspace=self._config.tools.restrict_to_workspace,
                host_policy=policy,
            )
            self._relay_client = MeshNodeClient(
                hub_url=acct_creds.relay_url,
                node_id=node_id,
                display_name=display_name,
                token=acct_creds.access_token,
                executor=relay_executor,
                home=self._home,
                identity=identity,
                require_e2ee=bool(mesh_cfg.require_e2ee_on_relay),
                use_bearer_header=True,
                transport_label="relay",
                tls_ca=mesh_cfg.tls_ca,
                default_timeout_s=float(mesh_cfg.default_tool_timeout_s),
            )
            await self._relay_client.start()

        self._started = True

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self._started = False
        if self._relay_client is not None:
            await self._relay_client.stop()
            self._relay_client = None
        if self._client is not None:
            await self._client.stop()
            self._client = None
        if self._hub is not None:
            await self._hub.stop()
            self._hub = None

    async def reconfigure(self, next_config: Config) -> None:
        async with self._lock:
            await self._stop_locked()
            self._config = next_config
            await self._start_locked()

    def _merged_peers_with_transport(
        self, *, include_self: bool = True
    ) -> list[tuple[PeerInfo, str]]:
        """Merge LAN and Relay peers, preferring LAN direct when a peer is on both."""
        by_id: dict[str, tuple[PeerInfo, str]] = {}
        if self._relay_client is not None:
            for peer in self._relay_client.list_peers(include_self=include_self):
                by_id[peer.node_id] = (peer, "relay")
        if self._client is not None:
            for peer in self._client.list_peers(include_self=include_self):
                by_id[peer.node_id] = (peer, "lan")
        elif self._hub is not None and not by_id:
            for peer in self._hub.list_online_peers():
                if include_self or peer.node_id != self.node_id:
                    by_id[peer.node_id] = (peer, "lan")
        return sorted(by_id.values(), key=lambda item: item[0].node_id)

    def list_peers(self, *, include_self: bool = True) -> list[PeerInfo]:
        return [peer for peer, _transport in self._merged_peers_with_transport(include_self=include_self)]

    def list_peers_with_transport(self, *, include_self: bool = True) -> list[tuple[PeerInfo, str]]:
        return self._merged_peers_with_transport(include_self=include_self)

    def online_remote_peers(self) -> list[PeerInfo]:
        return self.list_peers(include_self=False)

    def _pick_client_for_target(self, target: str) -> MeshNodeClient:
        """Select the best connected transport for ``target`` (prefers LAN direct over Relay)."""
        if self._client is not None and self._client.connected and self._client.resolve_peer(target) is not None:
            return self._client
        if self._relay_client is not None and self._relay_client.connected and self._relay_client.resolve_peer(target) is not None:
            return self._relay_client
        if self._client is not None and self._client.connected:
            return self._client
        if self._relay_client is not None and self._relay_client.connected:
            return self._relay_client
        raise MeshCallError("disconnected", "Mesh runtime is not connected to any Hub or Relay")

    def prompt_peers_summary(self) -> str:
        """Compact runtime summary for ContextBuilder when >=1 remote peer is online."""
        remotes = self._merged_peers_with_transport(include_self=False)
        if not remotes:
            return ""
        lines = [
            "Connected Mira Mesh peers (use `mesh_peers`, `mesh_call`, or `mesh_transfer` to work on them):"
        ]
        for peer, transport in remotes:
            caps = peer.capabilities
            tags = f", tags={','.join(caps.tags)}" if caps.tags else ""
            if caps.accept_inbound and caps.tools:
                tools_str = ",".join(caps.tools)
            else:
                tools_str = "inbound disabled"
            plat = caps.platform or "unknown OS"
            via = "LAN" if transport == "lan" else "Relay+E2EE"
            lines.append(
                f"- `{peer.node_id}` ({peer.display_name}, {plat}, via {via}{tags}): tools=[{tools_str}]"
            )
        return "\n".join(lines)

    def status(self) -> dict[str, Any]:
        mesh_cfg = self._config.mesh
        policy = self._effective_policy()
        primary = self._client or self._relay_client
        connected = bool(
            (self._client and self._client.connected)
            or (self._relay_client and self._relay_client.connected)
        )
        if connected:
            state = "connected"
        elif self._client is not None:
            state = self._client.state
        elif self._relay_client is not None:
            state = self._relay_client.state
        else:
            state = "disabled"

        hub_info: dict[str, Any] = {
            "enabled": bool(mesh_cfg.hub.enabled) and not policy.mesh_disabled,
            "running": self._hub.running if self._hub is not None else False,
            "hub_id": self._hub.hub_id if self._hub is not None else "",
            "host": mesh_cfg.hub.host,
            "port": self._hub.bound_port if self._hub is not None else mesh_cfg.hub.port,
            "tls": self._hub.tls_enabled if self._hub is not None else False,
            "urls": self._hub.suggested_urls() if self._hub is not None else [],
        }
        acct_creds = self._account_creds()
        relay_info: dict[str, Any] = {
            "auto_join": bool(mesh_cfg.account_auto_join) and not policy.mesh_disabled,
            "signed_in": acct_creds is not None,
            "account_email": self._account_email or (acct_creds.account_email if acct_creds else ""),
            "connected": bool(self._relay_client and self._relay_client.connected),
            "state": self._relay_client.state if self._relay_client is not None else "disabled",
            "url": self._relay_client.hub_url if self._relay_client is not None else (acct_creds.relay_url if acct_creds else ""),
            "e2ee_required": bool(mesh_cfg.require_e2ee_on_relay),
            "last_error": self._relay_client.last_error if self._relay_client is not None else "",
        }
        return {
            "enabled": self.enabled,
            "node_id": self.node_id,
            "display_name": mesh_cfg.display_name or socket.gethostname(),
            "connected": connected,
            "state": state,
            "last_error": (
                (self._client.last_error if self._client and not self._client.connected else "")
                or (self._relay_client.last_error if self._relay_client and not self._relay_client.connected else "")
            ),
            "hub_url": self._client.hub_url if self._client is not None else mesh_cfg.hub_url,
            "allow_inbound_tools": bool(
                mesh_cfg.allow_inbound_tools
                and not policy.mesh_disabled
                and not policy.mesh_inbound_disabled
            ),
            "allow_vault_access": bool(
                mesh_cfg.allow_vault_access
                and mesh_cfg.allow_inbound_tools
                and not policy.mesh_disabled
                and not policy.mesh_inbound_disabled
                and not policy.mesh_vault_disabled
            ),
            "offline_sandbox_available": (
                primary.executor.offline_sandbox_status[0]
                if primary is not None
                else False
            ),
            "exposed_tools": (
                list(primary.executor.exposed_tool_names)
                if primary is not None
                else []
            ),
            "peer_count": len(self.list_peers(include_self=True)),
            "remote_peer_count": len(self.online_remote_peers()),
            "hub": hub_info,
            "relay": relay_info,
        }

    def create_pair_code(self, ttl_s: int | None = None) -> dict[str, Any]:
        if self._hub is None or not self._hub.running:
            raise MeshCallError("hub_not_running", "Embedded Mesh Hub is not enabled on this node")
        return self._hub.create_pair_code(ttl_s=ttl_s)

    def list_paired_nodes(self) -> list[dict[str, Any]]:
        if self._hub is None:
            raise MeshCallError("hub_not_running", "Embedded Mesh Hub is not enabled on this node")
        online = {p.node_id for p in self._hub.list_online_peers()}
        nodes = self._hub.auth.list_nodes()
        for item in nodes:
            item["online"] = item["node_id"] in online
        return nodes

    async def revoke_node(self, node_id: str) -> bool:
        if self._hub is None:
            raise MeshCallError("hub_not_running", "Embedded Mesh Hub is not enabled on this node")
        return await self._hub.revoke_node(node_id)

    async def update_config(
        self,
        *,
        enabled: bool | None = None,
        hub_enabled: bool | None = None,
        hub_host: str | None = None,
        hub_port: int | None = None,
        allow_inbound_tools: bool | None = None,
        allow_vault_access: bool | None = None,
        account_auto_join: bool | None = None,
        relay_url: str | None = None,
        allowed_callers: list[str] | None = None,
        exposed_tools: list[str] | None = None,
        tags: list[str] | None = None,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        policy = self._effective_policy()
        if policy.mesh_disabled and (enabled is True or hub_enabled is True or account_auto_join is True):
            raise MeshCallError("forbidden", "Mesh networking is disabled by host policy")
        if policy.mesh_inbound_disabled and allow_inbound_tools is True:
            raise MeshCallError("forbidden", "Inbound mesh tools are disabled by host policy")
        if policy.mesh_vault_disabled and allow_vault_access is True:
            raise MeshCallError("forbidden", "Remote Vault access is disabled by host policy")

        mesh_cfg = self._config.mesh
        if enabled is not None:
            mesh_cfg.enabled = bool(enabled)
        if hub_enabled is not None:
            mesh_cfg.hub.enabled = bool(hub_enabled)
            if hub_enabled:
                mesh_cfg.enabled = True
        if hub_host is not None and hub_host.strip():
            mesh_cfg.hub.host = hub_host.strip()
        if hub_port is not None:
            mesh_cfg.hub.port = int(hub_port)
        if allow_inbound_tools is not None:
            mesh_cfg.allow_inbound_tools = bool(allow_inbound_tools)
        if allow_vault_access is not None:
            mesh_cfg.allow_vault_access = bool(allow_vault_access)
        if account_auto_join is not None:
            mesh_cfg.account_auto_join = bool(account_auto_join)
        if relay_url is not None:
            mesh_cfg.relay_url = relay_url.strip()
        if allowed_callers is not None:
            mesh_cfg.allowed_callers = [c.strip() for c in allowed_callers if isinstance(c, str) and c.strip()]
        if exposed_tools is not None:
            mesh_cfg.exposed_tools = [t.strip() for t in exposed_tools if isinstance(t, str) and t.strip()]
        if tags is not None:
            mesh_cfg.tags = [t.strip() for t in tags if isinstance(t, str) and t.strip()]
        if display_name is not None:
            mesh_cfg.display_name = display_name.strip()

        await self.reconfigure(self._config)
        return self.status()

    async def join_hub(
        self,
        *,
        hub_url: str,
        code: str = "",
        token: str = "",
        node_id: str = "",
        display_name: str = "",
        allow_inbound_tools: bool | None = None,
        tls_ca: str = "",
    ) -> dict[str, Any]:
        policy = self._effective_policy()
        if policy.mesh_disabled:
            raise MeshCallError("forbidden", "Mesh networking is disabled by host policy")

        normalized_url = normalize_hub_url(hub_url)
        resolved_node_id = ensure_node_id(node_id or self._config.mesh.node_id, home=self._home)
        resolved_name = (
            display_name or self._config.mesh.display_name or socket.gethostname()
        ).strip() or resolved_node_id

        hub_id = ""
        final_token = token.strip()
        if code.strip():
            paired = await pair_with_hub(
                normalized_url,
                code=code.strip(),
                node_id=resolved_node_id,
                display_name=resolved_name,
                tls_ca=tls_ca or self._config.mesh.tls_ca,
            )
            final_token = paired["token"]
            hub_id = paired["hub_id"]
            resolved_node_id = paired["node_id"]
        elif not final_token:
            raise MeshCallError("invalid_frame", "Either 'code' or 'token' must be provided")

        MeshCredentialStore(self._home).save(
            hub_url=normalized_url,
            node_id=resolved_node_id,
            token=final_token,
            hub_id=hub_id,
        )
        self._config.mesh.enabled = True
        self._config.mesh.hub_url = normalized_url
        self._config.mesh.node_id = resolved_node_id
        self._config.mesh.display_name = resolved_name
        if allow_inbound_tools is not None:
            self._config.mesh.allow_inbound_tools = bool(allow_inbound_tools)
        if tls_ca:
            self._config.mesh.tls_ca = tls_ca

        await self.reconfigure(self._config)
        connected = False
        if self._client is not None:
            connected = await self._client.wait_connected(timeout_s=5.0)
        return {
            "ok": True,
            "hub_url": normalized_url,
            "hub_id": hub_id or (self._client.hub_id if self._client else ""),
            "node_id": resolved_node_id,
            "connected": connected,
        }

    async def leave_mesh(
        self,
        *,
        scope: str = "all",
        forget_credentials: bool = True,
    ) -> dict[str, Any]:
        """Leave the active LAN Hub and/or entire Mesh network cleanly."""
        if scope not in {"all", "lan"}:
            raise ValueError("scope must be 'all' or 'lan'")

        mesh_cfg = self._config.mesh
        prev_hub_url = (
            (self._client.hub_url if self._client is not None else "")
            or (mesh_cfg.hub_url or "").strip()
        )
        had_hub = bool(self._hub is not None and self._hub.running) or bool(mesh_cfg.hub.enabled)
        had_relay = bool(self._relay_client is not None) or bool(mesh_cfg.account_auto_join)

        credentials_removed = False
        if forget_credentials and prev_hub_url:
            try:
                credentials_removed = MeshCredentialStore(self._home).remove(prev_hub_url)
            except ValueError:
                credentials_removed = False

        mesh_cfg.enabled = False
        mesh_cfg.hub.enabled = False
        mesh_cfg.hub_url = ""
        mesh_cfg.token = ""
        if scope == "all":
            mesh_cfg.account_auto_join = False

        await self.reconfigure(self._config)
        return {
            "ok": True,
            "scope": scope,
            "left_hub_url": prev_hub_url,
            "stopped_hub": had_hub,
            "disconnected_relay": scope == "all" and had_relay,
            "credentials_removed": credentials_removed,
            "status": self.status(),
        }

    async def call_tool(
        self,
        *,
        node_id: str,
        tool: str,
        params: dict[str, Any],
        timeout_s: float | None = None,
        caller_context: dict[str, Any] | None = None,
    ) -> Any:
        result, _meta = await self.call_tool_with_meta(
            node_id=node_id,
            tool=tool,
            params=params,
            timeout_s=timeout_s,
            caller_context=caller_context,
        )
        return result

    async def call_tool_with_meta(
        self,
        *,
        node_id: str,
        tool: str,
        params: dict[str, Any],
        timeout_s: float | None = None,
        caller_context: dict[str, Any] | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        client = self._pick_client_for_target(node_id)
        return await client.call_tool_with_meta(
            node_id=node_id,
            tool=tool,
            params=params,
            timeout_s=timeout_s,
            caller_context=caller_context,
        )

    async def push_file(
        self,
        *,
        node_id: str,
        remote_path: str,
        data: bytes,
        overwrite: bool = True,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        client = self._pick_client_for_target(node_id)
        return await client.push_file(
            node_id=node_id,
            remote_path=remote_path,
            data=data,
            overwrite=overwrite,
            timeout_s=timeout_s,
        )

    async def pull_file(
        self,
        *,
        node_id: str,
        remote_path: str,
        timeout_s: float = 60.0,
    ) -> tuple[bytes, dict[str, Any]]:
        client = self._pick_client_for_target(node_id)
        return await client.pull_file(
            node_id=node_id,
            remote_path=remote_path,
            timeout_s=timeout_s,
        )
