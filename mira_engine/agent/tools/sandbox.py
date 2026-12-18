"""Sandbox backends for agent shell commands (``tools.exec.sandbox``).

A backend turns a :class:`SandboxSpec` (what one command may see) into the
argv that runs the command confined. :func:`get_backend` maps the configured
mode to its backend; ``""`` means no sandbox.

``bwrap`` (bubblewrap, Linux) starts from an empty root and mounts only what a command needs:

- system directories read-only (``/usr``, ``/etc``, ``/opt``, ...), ``/proc``
  (own pid namespace), a minimal ``/dev`` plus GPU device nodes, ``/sys``
  read-only and a private ``/tmp``;
- ``$HOME`` backed by ``<MIRA_HOME>/sandbox/home``, so caches and ``pip
  --user`` installs persist between commands but the real home stays hidden;
- the uv cache and uv-managed interpreters, ``~/.local/bin``, the engine's own
  install, skill directories, the media directory and admin or user extra
  paths;
- the Mira home itself (config, provider keys, the gateway token) masked by an
  empty tmpfs;
- the project workspace read-write.

The whole shell runs inside (``bwrap ... -- bash -c <command>``), with the
curated environment from :class:`ExecTool`. ``network="none"`` adds a private
network namespace. If bwrap is missing or cannot create namespaces (for
example Ubuntu's AppArmor restriction on unprivileged user namespaces), the
command is refused rather than run unsandboxed.

``seatbelt`` (macOS) runs the command under ``sandbox-exec`` with a profile
built from the same spec. It cannot remount paths, so instead of an empty root
it hides user data (``/Users``, ``/Volumes``, temp dirs) and shows again only
what bwrap would mount; ``$HOME`` and ``$TMPDIR`` point into
``<MIRA_HOME>/sandbox``. The Mira home, private data and credential dirs
(``~/.ssh``, keychains, ...) are denied last. Apple marks ``sandbox-exec``
deprecated, but it still works and Chrome and other agents rely on it.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from mira_engine.config.paths import get_media_dir, legacy_private_sandbox_dirs
from mira_engine.utils.private_dirs import open_private_directory

if TYPE_CHECKING:
    from collections.abc import Callable

    from mira_engine.security.egress import Endpoint

BWRAP = "bwrap"
_SYSTEM_READ_ONLY = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/opt",
                     "/nix")
# Holds systemd-resolved's socket, which answers lookups (a DNS side channel)
# even without a network; only mounted when the sandbox has network.
_RESOLVER = "/run/systemd/resolve"
_GPU_DEVICES = ("/dev/nvidia*", "/dev/dri")
_PROBE_RETRY_S = 60.0

SEATBELT = "seatbelt"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# Where user data lives on macOS; hidden unless the spec shows it.
_USER_DATA = ("/Users", "/Volumes", "/private/var/folders", "/private/tmp", "/private/var/tmp")
# Credentials no command reads, even inside its workspace (relative to $HOME).
_CREDENTIALS = (".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".config/gcloud", ".config/gh",
                ".netrc", ".git-credentials", ".pypirc", ".npmrc", "Library/Keychains")
# Mach services a command may use: user lookups, logging, preferences and
# certificate checks. Not the keychain (com.apple.SecurityServer) or any
# service that could reach the network or the user's session for it.
_MACH_SERVICES = ("com.apple.system.opendirectoryd.libinfo", "com.apple.system.opendirectoryd.membership",
                  "com.apple.system.DirectoryService.libinfo_v1", "com.apple.system.logger",
                  "com.apple.system.notification_center", "com.apple.logd", "com.apple.diagnosticd",
                  "com.apple.cfprefsd.daemon", "com.apple.cfprefsd.agent", "com.apple.trustd.agent",
                  "com.apple.trustd", "com.apple.TrustEvaluationAgent", "com.apple.coreservices.launchservicesd", "com.apple.lsd.mapdb",
                  "com.apple.CoreServices.coreservicesd", "com.apple.analyticsd")
# DNS goes through mDNSResponder: a lookup is a side channel, so only with network.
_DNS_SERVICES = ("com.apple.dnssd.service", "com.apple.mDNSResponder")
_CS_DARWIN_USER_TEMP_DIR = 65537  # <unistd.h>; Python does not name it


def _mira_home() -> Path:
    from mira_engine.config.loader import get_home_dir

    return get_home_dir().expanduser().resolve()


def _resolve(path: str | Path) -> Path | None:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def private_dirs() -> tuple[Path, ...]:
    """Private data a sandboxed command must never see; the host-side file tools read it.

    A sandbox may reach the network, so anything it can read can leave the
    machine (``curl -F @...``). The long-term mind (USER.md, MEMORY.md, the
    history) therefore stays out of every sandbox, as do ``MIRA_HOME/private``
    (private chats' history, the send log) and the vault folders.
    """
    from mira_engine.config.paths import get_home_dir, get_mind_dir
    from mira_engine.security import outbound, vault

    home = get_home_dir().expanduser().resolve()
    return (get_mind_dir().resolve(), home / "private", *legacy_private_sandbox_dirs(home),
            *vault.roots(), *outbound.private_chat_roots())


def _exposes(path: Path, private: tuple[Path, ...]) -> bool:
    """Whether mounting ``path`` would show any of ``private``."""
    return any(_inside(path, p) or _inside(p, path) for p in private)


def _uv_dirs(home: Path) -> list[Path]:
    """The uv cache and interpreter dirs, shared with venvs created outside the sandbox."""
    cache = os.environ.get("UV_CACHE_DIR") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or str(home / ".cache"), "uv")
    python = os.environ.get("UV_PYTHON_INSTALL_DIR") or os.path.join(
        os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share"), "uv", "python")
    return [Path(cache), Path(python)]


@dataclass(frozen=True)
class SandboxSpec:
    """What one sandboxed command may see."""

    workspace: Path
    network: bool = True
    read_only: tuple[Path, ...] = ()
    read_write: tuple[Path, ...] = ()
    extra_read_only: tuple[Path, ...] = field(default=())  # e.g. skills, the uv binary
    # A private session's command: its own home, read-only uv dirs, and
    # ``protect`` (engine state inside the workspace) mounted read-only.
    private: bool = False
    protect: tuple[Path, ...] = field(default=())
    # ``network="proxy"``: no network of its own, only the egress proxy
    # (security/egress.py); set per command, since each gets its own token.
    proxy: "Endpoint | None" = None

    @classmethod
    def build(
        cls,
        workspace: str | Path,
        *,
        network: str = "full",  # "full", "none" or "proxy" (no network until the proxy is attached)
        read_only_paths: list[str] | tuple[str, ...] = (),
        read_write_paths: list[str] | tuple[str, ...] = (),
        extra_read_only: list[Path] | tuple[Path, ...] = (),
    ) -> SandboxSpec:
        def paths(values: list[str] | tuple[str, ...] | list[Path] | tuple[Path, ...]) -> tuple[Path, ...]:
            resolved = (_resolve(value) for value in values if str(value).strip())
            return tuple(dict.fromkeys(path for path in resolved if path is not None))

        from mira_engine.security import vault

        private = private_dirs()
        read_only, read_write = paths(read_only_paths), paths(read_write_paths)
        # Admin and user paths are mounted before the Mira home is masked, so
        # only one inside private data could show it: refuse rather than hide it.
        for path in (*read_only, *read_write):
            if any(_inside(path, p) for p in private):
                raise ValueError(f"{path} is private (the long-term mind, private chats, the send log, the vault) and cannot be mounted in the sandbox")
            if (root := vault.contained_in(path)) is not None:
                raise ValueError(f"{path} contains the vault {root}; remove it from the sandbox paths or move the vault")
        workspace_path = Path(workspace).expanduser().resolve()
        home = _mira_home()
        scratch = (home / "private" / "sandbox", *legacy_private_sandbox_dirs(home))
        if any(vault.inside(workspace_path, directory) for directory in scratch):
            raise ValueError(f"{workspace_path} holds private sandbox state and cannot be a command workspace")
        if vault.is_vault(workspace_path):
            raise ValueError(f"{workspace_path} is in the vault; commands cannot run there")
        return cls(
            workspace=workspace_path,
            network=network == "full",
            read_only=read_only,
            read_write=read_write,
            # The engine passes the mind with the skill dirs for its own file tools.
            extra_read_only=tuple(p for p in paths(extra_read_only) if not _exposes(p, private)),
        )


def _sandbox_dir(mira_home: Path, spec: SandboxSpec, name: str) -> Path:
    if spec.private:
        # Private tool caches and temporary files belong to the same workspace
        # as the MCP process. The engine's private tree also hides these files
        # from ordinary sessions' host-side tools.
        key = hashlib.sha256(os.fsencode(spec.workspace.resolve())).hexdigest()
        path = mira_home / "private" / "sandbox" / key / name
        with open_private_directory(path):
            return path
    path = mira_home / "sandbox" / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _target_cwd(spec: SandboxSpec, cwd: str | Path | None) -> Path:
    target = _resolve(cwd) if cwd is not None else spec.workspace
    return target if target is not None and _inside(target, spec.workspace) else spec.workspace


def _shared_read_only(spec: SandboxSpec, home: Path) -> list[Path]:
    """What every command may read besides its spec: ``~/.local/bin``, the
    engine's own install, the media dir and the extra dirs, minus private data."""
    shared = [home / ".local" / "bin", Path(sys.prefix), Path(sys.base_prefix)]
    media = None if spec.private else _resolve(get_media_dir())
    private = private_dirs()
    return [path for path in [*shared, *([media] if media else []), *spec.extra_read_only]
            if path.exists() and not _exposes(path, private)]


def bwrap_argv(spec: SandboxSpec, cwd: str | Path | None = None) -> list[str]:
    """``bwrap`` arguments up to and including ``--``; append the command argv."""
    home = Path(os.environ.get("HOME") or Path.home())
    mira_home = _mira_home()
    workspace = spec.workspace
    target_cwd = _target_cwd(spec, cwd)

    args = [BWRAP, "--new-session", "--die-with-parent", "--unshare-pid", "--unshare-ipc",
            "--unshare-uts", "--unshare-cgroup-try"]
    if not spec.network:
        args.append("--unshare-net")
    for path in (*_SYSTEM_READ_ONLY, *((_RESOLVER,) if spec.network else ())):
        args += ["--ro-bind-try", path, path]
    args += ["--proc", "/proc", "--dev", "/dev", "--ro-bind-try", "/sys", "/sys"]
    for pattern in _GPU_DEVICES:
        for device in sorted(glob.glob(pattern)):
            args += ["--dev-bind-try", device, device]
    args += ["--tmpfs", "/tmp", "--tmpfs", "/var/tmp"]
    if not spec.private:
        args += ["--bind", str(_sandbox_dir(mira_home, spec, "home")), str(home)]
    for path in spec.read_only:
        args += ["--ro-bind-try", str(path), str(path)]
    for path in spec.read_write:
        args += ["--bind-try", str(path), str(path)]
    read_only = _shared_read_only(spec, home)

    def mask_mira_home(only_inside: bool) -> list[str]:
        # Nothing before this may expose the Mira home (config.json, keys, the
        # gateway token); then the parts commands need are mounted again.
        masked = ["--tmpfs", str(mira_home)]
        for path in read_only:
            if not only_inside or _inside(path, mira_home):
                masked += ["--ro-bind", str(path), str(path)]
        return masked

    args += mask_mira_home(only_inside=False)
    for path in _uv_dirs(home):
        if path.is_dir():
            args += ["--ro-bind" if spec.private else "--bind", str(path), str(path)]
    args += ["--bind", str(workspace), str(workspace)]
    for path in spec.protect:
        args += ["--ro-bind-try", str(path), str(path)]
    if _inside(mira_home, workspace):
        # A workspace that contains the Mira home (e.g. the home directory).
        args += mask_mira_home(only_inside=True)
    for path in private_dirs():
        # A vault inside the workspace is hidden behind an empty folder.
        if (path != workspace and _inside(path, workspace) and path.is_dir()
                and not (_inside(mira_home, workspace) and _inside(path, mira_home))):
            args += ["--tmpfs", str(path)]
    if spec.private:
        # Apply after all workspace/mount grants, including a workspace that
        # contains the instance media tree or a custom media storage location.
        args += ["--tmpfs", str(get_media_dir().resolve())]
        private_home = str(_sandbox_dir(mira_home, spec, "home"))
        args += ["--bind", private_home, private_home, "--setenv", "HOME", private_home,
                 "--setenv", "TMPDIR", "/tmp", "--setenv", "TMP", "/tmp", "--setenv", "TEMP", "/tmp"]
    from mira_engine.security.outbound import private_records_in

    for record in private_records_in(workspace):
        # Private conversations' logs in the workspace read as empty files.
        args += ["--ro-bind", "/dev/null", str(record)]
    if spec.proxy is not None and spec.proxy.socket is not None:
        args += ["--bind", str(spec.proxy.socket), str(spec.proxy.socket)]
    args += ["--chdir", str(target_cwd), "--"]
    return args


# ── availability ─────────────────────────────────────────────────────

_probe_lock = threading.Lock()
_probe_cache: dict[tuple[str, bool], tuple[bool, str, float]] = {}


def _probe(network: bool) -> tuple[bool, str]:
    if not sys.platform.startswith("linux"):
        return False, "the bwrap sandbox is only available on Linux"
    binary = shutil.which(BWRAP)
    if binary is None:
        return False, "bwrap (bubblewrap) is not installed"
    with tempfile.TemporaryDirectory(prefix="mira-sandbox-probe-") as tmp:
        argv = bwrap_argv(SandboxSpec(workspace=Path(tmp).resolve(), network=network)) + ["/bin/sh", "-c", "true"]
        argv[0] = binary
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"bwrap could not run: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return False, "bwrap cannot create a sandbox here" + (f": {detail[-1]}" if detail else "")
    return True, ""


def _cached_probe(backend: str, network: bool, probe: "Callable[[bool], tuple[bool, str]]") -> tuple[bool, str]:
    """A backend's probe result; failures are re-checked after a minute."""
    now = time.monotonic()
    with _probe_lock:
        cached = _probe_cache.get((backend, network))
        if cached is not None and (cached[0] or now - cached[2] < _PROBE_RETRY_S):
            return cached[0], cached[1]
    ok, reason = probe(network)
    with _probe_lock:
        _probe_cache[(backend, network)] = (ok, reason, now)
    return ok, reason


def sandbox_available(network: bool = True) -> tuple[bool, str]:
    """Whether bwrap works on this host; failures are re-checked after a minute."""
    return _cached_probe(BWRAP, network, _probe)


def reset_probe_cache() -> None:
    with _probe_lock:
        _probe_cache.clear()


# ── seatbelt (macOS) ─────────────────────────────────────────────────


def _real(path: str | Path) -> str:
    # The kernel matches resolved paths (/tmp is /private/tmp on macOS).
    return os.path.realpath(os.path.expanduser(str(path)))


def _subpaths(paths: "list[Path] | tuple[Path, ...] | tuple[str, ...]") -> str:
    # json.dumps gives the double-quoted, backslash-escaped string SBPL expects.
    return " ".join(f"(subpath {json.dumps(_real(path))})" for path in dict.fromkeys(paths))


def _xcrun_cache() -> list[str]:
    # /usr/bin/python3, git and friends are xcrun shims that cache in the user's
    # temp dir (not $TMPDIR); allow only those cache files.
    try:
        temp = os.confstr(_CS_DARWIN_USER_TEMP_DIR)
    except (ValueError, OSError):
        return []
    if not temp:
        return []
    pattern = "^" + re.escape(_real(temp).rstrip("/") + "/xcrun_db")
    return [f"(allow file-read* file-write* (regex {json.dumps(pattern)}))"]


def seatbelt_profile(spec: SandboxSpec) -> str:
    """The ``sandbox-exec`` profile for ``spec``. The last matching rule wins."""
    home = Path(os.environ.get("HOME") or Path.home())
    mira_home = _mira_home()
    private = private_dirs()
    sandbox_home, tmp = _sandbox_dir(mira_home, spec, "home"), _sandbox_dir(mira_home, spec, "tmp")
    shared = _shared_read_only(spec, home)
    uv = [path for path in _uv_dirs(home) if path.is_dir()]
    writable = [spec.workspace, *spec.read_write, sandbox_home, tmp, *([] if spec.private else uv)]
    services = (*_MACH_SERVICES, *(_DNS_SERVICES if spec.network else ()))

    def allow(ops: str, paths: "list[Path] | tuple[Path, ...]") -> list[str]:
        return [f"(allow {ops} {_subpaths(paths)})"] if paths else []

    def deny(ops: str, paths: "list[Path] | tuple[Path, ...] | tuple[str, ...]") -> list[str]:
        return [f"(deny {ops} {_subpaths(paths)})"] if paths else []

    def mask_mira_home() -> list[str]:
        # Nothing before this may expose the Mira home (config.json, keys, the
        # gateway token); then the parts commands need are shown again.
        return [*deny("file-read* file-write*", [mira_home]),
                *allow("file-read*", [path for path in shared if _inside(path, mira_home)]),
                *allow("file-read* file-write*", [sandbox_home, tmp])]

    rules = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec process-fork signal process-info* sysctl-read pseudo-tty ipc-posix-sem"
        " ipc-posix-shm-read-data user-preference-read file-ioctl)",
        f"(allow mach-lookup (global-name {' '.join(json.dumps(s) for s in services)}))",
        # Path lookups (stat, realpath) work everywhere; contents do not.
        "(allow file-read-metadata)",
        "(allow file-read*)",
        *deny("file-read*", [*_USER_DATA, home]),
        *allow("file-read*", [*spec.read_only, *shared, *uv]),
        *mask_mira_home(),
        *deny("file-read* file-write*", private),
        "(allow file-read* file-write* (literal \"/dev/null\") (literal \"/dev/zero\") (literal \"/dev/tty\")"
        " (literal \"/dev/dtracehelper\") (regex #\"^/dev/fd/\") (regex #\"^/dev/ttys\"))",
        *allow("file-read* file-write*", writable),
        *deny("file-write*", spec.protect),
        *_xcrun_cache(),
    ]
    if _inside(mira_home, spec.workspace):
        # A workspace that contains the Mira home (e.g. the home directory).
        rules += mask_mira_home()
    # Private data stays hidden unless the command runs inside it (a private chat's folder).
    rules += deny("file-read* file-write*", [p for p in private if not _inside(spec.workspace, p)])
    if spec.private:
        rules += deny("file-read* file-write*", [get_media_dir().resolve()])
        # Reopen only this workspace's scratch after masking the private tree.
        rules += allow("file-read* file-write*", [sandbox_home, tmp])
    rules += deny("file-read* file-write*", [home / name for name in _CREDENTIALS])
    from mira_engine.security.outbound import private_records_in

    # Private conversations' logs in the workspace (bwrap shows them as empty files).
    rules += deny("file-read* file-write*", list(private_records_in(spec.workspace)))
    if spec.network:
        rules.append("(allow network*)")
    elif spec.proxy is not None:
        rules.append(f'(allow network-outbound (remote ip "localhost:{spec.proxy.port}"))')
    return "\n".join(rules) + "\n"


