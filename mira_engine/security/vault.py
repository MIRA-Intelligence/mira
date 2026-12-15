"""The vault: folders of private files that only the ``vault`` tool reads.

``<MIRA_HOME>/vault`` is always a vault; ``vault.paths`` in the config adds
more, and only the user changes them (in Mira's settings; agents cannot write
the config). Host policy ``[vault] allowed_roots`` limits which folders a user
may add.

Every other way in is closed:

* the file tools (read, write, edit, list, grep, glob) refuse a vault, the
  private compartment (``MIRA_HOME/private``) and writes to the mind, whatever
  ``restrict_to_workspace`` says; paths are compared after resolving symlinks,
  and without regard to case on macOS and Windows;
* no sandbox mounts a vault: one inside the workspace is masked, and a
  sandbox path that contains a vault is a configuration error.

The ``vault`` tool lists, searches and reads files there (text is extracted
from PDF and Word files, with the extracted text cached in
``MIRA_HOME/private/index``, never inside the vault), and copies one file into
the current private chat's folder. Every call is written to the send log.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from mira_engine.config.schema import Config, VaultConfig

# Larger files are not read or searched.
MAX_FILE_BYTES = 50 * 1024 * 1024
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".Trash", ".mira"})
_TEXT_SUFFIXES = frozenset({".json", ".jsonl", ".xml", ".yaml", ".yml", ".log", ".ini", ".cfg"})
_CASE_INSENSITIVE = sys.platform in ("darwin", "win32")

# None until configured: then the config file is read once.
_configured: tuple[str, ...] | None = None


def configure(config: "VaultConfig | None") -> None:
    """Apply the user's ``vault`` settings (gateway start and reload)."""
    global _configured
    _configured = tuple(str(p) for p in (config.paths if config else []) if str(p).strip())


def configured_paths() -> tuple[str, ...]:
    if _configured is None:
        from mira_engine.config.loader import load_config

        try:
            configure(load_config().vault)
        except Exception as exc:  # noqa: BLE001 - an unreadable config leaves the default vault
            logger.warning("Cannot read the vault settings: {}", exc)
            configure(None)
    return _configured or ()


def _home() -> Path:
    from mira_engine.config.loader import get_home_dir

    return get_home_dir().expanduser().resolve()


def default_root() -> Path:
    return _home() / "vault"


def resolve(path: str | Path) -> Path | None:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _key(path: Path) -> str:
    text = str(path)
    return text.casefold() if _CASE_INSENSITIVE else text


def inside(path: Path, root: Path) -> bool:
    """``path`` is ``root`` or below it (both already resolved)."""
    inner, outer = _key(path), _key(root)
    if inner == outer:
        return True
    return inner.startswith(outer.rstrip(os.sep) + os.sep) or (os.altsep is not None
                                                             and inner.startswith(outer.rstrip(os.altsep) + os.altsep))


def ensure_default_root() -> Path:
    root = default_root()
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        logger.warning("Cannot create the vault {}: {}", root, exc)
    return root


_roots_cache: tuple[tuple[Path, tuple[str, ...]], tuple[Path, ...]] | None = None


def roots() -> tuple[Path, ...]:
    """Every vault folder, resolved; the default one first."""
    global _roots_cache
    default = default_root()
    key = (default, configured_paths())
    if _roots_cache is not None and _roots_cache[0] == key:
        return _roots_cache[1]
    found = [default]
    for raw in key[1]:
        path = resolve(raw)
        if path is not None:
            found.append(path)
    result = tuple(dict.fromkeys(found))
    _roots_cache = (key, result)
    return result


def root_of(path: Path) -> Path | None:
    for root in roots():
        if inside(path, root):
            return root
    return None


def is_vault(path: str | Path) -> bool:
    """Whether ``path`` is in a vault, apart from the current turn's own vault project."""
    resolved = resolve(path)
    if resolved is None or root_of(resolved) is None:
        return False
    return not _own_vault_project(resolved)


