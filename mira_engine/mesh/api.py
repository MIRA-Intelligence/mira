"""aiohttp management routes for Mira LAN Mesh (``/api/mesh/*``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiohttp import web

from mira_engine.config import loader as config_loader
from mira_engine.mesh.client import MeshCallError

if TYPE_CHECKING:
    from mira_engine.mesh.runtime import MeshRuntime


def _error(code: str, message: str, status: int) -> web.Response:
    return web.json_response({"error": code, "message": message}, status=status)


def _status_for_mesh_error(code: str) -> int:
    return {
        "hub_not_running": 409,
        "hub_unreachable": 502,
        "disconnected": 503,
        "peer_offline": 404,
        "forbidden": 403,
        "unauthorized": 401,
        "pair_code_invalid": 401,
        "tool_not_exposed": 403,
        "invalid_frame": 400,
        "timeout": 504,
    }.get(code, 500)


class MeshHttpApi:
    """HTTP management endpoints mounted on the loopback UI gateway."""

    def __init__(self, runtime: "MeshRuntime | None" = None) -> None:
        self._runtime = runtime

    def set_runtime(self, runtime: "MeshRuntime | None") -> None:
        self._runtime = runtime

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/api/mesh/status", self._handle_status)
        app.router.add_put("/api/mesh/config", self._handle_update_config)
        app.router.add_get("/api/mesh/peers", self._handle_peers)
        app.router.add_post("/api/mesh/pair", self._handle_pair)
        app.router.add_post("/api/mesh/join", self._handle_join)
        app.router.add_post("/api/mesh/leave", self._handle_leave)
        app.router.add_get("/api/mesh/nodes", self._handle_list_nodes)
        app.router.add_delete("/api/mesh/nodes/{node_id}", self._handle_revoke_node)
        app.router.add_post("/api/mesh/call", self._handle_call)

    def _require_runtime(self) -> tuple["MeshRuntime | None", web.Response | None]:
        if self._runtime is None:
            return None, _error("mesh_unavailable", "Mesh runtime is not attached to this gateway", 503)
        return self._runtime, None

    async def _handle_status(self, _request: web.Request) -> web.Response:
        if self._runtime is None:
            return web.json_response(
                {
                    "enabled": False,
                    "connected": False,
                    "state": "disabled",
                    "peer_count": 0,
                    "remote_peer_count": 0,
                    "hub": {"enabled": False, "running": False},
                }
            )
        return web.json_response(self._runtime.status())

    async def _handle_update_config(self, request: web.Request) -> web.Response:
        runtime, err = self._require_runtime()
        if err is not None or runtime is None:
            return err or _error("mesh_unavailable", "Mesh unavailable", 503)
        try:
            body = await request.json()
        except Exception:
            return _error("bad_request", "Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _error("bad_request", "Request body must be a JSON object", 400)

        hub_port = body.get("hub_port")
        if hub_port is not None and (not isinstance(hub_port, int) or not (1 <= hub_port <= 65535)):
            return _error("bad_request", "hub_port must be an integer between 1 and 65535", 400)
        for key in ("enabled", "hub_enabled", "allow_inbound_tools", "allow_vault_access", "account_auto_join"):
            if key in body and body[key] is not None and not isinstance(body[key], bool):
                return _error("bad_request", f"{key} must be a boolean", 400)
        for key in ("allowed_callers", "exposed_tools", "tags"):
            if key in body and body[key] is not None and not isinstance(body[key], list):
                return _error("bad_request", f"{key} must be a list of strings", 400)

        try:
            status = await runtime.update_config(
                enabled=body.get("enabled"),
                hub_enabled=body.get("hub_enabled"),
                hub_host=body.get("hub_host"),
                hub_port=hub_port,
                allow_inbound_tools=body.get("allow_inbound_tools"),
                allow_vault_access=body.get("allow_vault_access"),
                account_auto_join=body.get("account_auto_join"),
                relay_url=body.get("relay_url") if isinstance(body.get("relay_url"), str) else None,
                allowed_callers=body.get("allowed_callers"),
                exposed_tools=body.get("exposed_tools"),
                tags=body.get("tags"),
                display_name=body.get("display_name"),
            )
        except MeshCallError as exc:
            return _error(exc.code, exc.message, _status_for_mesh_error(exc.code))

        if bool(body.get("persist", True)):
            try:
                cfg = config_loader.load_config()
                if body.get("enabled") is not None:
                    cfg.mesh.enabled = bool(body["enabled"])
                if body.get("hub_enabled") is not None:
                    cfg.mesh.hub.enabled = bool(body["hub_enabled"])
                    if body["hub_enabled"]:
                        cfg.mesh.enabled = True
                if isinstance(body.get("hub_host"), str) and body["hub_host"].strip():
                    cfg.mesh.hub.host = body["hub_host"].strip()
                if hub_port is not None:
                    cfg.mesh.hub.port = hub_port
                if body.get("allow_inbound_tools") is not None:
                    cfg.mesh.allow_inbound_tools = bool(body["allow_inbound_tools"])
                if body.get("allow_vault_access") is not None:
                    cfg.mesh.allow_vault_access = bool(body["allow_vault_access"])
                if body.get("account_auto_join") is not None:
                    cfg.mesh.account_auto_join = bool(body["account_auto_join"])
                if isinstance(body.get("relay_url"), str):
                    cfg.mesh.relay_url = body["relay_url"].strip()
                if body.get("allowed_callers") is not None:
                    cfg.mesh.allowed_callers = [
                        c.strip() for c in body["allowed_callers"] if isinstance(c, str) and c.strip()
                    ]
                if body.get("exposed_tools") is not None:
                    cfg.mesh.exposed_tools = [
                        t.strip() for t in body["exposed_tools"] if isinstance(t, str) and t.strip()
                    ]
                if body.get("tags") is not None:
                    cfg.mesh.tags = [
                        t.strip() for t in body["tags"] if isinstance(t, str) and t.strip()
                    ]
                if isinstance(body.get("display_name"), str):
                    cfg.mesh.display_name = body["display_name"].strip()
                config_loader.save_config(cfg)
            except Exception:
                pass

        return web.json_response(status)

    async def _handle_peers(self, request: web.Request) -> web.Response:
        if self._runtime is None:
            return web.json_response({"self_node_id": "", "peers": []})
        include_self = request.query.get("include_self", "1").lower() not in {"0", "false", "no"}
        self_id = self._runtime.node_id
        peers = [
            {
                **peer.to_dict(),
                "is_self": peer.node_id == self_id,
                "transport": transport,
                "e2ee": bool(peer.capabilities.e2ee_pubkey),
            }
            for peer, transport in self._runtime.list_peers_with_transport(include_self=include_self)
        ]
        return web.json_response({"self_node_id": self_id, "peers": peers})

    async def _handle_pair(self, request: web.Request) -> web.Response:
        runtime, err = self._require_runtime()
        if err is not None or runtime is None:
            return err or _error("mesh_unavailable", "Mesh unavailable", 503)
        body: dict[str, Any] = {}
        if request.can_read_body:
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:
                return _error("bad_request", "Invalid JSON body", 400)
        ttl_s = body.get("ttl_s")
        if ttl_s is not None and (not isinstance(ttl_s, int) or ttl_s < 10 or ttl_s > 3600):
            return _error("bad_request", "ttl_s must be an integer between 10 and 3600", 400)
        try:
            payload = runtime.create_pair_code(ttl_s=ttl_s)
        except MeshCallError as exc:
            return _error(exc.code, exc.message, _status_for_mesh_error(exc.code))
        return web.json_response(payload)

    async def _handle_join(self, request: web.Request) -> web.Response:
        runtime, err = self._require_runtime()
        if err is not None or runtime is None:
            return err or _error("mesh_unavailable", "Mesh unavailable", 503)
        try:
            body = await request.json()
        except Exception:
            return _error("bad_request", "Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _error("bad_request", "Request body must be a JSON object", 400)

        hub_url = str(body.get("hub_url") or "").strip()
        if not hub_url:
            return _error("bad_request", "hub_url is required", 400)
        code = str(body.get("code") or "").strip()
        token = str(body.get("token") or "").strip()
        node_id = str(body.get("node_id") or "").strip()
        display_name = str(body.get("display_name") or "").strip()
        tls_ca = str(body.get("tls_ca") or "").strip()
        allow_inbound = body.get("allow_inbound_tools")
        if allow_inbound is not None and not isinstance(allow_inbound, bool):
            return _error("bad_request", "allow_inbound_tools must be a boolean", 400)
        persist = bool(body.get("persist", True))

        try:
            result = await runtime.join_hub(
                hub_url=hub_url,
                code=code,
                token=token,
                node_id=node_id,
                display_name=display_name,
                allow_inbound_tools=allow_inbound,
                tls_ca=tls_ca,
            )
        except (MeshCallError, ValueError) as exc:
            err_code = exc.code if isinstance(exc, MeshCallError) else "bad_request"
            return _error(err_code, str(exc), _status_for_mesh_error(err_code))

        if persist:
            try:
                cfg = config_loader.load_config()
                cfg.mesh.enabled = True
                cfg.mesh.hub_url = result["hub_url"]
                cfg.mesh.node_id = result["node_id"]
                if display_name:
                    cfg.mesh.display_name = display_name
                if allow_inbound is not None:
                    cfg.mesh.allow_inbound_tools = allow_inbound
                if tls_ca:
                    cfg.mesh.tls_ca = tls_ca
                config_loader.save_config(cfg)
            except Exception:
                pass

        return web.json_response(result)

    async def _handle_leave(self, request: web.Request) -> web.Response:
        runtime, err = self._require_runtime()
        if err is not None or runtime is None:
            return err or _error("mesh_unavailable", "Mesh unavailable", 503)
        body: dict[str, Any] = {}
        if request.can_read_body:
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
                elif parsed is not None:
                    return _error("bad_request", "Request body must be a JSON object", 400)
            except Exception:
                return _error("bad_request", "Invalid JSON body", 400)

        scope = str(body.get("scope") or "all").strip().lower()
        if scope not in {"all", "lan"}:
            return _error("bad_request", "scope must be 'all' or 'lan'", 400)
        forget_credentials = body.get("forget_credentials", True)
        if not isinstance(forget_credentials, bool):
            return _error("bad_request", "forget_credentials must be a boolean", 400)
        persist = body.get("persist", True)
        if not isinstance(persist, bool):
            return _error("bad_request", "persist must be a boolean", 400)

        try:
            result = await runtime.leave_mesh(
                scope=scope,
                forget_credentials=forget_credentials,
            )
        except (MeshCallError, ValueError) as exc:
            err_code = exc.code if isinstance(exc, MeshCallError) else "bad_request"
            return _error(err_code, str(exc), _status_for_mesh_error(err_code))

        if persist:
            try:
                cfg = config_loader.load_config()
                cfg.mesh.enabled = False
                cfg.mesh.hub.enabled = False
                cfg.mesh.hub_url = ""
                cfg.mesh.token = ""
                if scope == "all":
                    cfg.mesh.account_auto_join = False
                config_loader.save_config(cfg)
            except Exception:
                pass

        return web.json_response(result)

    async def _handle_list_nodes(self, _request: web.Request) -> web.Response:
        runtime, err = self._require_runtime()
        if err is not None or runtime is None:
            return err or _error("mesh_unavailable", "Mesh unavailable", 503)
        try:
            nodes = runtime.list_paired_nodes()
        except MeshCallError as exc:
            return _error(exc.code, exc.message, _status_for_mesh_error(exc.code))
        return web.json_response({"nodes": nodes})

    async def _handle_revoke_node(self, request: web.Request) -> web.Response:
        runtime, err = self._require_runtime()
        if err is not None or runtime is None:
            return err or _error("mesh_unavailable", "Mesh unavailable", 503)
        node_id = request.match_info.get("node_id", "").strip()
        if not node_id:
            return _error("bad_request", "node_id is required", 400)
        try:
            revoked = await runtime.revoke_node(node_id)
        except MeshCallError as exc:
            return _error(exc.code, exc.message, _status_for_mesh_error(exc.code))
        if not revoked:
            return _error("not_found", f"Node '{node_id}' is not paired or connected", 404)
        return web.json_response({"ok": True, "node_id": node_id})

    async def _handle_call(self, request: web.Request) -> web.Response:
        runtime, err = self._require_runtime()
        if err is not None or runtime is None:
            return err or _error("mesh_unavailable", "Mesh unavailable", 503)
        try:
            body = await request.json()
        except Exception:
            return _error("bad_request", "Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _error("bad_request", "Request body must be a JSON object", 400)
        node_id = str(body.get("node_id") or "").strip()
        tool = str(body.get("tool") or "").strip()
        params = body.get("params")
        timeout_s = body.get("timeout_s")
        if not node_id or not tool or not isinstance(params, dict):
            return _error("bad_request", "node_id, tool, and params object are required", 400)
        try:
            result = await runtime.call_tool(
                node_id=node_id,
                tool=tool,
                params=params,
                timeout_s=float(timeout_s) if isinstance(timeout_s, (int, float)) else None,
            )
        except MeshCallError as exc:
            return _error(exc.code, exc.message, _status_for_mesh_error(exc.code))
        return web.json_response({"ok": True, "result": result})
