"""The MCP servers this build knows about, as the UI and the agent see them.

There is one: ``segmentation``. It owns the whole job — installing and removing
the TotalSegmentator tool environment under MIRA's own directory, browsing the
task catalogue, segmenting one image, and running a cohort with progress,
cancel and resume. Upstream's own ``totseg_mcp`` is deliberately *not*
registered as a second server: its capabilities are part of ours, and two
entries would mean two overlapping tool sets, two timeouts and two things to
keep installed.

``LEGACY_SERVER_NAMES`` is the migration path for a config written before that
decision.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

from loguru import logger

BUNDLED_SERVERS: tuple[dict[str, str], ...] = (
    {
        "name": "segmentation",
        "title": "TotalSegmentator",
        "description": (
            "TotalSegmentator MCP for medical image segmentation: install or remove the tool "
            "environment, browse tasks and classes, and let the agent segment one image or a "
            "whole cohort from chat."
        ),
        "install": "mira mcp install segmentation",
    },
)

#: Server names a previous build registered, now folded into ``segmentation``.
LEGACY_SERVER_NAMES: tuple[str, ...] = ("TotalSegmentator",)


def _config_entry(name: str) -> dict[str, Any] | None:
    from mira_engine.config.loader import load_config

    servers = getattr(load_config().tools, "mcp_servers", {}) or {}
    entry = servers.get(name)
    if entry is None:
        return None
    # Camel-case, like the config file on disk and like the MCP client reads it:
    # the config page shows entry.toolTimeout and entry.env.
    if hasattr(entry, "model_dump"):
        return entry.model_dump(by_alias=True)
    return dict(entry)


def migrate_legacy_servers() -> list[str]:
    """Drop config entries that are now part of ``segmentation``.

    Idempotent and cheap (a config read when there is nothing to do). Called
    wherever registered servers are about to be used, so neither the agent nor
    the config page ever sees two overlapping tool sets.
    """
    from mira_engine.config.loader import load_config, save_config

    config = load_config()
    servers = dict(getattr(config.tools, "mcp_servers", {}) or {})
    dropped = [name for name in LEGACY_SERVER_NAMES if name in servers]
    if not dropped:
        return []
    for name in dropped:
        servers.pop(name, None)
    config.tools.mcp_servers = servers
    save_config(config)
    logger.info("MCP: folded {} into 'segmentation'", ", ".join(dropped))
    return dropped


def _segmentation_status(refresh: bool = False) -> dict[str, Any]:
    """Everything the Segmentation card needs: capability, install state, plan."""
    from mira_mcps.segmentation import environment, setup

    report = environment.scan(refresh=refresh)
    # tail=0: this blob is polled often and carries no log; the host-level
    # /api/segmentation/setup endpoint is what the UI reads for the log and percent.
    state = setup.read_state(tail=0)
    if not state.get("version"):
        # The worker records the version it installed; before it got there (or for
        # runs from an older build) fall back to what the scan just found.
        state["version"] = report.version
    return {
        "available": report.installed,
        "version": report.version,
        "python": report.python,
        "mcp_command": report.mcp_command,
        # True when the install we found is the one MIRA made and can remove.
        "managed": report.managed,
        "source": report.source,
        "device": report.device,
        "hardware": report.hardware,
        "weights": report.weights,
        "license": report.license,
        "disk": report.disk,
        "usage": report.usage,
        "summary": report.summary(),
        "install_state": state,
        "install_plan": setup.install_plan(),
        # Weights and license an install could reuse, so the page can offer it.
        "adoptable": setup.adoptable_install(),
        "warnings": list(report.warnings),
    }


_STATUS_PROVIDERS: dict[str, Callable[..., dict[str, Any]]] = {
    "segmentation": _segmentation_status,
}


def _manifest_page_metadata(name: str) -> dict[str, Any]:
    """Localized title/description from an optional ``mira.ui.json``."""
    try:
        manifest = ui_manifest(name).get("manifest") or {}
    except Exception:
        return {}
    if not isinstance(manifest, dict):
        return {}
    metadata: dict[str, Any] = {}
    for key in ("title", "description"):
        value = manifest.get(key)
        if isinstance(value, dict):
            localized = {
                lang: str(value[lang]) for lang in ("zh", "en") if value.get(lang)
            }
            if localized:
                metadata[f"{key}_i18n"] = localized
    return metadata


def list_servers(*, refresh: bool = False, status: bool = True) -> list[dict[str, Any]]:
    """Every known server with its registration and readiness.

    ``refresh`` forces the environment scan (the 600 s cache otherwise), which is
    what the config page wants right after an install finishes. ``status=False``
    skips those capability probes entirely: the config page uses it for a fast
    first paint and fills the chips in with a second request.
    """
    from mira_engine.config.loader import load_config

    configured = dict(getattr(load_config().tools, "mcp_servers", {}) or {})
    servers: list[dict[str, Any]] = []
    bundled_names: set[str] = set()
    for spec in BUNDLED_SERVERS:
        name = spec["name"]
        bundled_names.add(name)
        entry = _config_entry(name)
        metadata = _manifest_page_metadata(name)
        provider = _STATUS_PROVIDERS.get(name)
        status_data = provider(refresh) if provider and status else {}
        available = bool(status_data.get("available"))
        servers.append(
            {
                **spec,
                "title": (metadata.get("title_i18n") or {}).get("en") or spec["title"],
                "description": (
                    (metadata.get("description_i18n") or {}).get("en")
                    or spec["description"]
                ),
                **metadata,
                "bundled": True,
                "registered": entry is not None,
                "entry": entry,
                "available": available,
                "ready": entry is not None and available,
                # The probe was deliberately skipped: render the card now and
                # let the follow-up request replace this with real status.
                "status_pending": bool(provider) and not status,
                **status_data,
            }
        )

    # Everything the user added or wrote by hand. No status probe: the page's
    # "test connection" button is the check, and it works for any transport.
    for name in sorted(configured):
        if name in bundled_names:
            continue
        entry = configured[name]
        entry_data = (
            entry.model_dump(by_alias=True)
            if hasattr(entry, "model_dump")
            else dict(entry)
        )
        metadata = _manifest_page_metadata(name)
        servers.append(
            {
                "name": name,
                "title": (metadata.get("title_i18n") or {}).get("en") or name,
                "description": (
                    (metadata.get("description_i18n") or {}).get("en")
                    or entry_data.get("description")
                    or "User-configured MCP server"
                ),
                **metadata,
                "bundled": False,
                "registered": True,
                "entry": entry_data,
                "ready": True,
                "available": True,
            }
        )
    return servers


def server_command(name: str) -> tuple[str, list[str]]:
    """How the engine should launch a server (development vs frozen build)."""
    import sys

    if name == "segmentation":
        if getattr(sys, "frozen", False):
            # The desktop bundle's entry point is the engine CLI, which forwards.
            return sys.executable, ["mcp", "segmentation"]
        return sys.executable, ["-m", "mira_mcps.segmentation"]

    raise ValueError(f"unknown MCP server '{name}'")


def _entry_for(
    name: str,
    *,
    force: bool,
    env_overrides: dict[str, str] | None = None,
    tool_timeout: int | None = None,
    permission: str | None = None,
    permission_overrides: dict[str, str] | None = None,
    enabled_tools: list[str] | None = None,
    manifest: Any = None,
) -> dict[str, Any]:
    from mira_mcps.segmentation import environment

    from mira_engine.config.schema import MCPServerConfig

    command, args = server_command(name)
    # The workers behind this server allow up to an hour for a DICOM conversion,
    # so the client must not give up on prepare_inputs long before they do.
    timeout = 3600
    # The home of the install the server will use: MIRA's own tool home when it
    # manages one, otherwise wherever the foreign install keeps its state.
    home = environment.install_home(environment.scan())
    env: dict[str, str] = {"MIRA_PROJECTS_ROOT": str(Path("~/.mira/workspace").expanduser())}
    # Pin the tool's state (license, weights) for the server and everything it
    # spawns. A MIRA install keeps it inside its own directory.
    env["TOTALSEG_HOME_DIR"] = str(home)
    # A stdio child gets only the env we pass. Weight downloads often need the
    # proxy the shell uses, so carry the proxy variables over explicitly.
    for key in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    ):
        value = os.environ.get(key)
        if value:
            env[key] = value
    if env_overrides:
        env = {**env, **{key: value for key, value in env_overrides.items() if value}}
    # Re-registering (an install, a backend switch) must not silently wipe the
    # policies the user set on the config page.
    existing = _config_entry(name) or {}
    entry = MCPServerConfig(
        type="stdio",
        description=str(existing.get("description") or ""),
        command=command,
        args=args,
        env=env,
        tool_timeout=int(tool_timeout) if tool_timeout else timeout,
        permission=permission or existing.get("permission") or "auto",
        permission_overrides=(
            permission_overrides
            if permission_overrides is not None
            else dict(existing.get("permissionOverrides") or {})
        ),
        enabled_tools=(
            enabled_tools
            if enabled_tools is not None
            else list(existing.get("enabledTools") or ["*"])
        ),
        manifest=manifest if manifest is not None else existing.get("manifest"),
    )
    return {"entry": entry.model_dump(), "server": entry}


def register(
    name: str,
    *,
    force: bool = False,
    env_overrides: dict[str, str] | None = None,
    tool_timeout: int | None = None,
    permission: str | None = None,
    permission_overrides: dict[str, str] | None = None,
    enabled_tools: list[str] | None = None,
    manifest: Any = None,
) -> dict[str, Any]:
    """Write a known server's entry into the engine config (idempotent).

    ``env_overrides`` lets the config page keep the user's own values (weights
    directory, license, a pinned interpreter) on top of what we detect.
    """
    from mira_engine.config.loader import load_config, save_config

    spec = next((item for item in BUNDLED_SERVERS if item["name"] == name), None)
    if spec is None:
        raise ValueError(f"unknown MCP server '{name}'")

    config = load_config()
    servers = dict(getattr(config.tools, "mcp_servers", {}) or {})
    if (
        name in servers
        and not force
        and not env_overrides
        and not tool_timeout
        and permission is None
        and permission_overrides is None
        and enabled_tools is None
        and manifest is None
    ):
        return {
            "name": name,
            "changed": False,
            "reason": "already registered (use force to overwrite)",
            "config_path": str(config_path()),
        }

    payload = _entry_for(
        name,
        force=force,
        env_overrides=env_overrides,
        tool_timeout=tool_timeout,
        permission=permission,
        permission_overrides=permission_overrides,
        enabled_tools=enabled_tools,
        manifest=manifest,
    )
    servers[name] = payload["server"]
    config.tools.mcp_servers = servers
    save_config(config)
    return {
        "name": name,
        "changed": True,
        "config_path": str(config_path()),
        "entry": payload["entry"],
    }


def unregister(name: str) -> dict[str, Any]:
    """Drop a server's entry from the engine config."""
    from mira_engine.config.loader import load_config, save_config

    config = load_config()
    servers = dict(getattr(config.tools, "mcp_servers", {}) or {})
    if name not in servers:
        return {"name": name, "changed": False, "reason": "not registered"}
    servers.pop(name)
    config.tools.mcp_servers = servers
    save_config(config)
    return {"name": name, "changed": True}