def _own_vault_project(path: Path) -> bool:
    """A vault folder the user opened as a project is read-write for that project's
    (private) turns; the rest of the vault stays closed to them."""
    from mira_engine.security.outbound import get_turn, vault_projects

    turn = get_turn()
    if not turn.sensitive or not turn.write_root:
        return False
    root = resolve(turn.write_root)
    if root is None or not inside(path, root):
        return False
    return any(_key(root) == _key(Path(p)) for p in vault_projects())


def contained_in(path: Path) -> Path | None:
    """A vault folder inside ``path`` (a sandbox mount would show it), or None.

    The default vault is left out: it is in MIRA_HOME, which every sandbox masks.
    """
    home = _home()
    for root in roots():
        if inside(root, path) and not inside(root, home):
            return root
    return None


def policy_allows(root: Path) -> bool:
    """Whether host policy lets the vault tool read ``root``."""
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    if root == default_root():
        return True
    try:
        allowed = load_host_policy().vault_allowed_roots
    except HostPolicyError:
        return False
    if not allowed:
        return True
    return any(inside(root, r) for r in (resolve(a) for a in allowed) if r is not None)


# ── configuration from the UI ────────────────────────────────────────


def validate_paths(raw: Iterable[Any], config: "Config") -> list[str]:
    """Clean a list of vault folders from the UI, or raise ValueError."""
    from mira_engine.security.host_policy import load_host_policy

    policy = load_host_policy()
    home = _home()
    workspace = resolve(config.workspace_path)
    sandbox_paths = [*config.tools.exec.sandbox_read_only_paths, *policy.read_only_paths, *policy.read_write_paths]
    cleaned: list[str] = []
    for value in raw:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("vault paths must be non-empty strings")
        text = value.strip()
        if not Path(text).expanduser().is_absolute():
            raise ValueError(f"{text}: a vault path must be absolute")
        path = resolve(text)
        if path is None:
            raise ValueError(f"{text}: invalid path")
        if path == default_root():
            continue
        if path.parent == path or path == Path.home().resolve():
            raise ValueError(f"{text}: a whole disk or home folder cannot be a vault; choose a folder inside it")
        if inside(home, path) or inside(path, home):
            raise ValueError(f"{text}: overlaps Mira's own folder ({home}); use {default_root()} or a folder elsewhere")
        if workspace is not None and inside(workspace, path):
            raise ValueError(f"{text}: contains Mira's workspace ({workspace})")
        for raw_sandbox in sandbox_paths:
            sandbox_path = resolve(raw_sandbox)
            if sandbox_path is not None and (inside(path, sandbox_path) or inside(sandbox_path, path)):
                raise ValueError(f"{text}: overlaps the sandbox path {raw_sandbox}; remove one of them")
        if policy.vault_allowed_roots and not any(
            inside(path, r) for r in (resolve(a) for a in policy.vault_allowed_roots) if r is not None
        ):
            raise ValueError(f"{text}: the host policy only allows vaults under "
                             + ", ".join(policy.vault_allowed_roots))
        cleaned.append(text)
    return list(dict.fromkeys(cleaned))


def _icloud(path: Path) -> bool:
    home = Path.home()
    mobile = home / "Library" / "Mobile Documents"
    if inside(path, resolve(mobile) or mobile):
        return True
    # "Desktop & Documents Folders" sync shows up as these folders in iCloud Drive.
    drive = mobile / "com~apple~CloudDocs"
    return any(inside(path, home / name) and (drive / name).exists() for name in ("Desktop", "Documents"))


def _onedrive(path: Path) -> bool:
    for env in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        base = os.environ.get(env)
        if base and (root := resolve(base)) is not None and inside(path, root):
            return True
    return any(part.casefold().startswith("onedrive") for part in path.parts)


def root_status(root: Path) -> dict[str, Any]:
    """What the settings page shows for one vault folder."""
    warnings: list[str] = []
    readable = False
    exists = root.is_dir()
    if exists:
        try:
            next(os.scandir(root), None)
            readable = True
        except PermissionError:
            warnings.append("macos_privacy" if sys.platform == "darwin" else "permission")
        except OSError:
            warnings.append("permission")
    else:
        warnings.append("missing")
    if sys.platform == "darwin" and _icloud(root):
        warnings.append("icloud")
    if _onedrive(root):
        warnings.append("onedrive")
    if not policy_allows(root):
        warnings.append("policy")
    return {"path": str(root), "default": root == default_root(), "exists": exists,
            "readable": readable, "warnings": warnings}


