"""Install a generated MCP server bundle (ZIP or folder) under ``MIRA_HOME/mcp/<name>/``.

A bundle is a Python MCP server project such as Paper2Agent's ``dist/<repo>-mcp.zip``.
Installing it takes two steps:

1. **Stage**: copy or extract it to ``MIRA_HOME/mcp/.staging/<token>/`` and work out how to
   run it (:func:`read_plan`). A ``mira-mcp.json`` manifest at the bundle root is used when
   present; otherwise the entry point, requirements, Python version and launch environment
   are inferred from the files and ``USAGE.md``. Several candidate entry points are left
   for the user to choose.
2. **Install**: move it to ``MIRA_HOME/mcp/<name>/``, create ``.venv`` with uv, install the
   requirements and return the server config (:func:`install_bundle`).

Manifest (all fields optional)::

    {"name": "tissue", "python": "3.11", "requirements": "src/requirements.txt",
     "entry": "src/TISSUE_mcp.py", "env": {"PYTHONPATH": "src:repo/TISSUE"},
     "tool_timeout": 600,
     "inputs": [{"key": "API_KEY", "label": "API key", "required": true, "secret": true}]}
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from mira_engine.config import loader as config_loader
from mira_engine.config.schema import MCPServerConfig, PythonRuntimeConfig
from mira_engine.runtime import python_env

MANIFEST = "mira-mcp.json"
MAX_FILES = 50_000
MAX_EXTRACTED_BYTES = 4 * 1024**3
# Bundled environments and caches are never used: the install builds its own .venv.
SKIPPED_DIRS = {".venv", "venv", "site-packages", "conda-meta", "__pycache__", ".git",
                "node_modules", ".ipynb_checkpoints", ".pytest_cache", ".mypy_cache", "__MACOSX"}
DEFAULT_TOOL_TIMEOUT = 600  # scientific tools often run for minutes

# Attachment tokens must never fall back to a manual install after an API restart.
ATTACHMENT_PREFIX = "a-"
_TOKEN = re.compile(rf"(?:{ATTACHMENT_PREFIX})?[a-f0-9]{{16}}")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(\S*)$")
_PYTHON_FLAG = re.compile(r"--python[= ](\d+\.\d+)")
_PYTHON_VERSION = re.compile(r"\bPython (3\.\d+)")


class BundleError(ValueError):
    """The bundle can't be staged or installed; the message is shown to the user."""


@dataclass
class BundlePlan:
    """How to install one staged bundle. Paths are relative to the bundle root."""

    token: str
    name: str
    entry: str
    entry_candidates: list[str]
    python: str
    requirements: str
    env: dict[str, str]
    inputs: list[dict[str, Any]]
    tool_timeout: int
    source: str  # "manifest" or "inferred"
    skipped_entries: int = 0  # bundled environment/cache files left out when staging

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def bundles_root() -> Path:
    return config_loader.get_home_dir() / "mcp"


def _staging_root() -> Path:
    return bundles_root() / ".staging"


def new_token() -> str:
    return secrets.token_hex(8)


def staged_dir(token: str) -> Path:
    if not _TOKEN.fullmatch(token):
        raise BundleError("unknown bundle")
    path = _staging_root() / token
    if path.is_symlink() or not path.is_dir():
        raise BundleError("unknown bundle; upload it again")
    return path


def discard(token: str) -> None:
    if _TOKEN.fullmatch(token):
        path = _staging_root() / token
        if path.is_symlink() or path.is_file():
            with suppress(OSError):
                path.unlink()
        else:
            shutil.rmtree(path, ignore_errors=True)


def _skipped(parts: tuple[str, ...]) -> bool:
    return bool(set(parts) & SKIPPED_DIRS) or (bool(parts) and parts[-1] == ".DS_Store")