def config_path() -> Path:
    from mira_engine.config.loader import get_config_path

    return get_config_path()


def _bundled_spec(name: str) -> dict[str, str] | None:
    return next((item for item in BUNDLED_SERVERS if item["name"] == name), None)


def ui_manifest(name: str) -> dict[str, Any]:
    """Return a server's optional ``mira.ui.json`` descriptor.

    A manifest lets a server publish roles (inventory/preview/execute), primary
    fields and bilingual labels without MIRA hard-coding that server in the UI.
    Bundled servers read the file from their Python package; user servers may
    store an inline object or a path in their config entry.
    """
    spec = _bundled_spec(name)
    entry = _config_entry(name)
    if spec is None and entry is None:
        raise ValueError(f"MCP server '{name}' is not configured")

    raw: Any = None
    source = "config"
    if spec is not None and name == "segmentation":
        try:
            import mira_mcps.segmentation as package

            path = Path(package.__file__).resolve().parent / "mira.ui.json"
            if path.is_file():
                raw = json.loads(path.read_text(encoding="utf-8"))
                source = str(path)
        except Exception as exc:  # noqa: BLE001 - a missing manifest is not fatal
            logger.warning("MCP '{}': could not read bundled manifest: {}", name, exc)
    if raw is None and entry is not None:
        raw = entry.get("manifest")

    if raw is None:
        return {"ok": True, "server": name, "manifest": None, "source": None}
    if isinstance(raw, str):
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = config_path().parent / path
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "server": name, "manifest": None, "error": str(exc)[:400]}
        source = str(path)
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "server": name,
            "manifest": None,
            "error": "manifest must be a JSON object or a path to one",
        }
    return {"ok": True, "server": name, "manifest": raw, "source": source}