def status() -> dict[str, Any]:
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    ensure_default_root()
    try:
        allowed = list(load_host_policy().vault_allowed_roots)
    except HostPolicyError:
        allowed = []
    entries = [{**root_status(default_root()), "source": None}]
    for raw in configured_paths():
        path = resolve(raw)
        if path is not None and path != default_root():
            entries.append({**root_status(path), "source": raw})
    return {"paths": list(configured_paths()), "roots": entries, "allowed_roots": allowed, "platform": sys.platform}


def permission_hint(path: Path) -> str:
    if sys.platform == "darwin":
        return (f"macOS has not given Mira access to {path}. Ask the user to allow it in System "
                "Settings → Privacy & Security → Files and Folders (or Full Disk Access).")
    return f"Mira has no permission to read {path}."


# ── reading ──────────────────────────────────────────────────────────


def walk(base: Path, *, max_bytes: int | None = MAX_FILE_BYTES,
         cancelled: Callable[[], bool] | None = None) -> Iterator[Path]:
    """Visit visible regular files without following links. Name lookups have no size limit."""
    for dirpath, dirnames, filenames in os.walk(base):
        if cancelled and cancelled():
            return
        children = []
        for name in sorted(dirnames):
            if name.startswith(".") or name in SKIP_DIRS:
                continue
            try:
                info = (Path(dirpath) / name).lstat()
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                children.append(name)
        dirnames[:] = children
        for name in sorted(filenames):
            if cancelled and cancelled():
                return
            if name.startswith("."):
                continue
            path = Path(dirpath) / name
            try:
                info = path.lstat()
            except OSError:
                continue
            if (stat.S_ISREG(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                    and (max_bytes is None or info.st_size <= max_bytes)):
                yield path


def searchable(path: Path) -> bool:
    from mira_engine.knowledge.ingest.documents import DOCUMENT_SUFFIXES

    suffix = path.suffix.lower()
    return suffix in DOCUMENT_SUFFIXES or suffix in _TEXT_SUFFIXES


def _index_dir() -> Path:
    path = _home() / "private" / "index"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def extract_text(path: Path) -> str | None:
    """The file's text (PDF and Word extracted), or None for binary files.

    Extracted text is cached outside the vault, keyed by path, size and mtime.
    """
    from mira_engine.knowledge.ingest.documents import decode_text, extract_document, is_document

    stat = path.stat()
    if stat.st_size > MAX_FILE_BYTES:
        raise ValueError(f"{path.name} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    if not is_document(path):
        return decode_text(path.read_bytes())
    if path.suffix.lower() not in (".pdf", ".docx"):
        document = extract_document(path)
        return document.text if document is not None else None
    stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    cache = _index_dir() / (hashlib.sha256(str(path).encode()).hexdigest() + ".json")
    try:
        cached = json.loads(cache.read_text(encoding="utf-8"))
        if cached.get("stamp") == stamp:
            return cached.get("text")
    except (OSError, ValueError):
        pass
    document = extract_document(path)
    text = document.text if document is not None else None
    try:
        fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"stamp": stamp, "text": text}, handle, ensure_ascii=False)
    except OSError as exc:
        logger.warning("Cannot cache the text of a vault file: {}", exc)
    return text


def audit(action: str, target: str, *, allowed: bool, reason: str) -> None:
    """One send-log record per vault call (the file's content is never logged)."""
    from mira_engine.security import send_log
    from mira_engine.security.outbound import get_turn

    record = {
        "kind": "tool",
        **send_log._turn_fields(),
        "attended": get_turn().attended,
        "tool": "vault",
        "outbound_kind": "vault",
        "target": f"{action} {target}".strip(),
        "attachments": 0,
        "decision": "allow" if allowed else "deny",
        "reason": reason,
    }
    send_log.append(record)
