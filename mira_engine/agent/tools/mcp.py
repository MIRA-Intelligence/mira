"""MCP client: connects to MCP servers and wraps their tools as native mira tools."""

import asyncio
import hashlib
import json
import re
from contextlib import AsyncExitStack
from contextvars import ContextVar
from typing import Any, Awaitable, Callable

import httpx
from loguru import logger

from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.tools import mcp_offline
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.bus.events import OutboundMessage
from mira_engine.security import outbound
from mira_engine.security.outbound import OutboundRequest

_MCP_CHANNEL: ContextVar[str] = ContextVar("mcp_tool_channel", default="")
_MCP_CHAT_ID: ContextVar[str] = ContextVar("mcp_tool_chat_id", default="")

#: OpenAI-compatible providers reject function names outside this alphabet.
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_TOOL_NAME_MAX = 64


def sanitize_tool_name(name: str, *, max_length: int = _TOOL_NAME_MAX) -> str:
    """Make a wrapped MCP name safe for every provider's function-name rule.

    MCP allows resource and prompt names such as ``architecture.md``; the tool
    wrappers add them verbatim to ``mcp_<server>_resource_<name>``. Providers
    such as OpenAI only accept ``^[a-zA-Z0-9_-]+$`` and cap the length, so the
    dot would fail the whole request before the model ever sees a tool.
    """
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(name))
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "tool"
    if len(cleaned) > max_length:
        digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:6]
        head = cleaned[: max_length - len(digest) - 1].rstrip("_")
        cleaned = f"{head}_{digest}"
    return cleaned


def unique_tool_name(
    name: str, used: set[str], *, max_length: int = _TOOL_NAME_MAX
) -> str:
    """Return ``name`` or a suffixed variant that does not collide with ``used``."""
    candidate = name
    counter = 2
    while candidate in used:
        suffix = f"_{counter}"
        candidate = f"{name[: max_length - len(suffix)].rstrip('_')}{suffix}"
        counter += 1
    used.add(candidate)
    return candidate


def set_mcp_turn_context(channel: str, chat_id: str) -> None:
    """Bind the current turn so a confirmation can be shown in the right chat."""
    _MCP_CHANNEL.set(channel)
    _MCP_CHAT_ID.set(chat_id)


def _annotation_value(annotations: Any, key: str) -> Any:
    if annotations is None:
        return None
    if isinstance(annotations, dict):
        return annotations.get(key)
    return getattr(annotations, key, None)


def resolve_permission(server_name: str, tool_def: Any, cfg: Any) -> str:
    """Resolve one tool's policy from config, with destructive tools opt-in."""
    overrides = getattr(cfg, "permission_overrides", {}) or {}
    legacy_wrapped = f"mcp_{server_name}_{tool_def.name}"
    for key in dict.fromkeys(
        (tool_def.name, legacy_wrapped, sanitize_tool_name(legacy_wrapped))
    ):
        if key in overrides:
            return str(overrides[key])
    if getattr(cfg, "permission", "auto") == "blocked":
        return "blocked"
    annotations = getattr(tool_def, "annotations", None)
    if _annotation_value(annotations, "destructiveHint") is True:
        return "confirm"
    return str(getattr(cfg, "permission", "auto") or "auto")


def _format_confirmation_value(value: Any, *, limit: int = 240) -> str:
    """Render one argument for a confirmation card without dumping raw JSON."""
    if isinstance(value, str):
        text = value
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, (list, tuple)):
        if all(isinstance(item, (str, int, float, bool)) for item in value):
            text = ", ".join(_format_confirmation_value(item, limit=60) for item in value)
        else:
            text = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, dict):
        text = ", ".join(
            f"{key}={_format_confirmation_value(item, limit=60)}" for key, item in value.items()
        )
    else:
        text = str(value)
    text = text.strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def manifest_document(server_name: str) -> dict[str, Any]:
    """Best-effort ``mira.ui.json`` lookup; a missing manifest is not an error."""
    try:
        from mira_engine.mcp_hub import tools as mcp_servers

        result = mcp_servers.ui_manifest(server_name)
    except Exception as exc:  # noqa: BLE001 - hints are optional
        logger.debug("MCP '{}': manifest unavailable: {}", server_name, exc)
        return {}
    manifest = result.get("manifest") if isinstance(result, dict) else None
    return manifest if isinstance(manifest, dict) else {}