def _resolve_transport(entry: Any) -> str:
    """Explicit type, else the same inference the agent uses."""
    if entry.type:
        return str(entry.type)
    if entry.command:
        return "stdio"
    if entry.url:
        return "sse" if entry.url.rstrip("/").endswith("/sse") else "streamableHttp"
    return ""


def _validated_entry(payload: dict[str, Any]) -> Any:
    """Build an ``MCPServerConfig`` from a page payload and check it is usable."""
    from mira_engine.config.schema import MCPServerConfig

    allowed = {
        "type", "description", "command", "args", "env", "url", "headers", "tool_timeout", "enabled_tools",
        "permission", "permission_overrides", "manifest",
        "toolTimeout", "enabledTools", "permissionOverrides",
    }
    entry = MCPServerConfig.model_validate(
        {key: value for key, value in payload.items() if key in allowed}
    )
    transport = _resolve_transport(entry)
    if not transport:
        raise ValueError("a server needs a command (stdio) or a url (SSE / streamable HTTP)")
    if transport == "stdio" and not entry.command:
        raise ValueError("stdio servers need a command")
    if transport in ("sse", "streamableHttp") and not entry.url:
        raise ValueError(f"{transport} servers need a url")
    entry.type = transport
    return entry


def create_server(name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Add a user server to the config (bundled names are reserved)."""
    from mira_engine.config.loader import load_config, save_config

    name = (name or "").strip()
    if not name:
        raise ValueError("name is required")
    if _bundled_spec(name) is not None:
        raise ValueError(f"'{name}' is a bundled server; configure it from its card")
    config = load_config()
    servers = dict(getattr(config.tools, "mcp_servers", {}) or {})
    if name in servers:
        raise ValueError(f"'{name}' already exists")
    entry = _validated_entry(payload)
    servers[name] = entry
    config.tools.mcp_servers = servers
    save_config(config)
    return {
        "name": name,
        "changed": True,
        "config_path": str(config_path()),
        "entry": entry.model_dump(by_alias=True),
    }


def update_server(name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Edit one entry. Bundled servers accept env/timeout, like their card offers."""
    from mira_engine.config.loader import load_config, save_config

    name = (name or "").strip()
    if _bundled_spec(name) is not None:
        env = payload.get("env") if isinstance(payload.get("env"), dict) else None
        timeout = payload.get("tool_timeout", payload.get("toolTimeout"))
        overrides = payload.get("permission_overrides", payload.get("permissionOverrides"))
        enabled = payload.get("enabled_tools", payload.get("enabledTools"))
        return register(
            name,
            force=True,
            env_overrides=env,
            tool_timeout=int(timeout) if timeout else None,
            permission=payload.get("permission"),
            permission_overrides=dict(overrides) if isinstance(overrides, dict) else None,
            enabled_tools=list(enabled) if isinstance(enabled, list) else None,
            manifest=payload.get("manifest"),
        )

    config = load_config()
    servers = dict(getattr(config.tools, "mcp_servers", {}) or {})
    current = servers.get(name)
    if current is None:
        raise ValueError(f"'{name}' is not configured")
    base = current.model_dump(by_alias=True) if hasattr(current, "model_dump") else dict(current)
    base.update({key: value for key, value in payload.items() if key not in ("name", "force")})
    entry = _validated_entry(base)
    servers[name] = entry
    config.tools.mcp_servers = servers
    save_config(config)
    return {
        "name": name,
        "changed": True,
        "config_path": str(config_path()),
        "entry": entry.model_dump(by_alias=True),
    }


def delete_server(name: str) -> dict[str, Any]:
    """Delete a user server. Bundled servers can only be unregistered."""
    from mira_engine.config.loader import load_config, save_config

    name = (name or "").strip()
    if _bundled_spec(name) is not None:
        raise ValueError("bundled servers can be unregistered, not deleted")
    config = load_config()
    servers = dict(getattr(config.tools, "mcp_servers", {}) or {})
    if name not in servers:
        raise ValueError(f"'{name}' is not configured")
    servers.pop(name)
    config.tools.mcp_servers = servers
    save_config(config)
    return {"name": name, "changed": True}


def _connection(name: str) -> dict[str, Any]:
    """Everything ``test_server`` needs to open one connection."""
    spec = _bundled_spec(name)
    entry = _config_entry(name)
    if spec is not None:
        command, args = server_command(name)
        return {
            "transport": "stdio",
            "command": command,
            "args": args,
            "env": (entry or {}).get("env") or None,
        }
    if entry is None:
        raise ValueError(f"MCP server '{name}' is not configured")
    from mira_engine.config.schema import MCPServerConfig

    model = MCPServerConfig.model_validate(entry)
    transport = _resolve_transport(model)
    if transport == "stdio":
        return {"transport": "stdio", "command": model.command, "args": model.args, "env": model.env or None}
    return {"transport": transport, "url": model.url, "headers": model.headers or None}


async def _open_session(connection: dict[str, Any], stack):
    """Open one MCP session on an existing exit stack.

    The caller owns the stack; this keeps the transport boilerplate in one place
    for the generic list/call endpoints, which use short-lived sessions.
    """
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    if connection["transport"] == "stdio":
        params = StdioServerParameters(
            command=connection["command"],
            args=connection["args"],
            env=connection["env"],
        )
        read, write = await stack.enter_async_context(stdio_client(params))
    elif connection["transport"] == "sse":
        import httpx

        def factory(headers=None, timeout=None, auth=None):
            return httpx.AsyncClient(
                headers={**(connection["headers"] or {}), **(headers or {})} or None,
                follow_redirects=True,
                timeout=timeout,
                auth=auth,
            )

        read, write = await stack.enter_async_context(
            sse_client(connection["url"], httpx_client_factory=factory)
        )
    else:
        import httpx

        client = await stack.enter_async_context(
            httpx.AsyncClient(
                headers=connection["headers"],
                follow_redirects=True,
                timeout=None,
            )
        )
        read, write, _ = await stack.enter_async_context(
            streamable_http_client(connection["url"], http_client=client)
        )
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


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
            payload.append(
                {"type": "image", "mime_type": block.mimeType, "data": block.data}
            )
        elif isinstance(block, types.AudioContent):
            payload.append(
                {"type": "audio", "mime_type": block.mimeType, "data": block.data}
            )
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


def default_timeout(name: str) -> float:
    """The server's configured tool timeout, or a sensible fallback.

    The generic UI must not invent its own 120 s limit: a bundled server with a
    long preparation step (segmentation allows an hour) would be cut off before
    the tool itself gives up.
    """
    entry = _config_entry(name) or {}
    value = entry.get("toolTimeout") or entry.get("tool_timeout")
    if value:
        return float(value)
    return 3600.0 if _bundled_spec(name) is not None else 30.0


def list_tools(name: str, *, timeout: float = 60.0) -> dict[str, Any]:
    """Tool definitions for one server, through a short-lived session."""
    import asyncio
    import time

    async def _probe() -> dict[str, Any]:
        from contextlib import AsyncExitStack

        connection = _connection(name)
        started = time.monotonic()
        async with AsyncExitStack() as stack:
            session = await _open_session(connection, stack)
            tools = await session.list_tools()
        return {
            "ok": True,
            "server": name,
            "transport": connection["transport"],
            "timeout": default_timeout(name),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "tools": [_tool_payload(tool) for tool in tools.tools],
        }

    try:
        return asyncio.run(asyncio.wait_for(_probe(), timeout=timeout))
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the UI verbatim
        return {"ok": False, "server": name, "error": str(exc)[:400], "tools": []}


def call_tool(
    name: str,
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Call one MCP tool and return a JSON-safe result.

    Short-lived on purpose: the generic UI path does not keep per-server state,
    and a crashed server cannot poison later calls. Long-running tools should
    hand back a job id of their own (the segmentation server already does).
    """
    import asyncio
    import time

    async def _run() -> dict[str, Any]:
        from contextlib import AsyncExitStack

        connection = _connection(name)
        started = time.monotonic()
        async with AsyncExitStack() as stack:
            session = await _open_session(connection, stack)
            result = await session.call_tool(tool, arguments=arguments or {})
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

    try:
        return asyncio.run(asyncio.wait_for(_run(), timeout=timeout))
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "server": name,
            "tool": tool,
            "is_error": True,
            "error": f"tool call timed out after {timeout:g}s",
            "content": [],
        }
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the UI verbatim
        return {
            "ok": False,
            "server": name,
            "tool": tool,
            "is_error": True,
            "error": str(exc)[:800],
            "content": [],
        }


def test_server(name: str, *, timeout: float = 60.0) -> dict[str, Any]:
    """Launch a server over stdio, list its tools, and shut it down.

    This is the "connection test" the config page offers: it proves the command
    works and shows the agent what it would gain.
    """
    import asyncio
    import time

    async def _probe() -> dict[str, Any]:
        from contextlib import AsyncExitStack

        import httpx
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.sse import sse_client
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import streamable_http_client

        connection = _connection(name)
        started = time.monotonic()
        async with AsyncExitStack() as stack:
            if connection["transport"] == "stdio":
                params = StdioServerParameters(
                    command=connection["command"],
                    args=connection["args"],
                    env=connection["env"],
                )
                read, write = await stack.enter_async_context(stdio_client(params))
            elif connection["transport"] == "sse":
                def factory(headers=None, timeout=None, auth=None):
                    return httpx.AsyncClient(
                        headers={**(connection["headers"] or {}), **(headers or {})} or None,
                        follow_redirects=True,
                        timeout=timeout,
                        auth=auth,
                    )

                read, write = await stack.enter_async_context(
                    sse_client(connection["url"], httpx_client_factory=factory)
                )
            else:
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        headers=connection["headers"],
                        follow_redirects=True,
                        timeout=None,
                    )
                )
                read, write, _ = await stack.enter_async_context(
                    streamable_http_client(connection["url"], http_client=client)
                )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            tools = await session.list_tools()
        return {
            "tools": [tool.name for tool in tools.tools],
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    try:
        payload = asyncio.run(asyncio.wait_for(_probe(), timeout=timeout))
    except Exception as exc:  # noqa: BLE001 - reported to the user verbatim
        return {"name": name, "ok": False, "error": str(exc)[:400]}
    return {"name": name, "ok": True, **payload}
