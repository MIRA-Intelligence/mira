"""Bounded observations of a running job for the live Mira window."""

from __future__ import annotations

import asyncio
import codecs
import math
import re
import stat
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from mira_engine.observability import redact
from mira_engine.security import outbound

if TYPE_CHECKING:
    from mira_engine.agent.tools.bg import BackgroundJob


@dataclass
class ForegroundJob:
    process: asyncio.subprocess.Process
    command: str
    owner_session_id: str | None
    owner_turn_id: str | None
    output_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: float = field(default_factory=time.time)
    timed_out: bool = False
    streams: dict[str, tuple[int, float, bytes]] = field(default_factory=dict)
    omitted: int = 0

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def running(self) -> bool:
        return self.process.returncode is None

    async def communicate(self, max_output: int) -> tuple[str, str]:
        """Drain both pipes concurrently, including partial lines and carriage-return progress."""
        async def read(name: str, pipe: asyncio.StreamReader) -> str:
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            size, omitted = 0, 0
            tail, text = b"", ""
            include = name == "stdout"
            while chunk := await pipe.read(65536):
                size += len(chunk)
                tail = (tail + chunk)[-_TAIL_BYTES:]
                # Publish a consistent byte count and tail to the sampling thread.
                self.streams[name] = (size, time.time(), tail)
                part = decoder.decode(chunk)
                include = include or bool(part.strip())
                text += part
                # Exec returns the beginning and end of the combined result. Keep
                # those intact even when one pipe writes many gigabytes.
                if len(text) > 2 * max_output:
                    omitted += len(text) - 2 * max_output
                    text = text[:max_output] + text[-max_output:]
            last = decoder.decode(b"", final=True)
            if not include and not last.strip():
                return ""
            self.omitted += omitted
            return text + last

        assert self.process.stdout is not None and self.process.stderr is not None
        async with asyncio.TaskGroup() as group:
            stdout = group.create_task(read("stdout", self.process.stdout))
            stderr = group.create_task(read("stderr", self.process.stderr))
        await self.process.wait()
        return stdout.result(), stderr.result()


SnapshotSender = Callable[[dict[str, Any], dict[str, str] | None], Awaitable[None]]
JobReporter = Callable[["BackgroundJob | ForegroundJob"], SnapshotSender | None]
watch_job: ContextVar[JobReporter | None] = ContextVar("watch_job", default=None)
_INTERVAL = 0.75
_TAIL_BYTES = 8192
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\r\n]*(?:\x07|\x1b\\|$))")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_URL = re.compile(r"(?i)\b[a-z][a-z\d+.-]{1,20}://[^\s'\"<>]+")
_SECRET = re.compile(
    r"(?i)(?:authorization|cookie|password|passwd|secret|credential|api[-_]?key|token|private[-_]?key)"
    r"['\"]?(?:\s*[=:]|\s+\S)|\b(?:bearer|basic)\s+\S|"
    r"(?:sk-|gh[pousr]_|github_pat_|pypi-|xox[baprs]-)[a-zA-Z0-9_-]+|"
    r"-----[A-Z ]*PRIVATE KEY|[a-z0-9_+/=-]{64,}"
)


def _display_lines(raw: bytes, size: int, *, final: bool) -> list[str]:
    """Sanitize complete context before cropping. Don't print half of a leading credential."""
    if b"\0" in raw:
        return ["[binary output]"]
    text = codecs.getincrementaldecoder("utf-8")("replace").decode(raw, final=final)
    lines = _CONTROL.sub("", _ANSI.sub("", text)).splitlines()
    if size > len(raw):
        lines = ["…", *lines[1:]]
    safe = []
    for line in lines[-60:]:
        line = _URL.sub("[url]", line)
        if _SECRET.search(line):
            # Preserve only the generic phase on a credential-bearing installer warning.
            if line.lstrip().lower().startswith(("warning: retrying", "retrying ")):
                line = "Retrying [redacted]"
            else:
                line = "[redacted]"
        safe.append(redact(line))
    return safe


_INSTALL = re.compile(r"\bpip3?(?:\.exe)?[\"']?\s+install\b", re.I)
_PACKAGE = re.compile(
    r"(Collecting|Downloading|Downloaded|Building|Built|Uninstalling)\s+"
    r"([a-z0-9][a-z0-9_.-]{0,95})(?=[\s=<>!~\[]|$)"
    r"(?:\s+\((\d{1,6}(?:\.\d{1,3})?\s?[KMGT]?i?B)\))?", re.I,
)
_SUMMARY = re.compile(r"(Resolved|Prepared|Installed|Uninstalled|Audited) (\d{1,6}) packages?\b", re.I)


