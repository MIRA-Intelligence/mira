"""Coordinate command lifetimes with changes to private folder visibility.

Sandbox policies are fixed at launch. Do not protect a public folder in place
while a command with the old view can still read it. OS-backed leases cover
foreground and background commands across Engine/CLI processes sharing a home.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from filelock import FileLock, Timeout

from mira_engine.config.loader import get_home_dir
from mira_engine.utils.locks import interprocess_lock
from mira_engine.utils.private_dirs import open_private_directory


class PrivateFolderBusyError(PermissionError):
    """A running command may still have the folder's old public view."""


def _directory() -> Path:
    return get_home_dir().expanduser().resolve() / "private" / "command-leases"


@contextmanager
def _gate() -> Iterator[Path]:
    directory = _directory()
    with open_private_directory(directory), interprocess_lock(directory / "gate"):
        yield directory


@dataclass
class CommandLease:
    lock: FileLock
    transferred: bool = False

    def close(self) -> None:
        self.lock.release()
        Path(self.lock.lock_file).unlink(missing_ok=True)


_current: ContextVar[CommandLease | None] = ContextVar("mira_command_lease", default=None)


def current() -> CommandLease | None:
    return _current.get()


@contextmanager
def command() -> Iterator[None]:
    with _gate() as directory:
        lock = FileLock(str(directory / f"{uuid.uuid4().hex}.lease"))
        lock.acquire(timeout=0)
    lease = CommandLease(lock)
    token = _current.set(lease)
    try:
        yield
    finally:
        _current.reset(token)
        if not lease.transferred:
            lease.close()


@contextmanager
def folder_transition() -> Iterator[None]:
    """Keep command registration and a visibility change mutually exclusive."""
    with _gate() as directory:
        for path in directory.glob("*.lease"):
            lock = FileLock(str(path))
            try:
                lock.acquire(timeout=0)
            except Timeout as exc:
                raise PrivateFolderBusyError(
                    "Cannot make this chat private while commands are running. "
                    "Wait for them to finish, then retry; no running job has been stopped."
                ) from exc
            else:
                lock.release()
                path.unlink(missing_ok=True)
        yield
