"""File system tools: read, write, edit, list."""

from __future__ import annotations

import asyncio
import difflib
import mimetypes
import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mira_engine.agent.tools.base import Tool, tool_parameters
from mira_engine.agent.tools.schema import (
    BooleanSchema,
    IntegerSchema,
    StringSchema,
    tool_parameters_schema,
)
from mira_engine.config.loader import get_config_path, get_home_dir
from mira_engine.config.paths import (
    get_media_dir,
    get_mind_dir,
    get_runtime_dir,
    legacy_private_sandbox_dirs,
)
from mira_engine.security import outbound, vault
from mira_engine.utils.helpers import build_image_content_blocks, detect_image_mime


def _is_under(path: Path, directory: Path) -> bool:
    directory = directory.resolve()
    if sys.platform in ("darwin", "win32"):
        # APFS and NTFS are case-insensitive by default: ~/.MIRA/config.json is ~/.mira/config.json.
        return vault.inside(path, directory)
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


# Files directly in MIRA_HOME that hold engine state. Other files there (a
# workspace that is MIRA_HOME itself) stay writable.
_ENGINE_ROOT_FILES = ("organization.json", "workspace.json")


def _is_engine_owned(path: Path) -> bool:
    """Mira's own config, keys and runtime state, which no agent may write.

    Writing them would let a prompt-injected agent switch protections off
    (sandbox, policy-free providers) before exfiltrating. This holds even when
    the tools are not restricted to the workspace.
    """
    home = get_home_dir().expanduser().resolve()
    if _is_under(path, get_config_path().expanduser()):
        return True
    if _is_under(path.parent, home) and _is_under(home, path.parent):  # directly in MIRA_HOME
        name = path.name.casefold()
        # config.json and its backups, organization/workspace state, approval ledgers
        if name.startswith("config") or name in _ENGINE_ROOT_FILES or name.endswith("approvals.jsonl"):
            return True
    # bin/ holds the launcher the desktop runs; .config holds OAuth state in containers;
    # private/ records which sessions are private (a private chat's own folder is its to write);
    # auth/ holds the Mira Account token; mesh/ holds LAN Mesh credentials and Hub state.
    if (own := outbound.own_private_chat_dir()) is not None and _is_under(path, own):
        return False
    owned = (home / "runtime", get_runtime_dir(), home / "config", home / ".config", home / "bin",
             home / "private", home / "auth", home / "mesh")
    return any(_is_under(path, directory) for directory in owned)


def _is_private_data(path: Path) -> bool:
    """``MIRA_HOME/private`` (private chats, their history, the send log with full
    payloads), ``MIRA_HOME/mesh`` (mesh credentials and Hub node ledger),
    a vault folder, or a private conversation's log.

    No file tool reads them: a normal session could otherwise pass them on.
    Vault files are read only through the audited ``vault`` tool; a private turn
    reads its own folder and the private mind.
    """
    home = get_home_dir().expanduser().resolve()
    if _is_under(path, home / "mesh"):
        return True
    if any(vault.inside(path, old) for old in legacy_private_sandbox_dirs(home)):
        return True
    if _is_under(path, home / "private"):
        return not outbound.private_readable(path)
    if any(_is_under(path, root) for root in outbound.private_chat_roots()):
        return not outbound.private_readable(path)
    return vault.is_vault(path) or outbound.is_private_record(path)


def _private_data_error(path: Path) -> str:
    if vault.is_vault(path):
        return f"{path} is in the vault; file tools cannot open it. Use the vault tool to read vault files."
    return f"{path} holds Mira's private records; agents may not open it."


def _resolve_path(
    path: str,
    workspace: Path | None = None,
    allowed_dir: Path | None = None,
    extra_allowed_dirs: list[Path] | None = None,
    allowed_dirs: list[Path] | None = None,
) -> Path:
    """Resolve path against workspace and enforce optional sandbox restriction."""
    p = Path(path).expanduser()
    if not p.is_absolute() and workspace:
        p = workspace / p
    resolved = p.resolve()
    effective_allowed: list[Path] = []
    if allowed_dir is not None:
        effective_allowed.append(allowed_dir)
    effective_allowed.extend(allowed_dirs or [])
    effective_allowed.extend(extra_allowed_dirs or [])

    if effective_allowed:
        media_path = get_media_dir().resolve()
        all_dirs = [*effective_allowed, media_path]
        if not any(_is_under(resolved, d) for d in all_dirs):
            raise PermissionError(f"Path {path} is outside allowed directories")
    return resolved


