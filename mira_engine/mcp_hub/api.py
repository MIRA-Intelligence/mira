"""aiohttp routes for the UI's MCP page (``/api/mcp``)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

from aiohttp import web
from loguru import logger

from mira_engine.agent.tools.mcp import mcp_status_snapshot, mcp_transport, open_mcp_session
from mira_engine.config import loader as config_loader
from mira_engine.config.schema import Config, MCPServerConfig
from mira_engine.security import host_policy

from .catalog import build_server_config, catalog_entry, catalog_payload

AuditFn = Callable[[str, dict[str, Any]], None]
ConfigUpdatedFn = Callable[[Config], Awaitable[None]]

# Wrapped tool names are ``mcp_<server>_<tool>``; providers accept [A-Za-z0-9_-]{1,64}.
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# First runs of npx/uvx download the package, so a test may take a while.
TEST_TIMEOUT_S = 120
# Fields a PATCH may change; everything else in the config is left as is.
_EDITABLE = {"command", "args", "url", "tool_timeout", "enabled_tools"}


def _error(message: str, status: int, **extra: Any) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


def _server_payload(name: str, cfg: MCPServerConfig, status: dict[str, Any] | None) -> dict[str, Any]:
    """One installed server for the UI. Env and header values may hold secrets: only keys go out."""
    if not cfg.enabled:
        state = {"state": "disabled", "tools": [], "error": ""}
    else:
        # No status yet: the agent connects MCP servers on the next turn.
        state = status or {"state": "idle", "tools": [], "error": ""}
    entry = catalog_entry(cfg.catalog_id) if cfg.catalog_id else None
    return {
        "name": name,
        "catalog_id": cfg.catalog_id,
        "icon": entry["icon"] if entry else "",
        "description": entry["description"] if entry else None,
        "homepage": entry["homepage"] if entry else "",
        "enabled": cfg.enabled,
        "transport": mcp_transport(cfg) or "",
        "command": cfg.command,
        "args": list(cfg.args),
        "url": cfg.url,
        "env_keys": sorted(cfg.env),
        "header_keys": sorted(cfg.headers),
        "tool_timeout": cfg.tool_timeout,
        "enabled_tools": list(cfg.enabled_tools),
        "status": state,
    }


class McpHttpApi:
    def __init__(
        self,
        *,
        on_config_updated: ConfigUpdatedFn | None = None,
        audit: AuditFn | None = None,
    ):
        self._on_config_updated = on_config_updated
        self._audit = audit or (lambda action, details: None)
        self._write_lock = asyncio.Lock()

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/api/mcp", self.overview)
        app.router.add_post("/api/mcp/servers", self.install)
        app.router.add_patch("/api/mcp/servers/{name}", self.update)
        app.router.add_delete("/api/mcp/servers/{name}", self.uninstall)
        app.router.add_post("/api/mcp/servers/{name}/test", self.test)

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError, ValueError):
            raise web.HTTPBadRequest(text='{"error":"invalid JSON"}', content_type="application/json")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text='{"error":"JSON body must be an object"}', content_type="application/json")
        return body

    @staticmethod
    def _locked() -> bool:
        return host_policy.load_host_policy().mcp_disabled

    def _payload(self, config: Config) -> dict[str, Any]:
        statuses = mcp_status_snapshot()
        servers = [
            _server_payload(name, cfg, statuses.get(name))
            for name, cfg in config.tools.mcp_servers.items()
        ]
        return {"servers": servers, "catalog": catalog_payload(), "locked": self._locked()}

    async def _mutate(self, action: str, details: dict[str, Any], change: Callable[[Config], None]) -> web.Response:
        """Load config.json, apply ``change``, save it and reload the agent's MCP servers."""
        if self._locked():
            return _error(
                "MCP servers are disabled by the host policy",
                403,
                code=host_policy.PolicyLockedError.code,
            )
        async with self._write_lock:
            config_path = config_loader.get_config_path().expanduser().resolve()
            config = config_loader.load_config(config_path)
            try:
                change(config)
            except KeyError as exc:
                return _error(str(exc.args[0]), 404)
            except ValueError as exc:
                return _error(str(exc), 400)
            try:
                config_loader.save_config(config, config_path)
            except OSError as exc:
                logger.warning("Failed to save MCP servers to {}: {}", config_path, exc)
                return _error(f"failed to save config: {exc}", 500)
            self._audit(action, details)
            if self._on_config_updated is not None:
                try:
                    await self._on_config_updated(config)
                except Exception as exc:
                    logger.exception("Failed to apply MCP server change")
                    return _error(f"saved, but failed to apply: {exc}", 500)
            return web.json_response(self._payload(config))

    async def overview(self, request: web.Request) -> web.Response:
        config = config_loader.load_config(config_loader.get_config_path().expanduser().resolve())
        return web.json_response(self._payload(config))

    async def install(self, request: web.Request) -> web.Response:
        """Install from the catalog (``catalog_id`` + ``inputs``) or a custom ``server`` config."""
        body = await self._json(request)
        catalog_id = str(body.get("catalog_id") or "").strip()
        name = str(body.get("name") or catalog_id).strip()
        if not _NAME.match(name):
            return _error("name must be 1-32 letters, digits, '-' or '_', starting with a letter or digit", 400)

        if catalog_id:
            entry = catalog_entry(catalog_id)
            if entry is None:
                return _error(f"unknown catalog entry: {catalog_id}", 404)
            inputs = body.get("inputs") or {}
            if not isinstance(inputs, dict):
                return _error("inputs must be an object", 400)
            try:
                server = build_server_config(entry, inputs)
            except ValueError as exc:
                return _error(str(exc), 400)
        else:
            raw = body.get("server")
            if not isinstance(raw, dict):
                return _error("either catalog_id or server is required", 400)
            try:
                server = MCPServerConfig.model_validate(raw)
            except ValueError as exc:
                return _error(f"invalid server config: {exc}", 400)
            if mcp_transport(server) is None:
                return _error("server needs a command or a url", 400)

        def change(config: Config) -> None:
            if name in config.tools.mcp_servers:
                raise ValueError(f"an MCP server named '{name}' is already installed")
            config.tools.mcp_servers[name] = server

        return await self._mutate(
            "api_mcp_server_installed",
            {"name": name, "catalog_id": catalog_id, "transport": mcp_transport(server)},
            change,
        )

    async def update(self, request: web.Request) -> web.Response:
        """Enable/disable a server, or change its launch fields, env or headers.

        ``env`` and ``headers`` merge into the existing values; a ``null`` value removes the key.
        """
        name = request.match_info["name"]
        body = await self._json(request)

        def merge(current: dict[str, str], patch: Any, field: str) -> dict[str, str]:
            if not isinstance(patch, dict):
                raise ValueError(f"{field} must be an object")
            merged = dict(current)
            for key, value in patch.items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[str(key)] = str(value)
            return merged

        def change(config: Config) -> None:
            cfg = config.tools.mcp_servers.get(name)
            if cfg is None:
                raise KeyError(f"no MCP server named '{name}'")
            data = cfg.model_dump()
            if "enabled" in body:
                data["enabled"] = bool(body["enabled"])
            for field in _EDITABLE & body.keys():
                data[field] = body[field]
            if "env" in body:
                data["env"] = merge(cfg.env, body["env"], "env")
            if "headers" in body:
                data["headers"] = merge(cfg.headers, body["headers"], "headers")
            updated = MCPServerConfig.model_validate(data)
            if mcp_transport(updated) is None:
                raise ValueError("server needs a command or a url")
            config.tools.mcp_servers[name] = updated

        return await self._mutate(
            "api_mcp_server_updated",
            {"name": name, "fields": sorted(body.keys())},
            change,
        )

    async def uninstall(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]

        def change(config: Config) -> None:
            if config.tools.mcp_servers.pop(name, None) is None:
                raise KeyError(f"no MCP server named '{name}'")

        return await self._mutate("api_mcp_server_removed", {"name": name}, change)

    async def test(self, request: web.Request) -> web.Response:
        """Start the server on its own, list what it offers, then stop it again."""
        name = request.match_info["name"]
        config = config_loader.load_config(config_loader.get_config_path().expanduser().resolve())
        cfg = config.tools.mcp_servers.get(name)
        if cfg is None:
            return _error(f"no MCP server named '{name}'", 404)
        result = await probe_server(cfg, timeout=TEST_TIMEOUT_S)
        self._audit("api_mcp_server_tested", {"name": name, "ok": result["ok"]})
        return web.json_response(result)


async def probe_server(cfg: MCPServerConfig, *, timeout: float) -> dict[str, Any]:
    """Connect to one server and list its tools: ``{ok, tools, error}``."""
    stack = AsyncExitStack()
    try:
        async with asyncio.timeout(timeout):
            session = await open_mcp_session(cfg, stack)
            listed = await session.list_tools()
        tools = [
            {"name": tool.name, "description": (tool.description or "").strip()}
            for tool in listed.tools
        ]
        return {"ok": True, "tools": tools, "error": ""}
    except TimeoutError:
        return {"ok": False, "tools": [], "error": f"no answer within {timeout:g}s"}
    except Exception as exc:
        return {"ok": False, "tools": [], "error": _describe(exc)}
    finally:
        try:
            await stack.aclose()
        except (RuntimeError, BaseExceptionGroup, Exception):
            pass  # MCP SDK cancel scope cleanup is noisy but harmless


def _describe(exc: BaseException) -> str:
    """Unwrap anyio exception groups so the UI shows the real cause (e.g. command not found)."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"