def seatbelt_argv(spec: SandboxSpec, cwd: str | Path | None = None) -> list[str]:
    """``sandbox-exec`` arguments that start in ``cwd``; append the command argv."""
    return [SANDBOX_EXEC, "-p", seatbelt_profile(spec), "/bin/sh", "-c", 'cd -- "$0" && exec "$@"',
            str(_target_cwd(spec, cwd))]


def _seatbelt_probe(network: bool) -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "the seatbelt sandbox is only available on macOS"
    if not os.path.exists(SANDBOX_EXEC):
        return False, f"{SANDBOX_EXEC} is missing"
    with tempfile.TemporaryDirectory(prefix="mira-sandbox-probe-") as tmp:
        argv = seatbelt_argv(SandboxSpec(workspace=Path(tmp).resolve(), network=network)) + ["/usr/bin/true"]
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"sandbox-exec could not run: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return False, "sandbox-exec cannot create a sandbox here" + (f": {detail[-1]}" if detail else "")
    return True, ""


# ── backends ─────────────────────────────────────────────────────────

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def proxy_env(env: dict[str, str] | None, url: str) -> dict[str, str]:
    """``env`` with every proxy variable pointing at the egress proxy."""
    env = dict(env if env is not None else os.environ)
    env.pop("NO_PROXY", None)
    env.pop("no_proxy", None)
    env.update(dict.fromkeys(PROXY_VARIABLES, url))
    return env



