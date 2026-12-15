"""Tool schemas, UI manifests and manual calls for the configured MCP servers."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mira_engine.agent.tools.mcp import (
    connect_mcp_session,
    describe_mcp_error,
    mcp_transport,
    resolve_permission,
    sanitize_tool_name,
)
from mira_engine.config import loader
from mira_engine.config.schema import MCPServerConfig
from mira_engine.security import host_policy
from mira_engine.mcp_hub.catalog import startup_timeout


def _connection(name: str) -> MCPServerConfig:
    if host_policy.load_host_policy().mcp_disabled:
        raise PermissionError("MCP servers are disabled by the host policy")
    cfg = loader.load_config(loader.get_config_path()).tools.mcp_servers.get(name)
    if cfg is None:
        raise ValueError(f"MCP server '{name}' is not configured")
    if not cfg.enabled:
        raise PermissionError(f"MCP server '{name}' is disabled")
    return cfg


def ui_manifest(name: str) -> dict[str, Any]:
    cfg = _connection(name)
    raw = cfg.manifest
    source = "config" if raw is not None else None
    if raw is None and cfg.bundle and cfg.cwd:
        candidate = Path(cfg.cwd) / "mira.ui.json"
        if candidate.is_file():
            raw = str(candidate)
    if isinstance(raw, str):
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = loader.get_config_path().parent / path
        path = path.resolve()
        if path.name != "mira.ui.json":
            return {
                "ok": False,
                "server": name,
                "manifest": None,
                "error": "Expected a mira.ui.json manifest",
            }
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "server": name, "manifest": None, "error": str(exc)[:400]}
        if not isinstance(raw, dict):
            return {
                "ok": False,
                "server": name,
                "manifest": None,
                "error": "manifest must be an object",
            }
        source = str(path)
    return {"ok": True, "server": name, "manifest": raw, "source": source}


def _permission(name, cfg, tool):
    enabled = cfg.enabled_tools
    wrapped = f"mcp_{name}_{tool.name}"
    if "*" not in enabled and not {tool.name, wrapped, sanitize_tool_name(wrapped)}.intersection(
        enabled
    ):
        return "blocked"
    return resolve_permission(name, tool, cfg)


def _tool_payload(tool: Any) -> dict[str, Any]:
    """One MCP tool as the UI sees it: schema plus behavior hints."""
    annotations = getattr(tool, "annotations", None)
    if hasattr(annotations, "model_dump"):
        annotations = annotations.model_dump(exclude_none=True)
    return {
        "name": tool.name,
        "description": tool.description or "",
        "input_schema": tool.inputSchema or {"type": "object", "properties": {}},
        "annotations": annotations or {},
    }


def _content_payload(blocks: Any) -> list[dict[str, Any]]:
    """Normalize MCP content blocks so the UI does not import the MCP SDK."""
    from mcp import types

    payload: list[dict[str, Any]] = []
    for block in blocks or []:
        if isinstance(block, types.TextContent):
            payload.append({"type": "text", "text": block.text})
        elif isinstance(block, types.ImageContent):
            payload.append({"type": "image", "mime_type": block.mimeType, "data": block.data})
        elif isinstance(block, types.AudioContent):
            payload.append({"type": "audio", "mime_type": block.mimeType, "data": block.data})
        elif isinstance(block, types.ResourceLink):
            payload.append(
                {
                    "type": "resource_link",
                    "uri": str(block.uri),
                    "name": block.name,
                    "mime_type": getattr(block, "mimeType", None),
                }
            )
        elif isinstance(block, types.EmbeddedResource):
            resource = block.resource
            if isinstance(resource, types.TextResourceContents):
                payload.append(
                    {
                        "type": "resource",
                        "uri": str(resource.uri),
                        "mime_type": resource.mimeType,
                        "text": resource.text,
                    }
                )
            elif isinstance(resource, types.BlobResourceContents):
                payload.append(
                    {
                        "type": "resource",
                        "uri": str(resource.uri),
                        "mime_type": resource.mimeType,
                        "blob": resource.blob,
                    }
                )
            else:
                payload.append({"type": "unknown", "raw": str(resource)[:2000]})
        else:
            payload.append({"type": "unknown", "raw": str(block)[:2000]})
    return payload


async def _listed(session):
    result = await session.list_tools()
    tools = list(result.tools)
    while result.nextCursor:
        result = await session.list_tools(cursor=result.nextCursor)
        tools.extend(result.tools)
    return tools


async def list_tools(
    name: str, *, timeout: float | None = None, include_disabled: bool = False
) -> dict[str, Any]:
    cfg = _connection(name)
    timeout = startup_timeout(cfg, 60.0) if timeout is None else timeout
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout), AsyncExitStack() as stack:
            session = await connect_mcp_session(cfg, stack)
            tools = await _listed(session)
        return {
            "ok": True,
            "server": name,
            "transport": mcp_transport(cfg),
            "timeout": cfg.tool_timeout,
            "tools": [
                {**_tool_payload(t), "permission": policy}
                for t in tools
                if (policy := _permission(name, cfg, t)) != "blocked" or include_disabled
            ],
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        return {"ok": False, "server": name, "tools": [], "error": describe_mcp_error(exc)}


async def call_tool(
    name: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    timeout: float | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    cfg = _connection(name)
    timeout = min(timeout, cfg.tool_timeout) if timeout is not None else cfg.tool_timeout
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout), AsyncExitStack() as stack:
            session = await connect_mcp_session(cfg, stack)
            definition = next((t for t in await _listed(session) if t.name == tool), None)
            if definition is None:
                return {
                    "ok": False,
                    "server": name,
                    "tool": tool,
                    "is_error": True,
                    "content": [],
                    "error": f"Unknown tool: {tool}",
                }
            permission = _permission(name, cfg, definition)
            allowed = permission != "blocked" and (permission != "confirm" or confirmed)
            if allowed:
                result = await session.call_tool(tool, arguments=arguments)
        if not allowed:
            raise PermissionError(f"MCP tool '{tool}' is blocked or requires confirmation")
    except PermissionError:
        raise
    except TimeoutError:
        return {
            "ok": False,
            "server": name,
            "tool": tool,
            "is_error": True,
            "content": [],
            "error": f"tool call timed out after {timeout:g}s",
        }
    except Exception as exc:
        return {
            "ok": False,
            "server": name,
            "tool": tool,
            "is_error": True,
            "content": [],
            "error": describe_mcp_error(exc),
        }
    is_error = bool(getattr(result, "isError", False))
    content = _content_payload(getattr(result, "content", []))
    payload = {
        "ok": not is_error,
        "server": name,
        "tool": tool,
        "is_error": is_error,
        "content": content,
        "structured": getattr(result, "structuredContent", None),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    if is_error:
        message = next(
            (
                block["text"]
                for block in content
                if block.get("type") == "text" and block.get("text")
            ),
            "",
        )
        payload["error"] = (message or "tool returned an error")[:800]
    return payload