class _FsTool(Tool):
    """Shared base for filesystem tools."""

    def __init__(
        self,
        workspace: Path | None = None,
        allowed_dir: Path | None = None,
        extra_allowed_dirs: list[Path] | None = None,
        supports_vision: bool = True,
        read_paths: tuple[Path, ...] = (),
        protect_mind: bool = True,
        private_root: Path | None = None,
    ):
        self._workspace = workspace
        # Only Dream may change the long-term mind; agents get a refusal.
        self._protect_mind = protect_mind
        # The private Dream's tools work in the private mind, inside MIRA_HOME/private.
        self._private_root = private_root.resolve() if private_root is not None else None
        self._allowed_dir = allowed_dir
        self._extra_allowed_dirs = extra_allowed_dirs
        self._read_paths: ContextVar[tuple[Path, ...]] = ContextVar(
            f"{self.__class__.__name__}_read_paths", default=read_paths,
        )
        # Whether the active model can accept image input. When False, image
        # reads degrade to a text placeholder instead of emitting base64 the
        # backend would reject.
        self._supports_vision = supports_vision
        self._runtime_workspace: ContextVar[Path | None] = ContextVar(
            f"{self.__class__.__name__}_workspace",
            default=None,
        )
        self._runtime_allowed_dir: ContextVar[Path | None] = ContextVar(
            f"{self.__class__.__name__}_allowed_dir",
            default=None,
        )
        self._runtime_extra_allowed_dirs: ContextVar[list[Path] | None] = ContextVar(
            f"{self.__class__.__name__}_extra_allowed_dirs",
            default=None,
        )

    def set_runtime_context(
        self,
        *,
        workspace: Path,
        allowed_dir: Path | None = None,
        extra_allowed_dirs: list[Path] | None = None,
    ) -> None:
        """Set the per-turn workspace used by a multi-project gateway."""

        self._runtime_workspace.set(workspace)
        self._runtime_allowed_dir.set(allowed_dir)
        self._runtime_extra_allowed_dirs.set(extra_allowed_dirs)

    def clear_runtime_context(self) -> None:
        """Clear the per-turn workspace and fall back to the static workspace."""

        self._runtime_workspace.set(None)
        self._runtime_allowed_dir.set(None)
        self._runtime_extra_allowed_dirs.set(None)

    def set_default_cwd(self, path: Path | None) -> None:
        """Resolve relative Quick Chat paths like exec, keeping the existing access rules."""
        self._runtime_workspace.set(path)

    def _current_workspace(self) -> Path | None:
        if own := outbound.own_private_chat_dir():
            return own
        return self._runtime_workspace.get() or self._workspace

    @contextmanager
    def allow_read_paths(self, paths: tuple[Path, ...]):
        """Attempt-scoped grants; reset even when execution fails or is cancelled."""
        token = self._read_paths.set(paths)
        try:
            yield
        finally:
            self._read_paths.reset(token)

    def _resolve(self, path: str) -> Path:
        workspace = self._current_workspace()
        allowed_dir = self._runtime_allowed_dir.get()
        extra_allowed_dirs = self._runtime_extra_allowed_dirs.get()
        extra_allowed_dirs = list(extra_allowed_dirs if extra_allowed_dirs is not None else self._extra_allowed_dirs or [])
        if (allowed_dir or self._allowed_dir) and (own := outbound.own_private_chat_dir()):
            extra_allowed_dirs.append(own)
        # Do not turn a read grant into write authority or impose restrictions
        # on unrestricted tools. Persisted roots are canonical; retargeted links
        # must not silently expand the original grant.
        if self.name in {"read_file", "list_dir", "grep", "glob"} and (allowed_dir or self._allowed_dir):
            extra_allowed_dirs.extend(p for p in self._read_paths.get() if p.resolve() == p)
        resolved = _resolve_path(
            path,
            workspace=workspace,
            allowed_dir=allowed_dir if allowed_dir is not None else self._allowed_dir,
            extra_allowed_dirs=extra_allowed_dirs,
        )
        if _is_private_data(resolved) and not self._in_private_root(resolved):
            raise PermissionError(_private_data_error(resolved))
        return resolved

    def _in_private_root(self, path: Path) -> bool:
        return self._private_root is not None and _is_under(path, self._private_root)

    def _write_down_request(self, path: Any, content: Any) -> outbound.OutboundRequest | None:
        """A private turn writing outside its own folder asks the user first (once per file)."""
        if not isinstance(path, str) or not path or not outbound.get_turn().sensitive:
            return None
        try:
            target = self._resolve(path)
        except (OSError, PermissionError, RuntimeError, ValueError):
            return None  # execute() reports why
        if not outbound.needs_write_down(target):
            return None
        return outbound.OutboundRequest(tool=self.name, kind="write", target=str(target),
                                        summary=str(content or ""))

    def _resolve_writable(self, path: str) -> Path:
        fp = self._resolve(path)
        if self._protect_mind and _is_under(fp, get_mind_dir().resolve()):
            raise PermissionError(
                f"{fp} is long-term memory maintained by Dream; do not edit it. "
                "Project facts belong in the project's memory/MEMORY.md."
            )
        if _is_engine_owned(fp) and not self._in_private_root(fp):
            raise PermissionError(
                f"{fp} is Mira's own configuration or runtime state; agents may not change it. "
                "Ask the user to change settings in Mira."
            )
        if error := outbound.private_write_error(fp):
            raise PermissionError(error)
        return fp


