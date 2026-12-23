"""Terminal-only prompt support, loaded when an interactive CLI is used."""

from __future__ import annotations

import os
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document as PtDocument
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.patch_stdout import patch_stdout

__all__ = [
    "PromptSession", "Completer", "Completion", "PtDocument", "HTML", "FileHistory",
    "KeyBindings", "Keys", "patch_stdout", "SafeFileHistory", "MiraCompleter",
    "_COMPLETER_IGNORE_DIRS",
]


class SafeFileHistory(FileHistory):
    """FileHistory that sanitizes surrogate characters on write."""

    def store_string(self, string: str) -> None:
        safe = string.encode("utf-8", errors="surrogateescape").decode(
            "utf-8", errors="replace"
        )
        super().store_string(safe)


# Directories never suggested in file-path completions.
_COMPLETER_IGNORE_DIRS = {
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


class MiraCompleter(Completer):
    """File-path completer triggered by @ in the CLI prompt."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self._file_cache: list[tuple[str, Path]] | None = None

    def _scan_files(self) -> list[str]:
        """Scan workspace once and return sorted relative paths as strings."""
        if self._file_cache is not None:
            return [p for p, _ in self._file_cache]
        entries: list[tuple[str, Path]] = []
        for root_str, dirnames, filenames in os.walk(self.workspace):
            dirnames[:] = [
                d for d in dirnames
                if not d.startswith(".") and d not in _COMPLETER_IGNORE_DIRS
            ]
            root_path = Path(root_str)
            for fname in filenames:
                if fname.startswith("."):
                    continue
                f = root_path / fname
                rel = f.relative_to(self.workspace)
                # Emit POSIX-style separators so completions are consistent across
                # platforms (Windows ``str(rel)`` would yield backslashes, breaking
                # "@dir/file" matching and downstream "/"-style path references).
                entries.append((rel.as_posix(), f))
        entries.sort(key=lambda e: e[0])
        self._file_cache = entries
        return [p for p, _ in entries]

    def get_completions(
        self, document: PtDocument, complete_event: object | None
    ) -> list[Completion]:
        text = document.text_before_cursor
        at_pos = text.rfind("@")
        if at_pos == -1:
            return []
        raw_partial = text[at_pos + 1:]
        filtered_partial = raw_partial.strip()
        yielded = 0
        for rel_str in self._scan_files():
            if filtered_partial and filtered_partial not in rel_str:
                continue
            yield Completion(rel_str, -(len(raw_partial) + 1))
            yielded += 1
            if yielded >= 50:
                break

