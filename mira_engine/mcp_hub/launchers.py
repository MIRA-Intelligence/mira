"""Resolve MCP stdio launchers (bundled ``uv``/``uvx`` and common tool PATHs).

Desktop background services (especially macOS LaunchAgents) inherit a bare
``PATH`` such as ``/usr/bin:/bin:/usr/sbin:/sbin``. Meanwhile ``mira-engine``
bundles ``uv`` inside the PyInstaller binary, and users commonly install Node.js
(``npx``) under Homebrew, ``nvm``, ``fnm``, ``volta``, ``asdf``/``mise``, or
Windows ``Program Files``.

Centralising launcher discovery and stdio rewrite here keeps the MCP catalog's
availability checks and the live stdio transport in sync.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from mira_engine.mcp_hub import totalsegmentator
from mira_engine.runtime import python_env

_UNSET = object()
_NVM_VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _nvm_sort_key(path: Path) -> tuple[int, int, int, str]:
    match = _NVM_VERSION_RE.match(path.name)
    if not match:
        return (0, 0, 0, path.name)
    return (
        int(match.group(1)),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
        path.name,
    )


def _common_tool_dirs(home: Path) -> list[Path]:
    """Well-known tool directories that desktop services often lack on PATH."""
    if sys.platform == "win32":
        dirs: list[Path] = []
        local_app = os.environ.get("LOCALAPPDATA")
        program_files = os.environ.get("ProgramFiles")
        program_files_x86 = os.environ.get("ProgramFiles(x86)")
        app_data = os.environ.get("APPDATA")
        if local_app:
            dirs.append(Path(local_app) / "Programs" / "nodejs")
            dirs.append(Path(local_app) / "Microsoft" / "WinGet" / "Links")
        if program_files:
            dirs.append(Path(program_files) / "nodejs")
        if program_files_x86:
            dirs.append(Path(program_files_x86) / "nodejs")
        if app_data:
            dirs.append(Path(app_data) / "npm")
        dirs.extend([
            home / ".local" / "bin",
            home / ".cargo" / "bin",
            home / ".volta" / "bin",
        ])
        return dirs

    dirs = [
        home / ".local" / "bin",
        home / ".cargo" / "bin",
        home / ".volta" / "bin",
        home / ".fnm" / "current" / "bin",
        home / "Library" / "Application Support" / "fnm" / "aliases" / "default" / "bin",
        home / ".asdf" / "shims",
        home / ".local" / "share" / "mise" / "shims",
    ]

    nvm_dir = home / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        try:
            versions = sorted(
                (p for p in nvm_dir.iterdir() if p.is_dir()),
                key=_nvm_sort_key,
                reverse=True,
            )
            for version_dir in versions:
                dirs.append(version_dir / "bin")
        except OSError:
            pass

    dirs.extend([
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        Path("/usr/local/sbin"),
        Path("/opt/local/bin"),
        Path("/usr/bin"),
        Path("/bin"),
        Path("/usr/sbin"),
        Path("/sbin"),
    ])
    return dirs


def augmented_search_path(base_path: str | None = None, *, home: Path | None = None) -> str:
    """Return ``base_path`` extended with existing standard tool directories."""
    raw = os.environ.get("PATH", "") if base_path is None else base_path
    resolved_home = Path(home).expanduser() if home is not None else Path.home()

    entries: list[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        cleaned = entry.strip()
        if not cleaned:
            return
        key = cleaned.lower() if sys.platform == "win32" else cleaned
        if key not in seen:
            seen.add(key)
            entries.append(cleaned)

    for part in raw.split(os.pathsep):
        _add(part)

    for candidate in _common_tool_dirs(resolved_home):
        try:
            if candidate.is_dir():
                _add(str(candidate))
        except OSError:
            continue

    return os.pathsep.join(entries)


def _which(cmd: str, search_path: str | None) -> str | None:
    if not search_path:
        return shutil.which(cmd)
    try:
        return shutil.which(cmd, path=search_path)
    except TypeError:
        # Respect 1-arg ``shutil.which`` monkeypatches used in unit tests.
        return shutil.which(cmd)


def _normalized_bare_command(cmd: str) -> str | None:
    """Return lowercase command stem when ``cmd`` is a bare executable name."""
    cleaned = cmd.strip()
    if not cleaned:
        return None
    if os.sep in cleaned or (os.altsep and os.altsep in cleaned):
        return None
    lower = cleaned.lower()
    if lower.endswith(".exe"):
        lower = lower[:-4]
    return lower


def detect_uv_path(*, search_path: str | None = None) -> str | None:
    """Return the usable ``uv`` binary path (bundled PyInstaller binary first)."""
    uv = python_env.detect_uv(search_path=search_path)
    return str(uv.path) if uv is not None else None


def find_launcher(
    cmd: str,
    *,
    search_path: str | None = None,
    uv_path: str | None | object = _UNSET,
) -> str | None:
    """Locate an MCP launcher executable, honouring bundled ``uv`` and augmented PATH."""
    effective_path = augmented_search_path() if search_path is None else search_path
    bare = _normalized_bare_command(cmd)
    if bare == "uv":
        resolved_uv = detect_uv_path(search_path=effective_path) if uv_path is _UNSET else uv_path
        return resolved_uv if isinstance(resolved_uv, str) and resolved_uv else None
    if bare == "uvx":
        resolved_uv = detect_uv_path(search_path=effective_path) if uv_path is _UNSET else uv_path
        if isinstance(resolved_uv, str) and resolved_uv:
            return resolved_uv
        return _which(cmd, effective_path)
    return _which(cmd, effective_path)


def is_launcher_available(
    cmd: str,
    *,
    search_path: str | None = None,
    uv_path: str | None | object = _UNSET,
) -> bool:
    return find_launcher(cmd, search_path=search_path, uv_path=uv_path) is not None


def _has_explicit_path(env: dict[str, str]) -> bool:
    if sys.platform == "win32":
        return any(k.lower() == "path" for k in env)
    return "PATH" in env


def _prepend_dir_to_path(directory: str, path_value: str) -> str:
    if not directory:
        return path_value
    parts = [p for p in path_value.split(os.pathsep) if p]
    key = directory.lower() if sys.platform == "win32" else directory
    filtered = [p for p in parts if (p.lower() if sys.platform == "win32" else p) != key]
    return os.pathsep.join([directory, *filtered])


def resolve_stdio_launch(
    command: str,
    args: list[str],
    env: dict[str, str] | None = None,
    *,
    search_path: str | None = None,
) -> tuple[str, list[str], dict[str, str] | None]:
    """Resolve an MCP stdio command/args/env for bundled and background runtimes.

    - ``uv`` resolves to the bundled PyInstaller ``uv`` (or PATH/PyPI ``uv``).
    - ``uvx <args>`` routes through ``<uv> tool run <args>`` when ``uv`` is
      available, so bundled ``uv`` covers both ``uv`` and ``uvx`` MCP servers
      without shipping a second binary.
    - Other bare commands (e.g. ``npx``) are resolved against the augmented
      ``PATH``, and the child ``PATH`` is populated so shebang scripts like
      ``#!/usr/bin/env node`` find their sibling interpreter under launchd.
    """
    effective_path = augmented_search_path() if search_path is None else search_path
    bare = _normalized_bare_command(command)

    resolved_command = command
    resolved_args = list(args)
    resolved_dir = ""

    if bare == "uv":
        uv = detect_uv_path(search_path=effective_path)
        if uv:
            resolved_command = uv
            resolved_dir = str(Path(uv).parent)
    elif bare == "uvx":
        uv = detect_uv_path(search_path=effective_path)
        if uv:
            resolved_command = uv
            resolved_args = ["tool", "run", *resolved_args]
            resolved_dir = str(Path(uv).parent)
        else:
            uvx = _which(command, effective_path)
            if uvx:
                resolved_command = uvx
                resolved_dir = str(Path(uvx).parent)
    elif bare is not None:
        hit = _which(command, effective_path)
        if hit:
            resolved_command = hit
            resolved_dir = str(Path(hit).parent)

    child_env: dict[str, str] = dict(env) if env else {}
    is_totalseg = bare == "uv" and args == totalsegmentator.UV_ARGS
    if is_totalseg:
        child_env = totalsegmentator.download_env(child_env)
        if sys.platform == "win32" and getattr(sys, "_MEIPASS", None):
            resolved_args = totalsegmentator.windows_tool_args()
    if sys.platform == "win32" and (is_totalseg or Path(command).stem.lower() == totalsegmentator.COMMAND):
        # The MCP SDK passes SYSTEMROOT but omits WINDIR. Preserve it in the
        # service and its CLI children without copying the engine environment.
        if not any(key.upper() == "WINDIR" for key in child_env):
            windir = os.environ.get("WINDIR") or os.environ.get("SYSTEMROOT")
            if windir:
                child_env["WINDIR"] = windir
    if not _has_explicit_path(child_env) and (effective_path or resolved_dir):
        child_env["PATH"] = _prepend_dir_to_path(resolved_dir, effective_path)
        # uv is already invoked by absolute path. Its PyInstaller directory
        # also contains the engine's DLLs, which must not take precedence
        # over the external interpreter's own native libraries on Windows.
        bundle = getattr(sys, "_MEIPASS", None)
        if is_totalseg and sys.platform == "win32" and bundle:
            root = Path(bundle)
            child_env["PATH"] = os.pathsep.join(
                part for part in child_env["PATH"].split(os.pathsep)
                if part and not Path(part.strip('"')).is_relative_to(root)
            )

    return resolved_command, resolved_args, child_env or None
