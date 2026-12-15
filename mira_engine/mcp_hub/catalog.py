"""Curated MCP servers offered on the UI's MCP page.

An entry describes how to run a server. ``{{KEY}}`` placeholders in ``args``,
``env``, ``url`` and ``headers`` are filled from the entry's ``inputs`` at
install time (``${VAR}`` is left alone: config.json resolves it from the
environment).
"""

from __future__ import annotations

import re
from typing import Any

from mira_engine.config.schema import MCPServerConfig
from mira_engine.mcp_hub import launchers

_PLACEHOLDER = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")


def _text(en: str, zh: str) -> dict[str, str]:
    return {"en": en, "zh": zh}


CATALOG: list[dict[str, Any]] = [
    {
        "id": "TotalSegmentator",
        "name": "TotalSegmentator",
        "author": "TotalSegmentator",
        "category": "research",
        "icon": "🩻",
        "homepage": "https://github.com/wasserth/TotalSegmentator/blob/v2.18.0/totalsegmentator_mcp/README.md",
        "description": _text(
            "Segment CT and MR images with the official local MCP server. The first run installs imaging libraries on the engine machine. The first segmentation may download model weights.",
            "通过官方本地 MCP 服务分割 CT 和 MR 图像。首次启动会在引擎所在机器上安装影像处理依赖，首次分割可能需要下载模型权重。",
        ),
        "requires": ["uv"],
        "installed_command": "totalseg_mcp",
        "installed_args": ["--transport", "stdio"],
        "startup_timeout": 900,
        "server": {
            "command": "uv",
            "args": ["run", "--no-project", "--isolated", "--python", "3.11", "--with", "TotalSegmentator[mcp]==2.18.0", "python", "-m", "totalsegmentator_mcp.mcp_server", "--transport", "stdio"],
            "env": {"CUDA_VISIBLE_DEVICES": "0"},
            "tool_timeout": 3600,
        },
    },
    {
        "id": "arxiv",
        "name": "arXiv",
        "author": "blazickjp",
        "category": "research",
        "icon": "📄",
        "homepage": "https://github.com/blazickjp/arxiv-mcp-server",
        "description": _text(
            "Search arXiv, download papers and read them as text.",
            "检索 arXiv、下载论文并以文本形式阅读。",
        ),
        "requires": ["uvx"],
        "server": {"command": "uvx", "args": ["arxiv-mcp-server"]},
    },
    {
        "id": "fetch",
        "name": "Fetch",
        "author": "Model Context Protocol",
        "category": "web",
        "icon": "🌐",
        "homepage": "https://github.com/modelcontextprotocol/servers/tree/main/src/fetch",
        "description": _text(
            "Fetch a web page and convert it to Markdown.",
            "抓取网页并转换为 Markdown。",
        ),
        "requires": ["uvx"],
        "server": {"command": "uvx", "args": ["mcp-server-fetch"]},
    },
    {
        "id": "context7",
        "name": "Context7",
        "author": "Upstash",
        "category": "developer",
        "icon": "📚",
        "homepage": "https://github.com/upstash/context7",
        "description": _text(
            "Up-to-date documentation and code examples for libraries.",
            "获取各类代码库的最新文档与示例。",
        ),
        "requires": ["npx"],
        "server": {"command": "npx", "args": ["-y", "@upstash/context7-mcp"]},
    },
    {
        "id": "github",
        "name": "GitHub",
        "author": "GitHub",
        "category": "developer",
        "icon": "🐙",
        "homepage": "https://github.com/github/github-mcp-server",
        "description": _text(
            "Repositories, issues and pull requests through GitHub's hosted MCP server.",
            "通过 GitHub 托管的 MCP 服务访问仓库、Issue 与 PR。",
        ),
        "requires": [],
        "inputs": [
            {
                "key": "GITHUB_TOKEN",
                "label": _text("GitHub personal access token", "GitHub 个人访问令牌"),
                "required": True,
                "secret": True,
            },
        ],
        "server": {
            "url": "https://api.githubcopilot.com/mcp/",
            "headers": {"Authorization": "Bearer {{GITHUB_TOKEN}}"},
        },
    },
    {
        "id": "playwright",
        "name": "Playwright",
        "author": "Microsoft",
        "category": "web",
        "icon": "🎭",
        "homepage": "https://github.com/microsoft/playwright-mcp",
        "description": _text(
            "Drive a real browser: open pages, click, fill forms, take snapshots.",
            "驱动真实浏览器：打开网页、点击、填写表单、截取页面快照。",
        ),
        "requires": ["npx"],
        "server": {"command": "npx", "args": ["@playwright/mcp@latest"], "tool_timeout": 120},
    },
    {
        "id": "filesystem",
        "name": "Filesystem",
        "author": "Model Context Protocol",
        "category": "files",
        "icon": "🗂️",
        "homepage": "https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem",
        "description": _text(
            "Read and write files inside one folder you choose.",
            "在指定文件夹内读写文件。",
        ),
        "requires": ["npx"],
        "inputs": [
            {
                "key": "ALLOWED_DIR",
                "label": _text("Folder the server may access", "允许访问的文件夹"),
                "required": True,
                "placeholder": "/Users/me/data",
            },
        ],
        "server": {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-filesystem", "{{ALLOWED_DIR}}"],
        },
    },
    {
        "id": "git",
        "name": "Git",
        "author": "Model Context Protocol",
        "category": "developer",
        "icon": "🌿",
        "homepage": "https://github.com/modelcontextprotocol/servers/tree/main/src/git",
        "description": _text(
            "Read history, diffs and branches of local Git repositories.",
            "查看本地 Git 仓库的历史、差异与分支。",
        ),
        "requires": ["uvx"],
        "server": {"command": "uvx", "args": ["mcp-server-git"]},
    },
    {
        "id": "sqlite",
        "name": "SQLite",
        "author": "Model Context Protocol",
        "category": "data",
        "icon": "🗄️",
        "homepage": "https://pypi.org/project/mcp-server-sqlite/",
        "description": _text(
            "Query and inspect a local SQLite database.",
            "查询和检查本地 SQLite 数据库。",
        ),
        "requires": ["uvx"],
        "inputs": [
            {
                "key": "DB_PATH",
                "label": _text("Database file", "数据库文件"),
                "required": True,
                "placeholder": "/Users/me/data/study.db",
            },
        ],
        "server": {"command": "uvx", "args": ["mcp-server-sqlite", "--db-path", "{{DB_PATH}}"]},
    },
    {
        "id": "memory",
        "name": "Knowledge Graph Memory",
        "author": "Model Context Protocol",
        "category": "knowledge",
        "icon": "🧠",
        "homepage": "https://github.com/modelcontextprotocol/servers/tree/main/src/memory",
        "description": _text(
            "A local knowledge graph of entities and relations the agent can build up.",
            "本地知识图谱，智能体可持续记录实体及其关系。",
        ),
        "requires": ["npx"],
        "server": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"]},
    },
    {
        "id": "sequential-thinking",
        "name": "Sequential Thinking",
        "author": "Model Context Protocol",
        "category": "reasoning",
        "icon": "🧩",
        "homepage": "https://github.com/modelcontextprotocol/servers/tree/main/src/sequentialthinking",
        "description": _text(
            "Structured step-by-step thinking with revisions and branches.",
            "支持修正与分支的结构化逐步思考。",
        ),
        "requires": ["npx"],
        "server": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-sequential-thinking"]},
    },
    {
        "id": "time",
        "name": "Time",
        "author": "Model Context Protocol",
        "category": "utility",
        "icon": "🕒",
        "homepage": "https://github.com/modelcontextprotocol/servers/tree/main/src/time",
        "description": _text(
            "Current time and time-zone conversion.",
            "获取当前时间并进行时区换算。",
        ),
        "requires": ["uvx"],
        "server": {"command": "uvx", "args": ["mcp-server-time"]},
    },
    {
        "id": "everything",
        "name": "Everything (test)",
        "author": "Model Context Protocol",
        "category": "developer",
        "icon": "🧪",
        "homepage": "https://github.com/modelcontextprotocol/servers/tree/main/src/everything",
        "description": _text(
            "Reference server exercising every MCP feature; handy for checking a setup.",
            "覆盖 MCP 全部特性的参考服务，适合检查连接配置。",
        ),
        "requires": ["npx"],
        "server": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-everything"]},
    },
]