@dataclass(frozen=True, slots=True)
class ReadFileSpan:
    """In-memory provenance of a successful, untruncated text read."""

    path: str
    resolved: Path
    version: tuple[int, ...]
    offset: int
    limit: int | None
    end: int
    whole: bool

    @staticmethod
    def fingerprint(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class ReadFileText(str):
    """Identical string on the wire; summaries and persisted text lose the span."""

    __slots__ = ("span",)
    span: ReadFileSpan


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("The file path to read"),
        offset=IntegerSchema(
            1,
            description="Line number to start reading from (1-indexed, default 1)",
            minimum=1,
        ),
        limit=IntegerSchema(
            2000,
            description="Maximum number of lines to read (default 2000)",
            minimum=1,
        ),
        required=["path"],
    )
)
class ReadFileTool(_FsTool):
    """Read file contents with bounded streaming line-based pagination."""

    _MAX_CHARS = 128_000
    _DEFAULT_LIMIT = 2000
    _MAX_IMAGE_BYTES = 20 * 1024 * 1024
    _MAX_LINE_BYTES = 256 * 1024
    _FAST_FULL_READ_BYTES = 2 * 1024 * 1024

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            "Read a text file. Output format: LINE_NUM|CONTENT. "
            "Use offset and limit for large files."
        )

    @property
    def read_only(self) -> bool:
        return True

    @staticmethod
    def _decode_utf8_prefix(raw: bytes) -> str:
        """Decode UTF-8 bytes, trimming an incomplete trailing multi-byte sequence if sliced."""
        for trim in range(4):
            chunk = raw[:-trim] if trim else raw
            try:
                return chunk.decode("utf-8")
            except UnicodeDecodeError:
                if trim == 3 or len(raw) <= trim + 1:
                    raise
        raise UnicodeDecodeError("utf-8", raw, 0, len(raw), "invalid utf-8")

    def _read_bounded_line(self, handle: Any, *, max_bytes: int) -> tuple[bytes, bool, bool]:
        """Read one line bounded to ``max_bytes``.

        Returns ``(prefix_bytes, was_truncated, eof)``. When truncated, the
        remainder of the line up to the next newline is discarded in fixed chunks.
        """
        data = handle.readline(max_bytes + 1)
        if not data:
            return b"", False, True
        if len(data) <= max_bytes or data.endswith(b"\n"):
            return data, False, False
        # Drain the rest of the oversized line without unbounded buffering.
        while True:
            extra = handle.readline(65536)
            if not extra or extra.endswith(b"\n"):
                break
        return data[:max_bytes], True, False

    def _read_sync(self, fp: Path, path: str, offset: int, limit: int | None) -> Any:
        before = fp.stat()
        file_size = before.st_size
        if file_size == 0:
            return f"(Empty file: {path})"

        with fp.open("rb") as f:
            def verified_text(text: str, end: int, whole: bool) -> str:
                # Bind the version to the open descriptor, not a later stat of
                # the path (which may already point to a different file).
                version = ReadFileSpan.fingerprint(before)
                try:
                    if not before.st_ino or version != ReadFileSpan.fingerprint(os.fstat(f.fileno())):
                        return text
                except OSError:
                    return text
                result = ReadFileText(text)
                result.span = ReadFileSpan(path, fp, version, offset, limit, end, whole)
                return result

            head = f.read(64)
            mime = detect_image_mime(head) or mimetypes.guess_type(path)[0]
            if mime and mime.startswith("image/"):
                if not self._supports_vision:
                    return (
                        f"(Image file: {path} — {file_size:,} bytes, {mime}. "
                        "The current model has no vision support, so the image "
                        "cannot be shown. Switch to a vision-capable model to "
                        "view it.)"
                    )
                if file_size > self._MAX_IMAGE_BYTES:
                    return (
                        f"Error: Image file {path} is too large "
                        f"({file_size:,} bytes; limit {self._MAX_IMAGE_BYTES:,} bytes)."
                    )
                raw = fp.read_bytes()
                return build_image_content_blocks(raw, mime, str(fp), f"(Image file: {path})")

            # Fast binary check on an initial bounded sample before streaming.
            f.seek(0)
            sample = f.read(min(8192, file_size))
            if b"\x00" in sample:
                return (
                    f"Error: Cannot read binary file {path} (MIME: {mime or 'unknown'}). "
                    "Only UTF-8 text and images are supported."
                )
            try:
                self._decode_utf8_prefix(sample)
            except UnicodeDecodeError:
                return (
                    f"Error: Cannot read binary file {path} (MIME: {mime or 'unknown'}). "
                    "Only UTF-8 text and images are supported."
                )

            f.seek(0)
            # Keep skill instructions on the numbered-text path even for a
            # one-line file, so successful loads have an unambiguous signature.
            if offset == 1 and limit is None and fp.name.lower() != "skill.md":
                probe_limit = max(self._MAX_CHARS * 4 + 4, self._MAX_LINE_BYTES)
                first_raw, first_trunc, _ = self._read_bounded_line(f, max_bytes=probe_limit)
                if not first_trunc and b"\n" not in first_raw and not f.read(1):
                    try:
                        text_content = first_raw.decode("utf-8")
                    except UnicodeDecodeError:
                        return (
                            f"Error: Cannot read binary file {path} (MIME: {mime or 'unknown'}). "
                            "Only UTF-8 text and images are supported."
                        )
                    if len(text_content) > self._MAX_CHARS:
                        return (
                            text_content[: self._MAX_CHARS]
                            + f"\n\n... (truncated — file is {len(text_content):,} chars, limit {self._MAX_CHARS:,})"
                            + "\n(File too large)"
                        )
                    return verified_text(text_content, 1, whole=len(first_raw) == file_size)
                if first_trunc and b"\n" not in first_raw and not f.read(1):
                    try:
                        prefix_text = self._decode_utf8_prefix(first_raw)
                    except UnicodeDecodeError:
                        return (
                            f"Error: Cannot read binary file {path} (MIME: {mime or 'unknown'}). "
                            "Only UTF-8 text and images are supported."
                        )
                    return (
                        prefix_text[: self._MAX_CHARS]
                        + f"\n\n... (truncated — file is {file_size:,} bytes, limit {self._MAX_CHARS:,} chars)"
                        + "\n(File too large)"
                    )
                f.seek(0)

            if offset < 1:
                offset = 1
            effective_limit = limit or self._DEFAULT_LIMIT
            line_no = 0
            selected: list[str] = []
            chars = 0
            stopped_by_limit = False
            truncated = False

            while True:
                raw_line, line_truncated, eof = self._read_bounded_line(f, max_bytes=self._MAX_LINE_BYTES)
                if eof:
                    break
                line_no += 1
                if line_no < offset:
                    continue
                try:
                    decoded = (
                        self._decode_utf8_prefix(raw_line)
                        if line_truncated
                        else raw_line.decode("utf-8")
                    )
                except UnicodeDecodeError:
                    return (
                        f"Error: Cannot read binary file {path} (MIME: {mime or 'unknown'}). "
                        "Only UTF-8 text and images are supported."
                    )
                line_text = decoded.rstrip("\r\n")
                if line_truncated:
                    line_text += " ... (line truncated)"
                    truncated = True
                formatted = f"{line_no}| {line_text}"
                if selected and chars + len(formatted) + 1 > self._MAX_CHARS:
                    truncated = True
                    stopped_by_limit = True
                    break
                if not selected and len(formatted) > self._MAX_CHARS:
                    formatted = formatted[: self._MAX_CHARS] + " ... (line truncated)"
                    truncated = True
                selected.append(formatted)
                chars += len(formatted) + 1
                if len(selected) >= effective_limit:
                    stopped_by_limit = True
                    break

            if not selected:
                return f"Error: offset {offset} is beyond end of file ({line_no} lines)"

            end = offset + len(selected) - 1
            result = "\n".join(selected)
            # Check before counting the remaining newlines for the footer: an
            # unterminated last line can otherwise look like a complete read.
            whole = offset == 1 and f.tell() == file_size

            if file_size <= self._FAST_FULL_READ_BYTES:
                total = line_no
                if stopped_by_limit:
                    # Count remaining lines cheaply for small/medium files.
                    if end < line_no:
                        # The line that tripped MAX_CHARS was already counted in line_no.
                        pass
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        total += chunk.count(b"\n")
                    # If the file does not end with a trailing newline, check last byte.
                    if total == line_no and end == line_no:
                        f.seek(file_size - 1)
                        if f.read(1) != b"\n":
                            pass
                if end < total:
                    result += (
                        f"\n\n(Showing lines {offset}-{end} of {total}. "
                        f"Use offset={end + 1} to continue.)"
                    )
                else:
                    result += f"\n\n(End of file — {total} lines total)"
            elif end < line_no or f.read(1):
                result += (
                    f"\n\n(Showing lines {offset}-{end} of {file_size:,}-byte file. "
                    f"Use offset={end + 1} to continue.)"
                )
            else:
                result += f"\n\n(End of file — {end} lines total)"
            return result if truncated else verified_text(result, end, whole)

    async def execute(
        self,
        path: str | None = None,
        offset: int = 1,
        limit: int | None = None,
        **kwargs: Any,
    ) -> Any:
        try:
            if not path:
                return "Error reading file: Unknown path"
            fp = self._resolve(path)
            if not fp.exists():
                return f"Error: File not found: {path}"
            if not fp.is_file():
                return f"Error: Not a file: {path}"
            return await asyncio.to_thread(self._read_sync, fp, path, offset, limit)
        except PermissionError as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error reading file: {e}"


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("The file path to write to"),
        content=StringSchema("The content to write"),
        required=["path", "content"],
    )
)
class WriteFileTool(_FsTool):
    """Write content to a file."""

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return "Write content to a file. Creates parent directories as needed."

    def outbound_request(self, params: dict[str, Any]) -> outbound.OutboundRequest | None:
        return self._write_down_request(params.get("path"), params.get("content"))

    async def execute(
        self,
        path: str | None = None,
        content: str | None = None,
        **kwargs: Any,
    ) -> str:
        try:
            if not path:
                raise ValueError("Unknown path")
            if content is None:
                raise ValueError("Unknown content")
            fp = self._resolve_writable(path)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
            return f"Successfully wrote {len(content)} bytes to {fp}"
        except PermissionError as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error writing file: {e}"