class SandboxBackend(Protocol):
    name: str

    def available(self, network: bool = True) -> tuple[bool, str]:
        """Whether the backend works on this host, and why not."""

    def argv(self, spec: SandboxSpec, cwd: str | Path | None = None,
             env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str] | None]:
        """The argv prefix (append the command) and the environment to run it with."""


class BwrapBackend:
    name = BWRAP

    def available(self, network: bool = True) -> tuple[bool, str]:
        return sandbox_available(network)

    def argv(self, spec: SandboxSpec, cwd: str | Path | None = None,
             env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str] | None]:
        argv = bwrap_argv(spec, cwd)
        if spec.proxy is None or spec.proxy.socket is None:
            return argv, env
        from mira_engine.security.egress import RELAY, RELAY_PORT, relay_python

        python = relay_python()
        if python is None:
            raise ValueError("the sandbox proxy needs python3 on this host")
        argv += [python, "-I", "-c", RELAY, str(spec.proxy.socket), str(RELAY_PORT)]
        return argv, proxy_env(env, spec.proxy.url(RELAY_PORT))


class SeatbeltBackend:
    name = SEATBELT

    def available(self, network: bool = True) -> tuple[bool, str]:
        return _cached_probe(SEATBELT, network, _seatbelt_probe)

    def argv(self, spec: SandboxSpec, cwd: str | Path | None = None,
             env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str] | None]:
        mira_home = _mira_home()
        env = dict(env if env is not None else os.environ)
        home = Path(env.get("HOME") or Path.home())
        # uv keeps using the shared cache and interpreters under the real home.
        cache, python = _uv_dirs(home)
        env.setdefault("UV_CACHE_DIR", str(cache))
        env.setdefault("UV_PYTHON_INSTALL_DIR", str(python))
        env["HOME"] = str(_sandbox_dir(mira_home, spec, "home"))
        env["TMPDIR"] = str(_sandbox_dir(mira_home, spec, "tmp")) + "/"
        if spec.private:
            env["TEMP"] = env["TMP"] = env["TMPDIR"]
        if spec.proxy is not None:
            env = proxy_env(env, spec.proxy.url())
        return seatbelt_argv(spec, cwd), env


_BACKENDS: dict[str, SandboxBackend] = {BWRAP: BwrapBackend(), SEATBELT: SeatbeltBackend()}


def get_backend(mode: str | None) -> SandboxBackend | None:
    """The backend for ``tools.exec.sandbox``; None for no sandbox or an unknown mode."""
    return _BACKENDS.get(mode or "")


def sandbox_status(mode: str, *, network: str = "full") -> dict[str, object]:
    """Sandbox state for /api/status."""
    backend = get_backend(mode)
    if backend is None:
        return {"mode": mode or None, "network": None, "available": None, "reason": None}
    ok, reason = backend.available(network == "full")
    return {"mode": mode, "network": network, "available": ok, "reason": reason or None}