def manifest_tool_meta(manifest: dict[str, Any], tool_name: str) -> dict[str, Any]:
    meta = ((manifest.get("tools") or {}).get(tool_name) or {})
    return meta if isinstance(meta, dict) else {}


def manifest_primary_fields(manifest: dict[str, Any], tool_name: str) -> list[str]:
    primary: list[str] = []
    for role in (manifest.get("roles") or {}).values():
        if isinstance(role, dict) and role.get("tool") == tool_name:
            primary.extend(str(name) for name in role.get("primary_fields") or [])
    return primary


def build_confirmation_fields(
    arguments: dict[str, Any],
    *,
    primary: list[str] | None = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Flatten arguments into labelled rows, primary fields first."""
    primary_names = set(primary or [])
    fields = [
        {
            "name": str(key),
            "label": str(key),
            "value": _format_confirmation_value(value),
            "primary": str(key) in primary_names,
        }
        for key, value in arguments.items()
    ]
    if not fields:
        return fields
    fields.sort(key=lambda field: not field["primary"])
    if len(fields) > limit:
        fields = fields[:limit] + [
            {"name": "", "label": "…", "value": f"+{len(fields) - limit} more"}
        ]
    return fields


def build_confirmation_labels(
    manifest: dict[str, Any], tool_name: str
) -> dict[str, Any]:
    meta = manifest_tool_meta(manifest, tool_name)
    labels: dict[str, Any] = {}
    for source, target in (("label", "title"), ("description", "description")):
        value = meta.get(source)
        if isinstance(value, dict):
            localized = {
                lang: str(value[lang])
                for lang in ("zh", "en")
                if isinstance(value.get(lang), str) and value[lang].strip()
            }
            if localized:
                labels[target] = localized
        elif isinstance(value, str) and value.strip():
            labels[target] = {"zh": value, "en": value}
    return labels


def _extract_nullable_branch(options: Any) -> tuple[dict[str, Any], bool] | None:
    if not isinstance(options, list):
        return None

    non_null: list[dict[str, Any]] = []
    saw_null = False
    for option in options:
        if not isinstance(option, dict):
            return None
        if option.get("type") == "null":
            saw_null = True
            continue
        non_null.append(option)

    if saw_null and len(non_null) == 1:
        return non_null[0], True
    return None


def _normalize_schema_for_openai(schema: Any) -> dict[str, Any]:
    """Normalize nullable JSON Schema patterns for MCP tool definitions."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    normalized = dict(schema)
    raw_type = normalized.get("type")
    if isinstance(raw_type, list):
        non_null = [item for item in raw_type if item != "null"]
        if "null" in raw_type and len(non_null) == 1:
            normalized["type"] = non_null[0]
            normalized["nullable"] = True

    for key in ("oneOf", "anyOf"):
        nullable_branch = _extract_nullable_branch(normalized.get(key))
        if nullable_branch is not None:
            branch, _ = nullable_branch
            merged = {k: v for k, v in normalized.items() if k != key}
            merged.update(branch)
            normalized = merged
            normalized["nullable"] = True
            break

    if "properties" in normalized and isinstance(normalized["properties"], dict):
        normalized["properties"] = {
            name: _normalize_schema_for_openai(prop) if isinstance(prop, dict) else prop
            for name, prop in normalized["properties"].items()
        }
    if "items" in normalized and isinstance(normalized["items"], dict):
        normalized["items"] = _normalize_schema_for_openai(normalized["items"])
    if normalized.get("type") != "object":
        return normalized
    normalized.setdefault("properties", {})
    normalized.setdefault("required", [])
    return normalized


def _mcp_target(server: str, cfg: Any = None) -> str:
    """Where a call goes: a remote server by its URL (a third party on the
    internet), a local one by its name."""
    if cfg is not None and mcp_transport(cfg) in {"sse", "streamableHttp"} and cfg.url:
        return cfg.url
    return server


def _mcp_request(tool: Tool, server: str, summary: str, cfg: Any = None) -> OutboundRequest:
    # Any MCP server may forward what it is given, local stdio ones included.
    return OutboundRequest(tool=tool.name, kind="mcp", target=_mcp_target(server, cfg), summary=summary)


class MCPToolError(str):
    """The MCP server returned an error result, even if its text contains links."""


class MCPToolWrapper(Tool):
    """Wraps a single MCP server tool as a mira Tool."""

    def __init__(
        self,
        session,
        server_name: str,
        tool_def,
        tool_timeout: int = 30,
        config: Any = None,
        *,
        permission: str = "auto",
        send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
        name: str | None = None,
    ):
        self._session = session
        self._server = server_name
        self._config = config
        self.original_name = tool_def.name
        self.server_name = server_name
        self.definition = tool_def
        self._name = name or sanitize_tool_name(
            f"mcp_{server_name}_{tool_def.name}"
        )
        self._description = tool_def.description or tool_def.name
        raw_schema = tool_def.inputSchema or {"type": "object", "properties": {}}
        self._parameters = _normalize_schema_for_openai(raw_schema)
        self._tool_timeout = tool_timeout
        self._permission = permission
        self._send_callback = send_callback
        self._destructive = _annotation_value(
            getattr(tool_def, "annotations", None), "destructiveHint"
        ) is True

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    @property
    def literature_field(self) -> str | None:
        """Expose only enabled, non-destructive tools callable with one query."""
        fields = self.parameters.get("properties")
        required = self.parameters.get("required") or []
        if self._destructive or self._permission == "blocked" or not isinstance(fields, dict):
            return None
        for field in ("query", "q", "search_query", "keywords", "term"):
            spec = fields.get(field)
            if (isinstance(spec, dict) and spec.get("type") == "string"
                    and isinstance(required, list) and all(k == field for k in required)):
                return field
        return None

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest | None:
        if mcp_offline.runs_offline(self._config):
            return None  # an offline copy in the sandbox: nothing leaves the machine
        return _mcp_request(self, self._server, json.dumps(params, ensure_ascii=False, default=str),
                            self._config)

    async def execute(self, **kwargs: Any) -> str:
        from mcp import types

        if self._permission == "blocked":
            return "(MCP tool call blocked by the server's permission policy)"
        if self._permission == "confirm":
            approved = await self._confirm(kwargs)
            if not approved:
                return "(MCP tool call was denied by the user)"

        offline_root = outbound.get_turn().write_root if mcp_offline.runs_offline(self._config) else ""
        try:
            if offline_root:
                result = await mcp_offline.pool.call(
                    self._server, self._config, offline_root, self.original_name, kwargs,
                    timeout=self._tool_timeout,
                )
            else:
                result = await asyncio.wait_for(
                    self._session.call_tool(self.original_name, arguments=kwargs),
                    timeout=self._tool_timeout,
                )
        except asyncio.TimeoutError:
            logger.warning("MCP tool '{}' timed out after {}s", self._name, self._tool_timeout)
            return f"(MCP tool call timed out after {self._tool_timeout}s)"
        except asyncio.CancelledError:
            # MCP SDK's anyio cancel scopes can leak CancelledError on timeout/failure.
            # Re-raise only if our task was externally cancelled (e.g. /stop).
            task = asyncio.current_task()
            if task is not None and task.cancelling() > 0:
                raise
            logger.warning("MCP tool '{}' was cancelled by server/SDK", self._name)
            return "(MCP tool call was cancelled)"
        except Exception as exc:
            logger.exception(
                "MCP tool '{}' failed: {}: {}",
                self._name,
                type(exc).__name__,
                exc,
            )
            if offline_root:
                return (f"(MCP tool call failed: the server's offline copy for this private conversation "
                        f"did not run: {type(exc).__name__}: {exc})")
            return f"(MCP tool call failed: {type(exc).__name__})"

        parts = []
        for block in result.content:
            if isinstance(block, types.TextContent):
                parts.append(block.text)
            else:
                parts.append(str(block))
        text = "\n".join(parts) or "(no output)"
        if getattr(result, "isError", False):
            if offline_root:
                text += mcp_offline.denial_note(text, offline_root)
            return MCPToolError(text)
        return text

    async def _confirm(self, arguments: dict[str, Any]) -> bool:
        if self._send_callback is None:
            logger.warning("MCP tool '{}' needs confirmation but no UI callback is available", self._name)
            return False
        chat_id = _MCP_CHAT_ID.get()
        channel = _MCP_CHANNEL.get()
        if channel != "ui" or not chat_id:
            logger.warning("MCP tool '{}' needs confirmation but this channel cannot show one", self._name)
            return False

        # A manifest read is a small config/file lookup and this path runs at
        # most once per confirmed call, so keep it inline rather than paying for
        # a thread hop on every interaction.
        manifest = manifest_document(self._server)
        labels = build_confirmation_labels(manifest, self.original_name)
        payload: dict[str, Any] = {
            "kind": "confirmation",
            "server": self._server,
            "tool": self.original_name,
            "destructive": self._destructive,
            "fields": build_confirmation_fields(
                arguments,
                primary=manifest_primary_fields(manifest, self.original_name),
            ),
            "arguments": arguments,
        }
        if labels:
            payload["labels"] = labels
        if not labels.get("title"):
            payload["title"] = f"{self._server} / {self.original_name}"
        pending = INTERACTIONS.create(kind="confirmation", session_id=chat_id, payload=payload)
        payload["interaction_id"] = pending.id
        payload["created_at"] = pending.created_at
        timeout = max(30.0, min(float(self._tool_timeout), 600.0))
        try:
            await self._send_callback(
                OutboundMessage(
                    channel=channel,
                    chat_id=chat_id,
                    content="",
                    metadata={"_user_interaction": payload},
                )
            )
            answer = await INTERACTIONS.wait(pending.id, timeout=timeout)
        except asyncio.TimeoutError:
            INTERACTIONS.discard(pending.id)
            return False
        except asyncio.CancelledError:
            INTERACTIONS.discard(pending.id)
            raise
        except Exception as exc:  # noqa: BLE001
            INTERACTIONS.discard(pending.id)
            logger.warning("MCP confirmation delivery failed for '{}': {}", self._name, exc)
            return False
        return isinstance(answer, dict) and answer.get("approved") is True


class MCPResourceWrapper(Tool):
    """Wrap an MCP resource URI as a read-only mira tool."""

    def __init__(
        self,
        session,
        server_name: str,
        resource_def,
        resource_timeout: int = 30,
        config: Any = None,
        *,
        name: str | None = None,
    ):
        self._session = session
        self._server = server_name
        self._config = config
        self._uri = resource_def.uri
        self._name = name or sanitize_tool_name(
            f"mcp_{server_name}_resource_{resource_def.name}"
        )
        desc = resource_def.description or resource_def.name
        self._description = f"[MCP Resource] {desc}\nURI: {self._uri}"
        self._parameters: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        self._resource_timeout = resource_timeout

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    @property
    def read_only(self) -> bool:
        return True

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest:
        return _mcp_request(self, self._server, str(self._uri), self._config)

    async def execute(self, **kwargs: Any) -> str:
        from mcp import types

        try:
            result = await asyncio.wait_for(
                self._session.read_resource(self._uri), timeout=self._resource_timeout
            )
        except asyncio.TimeoutError:
            logger.warning("MCP resource '{}' timed out after {}s", self._name, self._resource_timeout)
            return f"(MCP resource read timed out after {self._resource_timeout}s)"
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling() > 0:
                raise
            logger.warning("MCP resource '{}' was cancelled by server/SDK", self._name)
            return "(MCP resource read was cancelled)"
        except Exception as exc:
            logger.exception(
                "MCP resource '{}' failed: {}: {}",
                self._name,
                type(exc).__name__,
                exc,
            )
            return f"(MCP resource read failed: {type(exc).__name__})"

        parts: list[str] = []
        for block in result.contents:
            if isinstance(block, types.TextResourceContents):
                parts.append(block.text)
            elif isinstance(block, types.BlobResourceContents):
                parts.append(f"[Binary resource: {len(block.blob)} bytes]")
            else:
                parts.append(str(block))
        return "\n".join(parts) or "(no output)"


class MCPPromptWrapper(Tool):
    """Wrap an MCP prompt as a read-only mira tool."""

    def __init__(
        self,
        session,
        server_name: str,
        prompt_def,
        prompt_timeout: int = 30,
        config: Any = None,
        *,
        name: str | None = None,
    ):
        self._session = session
        self._server = server_name
        self._config = config
        self._prompt_name = prompt_def.name
        self._name = name or sanitize_tool_name(
            f"mcp_{server_name}_prompt_{prompt_def.name}"
        )
        desc = prompt_def.description or prompt_def.name
        self._description = (
            f"[MCP Prompt] {desc}\n"
            "Returns a filled prompt template that can be used as a workflow guide."
        )
        self._prompt_timeout = prompt_timeout

        properties: dict[str, Any] = {}
        required: list[str] = []
        for arg in prompt_def.arguments or []:
            prop: dict[str, Any] = {"type": "string"}
            if getattr(arg, "description", None):
                prop["description"] = arg.description
            properties[arg.name] = prop
            if arg.required:
                required.append(arg.name)
        self._parameters: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "required": required,
        }

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    @property
    def read_only(self) -> bool:
        return True

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest:
        return _mcp_request(self, self._server, json.dumps(params, ensure_ascii=False, default=str), self._config)

    async def execute(self, **kwargs: Any) -> str:
        from mcp import types
        from mcp.shared.exceptions import McpError

        try:
            result = await asyncio.wait_for(
                self._session.get_prompt(self._prompt_name, arguments=kwargs),
                timeout=self._prompt_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("MCP prompt '{}' timed out after {}s", self._name, self._prompt_timeout)
            return f"(MCP prompt call timed out after {self._prompt_timeout}s)"
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling() > 0:
                raise
            logger.warning("MCP prompt '{}' was cancelled by server/SDK", self._name)
            return "(MCP prompt call was cancelled)"
        except McpError as exc:
            logger.error(
                "MCP prompt '{}' failed: code={} message={}",
                self._name,
                exc.error.code,
                exc.error.message,
            )
            return f"(MCP prompt call failed: {exc.error.message} [code {exc.error.code}])"
        except Exception as exc:
            logger.exception(
                "MCP prompt '{}' failed: {}: {}",
                self._name,
                type(exc).__name__,
                exc,
            )
            return f"(MCP prompt call failed: {type(exc).__name__})"

        parts: list[str] = []
        for message in result.messages:
            content = message.content
            if isinstance(content, types.TextContent):
                parts.append(content.text)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, types.TextContent):
                        parts.append(block.text)
                    else:
                        parts.append(str(block))
            else:
                parts.append(str(content))
        return "\n".join(parts) or "(no output)"


