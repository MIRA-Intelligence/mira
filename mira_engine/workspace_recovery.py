"""Local, additive recovery of Mira projects and quick chats. Never switch the active root."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from mira_engine.agent.tools.filesystem import _is_engine_owned, _is_private_data
from mira_engine.config.loader import get_home_dir
from mira_engine.projects import PROJECT_META_SCHEMA_VERSION, validate_project_id
from mira_engine.security import outbound, vault
from mira_engine.utils.helpers import safe_filename

if TYPE_CHECKING:
    from mira_engine.channels.ui import UiChannel


class RecoveryError(ValueError):
    """A reason code safe to return to the model, without a filename or user content."""


def _check(path: Path) -> None:
    if path.resolve(strict=False) != path or path.is_symlink():
        raise RecoveryError("link")
    if _is_engine_owned(path) or _is_private_data(path) or vault.root_of(path):
        raise RecoveryError("protected")


def _ordinary(path: Path) -> os.stat_result:
    info = path.lstat()
    if (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
        or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
    ):
        raise RecoveryError("link_or_special_file")
    return info


def _identity(value: object) -> str:
    if not isinstance(value, str):
        raise RecoveryError("invalid_id")
    name = validate_project_id(value)
    if (
        value != name
        or name.startswith(".")
        or name.endswith(".")
        or Path(name).is_reserved()
        or safe_filename(name) != name
    ):
        raise RecoveryError("invalid_id")
    return name


def _quick(ident: str) -> bool:
    return ident.startswith("chat-") or ident == "__normal__"


def _check_log(path: Path, key: str | None = None) -> bool:
    """Validate locally. Never instantiate SessionManager here: reads can migrate old files."""
    _check(path)
    _ordinary(path)
    # Engines that renamed web_ to ui_ retained the old event keys, and
    # subsequent appends can legitimately contain both keys for the same ID.
    keys = {f"{prefix}:{key.partition(':')[2]}" for prefix in ("ui", "web")} if key else set()
    ui_visible = messages_visible = False
    with path.open(encoding="utf-8") as records:
        for line in records:
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise RecoveryError("invalid_log")
            if event.get("schema_version", 2) not in (1, 2):
                raise RecoveryError("unknown_log_format")
            if key and event.get("key", key) not in keys:
                raise RecoveryError("key_conflict")
            kind = event.get("_type")
            if kind == "metadata":
                int(event.get("last_consolidated") or 0)
                meta = event.get("metadata", {})
                if not isinstance(meta, dict) or meta.get("sensitivity") == outbound.SENSITIVE:
                    raise RecoveryError("protected")
            elif kind == "session_reset":
                messages_visible = False
            elif kind in ("message", "ui_event") or (kind is None and "role" in event):
                record = event.get("event" if kind == "ui_event" else "message") if kind else event
                if not isinstance(record, dict):
                    raise RecoveryError("invalid_log")
                details = record.get("metadata")
                if isinstance(details, dict) and details.get("sensitivity") == outbound.SENSITIVE:
                    raise RecoveryError("protected")
                if record.get("role") in {"user", "assistant"} and record.get("content"):
                    if kind == "ui_event":
                        ui_visible = True
                    else:
                        messages_visible = True
            elif key:
                raise RecoveryError("unknown_log_format")
    return ui_visible or messages_visible


@dataclass(frozen=True)
class Item:
    kind: str
    ident: str
    path: Path
    destination: Path
    stamp: tuple[int, int, int]
    assets: Path | None = None

    def transfers(self, workspace: Path) -> Iterable[tuple[Path, Path]]:
        if self.path != self.destination:
            yield self.path, self.destination
        if self.assets is not None:
            yield self.assets, workspace / "chats" / self.ident


def _stamp(path: Path) -> tuple[int, int, int]:
    info = _ordinary(path)
    return info.st_ino, info.st_size, info.st_mtime_ns


def _chat(source: Path, workspace: Path, path: Path) -> Item:
    prefix, _, raw = path.stem.partition("_")
    ident = _identity(raw)
    if (
        prefix not in ("web", "ui")
        or not _quick(ident)
        or path.suffix != ".jsonl"
        or "_run_" in ident
    ):
        raise RecoveryError("not_quick_chat")
    if outbound.is_marked(session_key=f"ui:{ident}") or outbound.private_chat_root(ident):
        raise RecoveryError("protected")
    stamp = _stamp(path)
    if not _check_log(path, f"{prefix}:{ident}"):
        raise RecoveryError("empty_log")
    dest = workspace / ".mira" / "sessions" / f"ui_{ident}.jsonl"
    _check(dest)
    # Older log names are read in place by SessionManager only when no ui_ log exists.
    for other in (dest.with_name(f"web_{ident}.jsonl"), get_home_dir() / "sessions" / dest.name):
        if other != path and os.path.lexists(other):
            raise RecoveryError("id_conflict")
    assets = None
    if source != workspace:
        for parent in ("chats", "projects", ".mira/projects"):
            candidate = source / parent / ident
            if os.path.lexists(candidate):
                _check(candidate)
                if not candidate.is_dir() or (candidate / ".mira/project.json").exists() or assets:
                    raise RecoveryError("ambiguous_assets")
                assets = candidate
            if os.path.lexists(workspace / parent / ident):
                raise RecoveryError("id_conflict")
    return Item("chat", ident, path, dest, stamp, assets)


def _project(source: Path, workspace: Path, path: Path) -> Item:
    marker = path / ".mira/project.json"
    _check(marker)
    stamp = _stamp(marker)
    meta = json.loads(marker.read_text("utf-8-sig"))
    if (
        not isinstance(meta, dict)
        or meta.get("schema_version", PROJECT_META_SCHEMA_VERSION) != PROJECT_META_SCHEMA_VERSION
    ):
        raise RecoveryError("invalid_project")
    ident = _identity(meta.get("id"))
    if _quick(ident):
        raise RecoveryError("ambiguous_id")
    if not isinstance(meta.get("display_name", ""), (str, type(None))):
        raise RecoveryError("invalid_project")
    if meta.get("sensitivity") == outbound.SENSITIVE or outbound.is_marked(project_dir=path):
        raise RecoveryError("protected")
    if source == workspace and path.parent in (workspace, workspace / "projects"):
        dest = path
    else:
        dest = workspace / "projects" / ident
    if dest.is_relative_to(path) and dest != path:
        raise RecoveryError("overlap")
    return Item("project", ident, path, dest, stamp)


def inspect_item(source: Path, workspace: Path, relative: str) -> Item:
    """Resolve one explicit mapping without relying on batch discovery or old absolute paths."""
    rel = Path(relative)
    if (
        not rel.parts
        or rel.anchor
        or ".." in rel.parts
        or any(":" in part or part.endswith((".", " ")) for part in rel.parts)
    ):
        raise RecoveryError("invalid_relative_path")
    path = source / rel
    _check(path)
    _ordinary(path)
    if path.is_dir():
        if any(part.casefold() in {".mira", "skills", "memory", "chats"} for part in rel.parts):
            raise RecoveryError("not_project_location")
        return _project(source, workspace, path)
    if (source / ".mira/project.json").exists() or rel.parent not in (
        Path(".mira/sessions"),
        Path("sessions"),
    ):
        raise RecoveryError("not_workspace_log")
    return _chat(source, workspace, path)


def discover(source: Path) -> Iterable[str]:
    """Only documented roots. An explicitly mapped archive can be recovered separately."""
    for parent in (source, source / "projects"):
        _check(parent)
        if parent.is_dir():
            for child in sorted(parent.iterdir()):
                if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                    continue
                if (child / ".mira/project.json").is_file():
                    yield str(child.relative_to(source))
    logs = source / ".mira/sessions"
    _check(logs)
    if logs.is_dir():
        for path in sorted(logs.glob("*.jsonl")):
            if path.stem.startswith(("ui_chat-", "web_chat-")) or path.stem in {
                "ui___normal__",
                "web___normal__",
            }:
                yield str(path.relative_to(source))


def check_destination(
    item: Item, workspace: Path, projects: dict[str, Path], hidden: set[str], chats: set[str]
) -> None:
    name = item.ident.casefold()
    _check(item.destination)
    if name in hidden:
        raise RecoveryError("hidden")
    if name in projects:
        if item.kind == "project" and projects[name] == item.path:
            raise RecoveryError("already_present")
        raise RecoveryError("id_conflict")
    if name in chats:
        raise RecoveryError("already_present" if item.path == item.destination else "id_conflict")
    # UiChannel resolves project candidates before opening a workspace-level chat.
    for root in (workspace, workspace / "projects"):
        other = root / item.ident
        if other != item.path and os.path.lexists(other):
            raise RecoveryError("id_conflict")
    for path, dest in item.transfers(workspace):
        _check(dest)
        if os.path.lexists(dest) or dest.is_relative_to(path):
            raise RecoveryError("id_conflict")


def map_item(
    source: Path,
    workspace: Path,
    relative: str,
    projects: dict[str, Path],
    hidden: set[str],
    chats: set[str],
) -> Item:
    item = inspect_item(source, workspace, relative)
    check_destination(item, workspace, projects, hidden, chats)
    return item


def plan(
    source: Path, workspace: Path, projects: dict[str, Path], hidden: set[str], chats: set[str]
) -> tuple[list[Item], Counter]:
    skipped = Counter()
    candidates = []
    for name in discover(source):
        try:
            candidates.append(map_item(source, workspace, name, projects, hidden, chats))
        except RecoveryError as exc:
            skipped[str(exc)] += 1
        except (ValueError, KeyError, OSError, RuntimeError, TypeError, OverflowError):
            skipped["unreadable_or_invalid"] += 1
    counts = Counter(i.ident.casefold() for i in candidates)
    ready = [i for i in candidates if counts[i.ident.casefold()] == 1]
    if len(ready) < len(candidates):
        skipped["duplicate_id"] += len(candidates) - len(ready)
    return ready, skipped


def _copy_file(src: Path, tmp: Path) -> None:
    """Stage bytes on the target volume and check both consistency and integrity."""
    original = _stamp(src)
    digest = hashlib.sha256()
    with src.open("rb") as reader, tmp.open("xb") as writer:
        while block := reader.read(1024 * 1024):
            digest.update(block)
            writer.write(block)
        writer.flush()
        os.fsync(writer.fileno())
    with tmp.open("rb") as reader:
        copied = hashlib.file_digest(reader, "sha256")
    if _stamp(src) != original or copied.digest() != digest.digest():
        raise RecoveryError("changed_or_corrupt")


def _copy_folder(src: Path, tmp: Path) -> None:
    _check(src)
    original = _stamp(src)
    if get_home_dir().resolve().is_relative_to(src):
        raise RecoveryError("contains_profile")
    tmp.mkdir()
    for entry in src.iterdir():
        _ordinary(entry)
        target = tmp / entry.name
        if entry.is_dir():
            # A copied skill could take precedence over the trusted builtin on the next turn.
            if entry.name.casefold() == "skills" and any(entry.iterdir()):
                raise RecoveryError("contains_skills")
            if (entry / ".mira/project.json").is_file():
                raise RecoveryError("nested_project")
            _copy_folder(entry, target)
        else:
            if entry.parent.name == "sessions" and entry.suffix == ".jsonl":
                _check_log(entry)
            elif entry.name == "history.jsonl":
                _check(entry)
            if entry.parent.name.casefold() == ".mira" and entry.name.casefold() in {
                "config.json",
                "organization.json",
                "workspace.json",
                "plugin_overrides.json",
            }:
                raise RecoveryError("contains_profile")
            _copy_file(entry, target)
    if original != _stamp(src):
        raise RecoveryError("source_changed")


def _has_project_history(directory: Path, ident: str) -> bool:
    logs = directory / ".mira/sessions"
    paths = [logs / f"{prefix}_{ident}.jsonl" for prefix in ("ui", "web")]
    existing = [path for path in paths if os.path.lexists(path)]
    if len(existing) > 1:
        raise RecoveryError("conflicting_project_sessions")
    return bool(existing) and _check_log(existing[0], f"ui:{ident}")


def stage(item: Item, source: Path, workspace: Path, scratch: Path) -> list[tuple[Path, Path]]:
    """Only write in scratch. A cancelled worker cannot publish anything."""
    relative = str(item.path.relative_to(source))
    if inspect_item(source, workspace, relative) != item:
        raise RecoveryError("source_changed")
    staged = []
    for path, dest in item.transfers(workspace):
        tmp = scratch / str(len(staged))
        if path.is_dir():
            _copy_folder(path, tmp)
            if item.kind == "project":
                marker = tmp / ".mira/project.json"
                meta = json.loads(marker.read_text("utf-8-sig"))
                if meta["id"] != item.ident or meta.get("sensitivity") == outbound.SENSITIVE:
                    raise RecoveryError("changed_project")
                _has_project_history(tmp, item.ident)
                meta["project_dir"] = str(dest)
                marker.write_text(
                    json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
        else:
            _copy_file(path, tmp)
        staged.append((tmp, dest))
    if inspect_item(source, workspace, relative) != item:
        raise RecoveryError("source_changed")
    return staged


def prepare_copy(item: Item, source: Path, workspace: Path):
    # The worker owns scratch until it returns. Cancellation never races its cleanup.
    scratch = tempfile.TemporaryDirectory(dir=workspace, prefix=".recover-")
    try:
        return scratch, stage(item, source, workspace, Path(scratch.name))
    except BaseException:
        scratch.cleanup()
        raise


def current_bindings(ui: UiChannel) -> tuple[dict[str, Path], set[str], set[str]]:
    projects = ui.project_registry
    return (
        {key.casefold(): path for key, path in projects.project_dirs.items()},
        {key.casefold() for key in projects.hidden_project_ids},
        {chat["id"].casefold() for chat in ui.organization_store.snapshot()["chats"]},
    )


def publish(ui: UiChannel, item: Item, staged: list[tuple[Path, Path]], backup: Path) -> None:
    """Short, non-awaiting commit on the UI loop. Publish the index last."""
    check_destination(item, ui.projects_root, *current_bindings(ui))
    published = []
    try:
        for tmp, dest in staged:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _check(dest)
            if os.path.lexists(dest):
                raise RecoveryError("id_conflict")
            if tmp.is_file() and os.name != "nt":
                # rename() on POSIX would replace a concurrently created log.
                os.link(tmp, dest)
                tmp.unlink()
            else:
                tmp.rename(dest)
            published.append((tmp, dest, _stamp(dest)))
        if item.kind == "chat":
            ui.organization_store.restore_missing_chat(item.ident, backup)
        else:
            ui.project_registry.restore_missing_project(item.ident, item.destination, backup)
    except BaseException:
        for tmp, dest, stamp in reversed(published):
            if _stamp(dest) == stamp:
                dest.rename(tmp)
        raise


def verify_index(item: Item, index: Path) -> bool:
    """Read back the published entry. A failed check is not a reason to write again."""
    data = json.loads(index.read_text(encoding="utf-8"))
    section = "chats" if item.kind == "chat" else "projects"
    rows = [row for row in data[section] if row["id"].casefold() == item.ident.casefold()]
    if len(rows) != 1 or rows[0]["id"] != item.ident:
        raise RecoveryError("index_changed")
    if item.kind == "chat":
        if not _check_log(item.destination, f"ui:{item.ident}"):
            raise RecoveryError("empty_log")
        return True
    marker = item.destination / ".mira/project.json"
    if (
        Path(rows[0]["project_dir"]) != item.destination
        or json.loads(marker.read_text(encoding="utf-8-sig"))["id"] != item.ident
    ):
        raise RecoveryError("project_changed")
    return _has_project_history(item.destination, item.ident)
