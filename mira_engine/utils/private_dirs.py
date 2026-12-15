"""Directory creation and anchored access for private workspace writes."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path


@contextmanager
def open_private_directory(path: Path) -> Iterator[int | None]:
    """Create the destination without traversing links. Anchor POSIX writes to its open fd."""
    if not path.is_absolute() or ".." in path.parts:
        raise PermissionError("Expected an absolute, normalized private workspace path")
    if os.name == "nt":
        # Windows lacks dir_fd. Keep directory handles open without write/delete
        # sharing during the operation so entries in the validated chain cannot
        # be retargeted to a junction or renamed underneath path-based writes.
        import _winapi

        read_attributes, share_read, open_existing = 0x80, 1, 3
        backup_semantics, open_reparse_point = 0x02000000, 0x00200000
        part = Path(path.anchor)
        with ExitStack() as handles:
            for name in path.parts[1:]:
                part /= name
                part.mkdir(exist_ok=True)
                handle = _winapi.CreateFile(str(part), read_attributes, share_read, 0, open_existing,
                                            backup_semantics | open_reparse_point, 0)
                handles.callback(_winapi.CloseHandle, handle)
                info = part.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PermissionError(f"Invalid private directory: {part}")
            yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, flags, dir_fd=directory)
            except FileNotFoundError:
                try:
                    os.mkdir(name, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass  # A concurrent copy created this directory.
                child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)