def _install_event(line: str) -> dict[str, str] | None:
    """Only send recognized installer facts. Logs can contain tokens, URLs and user data."""
    line = line.strip()
    if match := _PACKAGE.match(line):
        verb, name, size = match.groups()
        if name.lower().startswith(("sk-", "ghp_", "pypi-")):
            return None
        return {"kind": verb.lower(), "detail": f"{name} ({size})" if size else name}
    if match := _SUMMARY.match(line):
        return {"kind": match[1].lower(), "detail": match[2]}
    if line.startswith("Installing collected packages:"):
        return {"kind": "installing"}
    lower = line.lower()
    if lower.startswith(("warning: retrying", "retrying ")):
        return {"kind": "retrying"}
    if "timed out" in lower or "timeouterror" in lower:
        return {"kind": "timeout"}
    if lower.startswith(("error:", "× failed")):
        return {"kind": "error"}
    return None


def _observe_log(path: Path, read_output: bool) -> tuple[int, float, bytes]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Job log is unavailable")
    raw = b""
    if read_output and info.st_size:
        with path.open("rb") as fh:
            fh.seek(max(0, info.st_size - _TAIL_BYTES))
            raw = fh.read(_TAIL_BYTES)
    return info.st_size, info.st_mtime, raw


def job_snapshot(
    job: BackgroundJob | ForegroundJob, *, private: bool, final: bool = False,
    output: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Called off the event loop, including on slow or disconnected workspaces."""
    import psutil

    installer = bool(_INSTALL.search(job.command))
    data: dict[str, Any] = {"pid": job.pid, "installer": installer}
    if not final:
        with suppress(psutil.Error, OSError):
            parent = psutil.Process(job.pid)
            cpu = 0.0
            for process in [parent, *parent.children(recursive=True)]:
                with suppress(psutil.Error, OSError):
                    times = process.cpu_times()
                    cpu += times.user + times.system
            data["cpu_s"] = round(cpu, 2)
    logs = []
    for stream in ("stdout", "stderr"):
        if isinstance(job, ForegroundJob):
            size, modified, raw = job.streams.get(stream, (0, job.started_at, b""))
        else:
            path = job.stdout_path if stream == "stdout" else job.stderr_path
            try:
                size, modified, raw = _observe_log(path, not private)
            except OSError:
                continue
            # On Windows the last-write timestamp can stay unchanged until the
            # child closes its handle. Growth is evidence even across two waits.
            previous = job.log_observations.get(stream)
            if previous:
                modified = max(modified, time.time() if previous[0] != size else previous[1])
            job.log_observations[stream] = (size, modified)
        data[stream + "_bytes"] = size
        if not size:
            continue
        events = []
        if not private:
            lines = _display_lines(raw, size, final=final)
            if output is not None:
                output[stream] = "\n".join(lines)[-4096:]
            if installer:
                for line in reversed(lines):
                    if event := _install_event(line):
                        events.append(event)
                        if len(events) == 5:
                            break
        logs.append((modified, events))
    now = time.time()
    data["elapsed_s"] = max(0, int(now - job.started_at))
    if logs:
        logs.sort(key=lambda item: item[0], reverse=True)
        data["quiet_s"] = min(data["elapsed_s"], max(0, int(now - logs[0][0])))
        data["events"] = [event for _, events in logs for event in events][:5]
    return data


@asynccontextmanager
async def monitor(job: BackgroundJob | ForegroundJob, timeout: int) -> AsyncIterator[bool]:
    """Observe without putting the UI on the subprocess's pipe-draining path."""
    watch = watch_job.get()
    send = watch(job) if watch else None
    if send is None:
        yield False
        return
    deadline = time.monotonic() + timeout
    last_sent = 0.0
    previous = None

    def observe(final: bool) -> tuple[dict[str, Any], dict[str, str] | None]:
        # Privacy checks and background logs can both touch slow disks.
        output: dict[str, str] | None = None if outbound.get_turn().sensitive else {}
        return job_snapshot(job, private=output is None, final=final, output=output), output

    async def sample(final: bool) -> None:
        nonlocal last_sent, previous
        snapshot, output = await asyncio.to_thread(observe, final)
        now = time.monotonic()
        snapshot["remaining_s"] = max(0, math.ceil(deadline - now))
        revision = snapshot.get("stdout_bytes"), snapshot.get("stderr_bytes"), output is None
        if final:
            snapshot["exit_code"] = job.process.returncode
            if isinstance(job, ForegroundJob) and job.timed_out:
                snapshot["timed_out"] = True
        elif not job.running or (revision == previous and now - last_sent < 3):
            return
        await send(snapshot, output)
        previous, last_sent = revision, now

    async def report() -> None:
        while job.running and time.monotonic() < deadline:
            await sample(False)
            await asyncio.sleep(_INTERVAL)

    observer = asyncio.create_task(report())
    try:
        yield True
    finally:
        observer.cancel()
        # UI observations must not change the command's result or its timeout.
        await asyncio.gather(observer, return_exceptions=True)
    try:
        if not job.running or (isinstance(job, ForegroundJob) and job.timed_out):
            await asyncio.wait_for(sample(True), timeout=0.5)
    except Exception as exc:
        logger.debug("Job activity unavailable ({})", type(exc).__name__)
