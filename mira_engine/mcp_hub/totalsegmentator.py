"""Let uv resolve Python and the isolated TotalSegmentator tool environment."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

COMMAND = "totalseg_mcp"
STDIO_ARGS = ["--transport", "stdio"]
# Windows imaging wheels require x86-64, including on Windows on ARM.
# Leave interpreter discovery, download and caching entirely to uv.
PYTHON_REQUEST = "cpython->=3.11,<3.13-windows-x86_64-none" if sys.platform == "win32" else ">=3.11,<3.13"
# The 2.18.0 server imports MCPServer from SDK 2. Mira's client uses SDK 1.
UV_ARGS = [
    "tool", "run", "--python", PYTHON_REQUEST,
    "--with", "mcp>=2,<3", "--from", "TotalSegmentator[mcp]==2.18.0",
    COMMAND, *STDIO_ARGS,
]
_RC8_ARGS = [
    "tool", "run", "--no-python-downloads", "--python", ">=3.11,<3.13",
    "--with", "mcp>=2,<3", "--from", "TotalSegmentator[mcp]==2.18.0",
    COMMAND, *STDIO_ARGS,
]
_OLD_ARGS = [
    "run", "--no-project", "--isolated", "--python", "3.11",
    "--with", "TotalSegmentator[mcp]==2.18.0",
    "python", "-m", "totalsegmentator_mcp.mcp_server", "--transport", "stdio",
]


def windows_tool_args() -> list[str]:
    """Run the packaged entry point in uv's Python, never in the gateway."""
    source_at = UV_ARGS.index("--from")
    command_at = UV_ARGS.index(COMMAND)
    entry = Path(__file__).with_name("_totalseg_windows") / "sitecustomize.py"
    # Keep the C++ redistributables inside this tool's environment. The
    # user's catalog command stays portable and the engine needs no VC setup.
    return [
        *UV_ARGS[:source_at], "--with", "msvc-runtime>=14.44,<15",
        *UV_ARGS[source_at:command_at], "python", "-I", str(entry), *STDIO_ARGS,
    ]


def migrate_servers(servers: dict) -> None:
    """Upgrade only previous catalog defaults, preserving user settings."""
    for server in servers.values():
        if (
            isinstance(server, dict)
            and server.get("catalogId", server.get("catalog_id")) == "TotalSegmentator"
            and server.get("command") == "uv"
            and server.get("args") in (_OLD_ARGS, _RC8_ARGS)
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
        "UV_PYTHON_DOWNLOADS", "UV_PYTHON_INSTALL_DIR",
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
    mirror = os.environ.get("UV_PYTHON_INSTALL_MIRROR", "")
    if mirror.startswith(("https://", "file:///")) and not any(c in mirror for c in "@?#"):
        env.setdefault("UV_PYTHON_INSTALL_MIRROR", mirror)
    return env


# PyTorch appends a path to the OS error, even on non-English Windows.
# Only return known library names. stderr can contain credentials and user paths.
_TORCH_DLL = re.compile(
    rb'[/\\]torch[/\\]lib[/\\](libiomp5md|libiompstubs5md|c10(?:_cuda)?|shm|'
    rb'torch(?:_cpu|_cuda|_python|_global_deps)?|fbgemm|uv)\.dll["\']'
)
_SETUP_DLL = re.compile(
    rb"totalsegmentator dll setup: (wintrust|imagehlp|vcruntime140(?:_1)?|msvcp140|ucrtbase|libiomp5md)"
    rb"\.dll \[winerror (\d{1,5})\]"
)


def _dll_hint(text: bytes) -> str:
    for line in reversed(text.splitlines()):
        if setup := _SETUP_DLL.search(line):
            return (
                f"TotalSegmentator could not preload {setup[1].decode()}.dll. "
                f"Windows DLL setup failed (WinError {setup[2].decode()}) before importing PyTorch."
            )
        if not (error := re.search(rb"\bwinerror (126|127|193|1114)\b", line)):
            continue
        code = error[1].decode()
        dll = _TORCH_DLL.search(line)
        name = f"PyTorch {dll[1].decode()}.dll" if dll else "a native DLL"
        if code == "126":
            return (
                f"WinError 126: Windows could not find {name} or one of its dependencies. "
                "Check the DLL dependencies in the engine service environment."
            )
        if code == "127":
            return f"WinError 127: A required function was not found while loading {name}. Check for conflicting DLL versions."
        if code == "193":
            return f"WinError 193: Invalid binary format for {name}. Check that Python and its native packages use the same architecture."
        return f"WinError 1114: Initialization of {name} or a dependency failed. Check the engine log for DLL conflicts."
    if b"dll load failed" in text:
        return "TotalSegmentator could not load a native DLL. Check the engine log for the failing import."
    return ""


def startup_hint(stderr: bytes) -> str:
    """Classify diagnostics without exposing paths, proxy URLs or index credentials."""
    text = stderr.lower()
    if hint := _dll_hint(text):
        return hint
    if b"failed to acquire lock" in text or b"when waiting for lock" in text:
        return "The uv cache is busy. Wait for other installations on the engine host to finish, then retry."
    if b"python downloads are set to" in text or b"python downloads are disabled" in text:
        return "uv cannot provision Python while Python downloads are disabled. Check UV_PYTHON_DOWNLOADS and offline mode."
    if any(s in text for s in (b"no interpreter found", b"no python found", b"python-build-standalone",
                                b"failed to download python", b"failed to install python", b"failed to download cpython")):
        return "uv could not provision Python 3.11 or 3.12. Check network access or the Python download mirror."
    if b"no solution found" in text or b"unsatisfiable" in text:
        return "TotalSegmentator dependencies could not be resolved. Check the Python architecture and PyPI mirror."
    if b"permission denied" in text or b"access is denied" in text or b"os error 5)" in text:
        return "TotalSegmentator access denied. Check the engine account's permissions for Python and the uv cache."
    if b"modulenotfounderror" in text or b"importerror" in text:
        return "TotalSegmentator could not import a dependency. Check its isolated Python environment and MCP SDK 2."
    if any(s in text for s in (b"failed to download", b"failed to fetch", b"timed out", b"connection timeout",
                                b"certificate", b"connect error", b"dns error", b"network is disabled")):
        return "TotalSegmentator dependency download failed. Check the PyPI mirror, proxy and network on the engine host."
    return ""