def stage_attachment(path: Path, token: str, sha256: str, max_bytes: int) -> BundlePlan:
    """Extract only the verified private copy, never reopen the attachment as a ZIP."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.absolute() != path.resolve(strict=True):
        raise BundleError("the attachment must be a regular file, not a symlink")

    def open_source(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    _staging_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, "rb", opener=open_source) as src, tempfile.TemporaryFile(dir=_staging_root()) as snapshot:
        if not os.path.samestat(info, os.fstat(src.fileno())):
            raise BundleError("the attachment changed; inspect it again")
        remaining = max_bytes
        while chunk := src.read(min(1024**2, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise BundleError("the ZIP is larger than 2 GB")
            snapshot.write(chunk)
        snapshot.seek(0)
        if hashlib.file_digest(snapshot, "sha256").hexdigest() != sha256:
            raise BundleError("the attachment digest changed; inspect it again")
        snapshot.seek(0)
        skipped = stage_archive(snapshot, token)
    return read_plan(token, skipped)


def stage_archive(archive: Path | BinaryIO, token: str) -> int:
    """Extract a ZIP into the staging area. Returns how many entries were skipped."""
    dest = _staging_root() / token
    dest.mkdir(mode=0o700 if token.startswith(ATTACHMENT_PREFIX) else 0o777, parents=True, exist_ok=False)
    skipped = 0
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILES:
                raise BundleError(f"the archive has more than {MAX_FILES} entries")
            total = 0
            written = 0
            for info in infos:
                name = PurePosixPath(info.filename.replace("\\", "/"))
                if name.is_absolute() or ".." in name.parts:
                    raise BundleError(f"unsafe path in archive: {info.filename}")
                if _skipped(name.parts):
                    skipped += 1
                    continue
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise BundleError(f"the archive contains a symlink: {info.filename}")
                total += info.file_size
                if total > MAX_EXTRACTED_BYTES:
                    raise BundleError("the archive is larger than 4 GB when extracted")
                target = dest.joinpath(*name.parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as out:
                    while chunk := src.read(65536):
                        written += len(chunk)
                        if written > MAX_EXTRACTED_BYTES:
                            raise BundleError("the archive is larger than 4 GB when extracted")
                        out.write(chunk)
                mode = (info.external_attr >> 16) & 0o777
                if mode & 0o100:
                    target.chmod(0o755)
    except zipfile.BadZipFile as exc:
        shutil.rmtree(dest, ignore_errors=True)
        raise BundleError(f"not a valid ZIP file ({exc})") from None
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return skipped


def stage_directory(source: Path, token: str) -> int:
    """Copy a bundle folder into the staging area. Returns how many entries were skipped."""
    dest = _staging_root() / token
    skipped = 0

    def ignore(directory: str, names: list[str]) -> set[str]:
        nonlocal skipped
        dropped = {n for n in names if n in SKIPPED_DIRS or n == ".DS_Store"}
        skipped += len(dropped)
        return dropped

    try:
        shutil.copytree(source, dest, ignore=ignore, symlinks=True)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    if any(p.is_symlink() for p in dest.rglob("*")):
        shutil.rmtree(dest, ignore_errors=True)
        raise BundleError("the folder contains symlinks; package it as a ZIP without them")
    return skipped


def bundle_root(staged: Path) -> Path:
    """The folder holding the server: a single top-level folder, or the staging dir itself."""
    children = [p for p in staged.iterdir() if p.name not in SKIPPED_DIRS and p.name != ".DS_Store"]
    if len(children) == 1 and children[0].is_dir() and not (staged / MANIFEST).exists():
        return children[0]
    return staged


def default_name(root: Path) -> str:
    """``TISSUE-mcp`` -> ``tissue``: a valid MCP server name."""
    stem = re.sub(r"[-_]?mcp$", "", root.name, flags=re.IGNORECASE) or root.name
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-_").lower()
    return name[:32] or "bundle"


def _entry_candidates(root: Path) -> list[str]:
    """Python files that build a FastMCP/MCP server and run it, best guesses first."""
    found = []
    for folder in (root / "src", root):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.py")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if re.search(r"\b(FastMCP|Server)\(", text) and "__main__" in text:
                found.append(path.relative_to(root).as_posix())

    def rank(rel: str) -> tuple[int, str]:
        stem = PurePosixPath(rel).stem.lower()
        return (0 if stem.endswith("mcp") or stem in {"server", "main"} else 1, rel)

    return sorted(found, key=rank)


def _usage_text(root: Path) -> str:
    for name in ("USAGE.md", "README.md"):
        path = root / name
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    return ""


def _usage_python(usage: str) -> str:
    match = _PYTHON_FLAG.search(usage) or _PYTHON_VERSION.search(usage)
    return match.group(1) if match else ""


def _usage_env(usage: str, entry: str) -> dict[str, str]:
    """``PYTHONPATH=src:repo/X .venv/bin/python src/x_mcp.py`` -> ``{"PYTHONPATH": "src:repo/X"}``."""
    for line in usage.splitlines():
        if entry not in line:
            continue
        env = {}
        for token in line.strip().strip("`").split():
            match = _ENV_ASSIGNMENT.match(token)
            if not match:
                break
            env[match.group(1)] = match.group(2)
        if env:
            return env
    return {}


def _relative_file(root: Path, value: Any, label: str) -> str:
    rel = str(value or "").strip()
    if not rel:
        return ""
    path = (root / rel).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise BundleError(f"{MANIFEST}: {label} '{rel}' is not a file in the bundle")
    return PurePosixPath(rel).as_posix()


def read_plan(token: str, skipped_entries: int = 0) -> BundlePlan:
    root = bundle_root(staged_dir(token))
    manifest_path = root / MANIFEST
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise BundleError(f"{MANIFEST} is not valid JSON: {exc}") from None
        if not isinstance(manifest, dict):
            raise BundleError(f"{MANIFEST} must be a JSON object")
        source = "manifest"
    else:
        manifest = {}
        source = "inferred"

    candidates = _entry_candidates(root)
    entry = _relative_file(root, manifest.get("entry"), "entry") or (candidates[0] if candidates else "")
    if entry and entry not in candidates:
        candidates.insert(0, entry)
    if not entry:
        raise BundleError(
            "no MCP server entry point found: expected a Python file that creates FastMCP(...) "
            f"and runs it under __main__, or an 'entry' in {MANIFEST}. Only Python servers are supported."
        )

    requirements = _relative_file(root, manifest.get("requirements"), "requirements")
    if not requirements:
        for rel in ("src/requirements.txt", "requirements.txt"):
            if (root / rel).is_file():
                requirements = rel
                break

    usage = _usage_text(root)
    python = str(manifest.get("python") or _usage_python(usage)).strip()
    if python and not re.fullmatch(r"3\.\d+(\.\d+)?", python):
        raise BundleError(f"unsupported Python version '{python}'")

    raw_env = manifest.get("env") if "env" in manifest else _usage_env(usage, entry)
    if not isinstance(raw_env, dict):
        raise BundleError(f"{MANIFEST}: env must be an object")
    env = {str(k): str(v) for k, v in raw_env.items() if _ENV_KEY.match(str(k))}

    inputs = []
    for item in manifest.get("inputs") or []:
        if isinstance(item, dict) and _ENV_KEY.match(str(item.get("key", ""))):
            inputs.append({
                "key": str(item["key"]),
                "label": str(item.get("label") or item["key"]),
                "required": bool(item.get("required", False)),
                "secret": bool(item.get("secret", False)),
            })

    timeout = manifest.get("tool_timeout", DEFAULT_TOOL_TIMEOUT)
    tool_timeout = timeout if isinstance(timeout, int) and 1 <= timeout <= 86_400 else DEFAULT_TOOL_TIMEOUT

    return BundlePlan(
        token=token,
        name=default_name(root) if not manifest.get("name") else str(manifest["name"]),
        entry=entry,
        entry_candidates=candidates,
        python=python,
        requirements=requirements,
        env=env,
        inputs=inputs,
        tool_timeout=tool_timeout,
        source=source,
        skipped_entries=skipped_entries,
    )


def _uv_env(python_cfg: PythonRuntimeConfig) -> dict[str, str]:
    # Same scrubbing as project venvs: dependency builds don't see the engine's credentials.
    env = python_env._build_uv_env(python_cfg, None)
    env.pop("PYTHONPATH", None)
    return env


async def _run(args: list[str], *, cwd: Path, env: dict[str, str], log: Callable[[str], None]) -> None:
    log("$ " + " ".join(args))
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    assert proc.stdout is not None
    tail: list[str] = []
    async for raw in proc.stdout:
        line = raw.decode("utf-8", errors="replace").rstrip()
        if line:
            log(line)
            tail = (tail + [line])[-20:]
    if await proc.wait() != 0:
        raise BundleError(f"'{PurePosixPath(args[0]).name} {args[1]}' failed (exit {proc.returncode}): "
                          + (tail[-1] if tail else "no output"))


async def install_bundle(
    plan: BundlePlan,
    *,
    name: str,
    entry: str,
    env: dict[str, str],
    python_cfg: PythonRuntimeConfig,
    log: Callable[[str], None],
) -> MCPServerConfig:
    """Move the staged bundle to ``MIRA_HOME/mcp/<name>/``, build its venv, return its config."""
    if entry not in plan.entry_candidates:
        raise BundleError(f"unknown entry point: {entry}")
    uv = python_env.detect_uv()
    if uv is None:
        raise BundleError("uv is required to install MCP bundles but was not found")
    dest = bundles_root() / name
    if dest.exists():
        raise BundleError(f"{dest} already exists. Check the current MCP list or choose a different name.")

    root = bundle_root(staged_dir(plan.token))
    dest.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(shutil.move, str(root), str(dest))
    await asyncio.to_thread(discard, plan.token)
    try:
        uv_env = _uv_env(python_cfg)
        if plan.python:
            log(f"Making sure Python {plan.python} is available")
            await asyncio.to_thread(python_env.ensure_python_interpreter, uv, plan.python, env=uv_env)
        venv = dest / ".venv"
        await _run([str(uv.path), "venv", str(venv), *(["--python", plan.python] if plan.python else [])],
                   cwd=dest, env=uv_env, log=log)
        python = python_env.venv_python_path(venv)
        if plan.requirements:
            # Requirements may hold paths relative to the bundle root (e.g. "-e repo/X").
            # Compile now: a fresh scientific stack otherwise compiles on the server's first start,
            # which can take longer than an MCP client waits.
            await _run([str(uv.path), "pip", "install", "--compile-bytecode", "--python", str(python),
                        "-r", plan.requirements], cwd=dest, env=uv_env, log=log)
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, dest, True)
        raise
    return MCPServerConfig(
        command=str(python),
        args=[str(dest / entry)],
        env=env,
        cwd=str(dest),
        bundle=name,
        tool_timeout=plan.tool_timeout,
    )


def remove_bundle(name: str) -> None:
    """Delete an installed bundle's folder (only ever inside ``MIRA_HOME/mcp/``)."""
    root = bundles_root().resolve()
    target = (root / name).resolve()
    if target.parent == root and target.name and not target.name.startswith("."):
        shutil.rmtree(target, ignore_errors=True)
