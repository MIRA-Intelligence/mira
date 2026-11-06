"""MCP client: connects to MCP servers and wraps their tools as native mira tools."""

import asyncio
from contextlib import AsyncExitStack
from contextvars import ContextVar
from typing import Any, Awaitable, Callable

import httpx
from loguru import logger

from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.bus.events import OutboundMessage


_MCP_CHANNEL: ContextVar[str] = ContextVar("mcp_tool_channel", default="")
_MCP_CHAT_ID: ContextVar[str] = ContextVar("mcp_tool_chat_id", default="")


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
    for key in (tool_def.name, f"mcp_{server_name}_{tool_def.name}"):
        if key in overrides:
            return str(overrides[key])
    annotations = getattr(tool_def, "annotations", None)
    if _annotation_value(annotations, "destructiveHint") is True:
        return "confirm"
    return str(getattr(cfg, "permission", "auto") or "auto")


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


class MCPToolWrapper(Tool):
    """Wraps a single MCP server tool as a mira Tool."""

    def __init__(
        self,
        session,
        server_name: str,
        tool_def,
        tool_timeout: int = 30,
        *,
        permission: str = "auto",
        send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
    ):
        self._session = session
        self._server_name = server_name
        self._original_name = tool_def.name
        self._name = f"mcp_{server_name}_{tool_def.name}"
        self._description = tool_def.description or tool_def.name
        raw_schema = tool_def.inputSchema or {"type": "object", "properties": {}}
        self._parameters = _normalize_schema_for_openai(raw_schema)
        self._tool_timeout = tool_timeout
        self._permission = permission
        self._send_callback = send_callback

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    async def execute(self, **kwargs: Any) -> str:
        from mcp import types

        if self._permission == "blocked":
            return "(MCP tool call blocked by the server's permission policy)"
        if self._permission == "confirm":
            approved = await self._confirm(kwargs)
            if not approved:
                return "(MCP tool call was denied by the user)"

        try:
            result = await asyncio.wait_for(
                self._session.call_tool(self._original_name, arguments=kwargs),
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
            return f"(MCP tool call failed: {type(exc).__name__})"

        parts = []
        for block in result.content:
            if isinstance(block, types.TextContent):
                parts.append(block.text)
            else:
                parts.append(str(block))
        return "\n".join(parts) or "(no output)"

    async def _confirm(self, arguments: dict[str, Any]) -> bool:
        if self._send_callback is None:
            logger.warning("MCP tool '{}' needs confirmation but no UI callback is available", self._name)
            return False
        chat_id = _MCP_CHAT_ID.get()
        channel = _MCP_CHANNEL.get()
        if channel != "ui" or not chat_id:
            logger.warning("MCP tool '{}' needs confirmation but this channel cannot show one", self._name)
            return False

        payload: dict[str, Any] = {
            "kind": "confirmation",
            "title": f"Allow {self._server_name}/{self._original_name}?",
            "question": (
                "This MCP tool is marked as potentially destructive. "
                "Review the arguments and allow it once, or deny the call."
            ),
            "server": self._server_name,
            "tool": self._original_name,
            "arguments": arguments,
            "locale": "en",
        }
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

    def __init__(self, session, server_name: str, resource_def, resource_timeout: int = 30):
        self._session = session
        self._uri = resource_def.uri
        self._name = f"mcp_{server_name}_resource_{resource_def.name}"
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

    def __init__(self, session, server_name: str, prompt_def, prompt_timeout: int = 30):
        self._session = session
        self._prompt_name = prompt_def.name
        self._name = f"mcp_{server_name}_prompt_{prompt_def.name}"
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


async def connect_mcp_servers(
    mcp_servers: dict,
    registry: ToolRegistry,
    stack: AsyncExitStack,
    *,
    send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
) -> None:
    """Connect to configured MCP servers and register tools/resources/prompts."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    for name, cfg in mcp_servers.items():
        try:
            transport_type = cfg.type
            if not transport_type:
                if cfg.command:
                    transport_type = "stdio"
                elif cfg.url:
                    # Convention: URLs ending with /sse use SSE transport; others use streamableHttp
                    transport_type = (
                        "sse" if cfg.url.rstrip("/").endswith("/sse") else "streamableHttp"
                    )
                else:
                    logger.warning("MCP server '{}': no command or url configured, skipping", name)
                    continue

            if transport_type == "stdio":
                params = StdioServerParameters(
                    command=cfg.command, args=cfg.args, env=cfg.env or None
                )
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
                logger.warning("MCP server '{}': unknown transport type '{}'", name, transport_type)
                continue

            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()

            tools = await session.list_tools()
            enabled_tools = set(cfg.enabled_tools)
            allow_all_tools = "*" in enabled_tools
            registered_count = 0
            matched_enabled_tools: set[str] = set()
            available_raw_names = [tool_def.name for tool_def in tools.tools]
            available_wrapped_names = [f"mcp_{name}_{tool_def.name}" for tool_def in tools.tools]
            for tool_def in tools.tools:
                wrapped_name = f"mcp_{name}_{tool_def.name}"
                if (
                    not allow_all_tools
                    and tool_def.name not in enabled_tools
                    and wrapped_name not in enabled_tools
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
                wrapper = MCPToolWrapper(
                    session,
                    name,
                    tool_def,
                    tool_timeout=cfg.tool_timeout,
                    permission=permission,
                    send_callback=send_callback,
                )
                registry.register(wrapper)
                logger.debug("MCP: registered tool '{}' from server '{}'", wrapper.name, name)
                registered_count += 1
                if enabled_tools:
                    if tool_def.name in enabled_tools:
                        matched_enabled_tools.add(tool_def.name)
                    if wrapped_name in enabled_tools:
                        matched_enabled_tools.add(wrapped_name)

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

            for resource_def in resources:
                wrapper = MCPResourceWrapper(
                    session,
                    name,
                    resource_def,
                    resource_timeout=cfg.tool_timeout,
                )
                registry.register(wrapper)
                registered_count += 1
                logger.debug("MCP: registered resource '{}' from server '{}'", wrapper.name, name)

            for prompt_def in prompts:
                wrapper = MCPPromptWrapper(
                    session,
                    name,
                    prompt_def,
                    prompt_timeout=cfg.tool_timeout,
                )
                registry.register(wrapper)
                registered_count += 1
                logger.debug("MCP: registered prompt '{}' from server '{}'", wrapper.name, name)

            logger.info("MCP server '{}': connected, {} entries registered", name, registered_count)
        except Exception as e:
            logger.error("MCP server '{}': failed to connect: {}", name, e)
