"""Inherited control pipes for a gateway owned by the desktop (no SCM or public stop API)."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import threading
import time
import uuid

_listener: socket.socket | None = None
_instance = ""
_started = 0.0


def active() -> bool:
    return bool(_instance)


def reserve(host: str, port: int) -> int:
    global _listener, _instance, _started
    session = os.environ.pop("MIRA_DESKTOP_SESSION", "")
    if not session:
        return port
    if host != "127.0.0.1":
        raise ValueError("Desktop requires IPv4 loopback")
    _instance = str(uuid.UUID(session))
    _started = time.monotonic()
    sock = socket.socket()
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((host, port))
        except (PermissionError, OSError) as exc:
            import errno
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
            sock.bind((host, 0))
        sock.setblocking(False)
        _listener = sock
        return sock.getsockname()[1]
    except BaseException:
        sock.close()
        raise


def take_listener() -> socket.socket | None:
    global _listener
    sock, _listener = _listener, None
    return sock


def report(event: str, **data) -> None:
    if active():
        record = dict(event=event, instance=_instance, pid=os.getpid(),
                      elapsed_ms=round(1000 * (time.monotonic() - _started)), **data)
        try:
            os.write(1, b"\nMIRA_DESKTOP " + json.dumps(record).encode("ascii") + b"\n")
        except OSError:
            pass  # parent closed the control pipe


def supervise(shutdown, agent) -> None:
    if not active():
        return
    loop = asyncio.get_running_loop()

    async def drain():
        while any(agent._active_tasks.values()) or agent._processing_lock.locked():
            await asyncio.sleep(0.25)
        stop()

    def stop():
        if not shutdown.requested:
            shutdown.request(signal.SIGTERM)

    def read():
        try:
            while True:
                command = os.read(0, 128)
                if command.strip() == b"drain":
                    loop.call_soon_threadsafe(lambda: asyncio.create_task(drain()))
                    continue
                if not command or command.strip() == b"stop":
                    break
        except OSError:
            pass
        if not loop.is_closed():
            loop.call_soon_threadsafe(stop)

    threading.Thread(target=read, name="desktop-control", daemon=True).start()
