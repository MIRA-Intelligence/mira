"""Shell execution tool."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import subprocess
import sys
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.bg import (
    BackgroundJobRegistry,
    cleanup_old_job_dirs,
    spawn_background_job,
)
from mira_engine.agent.tools.job_activity import ForegroundJob, monitor
from mira_engine.agent.tools.registry import ToolTimeout
from mira_engine.agent.tools.sandbox import (
    BWRAP,
    PROXY_VARIABLES,
    SEATBELT,
    SandboxBackend,
    SandboxSpec,
    get_backend,
    sandbox_available,
)
from mira_engine.config.paths import get_media_dir
from mira_engine.security import command_leases, egress, outbound, vault
from mira_engine.security.network import contains_internal_url

if TYPE_CHECKING:
    from mira_engine.config.schema import PythonRuntimeConfig

logger = logging.getLogger(__name__)

_PYTHON_EXECUTABLE_NAMES = frozenset(
    {"python", "python3", "pip", "pip3", "pytest", "ipython", "jupyter", "uv"}
)
_SEGMENT_SEPARATOR_RE = re.compile(r"\s*(?:&&|\|\||[;|])\s*")
# Strips ``KEY=VAL `` env-var prefixes that appear at the head of a command
# segment in POSIX shells. Repeated to handle ``A=1 B=2 python x.py``.
_ENV_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S+\s+")


_PIP_INSTALL_RE = re.compile(
    r"""
    (?P<lead>(?:^|(?<=&&\ )|(?<=\|\|\ )|(?<=;\ )|(?<=\|\ )))   # boundary
    (?P<prefix>(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*)              # KEY=VAL prefixes
    (?P<head>
        (?:[\w./\\-]*pip3?(?:\.exe)?)                           # pip / pip3 (path or bare)
      | (?:[\w./\\-]*python3?(?:\.exe)?\s+-m\s+pip)             # python -m pip
    )
    \s+install\b                                                # the subcommand
    """,
    re.VERBOSE,
)


def rewrite_pip_install_to_uv(command: str) -> str:
    """Rewrite ``pip install`` (and ``python -m pip install``) into
    ``uv pip install`` for every command segment, preserving everything
    else (env-var prefixes, command chaining, the rest of the args).

    Read-only pip subcommands (``pip list``, ``pip show``, ``pip
    freeze``) are **not** rewritten — only ``install`` mutates state and
    benefits from uv.lock-aware routing.

    The function is text-based: it doesn't actually parse the shell
    grammar. It handles the common cases the agent is likely to emit:

    - ``pip install foo``
    - ``pip3 install foo``
    - ``python -m pip install foo``
    - ``./.venv/bin/pip install foo``
    - ``cd dir && pip install foo``
    - ``PIP_INDEX_URL=... pip install foo``

    Anything more exotic (subshells, here-docs, quoted ``pip install``
    inside a script literal) is left untouched on purpose; rewriting
    those is risk-greater than reward.
    """
    if not command or "install" not in command:
        return command

    def _replace(match: re.Match[str]) -> str:
        prefix = match.group("prefix") or ""
        return f"{prefix}uv pip install"

    return _PIP_INSTALL_RE.sub(_replace, command)


def _is_python_command(command: str) -> bool:
    """Return True if ``command`` looks like it expects a Python interpreter.

    Detects bare ``python``, ``python3``, ``pip``, ``pytest``, ``ipython``,
    ``jupyter``, ``uv`` invocations as well as path-prefixed variants
    (``/usr/bin/python``, ``./venv/bin/python``) and chained commands
    (``cd foo && python x``, ``activate; pip install .``,
    ``PYTHONHASHSEED=0 python script.py``). Used to decide whether to
    lazily bootstrap the project venv before spawning the subprocess.

    Slight over-triggering is acceptable: bootstrap is idempotent and the
    second invocation short-circuits via :class:`ExecTool._venv_cache`.
    """
    if not command:
        return False
    for raw_segment in _SEGMENT_SEPARATOR_RE.split(command):
        segment = raw_segment.strip()
        if not segment:
            continue
        # Drop any leading ``KEY=VAL`` assignments (one or more).
        while True:
            stripped = _ENV_PREFIX_RE.sub("", segment)
            if stripped == segment:
                break
            segment = stripped
        first_token = segment.split(None, 1)[0] if segment else ""
        if not first_token:
            continue
        # Strip path components: ``/usr/bin/python3`` -> ``python3``.
        basename = first_token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        # Drop a trailing ``.exe`` so Windows paths still match.
        if basename.lower().endswith(".exe"):
            basename = basename[:-4]
        if basename in _PYTHON_EXECUTABLE_NAMES:
            return True
    return False

_IS_WINDOWS = sys.platform == "win32"
# The sandbox a private turn's commands use when none is configured.
_PLATFORM_SANDBOX = SEATBELT if sys.platform == "darwin" else BWRAP


# What a command prints when the offline sandbox, not the command itself, made
# it fail: no network (DNS, connect), or a path it may not read or write.
_SANDBOX_DENIAL_RE = re.compile(
    "|".join((
        r"operation not permitted",
        r"permission denied",
        r"read-only file system",
        r"permissionerror",
        r"\[errno (?:1|13)\]",
        r"sandbox",
        r"deny\(1\)",
        r"could not resolve host",
        r"temporary failure in name resolution",
        r"nodename nor servname",
        r"name or service not known",
        r"getaddrinfo",
        r"failed to resolve",
        r"network is unreachable",
        r"no route to host",
        r"failed to establish a new connection",
        r"connectionerror",
    )),
    re.IGNORECASE,
)
_EXIT_CODE_RE = re.compile(r"\nExit code: (-?\d+)")
# The tail of the failed output shown to the user when asking.
_DENIAL_EXCERPT = 1500
# Set while a command the user allowed outside the offline sandbox runs again.
_outside_sandbox: ContextVar[bool] = ContextVar("mira_exec_outside_sandbox", default=False)


def sandbox_denied(result: str) -> bool:
    """Whether ``result`` (an exec tool result) looks like a failure caused by the sandbox.

    A guess from the output; a wrong guess only costs the user one question.
    """
    codes = _EXIT_CODE_RE.findall(result)
    return bool(codes) and codes[-1] != "0" and _SANDBOX_DENIAL_RE.search(result) is not None


def _available(backend: SandboxBackend, network: bool) -> tuple[bool, str]:
    # bwrap's probe is looked up in this module so it can be replaced in one place.
    return sandbox_available(network) if backend.name == BWRAP else backend.available(network)


def private_sandbox_available(mode: str | None) -> tuple[bool, str]:
    """Whether a private session's commands can run sandboxed without network.

    ``mode`` is ``tools.exec.sandbox``; without one, private sessions use the
    platform's sandbox (Seatbelt on macOS, bwrap elsewhere).
    """
    backend = get_backend(mode or _PLATFORM_SANDBOX)
    if backend is None:
        return False, f"unknown sandbox backend {mode!r}"
    return _available(backend, False)


_SENSITIVE_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "COOKIE")

# Runtime-relevant variables we transparently forward to subprocesses.
# Without these, an agent that runs ``python script.py`` either resolves
# ``python`` against bash login profiles (Unix) or fails to locate the
# correct interpreter inside a virtualenv / conda env that the engine itself
# was launched from. Sensitive markers above still apply on top of this list.
_UNIX_ENV_KEYS = (
    "HOME",
    "LANG",
    "TERM",
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "TZ",
    "TMPDIR",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "PYTHONPATH",
    "PYTHONHASHSEED",
    "PYTHONUNBUFFERED",
    "PYTHONIOENCODING",
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
)
_UNIX_ENV_PREFIXES = ("LC_", "MIRA_")  # locale + project meta we mint ourselves
# Windows core keys: always present in the subprocess env (defaulted if empty).
# Many Win32 APIs misbehave when these are unset entirely.
_WINDOWS_ENV_KEYS = (
    "SYSTEMROOT",
    "COMSPEC",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "TEMP",
    "TMP",
    "PATHEXT",
    "PATH",
    "APPDATA",
    "LOCALAPPDATA",
    "ProgramData",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramW6432",
)
# Windows optional keys: only forwarded when actually set in the parent env.
# We avoid synthesising empty values for VIRTUAL_ENV / CONDA_PREFIX because
# Python launchers and conda activate scripts treat "" differently from unset.
_WINDOWS_OPTIONAL_KEYS = (
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "PYTHONPATH",
    "PYTHONHASHSEED",
    "PYTHONUNBUFFERED",
    "PYTHONIOENCODING",
)
_WINDOWS_ENV_PREFIXES = ("MIRA_",)


class ExecTool(Tool):
    """Tool to execute shell commands."""
    _MAX_OUTPUT = 10_000
    _MAX_TIMEOUT = 600

    def __init__(
        self,
        timeout: int = 120,
        working_dir: str | None = None,
        deny_patterns: list[str] | None = None,
        allow_patterns: list[str] | None = None,
        restrict_to_workspace: bool = False,
        path_append: str = "",
        sandbox: str | None = None,
        background_registry: BackgroundJobRegistry | None = None,
        enable_background: bool = False,
        python_runtime: "PythonRuntimeConfig | None" = None,
        sandbox_network: str = "full",
        sandbox_read_only_paths: list[str] | None = None,
        sandbox_extra_dirs: list[Path] | None = None,
        sandbox_ask_outside: bool = True,
    ):
        self.timeout = timeout
        self.working_dir = working_dir
        self._runtime_working_dir: ContextVar[str | None] = ContextVar(
            "exec_runtime_working_dir",
            default=None,
        )
        self._runtime_extra_dirs: ContextVar[list[Path] | None] = ContextVar(
            "exec_runtime_extra_dirs", default=None
        )
        # Where commands start when the model gives no working_dir (a Quick
        # Chat's folder). Unlike the working dir above, it is not the boundary
        # for restrictions or the sandbox.
        self._runtime_default_cwd: ContextVar[str | None] = ContextVar(
            "exec_runtime_default_cwd", default=None
        )
        self._runtime_session_id: ContextVar[str | None] = ContextVar(
            "exec_runtime_session_id", default=None
        )
        self._runtime_turn_id: ContextVar[str | None] = ContextVar(
            "exec_runtime_turn_id", default=None
        )
        # Background execution is opt-in: callers (the loop) wire a shared
        # registry and flip ``enable_background``. Subagents leave it off so
        # the LLM doesn't accidentally spawn fire-and-forget jobs in a
        # context that has no companion ``bg`` tool to inspect them.
        self.background_registry = background_registry
        self.enable_background = enable_background and background_registry is not None
        # Per-project Python runtime config. ``None`` and ``manager == "off"``
        # both mean "do not manage venvs"; the tool resolves ``python`` against
        # the parent process environment exactly like before.
        self.python_runtime = python_runtime
        # Per-project venv cache: working_dir -> resolved venv path (or None
        # to mean "bootstrap was attempted and failed; do not retry"). Keeps
        # the bootstrap subprocess off the hot path for repeated commands.
        self._venv_cache: dict[str, Path | None] = {}
        # Why bootstrap failed for a cwd; surfaced to the agent so it does not
        # go hunting for an interpreter on its own.
        self._venv_errors: dict[str, str] = {}
        self._venv_cache_lock = asyncio.Lock()
        self.deny_patterns = deny_patterns or [
            r"\brm\s+-[rf]{1,2}\b",          # rm -r, rm -rf, rm -fr
            r"\bdel\s+/[fq]\b",              # del /f, del /q
            r"\brmdir\s+/s\b",               # rmdir /s
            r"(?:^|[;&|]\s*)format\b",       # format (as standalone command only)
            r"\b(mkfs|diskpart)\b",          # disk operations
            r"\bdd\s+if=",                   # dd
            r">\s*/dev/sd",                  # write to disk
            r"\b(shutdown|reboot|poweroff)\b",  # system power
            r":\(\)\s*\{.*\};\s*:",          # fork bomb
        ]
        self.allow_patterns = allow_patterns or []
        self.restrict_to_workspace = restrict_to_workspace
        self.path_append = path_append
        self.sandbox = sandbox
        self.sandbox_ask_outside = sandbox_ask_outside
        self.sandbox_network = sandbox_network
        self.sandbox_read_only_paths = list(sandbox_read_only_paths or [])
        # Directories commands may read besides the workspace (skills).
        self.sandbox_extra_dirs = list(sandbox_extra_dirs or [])

    def set_runtime_context(
        self, *, workspace: Path, extra_allowed_dirs: list[Path] | None = None, **_: Any
    ) -> None:
        """Set the per-turn working directory used by a multi-project gateway."""

        self._runtime_working_dir.set(str(workspace))
        self._runtime_extra_dirs.set(list(extra_allowed_dirs) if extra_allowed_dirs else None)

    def clear_runtime_context(self) -> None:
        """Clear the per-turn working directory."""

        self._runtime_working_dir.set(None)
        self._runtime_extra_dirs.set(None)
        self._runtime_default_cwd.set(None)

    def set_default_cwd(self, path: Path | None) -> None:
        """Start commands without a working_dir in *path* for this turn."""
        self._runtime_default_cwd.set(str(path) if path is not None else None)

    def set_session_context(self, session_id: str, turn_id: str | None = None) -> None:
        """Associate spawned processes with the active UI/session turn."""
        self._runtime_session_id.set(session_id)
        self._runtime_turn_id.set(turn_id)

    @property
    def name(self) -> str:
        return "exec"

    @property
    def description(self) -> str:
        base = "Execute a shell command and return its output. Use with caution."
        if self.enable_background:
            base += (
                " Set background=true for long-running tasks (e.g. neural-net "
                "training): the command is launched as a detached subprocess, "
                "logs go to .mira/jobs/<job_id>/, and the call returns "
                "immediately with a job_id. Use the `bg` tool to poll, tail, "
                "wait, or kill it."
            )
        return base

    @property
    def parameters(self) -> dict[str, Any]:
        props: dict[str, Any] = {
            "command": {
                "type": "string",
                "description": "The shell command to execute"
            },
            "working_dir": {
                "type": "string",
                "description": "Optional working directory for the command"
            }
        }
        if self.enable_background:
            props["background"] = {
                "type": "boolean",
                "description": (
                    "If true, launch the command as a detached background job "
                    "and return immediately with a job_id (foreground timeout "
                    "does not apply). Monitor / control the job via the `bg` "
                    "tool. Use this for any command that may run longer than "
                    "a few minutes (model training, large preprocessing, "
                    "long simulations)."
                ),
            }
            props["description"] = {
                "type": "string",
                "description": (
                    "Optional human-readable label for the background job, "
                    "shown in `bg list`. Ignored when background=false."
                ),
            }
        return {
            "type": "object",
            "properties": props,
            "required": ["command"],
        }

    def _workspace(self) -> str:
        return self._runtime_working_dir.get() or self.working_dir or os.getcwd()

    def _default_cwd(self) -> str:
        return self._runtime_default_cwd.get() or self._workspace()

    def _working_dir_error(self, working_dir: str | None) -> str | None:
        """A model-supplied working_dir must stay in the workspace when access is restricted."""
        offline = self._offline_for_turn()
        if not working_dir or not (self.restrict_to_workspace or get_backend(self.sandbox) or offline):
            return None
        try:
            requested = Path(working_dir).expanduser()
            if not requested.is_absolute():
                requested = Path(self._default_cwd()) / requested
            requested = requested.resolve()
            workspace = Path(self._private_root() if offline else self._workspace()).resolve()
        except (OSError, RuntimeError):
            return "Error: invalid working_dir"
        if requested == workspace or workspace in requested.parents:
            return None
        return "Error: Command blocked by safety guard (working_dir outside the workspace)"

    def _offline_for_turn(self) -> bool:
        """A private session's commands run sandboxed with no network when they can.

        That holds even when no sandbox is configured (bwrap on Linux, Seatbelt
        on macOS): being private is the user's request that nothing leaves the
        machine unseen.
        """
        if not outbound.get_turn().sensitive or _IS_WINDOWS or _outside_sandbox.get():
            return False
        backend = self._backend(offline=True)
        return backend is not None and _available(backend, False)[0]

    def outbound_request(self, params: dict[str, Any]) -> outbound.OutboundRequest | None:
        if self._offline_for_turn():
            return None
        if params.get("background") and outbound.get_turn().sensitive:
            return None  # execute() refuses it without the offline sandbox: do not ask first
        if get_backend(self.sandbox) and self._sandbox_network_off():
            return None
        return outbound.OutboundRequest(tool=self.name, kind="network", target="shell command",
                                        summary=str(params.get("command", "")))

    def _sandbox_network_off(self) -> bool:
        from mira_engine.security.host_policy import load_host_policy

        return self.sandbox_network == "none" or load_host_policy().network_disabled

    def _network_mode(self, offline: bool = False) -> str:
        """``full``, ``none`` or ``proxy`` (only allowlisted hosts, through security/egress.py)."""
        from mira_engine.security.host_policy import load_host_policy

        policy = load_host_policy()
        if offline or policy.network_disabled:
            return "none"
        if policy.network_proxy and self.sandbox_network == "full":
            return "proxy"
        return self.sandbox_network

    def _sandbox_spec(self, *, offline: bool = False) -> SandboxSpec:
        from mira_engine.security.host_policy import load_host_policy

        policy = load_host_policy()
        spec = SandboxSpec.build(
            self._private_root() if offline else self._workspace(),
            network=self._network_mode(offline),
            read_only_paths=[*self.sandbox_read_only_paths, *policy.read_only_paths],
            # A private session writes only to its own folder.
            read_write_paths=[] if offline else list(policy.read_write_paths),
            extra_read_only=self._runtime_extra_dirs.get() or self.sandbox_extra_dirs,
        )
        if not offline:
            return spec
        protect = outbound.engine_state_in(spec.workspace)
        for path in protect:
            # Mounted read-only, so they must exist: a command must not create them.
            if path.suffix:
                path.touch(exist_ok=True)
            else:
                path.mkdir(exist_ok=True)
        return replace(spec, private=True, protect=protect)

    def _private_root(self) -> str:
        return outbound.get_turn().write_root or self._workspace()

    def _backend(self, offline: bool = False) -> SandboxBackend | None:
        """The configured sandbox; a private turn without one uses the platform's."""
        if _outside_sandbox.get():
            return None  # the user allowed this command outside the sandbox
        return get_backend(self.sandbox or (_PLATFORM_SANDBOX if offline else ""))

    def _sandbox_error(self, backend: SandboxBackend, spec: SandboxSpec) -> str | None:
        if _IS_WINDOWS:
            return f"Error: the {backend.name} sandbox is required (tools.exec.sandbox) but is not available on Windows"
        ok, reason = _available(backend, spec.network)
        if ok:
            return None
        hint = (" Ask an administrator to install bubblewrap and allow unprivileged user namespaces."
                if backend.name == BWRAP else "")
        return (f"Error: shell commands must run in the {backend.name} sandbox (tools.exec.sandbox), "
                f"but it is unavailable on this host: {reason}.{hint}")

    async def execute(self, command: str, working_dir: str | None = None, **kwargs: Any) -> str:
        may_leave = self._may_leave_sandbox(bool(kwargs.get("background")))
        tokens: list[str] = []
        try:
            with command_leases.command():
                result = await self._execute(command, working_dir, tokens, **kwargs)
        finally:
            # A background job keeps its proxy token while it runs.
            denied = [] if kwargs.get("background") else [h for t in tokens for h in egress.proxy().close(t)]
        note = egress.denied_note(list(dict.fromkeys(denied)))
        if isinstance(result, ToolTimeout):
            return ToolTimeout(result + note)
        result += note
        if may_leave and sandbox_denied(result):
            return await self._offer_outside_sandbox(command, working_dir, result, **kwargs)
        return result

    def _may_leave_sandbox(self, background: bool) -> bool:
        """Whether the user may be asked to run a foreground command the sandbox stopped outside it.

        That holds for a private turn's offline sandbox and for a sandbox the
        user turned on (unless ``sandboxAskOutside`` is off); a sandbox the host
        policy requires is never left.
        """
        from mira_engine.security.host_policy import HostPolicyError, load_host_policy

        if background or _IS_WINDOWS or _outside_sandbox.get():
            return False
        try:
            if load_host_policy().sandbox:
                return False
        except HostPolicyError:
            return False
        if self.sandbox:
            return self.sandbox_ask_outside and get_backend(self.sandbox) is not None
        return self._offline_for_turn()

    async def _offer_outside_sandbox(self, command: str, working_dir: str | None, result: str,
                                     **kwargs: Any) -> str:
        """Ask the user whether a command the sandbox stopped may run outside it.

        Only an attended turn in the Mira window asks; unattended, strict-mode
        and other channels' turns are refused without asking (outbound.decide).
        Every answer is recorded in the send log.
        """
        excerpt = result[-_DENIAL_EXCERPT:]
        req = outbound.OutboundRequest(
            tool=self.name, kind="unsandboxed", target="outside the sandbox",
            summary=f"{command}\n\n--- {'…' if len(result) > len(excerpt) else ''}output in the sandbox ---\n{excerpt}")
        decision = await outbound.request(req, confirmed="confirmed by the user: run outside the sandbox")
        if decision.action != "allow":
            return (f"{result}\n\nNOTE: commands here run in a sandbox, which "
                    f"looks like the reason this command failed. Running it outside the sandbox was not "
                    f"allowed ({decision.reason}). Do not try to work around the sandbox; tell the user "
                    "what failed and why.")
        token = _outside_sandbox.set(True)
        try:
            rerun = await self.execute(command, working_dir, **kwargs)
        finally:
            _outside_sandbox.reset(token)
        return (f"{rerun}\n\nNOTE: the user allowed this command to run outside the sandbox; it ran "
                "with network access and access to all files.")

    async def _execute(self, command: str, working_dir: str | None, egress_tokens: list[str],
                       **kwargs: Any) -> str:
        if error := self._working_dir_error(working_dir):
            return error
        if working_dir and not Path(working_dir).expanduser().is_absolute():
            working_dir = str(Path(self._default_cwd()) / working_dir)
        cwd = working_dir or self._default_cwd()
        background = bool(kwargs.get("background", False))
        timeout = kwargs.get("timeout", self.timeout)
        try:
            timeout = int(timeout)
        except Exception:
            timeout = self.timeout
        timeout = max(1, min(timeout, self._MAX_TIMEOUT))
        guard_error = self._guard_command(command, cwd)
        if guard_error:
            return guard_error

        if background and outbound.get_turn().sensitive and not self._offline_for_turn():
            # One approval would leave a networked job running after the turn.
            return ("Error: a private session can only run background commands in the offline "
                    "sandbox, which is not available here. Run it in the foreground instead.")
        if background:
            if not self.enable_background:
                return (
                    "Error: background execution is not enabled in this context. "
                    "Re-run with background=false (foreground), or escalate to "
                    "the main loop where the `bg` tool is available."
                )

        sandbox_spec: SandboxSpec | None = None
        offline = self._offline_for_turn()
        backend = self._backend(offline)
        if backend is not None:
            try:
                sandbox_spec = self._sandbox_spec(offline=offline)
            except Exception as exc:  # noqa: BLE001 - e.g. an invalid host policy
                return f"Error: cannot prepare the sandbox: {exc}"
            if error := self._sandbox_error(backend, sandbox_spec):
                return error
            if self._network_mode(offline) == "proxy":
                endpoint = await egress.proxy().open(outbound.get_turn())
                egress_tokens.append(endpoint.token)
                sandbox_spec = replace(sandbox_spec, proxy=endpoint)
        elif self.sandbox and get_backend(self.sandbox) is None:
            return f"Error: unknown sandbox backend {self.sandbox!r} (tools.exec.sandbox)"

        # A chat's default folder shares the workspace venv instead of getting its own.
        # Offline, a new venv could not install anything, so only an existing one is used.
        venv = await self._maybe_bootstrap_venv(command, working_dir or self._workspace(), sandbox_spec,
                                                bootstrap=not offline, backend=backend)
        env = self._build_env()
        if venv is not None:
            self._apply_venv_to_env(env, venv)
        spawn_command = command
        if venv is not None and self._should_rewrite_pip():
            spawn_command = rewrite_pip_install_to_uv(spawn_command)

        if self.path_append:
            if _IS_WINDOWS:
                env["PATH"] = (env.get("PATH", "") + ";" + self.path_append).strip(";")
            else:
                spawn_command = f'export PATH="$PATH:{self.path_append}" && {spawn_command}'

        argv: list[str] | None = None
        if backend is not None and sandbox_spec is not None:
            # The whole shell runs inside; no login profile, only the curated env.
            try:
                prefix, env = backend.argv(sandbox_spec, cwd, env)
            except ValueError as exc:
                return f"Error: cannot prepare the sandbox: {exc}"
            argv = [*prefix, "bash", "-c", spawn_command]
            cwd = str(sandbox_spec.workspace)

        if background:
            return await self._launch_background(
                spawn_command=spawn_command,
                argv=argv,
                cwd=cwd,
                env=env,
                description=kwargs.get("description"),
                egress_tokens=egress_tokens,
            )

        try:
            if argv is not None:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    env=env,
                    start_new_session=True,
                )
            else:
                process = await self._spawn(spawn_command, cwd, env)

            job = ForegroundJob(
                process, spawn_command, self._runtime_session_id.get(), self._runtime_turn_id.get(),
            )
            try:
                async with monitor(job, timeout) as observed:
                    try:
                        if observed:
                            stdout, stderr = await asyncio.wait_for(job.communicate(self._MAX_OUTPUT), timeout=timeout)
                        else:
                            out, err = await asyncio.wait_for(process.communicate(), timeout=timeout)
                            stdout = out.decode("utf-8", errors="replace") if out else ""
                            stderr = err.decode("utf-8", errors="replace") if err else ""
                            if not stderr.strip():
                                stderr = ""
                    except asyncio.TimeoutError:
                        job.timed_out = True
                        await self._terminate_process_tree(process)
                        return ToolTimeout(f"Error: Command timed out after {timeout} seconds")
            except asyncio.CancelledError:
                # Cancelling the agent task must not leave its shell or any
                # scientific worker processes running after the UI says stop.
                await asyncio.shield(self._terminate_process_tree(process))
                raise

            output_parts = []

            if stdout:
                output_parts.append(stdout)

            if stderr:
                output_parts.append(f"STDERR:\n{stderr}")

            output_parts.append(f"\nExit code: {process.returncode}")

            result = "\n".join(output_parts) if output_parts else "(no output)"

            bootstrap_error = self._venv_errors.get(cwd)
            if bootstrap_error and _is_python_command(command):
                result += (
                    "\n\nNOTE: the managed Python environment could not be "
                    f"created ({bootstrap_error}). Do NOT search the filesystem "
                    "for a Python interpreter (no `where python`, `ls C:/...`, "
                    "glob). Tell the user to install uv "
                    "(https://docs.astral.sh/uv/) or Python >= 3.11, then retry."
                )

            # Truncate very long output
            max_len = self._MAX_OUTPUT
            if len(result) > max_len:
                head = result[: max_len // 2]
                tail = result[-(max_len // 2) :]
                removed = len(result) + job.omitted - len(head) - len(tail)
                result = (
                    f"{head}\n... ({removed} chars truncated) ...\n{tail}"
                )

            return result

        except Exception as e:
            return f"Error executing command: {str(e)}"

    async def _launch_background(
        self,
        *,
        spawn_command: str,
        cwd: str,
        env: dict[str, str],
        description: str | None,
        argv: list[str] | None = None,
        egress_tokens: list[str] | None = None,
    ) -> str:
        """Spawn a detached subprocess and register it with the bg registry.

        We don't apply ``_MAX_TIMEOUT`` here — that's the whole point of the
        background path. The subprocess survives across agent loop iterations
        until it exits naturally, the agent kills it via ``bg(action='kill')``,
        or the loop shuts down (which best-effort terminates everything).
        """
        assert self.background_registry is not None  # guarded by enable_background
        jobs_root = Path(cwd) / ".mira" / "jobs"
        cleanup_old_job_dirs(jobs_root)
        transferred = list(egress_tokens or [])
        try:
            job = await spawn_background_job(
                registry=self.background_registry,
                command=spawn_command,
                argv=argv,
                cwd=cwd,
                env=env,
                description=description,
                job_dir_root=jobs_root,
                owner_session_id=self._runtime_session_id.get(),
                owner_turn_id=self._runtime_turn_id.get(),
                egress_tokens=transferred,
            )
        except Exception as e:
            for tok in transferred:
                egress.proxy().close(tok)
            if egress_tokens is not None:
                egress_tokens.clear()
            return f"Error launching background job: {e}"
        if egress_tokens is not None:
            egress_tokens.clear()
        if lease := command_leases.current():
            job.command_lease = lease
            lease.transferred = True
        return (
            f"Started background job {job.job_id} (pid={job.pid}).\n"
            f"Logs: {job.log_dir}\n"
            f"Use bg(action='status', job_id='{job.job_id}') or "
            f"bg(action='wait', job_id='{job.job_id}', timeout=...) to monitor."
        )

    async def _maybe_bootstrap_venv(
        self, command: str, cwd: str, sandbox_spec: SandboxSpec | None = None, *, bootstrap: bool = True,
        backend: SandboxBackend | None = None,
    ) -> Path | None:
        """Lazily provision a project-local venv before running ``command``.

        Returns the resolved venv path if the configured manager is active,
        the command looks like it needs Python, and bootstrap succeeded.
        Returns ``None`` in all other cases — including when bootstrap fails;
        the caller should fall back to the legacy environment so a
        misconfigured uv install doesn't bring the agent to a halt.
        """
        runtime = self.python_runtime
        if runtime is None or runtime.manager != "uv":
            return None
        if not runtime.auto_bootstrap:
            return None
        if not _is_python_command(command):
            return None

        async with self._venv_cache_lock:
            if cwd in self._venv_cache or not bootstrap:
                return self._venv_cache.get(cwd)

            try:
                sandbox = () if sandbox_spec is None else (sandbox_spec, backend)
                venv = await asyncio.to_thread(self._bootstrap_venv_sync, cwd, runtime, *sandbox)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Failed to bootstrap project venv at %s: %s; "
                    "falling back to system python.",
                    cwd,
                    exc,
                )
                self._venv_cache[cwd] = None
                self._venv_errors[cwd] = str(exc)
                return None

            self._venv_cache[cwd] = venv
            return venv

    @staticmethod
    def _bootstrap_venv_sync(
        cwd: str, runtime: "PythonRuntimeConfig", sandbox_spec: SandboxSpec | None = None,
        backend: SandboxBackend | None = None,
    ) -> Path | None:
        """Synchronous bridge to :func:`ensure_project_venv`.

        Imported lazily so importing this module never requires
        :mod:`mira_engine.runtime` to be loadable (keeps the engine bootable
        on hosts without uv).
        """
        from mira_engine.runtime.python_env import ensure_project_venv

        wrap = None
        if sandbox_spec is not None:
            spec = sandbox_spec
            sandbox = backend or get_backend(BWRAP)
            assert sandbox is not None

            def wrap(args: list[str]) -> list[str]:
                # uv sync runs build backends from the project and its
                # dependencies, so it is sandboxed like any other command.
                uv_binary = Path(args[0])
                extra = spec.extra_read_only + ((uv_binary,) if uv_binary.is_absolute() else ())
                prefix, env = sandbox.argv(replace(spec, extra_read_only=extra), cwd, {})
                # Downloads go through the egress proxy when the sandbox has one.
                proxy = [f"{key}={env[key]}" for key in PROXY_VARIABLES if env and key in env]
                return [*prefix, *(["/usr/bin/env", *proxy] if proxy else []), *args]

        return ensure_project_venv(cwd, runtime, wrap=wrap)

    def _should_rewrite_pip(self) -> bool:
        """True iff the active runtime config asked us to rewrite
        ``pip install`` into ``uv pip install``."""
        runtime = self.python_runtime
        if runtime is None or runtime.manager != "uv":
            return False
        return bool(getattr(runtime, "rewrite_pip_install", False))

    @staticmethod
    def _apply_venv_to_env(env: dict[str, str], venv: Path) -> None:
        """Mutate ``env`` so subprocesses see the venv as activated.

        Mirrors what ``source <venv>/bin/activate`` does: prepends the
        venv's ``bin/`` (or ``Scripts/``) to PATH, sets ``VIRTUAL_ENV``,
        and scrubs ``CONDA_*`` / ``PYTHONHOME`` so a coexisting conda
        activation doesn't shadow the venv's interpreter.
        """
        bin_name = "Scripts" if _IS_WINDOWS else "bin"
        venv_bin = str(venv / bin_name)
        # Use the platform's native PATH separator regardless of the
        # interpreter's ``os.pathsep`` (which only reflects the host OS,
        # not the simulated platform under test).
        pathsep = ";" if _IS_WINDOWS else ":"
        existing_path = env.get("PATH", "")
        env["PATH"] = (
            venv_bin + pathsep + existing_path if existing_path else venv_bin
        )
        env["VIRTUAL_ENV"] = str(venv)
        env.pop("CONDA_PREFIX", None)
        env.pop("CONDA_DEFAULT_ENV", None)
        env.pop("PYTHONHOME", None)

    def _build_env(self) -> dict[str, str]:
        """Build a curated subprocess environment.

        Forwards a positive allowlist of runtime-relevant variables (PATH,
        locale, virtualenv / conda activation hints, native library search
        paths, etc.) while still scrubbing anything that looks like a credential
        via :data:`_SENSITIVE_ENV_MARKERS`.
        """
        if _IS_WINDOWS:
            env: dict[str, str] = {}
            for key in _WINDOWS_ENV_KEYS:
                env[key] = os.environ.get(key) or ""
            env["SYSTEMROOT"] = env["SYSTEMROOT"] or r"C:\Windows"
            env["COMSPEC"] = env["COMSPEC"] or "cmd.exe"
            env["USERPROFILE"] = env["USERPROFILE"] or r"C:\Users\Default"
            env["HOMEDRIVE"] = env["HOMEDRIVE"] or "C:"
            env["HOMEPATH"] = env["HOMEPATH"] or r"\Users\Default"
            env["TEMP"] = env["TEMP"] or r"C:\Windows\Temp"
            env["TMP"] = env["TMP"] or env["TEMP"]
            env["PATHEXT"] = env["PATHEXT"] or ".COM;.EXE;.BAT;.CMD"
            env["PATH"] = env["PATH"] or r"C:\Windows\System32;C:\Windows"
            for key in _WINDOWS_OPTIONAL_KEYS:
                value = os.environ.get(key)
                if value:
                    env[key] = value
            for name, value in os.environ.items():
                if any(name.startswith(prefix) for prefix in _WINDOWS_ENV_PREFIXES):
                    env.setdefault(name, value)
            return self._scrub_sensitive(env)

        env: dict[str, str] = {
            "HOME": os.environ.get("HOME", str(Path.home())),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "TERM": os.environ.get("TERM", "xterm-256color"),
        }
        for key in _UNIX_ENV_KEYS:
            if key in env:
                continue
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
        for name, value in os.environ.items():
            if any(name.startswith(prefix) for prefix in _UNIX_ENV_PREFIXES):
                env.setdefault(name, value)
        return self._scrub_sensitive(env)

    @staticmethod
    def _scrub_sensitive(env: dict[str, str]) -> dict[str, str]:
        return {
            key: value
            for key, value in env.items()
            if not any(marker in key.upper() for marker in _SENSITIVE_ENV_MARKERS)
        }

    @staticmethod
    async def _spawn(command: str, cwd: str, env: dict[str, str]) -> asyncio.subprocess.Process:
        """Spawn platform-specific shell process."""
        if _IS_WINDOWS:
            comspec = env.get("COMSPEC") or os.environ.get("COMSPEC") or "cmd.exe"
            return await asyncio.create_subprocess_exec(
                comspec,
                "/c",
                command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        return await asyncio.create_subprocess_exec(
            "bash",
            "-l",
            "-c",
            command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )

    @staticmethod
    async def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
        """Terminate ``process`` and descendants, then reap the shell."""
        if process.returncode is not None:
            return
        try:
            if _IS_WINDOWS:
                from mira_engine.agent.tools.bg import _terminate_windows_tree

                await asyncio.to_thread(_terminate_windows_tree, process.pid, False)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
            return
        except asyncio.TimeoutError:
            pass
        try:
            if _IS_WINDOWS:
                from mira_engine.agent.tools.bg import _terminate_windows_tree

                await asyncio.to_thread(_terminate_windows_tree, process.pid, True)
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            logger.warning("Process tree rooted at pid=%s did not exit", process.pid)

    def _guard_command(self, command: str, cwd: str) -> str | None:
        """Best-effort safety guard for potentially destructive commands."""
        cmd = command.strip()
        lower = cmd.lower()

        for pattern in self.deny_patterns:
            if re.search(pattern, lower):
                return "Error: Command blocked by safety guard (dangerous pattern detected)"

        if self.allow_patterns:
            if not any(re.search(p, lower) for p in self.allow_patterns):
                return "Error: Command blocked by safety guard (not in allowlist)"

        if contains_internal_url(cmd):
            return "Error: Command blocked by safety guard (internal/private URL detected)"

        # Best effort where no sandbox hides the vault: naming it is refused.
        if vault.is_vault(cwd) or any(vault.is_vault(raw.strip()) for raw in self._extract_absolute_paths(cmd)):
            return ("Error: Command blocked: it uses a vault folder. Shell commands cannot touch the "
                    "vault; use the vault tool (copy a file into a private chat to work on it).")

        if self.restrict_to_workspace:
            if re.search(r"(?:^|\s)\.\.(?:$|\s|/|\\)", cmd) or "..\\" in cmd or "../" in cmd:
                return "Error: Command blocked by safety guard (path traversal detected)"

            cwd_path = Path(cwd).resolve()
            media_path = get_media_dir().resolve()

            for raw in self._extract_absolute_paths(cmd):
                try:
                    p = Path(raw.strip()).expanduser().resolve()
                except Exception:
                    continue
                if (
                    p.is_absolute()
                    and cwd_path not in p.parents
                    and p != cwd_path
                    and media_path not in p.parents
                    and p != media_path
                ):
                    return "Error: Command blocked by safety guard (path outside working dir)"

        return None

    @staticmethod
    def _extract_absolute_paths(command: str) -> list[str]:
        win_paths = re.findall(r"[A-Za-z]:\\(?:[^\s\"'|><;]+)?", command)   # Windows: C:\...
        posix_paths = re.findall(r"(?:^|[\s|>\"])(/[^\s\"'>]+)", command) # POSIX: /absolute only
        home_paths = re.findall(r"~(?:/[^\s\"'|><;]+)?", command)
        return win_paths + posix_paths + home_paths
