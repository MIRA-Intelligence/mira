"""Launch the PyPI distribution without fetching Python from GitHub."""

from __future__ import annotations

import os

COMMAND = "totalseg_mcp"
STDIO_ARGS = ["--transport", "stdio"]
# The 2.18.0 server imports MCPServer from SDK 2. Mira's client uses SDK 1.
UV_ARGS = [
    "tool", "run", "--no-python-downloads", "--python", ">=3.11,<3.13",
    "--with", "mcp>=2,<3", "--from", "TotalSegmentator[mcp]==2.18.0",
    COMMAND, *STDIO_ARGS,
]
_OLD_ARGS = [
    "run", "--no-project", "--isolated", "--python", "3.11",
    "--with", "TotalSegmentator[mcp]==2.18.0",
    "python", "-m", "totalsegmentator_mcp.mcp_server", "--transport", "stdio",
]


def migrate_servers(servers: dict) -> None:
    """Upgrade only the previous catalog default, preserving user settings."""
    for server in servers.values():
        if (
            isinstance(server, dict)
            and server.get("catalogId", server.get("catalog_id")) == "TotalSegmentator"
            and server.get("command") == "uv"
            and server.get("args") == _OLD_ARGS
        ):
            from mira_engine.mcp_hub import launchers

            installed = launchers.find_launcher(COMMAND)
            if installed:
                server.update(command=installed, args=STDIO_ARGS.copy())
            else:
                server["args"] = UV_ARGS.copy()


def download_env(overrides: dict[str, str]) -> dict[str, str]:
    """Pass public download settings to this tool only, never store them in config."""
    env = dict(overrides)
    for key in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "UV_HTTP_TIMEOUT", "UV_HTTP_CONNECT_TIMEOUT", "UV_HTTP_RETRIES", "UV_OFFLINE",
        "SSL_CERT_FILE", "SSL_CERT_DIR",
    ):
        value = os.environ.get(key)
        if value and not value.startswith("()") and "@" not in value:
            env.setdefault(key, value)
    # Large imaging wheels can stall on slow links during the first launch.
    env.setdefault("UV_HTTP_TIMEOUT", "120")
    if "UV_DEFAULT_INDEX" not in env and "UV_INDEX_URL" not in env:
        index = os.environ.get("UV_DEFAULT_INDEX") or os.environ.get("UV_INDEX_URL")
        if index and index.startswith("https://") and not any(c in index for c in "@?#"):
            env["UV_DEFAULT_INDEX"] = index
    return env
