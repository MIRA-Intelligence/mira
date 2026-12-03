"""MCP client: connects to MCP servers and wraps their tools as native mira tools."""

import asyncio
import json
from contextlib import AsyncExitStack
from typing import Any

import httpx
from loguru import logger

from mira_engine.agent.tools import mcp_offline
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.security import outbound
from mira_engine.security.outbound import OutboundRequest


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


class MCPToolWrapper(Tool):
    """Wraps a single MCP server tool as a mira Tool."""

    def __init__(self, session, server_name: str, tool_def, tool_timeout: int = 30, config: Any = None):
        self._session = session
        self._server = server_name
        self._config = config
        self._original_name = tool_def.name
        self._name = f"mcp_{server_name}_{tool_def.name}"
        self._description = tool_def.description or tool_def.name
        raw_schema = tool_def.inputSchema or {"type": "object", "properties": {}}
        self._parameters = _normalize_schema_for_openai(raw_schema)
        self._tool_timeout = tool_timeout

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest | None:
        if mcp_offline.runs_offline(self._config):
            return None  # an offline copy in the sandbox: nothing leaves the machine
        return _mcp_request(self, self._server, json.dumps(params, ensure_ascii=False, default=str),
                            self._config)

    async def execute(self, **kwargs: Any) -> str:
        from mcp import types

        offline_root = outbound.get_turn().write_root if mcp_offline.runs_offline(self._config) else ""
        try:
            if offline_root:
                result = await mcp_offline.pool.call(
                    self._server, self._config, offline_root, self._original_name, kwargs,
                    timeout=self._tool_timeout,
                )
            else:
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
        if offline_root and result.isError:
            text += mcp_offline.denial_note(text, offline_root)
        return text


class MCPResourceWrapper(Tool):
    """Wrap an MCP resource URI as a read-only mira tool."""

    def __init__(self, session, server_name: str, resource_def, resource_timeout: int = 30, config: Any = None):
        self._session = session
        self._server = server_name
        self._config = config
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

    def __init__(self, session, server_name: str, prompt_def, prompt_timeout: int = 30, config: Any = None):
        self._session = session
        self._server = server_name
        self._config = config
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


async def open_mcp_session(cfg, stack: AsyncExitStack):
    """Start one MCP server's transport and return its initialized ClientSession."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    transport_type = mcp_transport(cfg)
    if transport_type is None:
        raise ValueError("no command or url configured")

    if transport_type == "stdio":
        params = StdioServerParameters(
            command=cfg.command, args=cfg.args, env=cfg.env or None, cwd=cfg.cwd or None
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
        raise ValueError(f"unknown transport type '{transport_type}'")

    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


class MCPConnectError(Exception):
    """An MCP server failed to start or initialize; the message names the real cause."""


def describe_mcp_error(exc: BaseException) -> str:
    """Unwrap anyio exception groups so the message shows the real cause (e.g. HTTP 401)."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, asyncio.CancelledError):
        return "the server closed the connection during initialization"
    return f"{type(exc).__name__}: {exc}"


async def connect_mcp_session(cfg, stack: AsyncExitStack):
    """Open one server on its own exit stack, so a failing server cannot take down the caller.

    When an HTTP server rejects the request (e.g. an expired token), the MCP SDK
    cancels its transport task group: ``initialize()`` raises a bare
    CancelledError, and the real error only surfaces when the transport is
    closed. Turn that into an MCPConnectError naming the cause. A cancellation
    of the calling task itself (a timeout, a stopped turn) still propagates.
    """
    server_stack = AsyncExitStack()
    try:
        session = await open_mcp_session(cfg, server_stack)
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
    mcp_servers: dict, registry: ToolRegistry, stack: AsyncExitStack
) -> None:
    """Connect to configured MCP servers and register tools/resources/prompts."""
    for name, cfg in mcp_servers.items():
        if not getattr(cfg, "enabled", True):
            _record_status(name, "disabled")
            continue
        try:
            if mcp_transport(cfg) is None:
                logger.warning("MCP server '{}': no command or url configured, skipping", name)
                _record_status(name, "failed", error="no command or url configured")
                continue
            session = await connect_mcp_session(cfg, stack)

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
                wrapper = MCPToolWrapper(session, name, tool_def, tool_timeout=cfg.tool_timeout, config=cfg)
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
                    config=cfg,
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
                    config=cfg,
                )
                registry.register(wrapper)
                registered_count += 1
                logger.debug("MCP: registered prompt '{}' from server '{}'", wrapper.name, name)

            logger.info("MCP server '{}': connected, {} entries registered", name, registered_count)
            _record_status(name, "connected", tools=available_raw_names)
        except Exception as e:
            logger.error("MCP server '{}': failed to connect: {}", name, e)
            _record_status(name, "failed", error=str(e) if isinstance(e, MCPConnectError) else describe_mcp_error(e))