# Last known connection state per configured server, for the UI's MCP page.
# One agent loop per engine process connects MCP servers, so a module-level
# board is enough. States: connected | failed | disabled.
_mcp_status: dict[str, dict[str, Any]] = {}


def mcp_status_snapshot() -> dict[str, dict[str, Any]]:
    return {name: dict(status) for name, status in _mcp_status.items()}


def reset_mcp_status() -> None:
    """Forget connection states; servers reconnect lazily on the next turn."""
    _mcp_status.clear()


def _record_status(name: str, state: str, *, tools: list[str] | None = None, error: str = "") -> None:
    _mcp_status[name] = {"state": state, "tools": tools or [], "error": error}


def mcp_transport(cfg) -> str | None:
    """The transport a server config uses, or None when it has no command or url."""
    if cfg.type:
        return cfg.type
    if cfg.command:
        return "stdio"
    if cfg.url:
        # Convention: URLs ending with /sse use SSE transport; others use streamableHttp
        return "sse" if cfg.url.rstrip("/").endswith("/sse") else "streamableHttp"
    return None


# Called both on the event loop and by the uv stderr reader thread.
McpProgress = Callable[[dict[str, str]], None]


async def open_mcp_session(cfg, stack: AsyncExitStack, *, progress: McpProgress | None = None):
    """Start one MCP server's transport and return its initialized ClientSession."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    read_tail = None
    is_totalseg = getattr(cfg, "catalog_id", "") == "TotalSegmentator"
    transport_type = mcp_transport(cfg)
    if transport_type is None:
        raise ValueError("no command or url configured")

    if transport_type == "stdio":
        from mira_engine.mcp_hub.launchers import resolve_stdio_launch
        from mira_engine.mcp_hub.stdio_progress import startup_stderr, uses_uv

        command, args, env = resolve_stdio_launch(cfg.command, list(cfg.args), cfg.env or None)
        params = StdioServerParameters(
            command=command, args=args, env=env, cwd=cfg.cwd or None
        )
        uv_progress = progress if uses_uv(cfg.command) else None
        if uv_progress:
            uv_progress({"stage": "uv"})
        if is_totalseg or uv_progress:
            with startup_stderr(uv_progress) as (errlog, read_tail):
                read, write = await stack.enter_async_context(stdio_client(params, errlog=errlog))
        else:
            read, write = await stack.enter_async_context(stdio_client(params))
    elif transport_type == "sse":
        def httpx_client_factory(
            headers: dict[str, str] | None = None,
            timeout: httpx.Timeout | None = None,
            auth: httpx.Auth | None = None,
        ) -> httpx.AsyncClient:
            merged_headers = {**(cfg.headers or {}), **(headers or {})}
            return httpx.AsyncClient(
                headers=merged_headers or None,
                follow_redirects=True,
                timeout=timeout,
                auth=auth,
            )

        read, write = await stack.enter_async_context(
            sse_client(cfg.url, httpx_client_factory=httpx_client_factory)
        )
    elif transport_type == "streamableHttp":
        # Always provide an explicit httpx client so MCP HTTP transport does not
        # inherit httpx's default 5s timeout and preempt the higher-level tool timeout.
        http_client = await stack.enter_async_context(
            httpx.AsyncClient(
                headers=cfg.headers or None,
                follow_redirects=True,
                timeout=None,
            )
        )
        read, write, _ = await stack.enter_async_context(
            streamable_http_client(cfg.url, http_client=http_client)
        )
    else:
        raise ValueError(f"unknown transport type '{transport_type}'")

    if progress:
        progress({"stage": "initializing"})
    session = await stack.enter_async_context(ClientSession(read, write))
    try:
        await session.initialize()
    except Exception as exc:
        if is_totalseg and read_tail and "connection closed" in str(exc).lower():
            from mira_engine.mcp_hub.totalsegmentator import startup_hint

            hint = startup_hint(await read_tail())
            if hint:
                raise MCPConnectError(hint) from exc
        raise
    return session


class MCPConnectError(Exception):
    """An MCP server failed to start or initialize; the message names the real cause."""


def describe_mcp_error(exc: BaseException) -> str:
    """Unwrap anyio exception groups so the message shows the real cause (e.g. HTTP 401)."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, asyncio.CancelledError):
        return "the server closed the connection during initialization"
    if isinstance(exc, MCPConnectError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


async def connect_mcp_session(cfg, stack: AsyncExitStack, *, progress: McpProgress | None = None):
    """Open one server on its own exit stack, so a failing server cannot take down the caller.

    When an HTTP server rejects the request (e.g. an expired token), the MCP SDK
    cancels its transport task group: ``initialize()`` raises a bare
    CancelledError, and the real error only surfaces when the transport is
    closed. Turn that into an MCPConnectError naming the cause. A cancellation
    of the calling task itself (a timeout, a stopped turn) still propagates.
    """
    server_stack = AsyncExitStack()
    try:
        session = await open_mcp_session(cfg, server_stack, progress=progress)
    except BaseException as exc:
        cause: BaseException = exc
        try:
            await server_stack.aclose()
        except BaseException as close_exc:
            if not isinstance(close_exc, asyncio.CancelledError):
                cause = close_exc
        task = asyncio.current_task()
        if not isinstance(exc, Exception | asyncio.CancelledError) or (task is not None and task.cancelling()):
            raise
        raise MCPConnectError(describe_mcp_error(cause)) from exc
    stack.push_async_exit(server_stack)
    return session


async def connect_mcp_servers(
    mcp_servers: dict, registry: ToolRegistry, stack: AsyncExitStack, *,
    send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
    deferred=None,
) -> None:
    """Connect to configured MCP servers and register tools/resources/prompts."""
    used_names = set(registry.tool_names)
    for name, cfg in mcp_servers.items():
        if not getattr(cfg, "enabled", True):
            _record_status(name, "disabled")
            continue
        try:
            if mcp_transport(cfg) is None:
                logger.warning("MCP server '{}': no command or url configured, skipping", name)
                _record_status(name, "failed", error="no command or url configured")
                continue
            session = deferred or await connect_mcp_session(cfg, stack)

            tools = await session.list_tools()
            used_names.update(registry.tool_names)
            enabled_tools = set(cfg.enabled_tools)
            allow_all_tools = "*" in enabled_tools
            registered_count = 0
            literature_tools = []
            matched_enabled_tools: set[str] = set()
            available_raw_names = [tool_def.name for tool_def in tools.tools]
            available_wrapped_names = [
                sanitize_tool_name(f"mcp_{name}_{tool_def.name}")
                for tool_def in tools.tools
            ]
            for tool_def in tools.tools:
                legacy_wrapped_name = f"mcp_{name}_{tool_def.name}"
                wrapped_name = sanitize_tool_name(legacy_wrapped_name)
                if (
                    not allow_all_tools
                    and tool_def.name not in enabled_tools
                    and wrapped_name not in enabled_tools
                    and legacy_wrapped_name not in enabled_tools
                ):
                    logger.debug(
                        "MCP: skipping tool '{}' from server '{}' (not in enabledTools)",
                        wrapped_name,
                        name,
                    )
                    continue
                permission = resolve_permission(name, tool_def, cfg)
                if permission == "blocked":
                    logger.info(
                        "MCP: skipping tool '{}' from server '{}' (blocked by permission policy)",
                        wrapped_name,
                        name,
                    )
                    continue
                registered_name = unique_tool_name(wrapped_name, used_names)
                wrapper = MCPToolWrapper(
                    session,
                    name,
                    tool_def,
                    tool_timeout=cfg.tool_timeout,
                    config=cfg,
                    permission=permission,
                    send_callback=send_callback,
                    name=registered_name,
                )
                registry.register(wrapper)
                if field := wrapper.literature_field:
                    literature_tools.append({"server": name, "tool": registered_name,
                                             "original": tool_def.name, "field": field})
                logger.debug("MCP: registered tool '{}' from server '{}'", wrapper.name, name)
                registered_count += 1
                if enabled_tools:
                    if tool_def.name in enabled_tools:
                        matched_enabled_tools.add(tool_def.name)
                    if wrapped_name in enabled_tools:
                        matched_enabled_tools.add(wrapped_name)
                    if legacy_wrapped_name in enabled_tools:
                        matched_enabled_tools.add(legacy_wrapped_name)

            if enabled_tools and not allow_all_tools:
                unmatched_enabled_tools = sorted(enabled_tools - matched_enabled_tools)
                if unmatched_enabled_tools:
                    logger.warning(
                        "MCP server '{}': enabledTools entries not found: {}. Available raw names: {}. "
                        "Available wrapped names: {}",
                        name,
                        ", ".join(unmatched_enabled_tools),
                        ", ".join(available_raw_names) or "(none)",
                        ", ".join(available_wrapped_names) or "(none)",
                    )

            resources = []
            list_resources = getattr(session, "list_resources", None)
            if callable(list_resources):
                try:
                    resources_result = await list_resources()
                    resources = list(getattr(resources_result, "resources", []) or [])
                except Exception as exc:
                    logger.warning("MCP server '{}': list_resources failed: {}", name, exc)

            prompts = []
            list_prompts = getattr(session, "list_prompts", None)
            if callable(list_prompts):
                try:
                    prompts_result = await list_prompts()
                    prompts = list(getattr(prompts_result, "prompts", []) or [])
                except Exception as exc:
                    logger.warning("MCP server '{}': list_prompts failed: {}", name, exc)

            used_names.update(registry.tool_names)
            for resource_def in resources:
                registered_name = unique_tool_name(
                    sanitize_tool_name(
                        f"mcp_{name}_resource_{resource_def.name}"
                    ),
                    used_names,
                )
                wrapper = MCPResourceWrapper(
                    session,
                    name,
                    resource_def,
                    resource_timeout=cfg.tool_timeout,
                    name=registered_name,
                    config=cfg,
                )
                registry.register(wrapper)
                registered_count += 1
                logger.debug("MCP: registered resource '{}' from server '{}'", wrapper.name, name)

            for prompt_def in prompts:
                registered_name = unique_tool_name(
                    sanitize_tool_name(f"mcp_{name}_prompt_{prompt_def.name}"),
                    used_names,
                )
                wrapper = MCPPromptWrapper(
                    session,
                    name,
                    prompt_def,
                    prompt_timeout=cfg.tool_timeout,
                    name=registered_name,
                    config=cfg,
                )
                registry.register(wrapper)
                registered_count += 1
                logger.debug("MCP: registered prompt '{}' from server '{}'", wrapper.name, name)

            if deferred is None and getattr(cfg, "bundle", ""):
                from mira_engine.mcp_hub.lazy import save
                await asyncio.to_thread(save, name, cfg, tools.tools, resources, prompts)
            logger.info("MCP server '{}': connected, {} entries registered", name, registered_count)
            _record_status(name, "idle" if deferred else "connected", tools=available_raw_names)
            if literature_tools:
                _mcp_status[name]["literature_tools"] = literature_tools
        except Exception as e:
            logger.error("MCP server '{}': failed to connect: {}", name, e)
            _record_status(name, "failed", error=str(e) if isinstance(e, MCPConnectError) else describe_mcp_error(e))