def _find_match(content: str, old_text: str) -> tuple[str | None, int]:
    """Find exact or indentation-insensitive match of old_text in content."""
    if old_text in content:
        return old_text, content.count(old_text)

    old_lines = old_text.splitlines()
    if not old_lines:
        return None, 0
    stripped_old = [line.strip() for line in old_lines]
    content_lines = content.splitlines()

    candidates: list[str] = []
    for i in range(len(content_lines) - len(stripped_old) + 1):
        window = content_lines[i : i + len(stripped_old)]
        if [line.strip() for line in window] == stripped_old:
            candidates.append("\n".join(window))
    if candidates:
        return candidates[0], len(candidates)
    return None, 0


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("The file path to edit"),
        old_text=StringSchema("The text to find and replace"),
        new_text=StringSchema("The text to replace with"),
        replace_all=BooleanSchema(description="Replace all occurrences (default false)"),
        required=["path", "old_text", "new_text"],
    )
)
class EditFileTool(_FsTool):
    """Edit a file by replacing text."""

    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return (
            "Edit a file by replacing old_text with new_text. "
            "Tolerates minor whitespace/indentation differences."
        )

    def outbound_request(self, params: dict[str, Any]) -> outbound.OutboundRequest | None:
        return self._write_down_request(params.get("path"), params.get("new_text"))

    async def execute(
        self,
        path: str | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
        **kwargs: Any,
    ) -> str:
        try:
            if not path:
                raise ValueError("Unknown path")
            if old_text is None:
                raise ValueError("Unknown old_text")
            if new_text is None:
                raise ValueError("Unknown new_text")

            fp = self._resolve_writable(path)
            if not fp.exists():
                return f"Error: File not found: {path}"

            raw = fp.read_bytes()
            uses_crlf = b"\r\n" in raw
            content = raw.decode("utf-8").replace("\r\n", "\n")
            match, count = _find_match(content, old_text.replace("\r\n", "\n"))

            if match is None:
                return self._not_found_msg(old_text, content, path)
            if count > 1 and not replace_all:
                return (
                    f"Warning: old_text appears {count} times. "
                    "Provide more context to make it unique, or set replace_all=true."
                )

            norm_new = new_text.replace("\r\n", "\n")
            new_content = (
                content.replace(match, norm_new)
                if replace_all
                else content.replace(match, norm_new, 1)
            )
            if uses_crlf:
                new_content = new_content.replace("\n", "\r\n")
            fp.write_bytes(new_content.encode("utf-8"))
            return f"Successfully edited {fp}"
        except PermissionError as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error editing file: {e}"

    @staticmethod
    def _not_found_msg(old_text: str, content: str, path: str) -> str:
        lines = content.splitlines(keepends=True)
        old_lines = old_text.splitlines(keepends=True)
        window = len(old_lines)

        best_ratio, best_start = 0.0, 0
        for i in range(max(1, len(lines) - window + 1)):
            ratio = difflib.SequenceMatcher(None, old_lines, lines[i : i + window]).ratio()
            if ratio > best_ratio:
                best_ratio, best_start = ratio, i

        if best_ratio > 0.5:
            diff = "\n".join(
                difflib.unified_diff(
                    old_lines,
                    lines[best_start : best_start + window],
                    fromfile="old_text (provided)",
                    tofile=f"{path} (actual, line {best_start + 1})",
                    lineterm="",
                )
            )
            return (
                f"Error: old_text not found in {path}.\n"
                f"Best match ({best_ratio:.0%} similar) at line {best_start + 1}:\n{diff}"
            )
        return f"Error: old_text not found in {path}. No similar text found. Verify the file content."

    @staticmethod
    def _not_found_message(old_text: str, content: str, path: str) -> str:
        return EditFileTool._not_found_msg(old_text, content, path)


