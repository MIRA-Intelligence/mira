"""Tool registry for dynamic tool management."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable, Callable

from mira_engine.agent.tools.base import Tool
from mira_engine.security import outbound


TOOL_ERROR_HINT = "\n\n[Analyze the error above and try a different approach.]"


class BlockedToolResult(str):
    """The registered policy refused the call. Its tool did not run."""


class ToolTimeout(str):
    """A timeout observed by the host, not text printed by the command."""


def with_error_hint(text: str) -> str:
    if text.endswith(TOOL_ERROR_HINT):
        return text
    hinted = text + TOOL_ERROR_HINT
    return ToolTimeout(hinted) if isinstance(text, ToolTimeout) else hinted


class ToolRegistry:
    """
    Registry for agent tools.

    Allows dynamic registration and execution of tools.
    """

    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self._extras: ContextVar[dict[str, Tool] | None] = ContextVar(
            f"turn_tools_{id(self)}", default=None
        )
        self._visible_tools: ContextVar[frozenset[str] | None] = ContextVar(
            f"visible_tools_{id(self)}", default=None
        )
        self._hidden_tools: ContextVar[frozenset[str]] = ContextVar(
            f"hidden_tools_{id(self)}", default=frozenset()
        )
        self._execution_guard: ContextVar[
            Callable[[str, dict[str, Any]], Awaitable[str | None]] | None
        ] = ContextVar(f"execution_guard_{id(self)}", default=None)

    def _is_visible(self, name: str) -> bool:
        if name in self._hidden_tools.get():
            return False
        visible = self._visible_tools.get()
        return visible is None or name in visible

    @contextmanager
    def extra_tools(self, tools: dict[str, Tool]):
        """Local overlays are updated on mid-turn skill activation, never shared with other turns."""
        token = self._extras.set(tools)
        try:
            yield
        finally:
            self._extras.reset(token)

    def hide_for_turn(self, names: set[str] | frozenset[str]) -> None:
        """Hide ``names`` from definitions and execution for the current turn's task.

        Set at the start of every turn (``BaseAgentLoop._scope_turn_tools``), so
        it never carries over; unlike ``restrict_to`` it composes with it.
        """
        self._hidden_tools.set(frozenset(names))

    @contextmanager
    def restrict_to(
        self,
        names: set[str] | frozenset[str],
        *,
        execution_guard: Callable[[str, dict[str, Any]], Awaitable[str | None]] | None = None,
    ):
        """Limit definitions and execution to this task-local capability set."""
        parent = self._visible_tools.get()
        visible = frozenset(names)
        visible_token = self._visible_tools.set(visible if parent is None else visible & parent)
        try:
            with self.with_execution_guard(execution_guard):
                yield
        finally:
            self._visible_tools.reset(visible_token)

    @contextmanager
    def with_execution_guard(
        self,
        guard: Callable[[str, dict[str, Any]], Awaitable[str | None]] | None,
    ):
        """Compose ``guard`` on top of any already-active execution guard."""
        if guard is None:
            yield
            return
        parent = self._execution_guard.get()
        if parent is None:
            composed = guard
        else:
            async def composed(name: str, params: dict[str, Any]) -> str | None:
                blocked = await parent(name, params)
                if blocked is not None:
                    return blocked
                return await guard(name, params)
        token = self._execution_guard.set(composed)
        try:
            yield
        finally:
            self._execution_guard.reset(token)

    def register(self, tool: Tool) -> None:
        """Register a tool."""
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> None:
        """Unregister a tool by name."""
        self._tools.pop(name, None)

    def get(self, name: str) -> Tool | None:
        """Get a tool by name."""
        if not self._is_visible(name):
            return None
        if name in self._tools:
            return self._tools[name]
        return (self._extras.get() or {}).get(name)

    def has(self, name: str) -> bool:
        """Check if a tool is registered."""
        return self.get(name) is not None

    def get_definitions(self) -> list[dict[str, Any]]:
        """Get all tool definitions in OpenAI format."""
        names = sorted(self.tool_names, key=lambda name: (name.startswith("mcp_"), name))
        return [tool.to_schema() for name in names if (tool := self.get(name)) is not None]

    async def execute(self, name: str, params: dict[str, Any]) -> str:
        """Execute a tool by name with given parameters."""
        hint = TOOL_ERROR_HINT

        tool = self.get(name)
        if not tool:
            return f"Error: Tool '{name}' not found. Available: {', '.join(self.tool_names)}"

        try:
            guard = self._execution_guard.get()
            if guard is not None:
                blocked = await guard(name, params)
                if blocked is not None:
                    return BlockedToolResult(blocked)
            # Attempt to cast parameters to match schema types
            params = tool.cast_params(params)

            # Validate parameters
            errors = tool.validate_params(params)
            if errors:
                return f"Error: Invalid parameters for tool '{name}': " + "; ".join(errors) + hint
            # Not a guard slot: nothing a ModuleRun or delegate installs replaces it.
            if (blocked := await outbound.check(tool, params)) is not None:
                return blocked
            result = await tool.execute(**params)
            if isinstance(result, str) and result.startswith("Error"):
                return with_error_hint(result)
            return result
        except Exception as e:
            return f"Error executing {name}: {str(e)}" + hint

    @property
    def tool_names(self) -> list[str]:
        """Get list of registered tool names."""
        return [name for name in self.all_tool_names if self._is_visible(name)]

    @property
    def all_tool_names(self) -> list[str]:
        """Get registered names without applying a task-local visibility scope."""
        extras = self._extras.get()
        return list(self._tools | extras) if extras else list(self._tools)

    def __len__(self) -> int:
        return len(self.all_tool_names)

    def __contains__(self, name: str) -> bool:
        return self.has(name)
