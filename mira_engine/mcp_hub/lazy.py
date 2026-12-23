"""Keep local MCP catalogues available while their processes are asleep."""
from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import AsyncExitStack
from pathlib import Path

from mira_engine.config.loader import get_home_dir
from mira_engine.utils.locks import atomic_write_text


def _path(name: str) -> Path:
    return get_home_dir() / "runtime" / "mcp-index" / (hashlib.sha256(name.encode()).hexdigest() + ".json")


def _key(cfg) -> str:
    digest = hashlib.sha256(cfg.model_dump_json().encode())
    for value in [cfg.command, *cfg.args, str(Path(cfg.cwd) / "mira-mcp.json")]:
        path = Path(value)
        if path.is_absolute() and path.is_file():
            stat = path.stat()
            digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
    return digest.hexdigest()


def save(name, cfg, tools, resources, prompts):
    if not cfg.bundle:
        return
    try:
        data = json.dumps({
            "key": _key(cfg),
            "tools": [t.model_dump(mode="json", by_alias=True) for t in tools],
            "resources": [r.model_dump(mode="json", by_alias=True) for r in resources],
            "prompts": [p.model_dump(mode="json", by_alias=True) for p in prompts],
        })
        if len(data) < 2_000_000:
            _path(name).parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(_path(name), data)
    except (OSError, ValueError, TypeError, AttributeError):
        pass  # The index is optional.


def cached(name, cfg):
    if not cfg.bundle:
        return None
    try:
        from mcp import types
        data = json.loads(_path(name).read_text(encoding="utf-8"))
        if data["key"] == _key(cfg):
            return DeferredSession(name, cfg, types.ListToolsResult(tools=data["tools"]),
                                   types.ListResourcesResult(resources=data["resources"]),
                                   types.ListPromptsResult(prompts=data["prompts"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


class DeferredSession:
    """Each invocation owns its SDK stack. No cross-task cancel scopes or idle workers."""

    def __init__(self, name, cfg, tools, resources, prompts):
        self.name, self.cfg = name, cfg
        self.tools, self.resources, self.prompts = tools, resources, prompts
        self.lock = asyncio.Lock()

    async def list_tools(self):
        return self.tools

    async def list_resources(self):
        return self.resources

    async def list_prompts(self):
        return self.prompts

    async def _invoke(self, method, *args, **kwargs):
        from mira_engine.agent.tools.mcp import connect_mcp_session
        async with self.lock, AsyncExitStack() as stack:
            live = await connect_mcp_session(self.cfg, stack)
            kind = {"call_tool": "tools", "read_resource": "resources", "get_prompt": "prompts"}[method]
            current = await getattr(live, "list_" + kind)()
            if getattr(current, kind) != getattr(getattr(self, kind), kind):
                _path(self.name).unlink(missing_ok=True)
                raise RuntimeError("MCP definitions changed. Reconnect the server before running this tool.")
            return await getattr(live, method)(*args, **kwargs)

    async def call_tool(self, *args, **kwargs):
        return await self._invoke("call_tool", *args, **kwargs)

    async def read_resource(self, *args, **kwargs):
        return await self._invoke("read_resource", *args, **kwargs)

    async def get_prompt(self, *args, **kwargs):
        return await self._invoke("get_prompt", *args, **kwargs)