@tool_parameters(
    tool_parameters_schema(
        path=StringSchema("The directory path to list"),
        recursive=BooleanSchema(description="Recursively list all files (default false)"),
        max_entries=IntegerSchema(
            200,
            description="Maximum entries to return (default 200)",
            minimum=1,
        ),
        required=["path"],
    )
)
class ListDirTool(_FsTool):
    """List directory contents."""

    _DEFAULT_MAX = 200
    _IGNORE_DIRS = {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".coverage",
        "htmlcov",
    }

    @property
    def name(self) -> str:
        return "list_dir"

    @property
    def description(self) -> str:
        return "List the contents of a directory."

    @property
    def read_only(self) -> bool:
        return True

    async def execute(
        self,
        path: str | None = None,
        recursive: bool = False,
        max_entries: int | None = None,
        **kwargs: Any,
    ) -> str:
        try:
            if not path:
                return "Error listing directory: Unknown path"
            dir_path = self._resolve(path)
            if not dir_path.exists():
                return f"Error: Directory not found: {path}"
            if not dir_path.is_dir():
                return f"Error: Not a directory: {path}"

            entries: list[str] = []
            if recursive:
                for root_str, dirnames, filenames in os.walk(dir_path):
                    root_path = Path(root_str)
                    pruned_dirs: list[str] = []
                    for d in sorted(dirnames):
                        if d in self._IGNORE_DIRS:
                            continue
                        sub = root_path / d
                        if _is_private_data(sub.resolve()):
                            continue
                        pruned_dirs.append(d)
                        entries.append(str(sub.relative_to(dir_path)))
                    dirnames[:] = pruned_dirs
                    for fname in sorted(filenames):
                        file_path = root_path / fname
                        if _is_private_data(file_path.resolve()):
                            continue
                        entries.append(str(file_path.relative_to(dir_path)))
                entries.sort()
            else:
                for item in sorted(dir_path.iterdir()):
                    if item.name in self._IGNORE_DIRS or _is_private_data(item.resolve()):
                        continue
                    entries.append(f"{'📁' if item.is_dir() else '📄'} {item.name}")

            if not entries:
                return f"Directory {path} is empty"

            limit = max_entries or self._DEFAULT_MAX
            if len(entries) > limit:
                shown = entries[:limit]
                return (
                    "\n".join(shown)
                    + f"\n\n(Output truncated: showing {limit} of {len(entries)} entries)"
                )
            return "\n".join(entries)
        except PermissionError as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error listing directory: {e}"
