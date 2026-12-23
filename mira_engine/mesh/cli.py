"""CLI commands for Mira LAN Mesh (`mira mesh ...`)."""

from __future__ import annotations

import asyncio
import json
import signal
import socket
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console
from rich.table import Table

from mira_engine.config.loader import load_config, save_config
from mira_engine.mesh.auth import (
    MeshCredentialStore,
    ensure_node_id,
    normalize_hub_url,
    resolve_node_token,
)
from mira_engine.mesh.client import MeshNodeClient, bypass_proxy, pair_with_hub
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.hub import MeshHub
from mira_engine.security.gateway_auth import local_gateway_tokens
from mira_engine.security.host_policy import load_host_policy

mesh_app = typer.Typer(help="Manage Mira LAN Mesh networking (Hub, execution nodes, pairing)")
console = Console()


def _gateway_base_url(config_path: str | None = None, gateway_url: str | None = None) -> str:
    if gateway_url:
        return gateway_url.rstrip("/")
    cfg = load_config(Path(config_path) if config_path else None)
    host = cfg.gateway.host
    if host in {"0.0.0.0", "::", ""}:
        host = "127.0.0.1"
    return f"http://{host}:{cfg.gateway.port}"


def _gateway_request(
    method: str,
    path: str,
    *,
    config_path: str | None = None,
    gateway_url: str | None = None,
    json_body: dict[str, Any] | None = None,
    timeout_s: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    base = _gateway_base_url(config_path, gateway_url)
    tokens = local_gateway_tokens(config_path)
    last_status = 0
    last_data: dict[str, Any] = {}
    for token in tokens or [""]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            resp = httpx.request(
                method,
                f"{base}{path}",
                headers=headers,
                json=json_body,
                trust_env=not bypass_proxy(base),
                timeout=timeout_s,
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Could not reach local Mira gateway at {base}: {exc}") from None
        try:
            data = resp.json()
        except ValueError:
            data = {"error": "invalid_response", "message": resp.text}
        if resp.status_code != 401:
            return resp.status_code, data if isinstance(data, dict) else {"data": data}
        last_status = resp.status_code
        last_data = data if isinstance(data, dict) else {}
    return last_status, last_data


def _install_stop_event(loop: asyncio.AbstractEventLoop) -> asyncio.Event:
    stop = asyncio.Event()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    return stop


@mesh_app.command("hub")
def mesh_hub(
    host: str = typer.Option("0.0.0.0", "--host", help="Bind address for the LAN Mesh Hub"),
    port: int = typer.Option(18795, "--port", "-p", help="Port for the LAN Mesh Hub"),
    token: str = typer.Option("", "--token", help="Override static mesh token"),
    tls_cert: str = typer.Option("", "--tls-cert", help="Optional TLS certificate path"),
    tls_key: str = typer.Option("", "--tls-key", help="Optional TLS private key path"),
    pair_code: bool = typer.Option(
        True, "--pair-code/--no-pair-code", help="Print an initial one-time pairing code on startup"
    ),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
) -> None:
    """Start a standalone lightweight LAN Mesh Hub (no LLM or UI required)."""
    cfg = load_config(Path(config) if config else None)
    policy = load_host_policy()
    if policy.mesh_disabled:
        console.print("[red]Error: Mesh networking is disabled by host policy.[/red]")
        raise typer.Exit(1)

    async def _run() -> None:
        hub = MeshHub(
            host=host or cfg.mesh.hub.host,
            port=port or cfg.mesh.hub.port,
            static_token=token or cfg.mesh.token,
            tls_cert=tls_cert or cfg.mesh.hub.tls_cert,
            tls_key=tls_key or cfg.mesh.hub.tls_key,
            pair_code_ttl_s=cfg.mesh.hub.pair_code_ttl_s,
        )
        await hub.start()
        console.print(f"[green]✓[/green] Mira Mesh Hub running (hub_id={hub.hub_id})")
        for url in hub.suggested_urls():
            console.print(f"  Endpoint: [cyan]{url}[/cyan]")
        if pair_code:
            invite = hub.create_pair_code()
            console.print(
                f"  Pairing code (valid {invite['ttl_s']}s): [bold yellow]{invite['code']}[/bold yellow]"
            )
            console.print(f"  Join command: [bold]{invite['join_command']}[/bold]")

        stop = _install_stop_event(asyncio.get_running_loop())
        try:
            await stop.wait()
        except KeyboardInterrupt:
            pass
        finally:
            await hub.stop()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


@mesh_app.command("node")
def mesh_node(
    hub: str = typer.Option("", "--hub", help="Mesh Hub WebSocket URL (ws://<ip>:18795/mesh/ws)"),
    token: str = typer.Option("", "--token", help="Mesh authentication token"),
    name: str = typer.Option("", "--name", help="Node ID (default: configured or persisted node-id)"),
    display_name: str = typer.Option("", "--display-name", help="Human-friendly label for this node"),
    workspace: str | None = typer.Option(None, "--workspace", "-w", help="Workspace directory"),
    tag: list[str] = typer.Option([], "--tag", help="Capability tags (repeatable, e.g. --tag gpu)"),
    restrict_to_workspace: bool | None = typer.Option(
        None,
        "--restrict-to-workspace/--no-restrict-to-workspace",
        help="Restrict file/exec tools to the workspace directory",
    ),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
) -> None:
    """Start a headless LAN Mesh execution node (ideal for offline servers with no LLM)."""
    cfg = load_config(Path(config) if config else None)
    policy = load_host_policy()
    if policy.mesh_disabled:
        console.print("[red]Error: Mesh networking is disabled by host policy.[/red]")
        raise typer.Exit(1)
    if policy.mesh_inbound_disabled:
        console.print("[red]Error: Inbound mesh tools are disabled by host policy.[/red]")
        raise typer.Exit(1)

    from mira_engine.security import egress, outbound, vault

    outbound.configure(cfg.tools.outbound)
    egress.configure(cfg)
    vault.configure(cfg.vault)

    hub_url = (hub or cfg.mesh.hub_url).strip()
    if not hub_url:
        console.print(
            "[red]Error: No Hub URL configured. Run `mira mesh join <hub_url> --code ...` "
            "or pass `--hub ws://<ip>:18795/mesh/ws`.[/red]"
        )
        raise typer.Exit(1)
    try:
        hub_url = normalize_hub_url(hub_url)
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from None

    resolved_token = resolve_node_token(configured=token or cfg.mesh.token, hub_url=hub_url)
    if not resolved_token:
        console.print(
            "[red]Error: No mesh credentials found for this hub. "
            "Run `mira mesh join <hub_url> --code <CODE>` or set MIRA_MESH_TOKEN.[/red]"
        )
        raise typer.Exit(1)

    node_id = ensure_node_id(name or cfg.mesh.node_id)
    label = (display_name or cfg.mesh.display_name or socket.gethostname()).strip() or node_id
    ws_path = Path(workspace).expanduser() if workspace else cfg.workspace_path
    mesh_cfg = cfg.mesh.model_copy(deep=True)
    mesh_cfg.allow_inbound_tools = True
    if tag:
        mesh_cfg.tags = list(dict.fromkeys([*mesh_cfg.tags, *tag]))
    restrict = (
        cfg.tools.restrict_to_workspace
        if restrict_to_workspace is None
        else restrict_to_workspace
    )

    executor = MeshToolExecutor(
        workspace=ws_path,
        mesh_config=mesh_cfg,
        exec_config=cfg.tools.exec,
        restrict_to_workspace=restrict,
        host_policy=policy,
    )

    async def _run() -> None:
        client = MeshNodeClient(
            hub_url=hub_url,
            node_id=node_id,
            display_name=label,
            token=resolved_token,
            executor=executor,
            tls_ca=mesh_cfg.tls_ca,
            default_timeout_s=float(mesh_cfg.default_tool_timeout_s),
        )
        await client.start()
        console.print(
            f"[green]✓[/green] Mesh node [bold]{node_id}[/bold] connecting to [cyan]{hub_url}[/cyan]"
        )
        console.print(
            f"  Workspace: {executor.workspace} | Tools: {', '.join(executor.exposed_tool_names)}"
        )
        stop = _install_stop_event(asyncio.get_running_loop())
        try:
            await stop.wait()
        except KeyboardInterrupt:
            pass
        finally:
            await client.stop()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


@mesh_app.command("config")
def mesh_config(
    enable: bool | None = typer.Option(None, "--enable/--disable", help="Enable or disable LAN Mesh"),
    hub: bool | None = typer.Option(None, "--hub/--no-hub", help="Enable or disable the embedded Mesh Hub"),
    hub_host: str | None = typer.Option(None, "--hub-host", help="Bind address for embedded Hub"),
    hub_port: int | None = typer.Option(None, "--hub-port", help="Port for embedded Hub"),
    allow_inbound: bool | None = typer.Option(
        None,
        "--allow-inbound/--no-allow-inbound",
        help="Allow remote mesh peers to execute tools on this machine",
    ),
    allow_vault: bool | None = typer.Option(
        None,
        "--allow-vault/--no-allow-vault",
        help="Allow paired peers to access this machine's Vault (enforces private session + offline sandbox)",
    ),
    account_auto_join: bool | None = typer.Option(
        None,
        "--account-auto-join/--no-account-auto-join",
        help="Automatically join the Mira Account CVM Mesh Relay (E2EE) when signed in",
    ),
    relay_url: str | None = typer.Option(
        None,
        "--relay-url",
        help="Override CVM Mesh Relay WebSocket URL (pinned to wss://*.mira-intelligence.com)",
    ),
    allowed_caller: list[str] | None = typer.Option(
        None,
        "--allowed-caller",
        help="Restrict inbound callers to these node IDs (repeatable; empty clears restriction)",
    ),
    tag: list[str] | None = typer.Option(
        None, "--tag", help="Capability tags advertised to peers (repeatable)"
    ),
    display_name: str | None = typer.Option(None, "--display-name", help="Friendly display name"),
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
) -> None:
    """Update LAN Mesh settings (live on running `mira gateway`, or directly in config.json)."""
    payload: dict[str, Any] = {}
    if enable is not None:
        payload["enabled"] = enable
    if hub is not None:
        payload["hub_enabled"] = hub
    if hub_host is not None:
        payload["hub_host"] = hub_host
    if hub_port is not None:
        payload["hub_port"] = hub_port
    if allow_inbound is not None:
        payload["allow_inbound_tools"] = allow_inbound
    if allow_vault is not None:
        payload["allow_vault_access"] = allow_vault
    if account_auto_join is not None:
        payload["account_auto_join"] = account_auto_join
    if relay_url is not None:
        payload["relay_url"] = relay_url
    if allowed_caller is not None:
        payload["allowed_callers"] = list(allowed_caller)
    if tag is not None:
        payload["tags"] = list(tag)
    if display_name is not None:
        payload["display_name"] = display_name

    if not payload:
        console.print("[yellow]No settings specified. Pass e.g. --hub or --allow-inbound.[/yellow]")
        raise typer.Exit(1)

    try:
        status, data = _gateway_request(
            "PUT",
            "/api/mesh/config",
            config_path=config,
            gateway_url=gateway_url,
            json_body=payload,
        )
    except RuntimeError:
        # Gateway not running: update config.json directly so next `mira gateway` picks it up.
        cfg_path = Path(config) if config else None
        cfg = load_config(cfg_path)
        if "enabled" in payload:
            cfg.mesh.enabled = payload["enabled"]
        if "hub_enabled" in payload:
            cfg.mesh.hub.enabled = payload["hub_enabled"]
            if payload["hub_enabled"]:
                cfg.mesh.enabled = True
        if "hub_host" in payload:
            cfg.mesh.hub.host = payload["hub_host"]
        if "hub_port" in payload:
            cfg.mesh.hub.port = payload["hub_port"]
        if "allow_inbound_tools" in payload:
            cfg.mesh.allow_inbound_tools = payload["allow_inbound_tools"]
        if "allow_vault_access" in payload:
            cfg.mesh.allow_vault_access = payload["allow_vault_access"]
        if "account_auto_join" in payload:
            cfg.mesh.account_auto_join = payload["account_auto_join"]
        if "relay_url" in payload:
            cfg.mesh.relay_url = payload["relay_url"]
        if "allowed_callers" in payload:
            cfg.mesh.allowed_callers = payload["allowed_callers"]
        if "tags" in payload:
            cfg.mesh.tags = payload["tags"]
        if "display_name" in payload:
            cfg.mesh.display_name = payload["display_name"]
        save_config(cfg, cfg_path)
        console.print("[green]✓[/green] Saved mesh config (takes effect on next `mira gateway`).")
        return

    if status != 200:
        console.print(f"[red]Error ({status}): {data.get('message') or data.get('error')}[/red]")
        raise typer.Exit(1)
    console.print(
        f"[green]✓[/green] Updated live `mira gateway` mesh config: "
        f"state={data.get('state')}, hub_running={bool((data.get('hub') or {}).get('running'))}, "
        f"allow_inbound={data.get('allow_inbound_tools')}"
    )


@mesh_app.command("pair")
def mesh_pair(
    ttl: int = typer.Option(300, "--ttl", help="Pairing code lifetime in seconds"),
    enable_hub: bool = typer.Option(
        False,
        "--enable-hub",
        help="Automatically enable the embedded Mesh Hub on the running gateway if not yet enabled",
    ),
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Generate a one-time pairing code from the running local Mesh Hub."""
    try:
        if enable_hub:
            cfg_status, cfg_data = _gateway_request(
                "PUT",
                "/api/mesh/config",
                config_path=config,
                gateway_url=gateway_url,
                json_body={"hub_enabled": True},
            )
            if cfg_status != 200:
                console.print(
                    f"[red]Error enabling hub ({cfg_status}): "
                    f"{cfg_data.get('message') or cfg_data.get('error')}[/red]"
                )
                raise typer.Exit(1)
        status, data = _gateway_request(
            "POST",
            "/api/mesh/pair",
            config_path=config,
            gateway_url=gateway_url,
            json_body={"ttl_s": ttl},
        )
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from None

    if status != 200:
        msg = data.get("message") or data.get("error")
        if data.get("error") == "hub_not_running":
            msg = f"{msg}. Run `mira mesh pair --enable-hub` or `mira mesh config --hub`."
        console.print(f"[red]Error ({status}): {msg}[/red]")
        raise typer.Exit(1)

    if as_json:
        console.print_json(json.dumps(data))
        return

    console.print(f"Pairing code (expires in {data['ttl_s']}s): [bold yellow]{data['code']}[/bold yellow]")
    console.print(f"Run on another machine:\n  [bold]{data['join_command']}[/bold]")


@mesh_app.command("join")
def mesh_join(
    hub_url: str = typer.Argument(..., help="Mesh Hub WebSocket URL (e.g. ws://192.168.1.10:18795/mesh/ws)"),
    code: str = typer.Option("", "--code", help="One-time pairing code from `mira mesh pair`"),
    token: str = typer.Option("", "--token", help="Static mesh token (alternative to --code)"),
    name: str = typer.Option("", "--name", help="Node ID for this machine"),
    display_name: str = typer.Option("", "--display-name", help="Friendly display name"),
    allow_inbound: bool = typer.Option(
        False,
        "--allow-inbound/--no-allow-inbound",
        help="Allow remote mesh peers to run tools on this machine",
    ),
    tls_ca: str = typer.Option("", "--tls-ca", help="Optional CA certificate path for wss:// hubs"),
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
) -> None:
    """Pair this machine with a LAN Mesh Hub (live-connects if `mira gateway` is running)."""
    if not code.strip() and not token.strip():
        console.print("[red]Error: Provide either --code <PAIR_CODE> or --token <TOKEN>.[/red]")
        raise typer.Exit(1)

    try:
        normalized = normalize_hub_url(hub_url)
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from None

    # Prefer hot-joining the already-running local `mira gateway` so no restart is needed.
    join_payload: dict[str, Any] = {
        "hub_url": normalized,
        "code": code.strip(),
        "token": token.strip(),
        "node_id": name.strip(),
        "display_name": display_name.strip(),
        "allow_inbound_tools": allow_inbound,
        "tls_ca": tls_ca.strip(),
        "persist": True,
    }
    try:
        gw_status, gw_data = _gateway_request(
            "POST",
            "/api/mesh/join",
            config_path=config,
            gateway_url=gateway_url,
            json_body=join_payload,
        )
    except RuntimeError:
        gw_status = 0
        gw_data = {}

    if gw_status == 200:
        console.print(
            f"[green]✓[/green] Paired and connected live gateway node [bold]{gw_data.get('node_id')}[/bold] "
            f"to [cyan]{gw_data.get('hub_url')}[/cyan] (connected={gw_data.get('connected')})"
        )
        return
    if gw_status not in {0, 404}:
        console.print(
            f"[red]Pairing failed ({gw_status}): {gw_data.get('message') or gw_data.get('error')}[/red]"
        )
        raise typer.Exit(1)

    # No local gateway running: pair directly and persist config/credentials for next startup.
    cfg_path = Path(config) if config else None
    cfg = load_config(cfg_path)
    node_id = ensure_node_id(name or cfg.mesh.node_id)
    label = (display_name or cfg.mesh.display_name or socket.gethostname()).strip() or node_id

    hub_id = ""
    final_token = token.strip()
    if code.strip():
        try:
            paired = asyncio.run(
                pair_with_hub(
                    normalized,
                    code=code.strip(),
                    node_id=node_id,
                    display_name=label,
                    tls_ca=tls_ca or cfg.mesh.tls_ca,
                )
            )
        except Exception as exc:
            console.print(f"[red]Pairing failed: {exc}[/red]")
            raise typer.Exit(1) from None
        final_token = paired["token"]
        hub_id = paired["hub_id"]
        node_id = paired["node_id"]

    MeshCredentialStore().save(
        hub_url=normalized,
        node_id=node_id,
        token=final_token,
        hub_id=hub_id,
    )
    cfg.mesh.enabled = True
    cfg.mesh.hub_url = normalized
    cfg.mesh.node_id = node_id
    cfg.mesh.display_name = label
    if allow_inbound:
        cfg.mesh.allow_inbound_tools = True
    if tls_ca:
        cfg.mesh.tls_ca = tls_ca
    save_config(cfg, cfg_path)

    console.print(f"[green]✓[/green] Paired node [bold]{node_id}[/bold] with [cyan]{normalized}[/cyan]")
    console.print("  Start Mira with: [bold]mira gateway[/bold] (or headless `mira gateway --no-ui` / `mira mesh node`)")


@mesh_app.command("status")
def mesh_status(
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Show LAN Mesh status from the running local gateway."""
    try:
        status, data = _gateway_request(
            "GET", "/api/mesh/status", config_path=config, gateway_url=gateway_url
        )
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from None
    if status != 200:
        console.print(f"[red]Error ({status}): {data.get('message') or data.get('error')}[/red]")
        raise typer.Exit(1)
    if as_json:
        console.print_json(json.dumps(data))
        return
    console.print(f"Node ID:      [bold]{data.get('node_id')}[/bold]")
    console.print(f"State:        {data.get('state')} (connected={data.get('connected')})")
    console.print(f"Hub URL:      {data.get('hub_url') or '(none)'}")
    console.print(f"Inbound:      {data.get('allow_inbound_tools')} ({', '.join(data.get('exposed_tools') or [])})")
    console.print(f"Peers:        {data.get('remote_peer_count', 0)} remote / {data.get('peer_count', 0)} total")
    hub_info = data.get("hub") or {}
    if hub_info.get("enabled"):
        console.print(
            f"Embedded Hub: running={hub_info.get('running')} "
            f"({hub_info.get('host')}:{hub_info.get('port')})"
        )
    relay_info = data.get("relay") or {}
    if relay_info:
        console.print(
            f"Account Relay: auto_join={relay_info.get('auto_join')}, "
            f"signed_in={relay_info.get('signed_in')}, "
            f"connected={relay_info.get('connected')} ({relay_info.get('url') or 'default'})"
        )


@mesh_app.command("peers")
def mesh_peers(
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """List online peers in the LAN Mesh."""
    try:
        status, data = _gateway_request(
            "GET", "/api/mesh/peers", config_path=config, gateway_url=gateway_url
        )
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from None
    if status != 200:
        console.print(f"[red]Error ({status}): {data.get('message') or data.get('error')}[/red]")
        raise typer.Exit(1)
    if as_json:
        console.print_json(json.dumps(data))
        return
    table = Table(title="Mira Mesh Peers")
    table.add_column("Node ID", style="cyan")
    table.add_column("Name")
    table.add_column("Via")
    table.add_column("Platform")
    table.add_column("Inbound")
    table.add_column("Tools")
    for peer in data.get("peers") or []:
        caps = peer.get("capabilities") or {}
        nid = peer.get("node_id", "")
        if peer.get("is_self"):
            nid = f"{nid} (self)"
        transport = str(peer.get("transport") or "lan")
        via = f"{transport}+E2EE" if peer.get("e2ee") else transport
        table.add_row(
            nid,
            peer.get("display_name", ""),
            via,
            caps.get("platform", ""),
            "yes" if caps.get("accept_inbound") else "no",
            ", ".join(caps.get("tools") or []),
        )
    console.print(table)


@mesh_app.command("revoke")
def mesh_revoke(
    node_id: str = typer.Argument(..., help="Node ID to revoke from the local Mesh Hub"),
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
) -> None:
    """Revoke a paired node's token and disconnect it from the Hub."""
    try:
        status, data = _gateway_request(
            "DELETE",
            f"/api/mesh/nodes/{node_id}",
            config_path=config,
            gateway_url=gateway_url,
        )
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from None
    if status != 200:
        console.print(f"[red]Error ({status}): {data.get('message') or data.get('error')}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]✓[/green] Revoked mesh node [bold]{node_id}[/bold]")


@mesh_app.command("leave")
def mesh_leave(
    lan_only: bool = typer.Option(
        False,
        "--lan-only",
        help="Leave only the LAN Hub (keep MIRA Account Relay auto-join setting unchanged)",
    ),
    keep_credentials: bool = typer.Option(
        False,
        "--keep-credentials",
        help="Keep stored Hub pairing credentials instead of deleting them",
    ),
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
) -> None:
    """Leave the active LAN Hub / Mesh network and stop any local embedded Hub."""
    scope = "lan" if lan_only else "all"
    try:
        status, data = _gateway_request(
            "POST",
            "/api/mesh/leave",
            config_path=config,
            gateway_url=gateway_url,
            json_body={
                "scope": scope,
                "forget_credentials": not keep_credentials,
            },
        )
        if status == 200:
            console.print("[green]✓[/green] Left the Mira Mesh network")
            return
        console.print(f"[red]Error ({status}): {data.get('message') or data.get('error')}[/red]")
        raise typer.Exit(1)
    except RuntimeError:
        # Fallback when gateway is not running: update config & credentials offline.
        cfg_path = Path(config) if config else None
        cfg = load_config(cfg_path)
        prev_url = (cfg.mesh.hub_url or "").strip()
        if not keep_credentials and prev_url:
            try:
                MeshCredentialStore().remove(prev_url)
            except ValueError:
                pass
        cfg.mesh.enabled = False
        cfg.mesh.hub.enabled = False
        cfg.mesh.hub_url = ""
        cfg.mesh.token = ""
        if scope == "all":
            cfg.mesh.account_auto_join = False
        save_config(cfg, cfg_path)
        console.print("[green]✓[/green] Left the Mira Mesh network (updated local config)")


@mesh_app.command("exec")
def mesh_exec(
    node_id: str = typer.Argument(..., help="Target peer node ID or display name"),
    command: list[str] = typer.Argument(..., help="Shell command to execute on the target peer"),
    working_dir: str | None = typer.Option(None, "--cwd", help="Optional remote working directory"),
    timeout: int = typer.Option(120, "--timeout", help="Timeout in seconds"),
    gateway_url: str | None = typer.Option(None, "--gateway-url", help="Local gateway URL"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
) -> None:
    """Run a shell command on a remote mesh peer via the local gateway."""
    cmd_str = " ".join(command).strip()
    if not cmd_str:
        console.print("[red]Error: Command cannot be empty.[/red]")
        raise typer.Exit(1)
    params: dict[str, Any] = {"command": cmd_str}
    if working_dir:
        params["working_dir"] = working_dir
    try:
        status, data = _gateway_request(
            "POST",
            "/api/mesh/call",
            config_path=config,
            gateway_url=gateway_url,
            json_body={
                "node_id": node_id,
                "tool": "exec",
                "params": params,
                "timeout_s": timeout,
            },
            timeout_s=float(timeout) + 10.0,
        )
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from None
    if status != 200:
        console.print(f"[red]Error ({status}): {data.get('message') or data.get('error')}[/red]")
        raise typer.Exit(1)
    result = data.get("result")
    console.print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))