_BY_ID = {entry["id"]: entry for entry in CATALOG}


def catalog_entry(catalog_id: str) -> dict[str, Any] | None:
    return _BY_ID.get(catalog_id)


def startup_timeout(cfg: MCPServerConfig, default: float) -> float:
    entry = catalog_entry(cfg.catalog_id)
    return float(entry.get("startup_timeout", default)) if entry else default


def missing_requirements(
    entry: dict[str, Any],
    *,
    search_path: str | None = None,
    uv_path: str | None = None,
    _use_precomputed: bool = False,
) -> list[str]:
    """Launchers the entry needs that are unavailable on this host."""
    effective_path = launchers.augmented_search_path() if search_path is None else search_path
    if entry.get("installed_command") and launchers.find_launcher(entry["installed_command"], search_path=effective_path):
        return []
    requires = entry.get("requires", [])
    if not requires:
        return []
    if _use_precomputed:
        return [
            cmd
            for cmd in requires
            if not launchers.is_launcher_available(cmd, search_path=effective_path, uv_path=uv_path)
        ]
    return [cmd for cmd in requires if not launchers.is_launcher_available(cmd, search_path=effective_path)]


def catalog_payload() -> list[dict[str, Any]]:
    """The catalog as the UI sees it, with local availability."""
    effective_path = launchers.augmented_search_path()
    uv_path = launchers.detect_uv_path(search_path=effective_path)
    items = []
    for entry in CATALOG:
        server = entry["server"]
        items.append({
            "id": entry["id"],
            "name": entry["name"],
            "author": entry["author"],
            "category": entry["category"],
            "icon": entry["icon"],
            "homepage": entry["homepage"],
            "description": entry["description"],
            "transport": "stdio" if server.get("command") else "http",
            "requires": list(entry.get("requires", [])),
            "missing": missing_requirements(
                entry,
                search_path=effective_path,
                uv_path=uv_path,
                _use_precomputed=True,
            ),
            "inputs": [dict(item) for item in entry.get("inputs", [])],
        })
    return items


def _fill(value: str, inputs: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda m: inputs.get(m.group(1), ""), value)


def build_server_config(entry: dict[str, Any], inputs: dict[str, str]) -> MCPServerConfig:
    """Turn a catalog entry and the user's inputs into a server config.

    Raises ValueError naming the first required input that is empty.
    """
    values = {k: str(v).strip() for k, v in inputs.items() if isinstance(k, str) and v is not None}
    for item in entry.get("inputs", []):
        if item.get("required") and not values.get(item["key"]):
            raise ValueError(f"missing required input: {item['key']}")
    server = entry["server"]
    installed = launchers.find_launcher(entry["installed_command"]) if entry.get("installed_command") else None
    return MCPServerConfig(
        catalog_id=entry["id"],
        command=installed or server.get("command", ""),
        args=list(entry["installed_args"]) if installed else [_fill(arg, values) for arg in server.get("args", [])],
        env={k: _fill(v, values) for k, v in server.get("env", {}).items()},
        url=_fill(server.get("url", ""), values),
        headers={k: _fill(v, values) for k, v in server.get("headers", {}).items()},
        tool_timeout=server.get("tool_timeout", 30),
    )
