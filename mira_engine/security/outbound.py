"""Outbound gate: one check for every tool call that can send data off the machine.

A private ("sensitive") session holds data the user does not want to leave the
machine unseen. Every tool says what it would send (``Tool.outbound_request``)
and :func:`check` decides before it runs:

* attachments from private data (the long-term mind) are refused in every
  session, and no confirmation can override that;
* normal sessions behave as before, the call is only audited;
* in a private session an unattended turn (cron, heartbeat, a background
  subagent) is refused, since nobody could confirm it; an attended turn asks
  the user in Mira (``outbound_confirm``) unless the target is allowlisted,
  or is refused outright in strict mode.

A private turn may also only write inside its own folder (the project, or the
chat's folder), never into the engine state there (``.mira/``, cron jobs,
HEARTBEAT.md): a file a later normal or scheduled turn acts on would carry the
data out past the gate. Which sessions and projects are private is kept in
``MIRA_HOME/private/marks.json``, which no agent can write.

The LLM request itself is not an outbound tool call: each one a provider sends
is recorded in the send log (``send_log``), as is every decision made here.
"""

from __future__ import annotations

import hashlib
import json
import threading
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from loguru import logger

if TYPE_CHECKING:
    from mira_engine.agent.tools.base import Tool
    from mira_engine.config.schema import OutboundConfig

Sensitivity = Literal["normal", "sensitive"]
# "write": a private turn writing outside its own folder ("writing down").
# "unsandboxed": re-running a command outside the offline sandbox it failed in.
OutboundKind = Literal["network", "message", "mcp", "install", "write", "unsandboxed"]
Action = Literal["allow", "confirm", "deny"]

SENSITIVE: Sensitivity = "sensitive"
# What the user is shown must be what is sent; only very long payloads are cut,
# keeping both ends and saying so.
SUMMARY_LIMIT = 8000


def normalize_sensitivity(value: Any) -> Sensitivity:
    return SENSITIVE if isinstance(value, str) and value.strip().lower() == SENSITIVE else "normal"


@dataclass(frozen=True)
class TurnScope:
    """Who a turn belongs to and whether someone is there to confirm."""

    session_key: str = ""
    channel: str = ""
    chat_id: str = ""
    sensitivity: Sensitivity = "normal"
    attended: bool = True
    # The only folder a private turn may write to (its project, or the chat's folder).
    write_root: str = ""
    project_dir: str = ""

    @property
    def sensitive(self) -> bool:
        return self.sensitivity == SENSITIVE


# Set at the start of every turn; tasks the turn starts (spawn, consult)
# copy it, so they inherit the session's sensitivity.
current_turn: ContextVar[TurnScope | None] = ContextVar("mira_outbound_turn", default=None)


def set_turn(scope: TurnScope) -> Token:
    return current_turn.set(scope)


# Sessions that became private during a turn (by reading the vault), with their
# working folder. Tool calls and subagents run in their own tasks, so the turn's
# context variable cannot carry this; later turns start private (marks.json).
_upgraded: dict[str, str] = {}
_private_projects: set[str] = set()
_upgrade_lock = threading.Lock()


def get_turn() -> TurnScope:
    scope = current_turn.get() or TurnScope()
    if scope.sensitive or not scope.session_key:
        return scope
    with _upgrade_lock:
        if scope.project_dir and _project_identity(scope.project_dir) in _private_projects:
            write_root = scope.project_dir
        else:
            write_root = _upgraded.get(scope.session_key)
    if write_root is None and scope.project_dir:
        # A concurrent CLI or gateway process may mark the same project while
        # this turn is running. Keep checking until that one-way change occurs.
        if is_marked(project_dir=scope.project_dir):
            write_root = scope.project_dir
            with _upgrade_lock:
                _private_projects.add(_project_identity(write_root))
    if write_root is None and not scope.project_dir and scope.channel == "ui":
        if root := private_chat_root(scope.chat_id):
            write_root = str(root)
    if write_root is None:
        return scope
    return replace(scope, sensitivity=SENSITIVE, write_root=write_root)


def private_write_root(scope: TurnScope) -> str:
    """Choose the private destination before a chat can access Vault content."""
    if scope.project_dir:
        return scope.project_dir
    from mira_engine.chats import ensure_private_channel_workdir, ensure_private_chat_workdir

    try:
        if scope.channel == "ui":
            return str(ensure_private_chat_workdir(
                scope.chat_id, existing_dir=Path(scope.write_root) if scope.write_root else None,
            ))
        return str(ensure_private_channel_workdir(scope.session_key))
    except (OSError, ValueError) as exc:
        raise PermissionError(f"Cannot open the private session folder; Vault access is blocked. {exc}") from exc


def upgrade_turn(reason: str) -> TurnScope:
    """Make the current session private for good, from this moment on.

    Used when a normal session reads the vault: the rest of the turn is gated
    like a private one, keeping an existing chat's working folder.
    """
    scope = get_turn()
    if scope.sensitive or not scope.session_key:
        return scope
    write_root = private_write_root(scope)
    mark_private(session_key=scope.session_key, project_dir=scope.project_dir or None)
    with _upgrade_lock:
        _upgraded[scope.session_key] = write_root
    logger.info("Session {} is now private: {}", scope.session_key, reason)
    return get_turn()


@dataclass(frozen=True)
class OutboundRequest:
    """What a tool call would send, as shown to the user and audited."""

    tool: str
    kind: OutboundKind
    target: str
    summary: str = ""
    attachments: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if len(self.summary) > SUMMARY_LIMIT:
            cut = len(self.summary) - SUMMARY_LIMIT
            head, tail = self.summary[: SUMMARY_LIMIT // 2], self.summary[-SUMMARY_LIMIT // 2:]
            object.__setattr__(self, "summary", f"{head}\n[… {cut} characters not shown …]\n{tail}")

    def payload(self) -> dict[str, Any]:
        return {"tool": self.tool, "kind": self.kind, "target": self.target,
                "summary": self.summary, "attachments": list(self.attachments)}


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str


@dataclass(frozen=True)
class OutboundPolicy:
    mode: Literal["confirm", "strict"] = "confirm"
    allowed_hosts: tuple[str, ...] = ()
    confirm_timeout: float = 120.0


_configured = OutboundPolicy()


def configure(config: "OutboundConfig | None") -> None:
    """Apply the user's ``tools.outbound`` settings (gateway start and reload)."""
    global _configured
    from mira_engine.security import send_log

    send_log.configure(config.send_log_retention_days if config else None)
    if config is None:
        _configured = OutboundPolicy()
        return
    _configured = OutboundPolicy(
        mode=config.mode,
        allowed_hosts=tuple(_host(h) for h in config.allowed_hosts if _host(h)),
        confirm_timeout=float(config.confirm_timeout_seconds),
    )


def effective_policy() -> OutboundPolicy:
    """The user's policy with the host policy's ``[outbound]`` applied on top.

    An unreadable host policy makes private sessions strict rather than open.
    """
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    try:
        policy = load_host_policy()
    except HostPolicyError as exc:
        logger.warning("Host policy unreadable, private sessions send nothing: {}", exc)
        return OutboundPolicy(mode="strict", allowed_hosts=(), confirm_timeout=_configured.confirm_timeout)
    mode = "strict" if policy.outbound_strict else _configured.mode
    hosts = tuple(dict.fromkeys([*_configured.allowed_hosts, *policy.outbound_allowed_hosts]))
    return OutboundPolicy(mode=mode, allowed_hosts=hosts, confirm_timeout=_configured.confirm_timeout)


def _host(value: str) -> str:
    value = (value or "").strip().lower()
    if "://" in value:
        value = urlparse(value).hostname or ""
    return value.rstrip(".")


def url_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    host = _host(host)
    return bool(host) and any(host == entry or host.endswith("." + entry) for entry in allowed)


def _private_attachment(paths: tuple[str, ...]) -> str | None:
    from mira_engine.agent.tools.sandbox import _inside, private_dirs

    private = private_dirs()
    for raw in paths:
        try:
            path = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError):
            return raw  # an attachment we cannot place is not sent
        if any(_inside(path, directory) for directory in private):
            return raw
    return None


def decide(req: OutboundRequest, turn: TurnScope, policy: OutboundPolicy) -> Decision:
    if blocked := _private_attachment(req.attachments):
        return Decision("deny", f"{blocked} is private data (the long-term memory) and is never sent")
    if req.kind == "unsandboxed":
        # Leaving the sandbox is the user's call in every session, made in Mira.
        if not turn.attended:
            return Decision("deny", "nobody is there to confirm running it outside the sandbox")
        if turn.channel != "ui":
            return Decision("deny", "running a command outside the sandbox is only asked in the Mira window")
        if policy.mode == "strict":
            return Decision("deny", "strict mode: commands never run outside the sandbox")
        return Decision("confirm", "the sandbox stopped this command")
    if not turn.sensitive:
        return Decision("allow", "normal session")
    if not turn.attended:
        return Decision("deny", "private session and nobody is there to confirm (scheduled or background run)")
    if req.kind == "network" and req.tool == "web_fetch" and host_allowed(req.target, policy.allowed_hosts):
        return Decision("allow", "allowlisted host")
    if policy.mode == "strict":
        return Decision("deny", "private session in strict mode: nothing leaves this machine")
    return Decision("confirm", "private session")


# ── which sessions and projects are private ──────────────────────────


def _private_dir() -> Path:
    from mira_engine.config.loader import get_home_dir

    return get_home_dir().expanduser() / "private"


def private_mind_dir() -> Path:
    """Where a private chat's history goes instead of the shared mind."""
    path = _private_dir() / "mind"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _marks_path() -> Path:
    return _private_dir() / "marks.json"


_MARK_KEYS = ("sessions", "projects", "vault_projects")


def _read_marks() -> dict:
    path = _marks_path()
    try:
        if path.is_symlink() or path.parent.is_symlink():
            raise PermissionError("Unexpected link in private session records")
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {**{key: [] for key in _MARK_KEYS}, "chat_roots": {}}
    except (OSError, ValueError) as exc:
        raise PermissionError("Cannot read private session records; access is blocked.") from exc
    if not isinstance(data, dict) or not {"sessions", "projects"}.intersection(data):
        raise PermissionError("Invalid private session records; access is blocked.")
    # Early versions omitted vault_projects. Preserve all original entries and
    # refuse malformed fields instead of discarding a privacy mark upon save.
    for key in _MARK_KEYS:
        values = data.setdefault(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            raise PermissionError("Invalid private session records; access is blocked.")
    roots = data.setdefault("chat_roots", {})
    if not isinstance(roots, dict) or not all(
        isinstance(k, str) and k and isinstance(v, str) and Path(v).is_absolute()
        for k, v in roots.items()
    ):
        raise PermissionError("Invalid private session records; access is blocked.")
    return data


def private_chat_root(chat_id: str) -> Path | None:
    root = _read_marks()["chat_roots"].get(f"ui:{chat_id}")
    return Path(root) if root else None


def private_chat_roots() -> tuple[Path, ...]:
    """Chat folders protected in place, including those outside MIRA_HOME."""
    return tuple(Path(root) for root in _read_marks()["chat_roots"].values())


def mark_private_chat_root(chat_id: str, root: Path) -> None:
    from mira_engine.security.command_leases import folder_transition

    if private_chat_root(chat_id) is None and not root.is_relative_to(_private_dir().resolve()):
        with folder_transition():
            _add_marks(session_key=f"ui:{chat_id}", chat_root=root)
    else:
        _add_marks(session_key=f"ui:{chat_id}", chat_root=root)


def _project_key(project_dir: str | Path) -> str:
    return str(Path(project_dir).expanduser().resolve(strict=False))


def _project_identity(resolved: str) -> str:
    from mira_engine.security.vault import _key

    return _key(Path(resolved))


def project_scope_key(project_dir: str | Path) -> str:
    return hashlib.sha256(_project_key(project_dir).encode("utf-8")).hexdigest()[:16]


def _project_marked(project_dir: str | Path, marks: dict[str, list[str]]) -> bool:
    identity = _project_identity(_project_key(project_dir))
    if any(_project_identity(project) == identity for project in marks["projects"]):
        return True
    # Before Vault upgrades marked the entire project, only a scoped session
    # key was saved. Recognize those records before opening any sibling chat.
    prefix = f"project:{project_scope_key(project_dir)}:"
    return any(key.startswith(prefix) for key in marks["sessions"])


def is_marked(*, session_key: str | None = None, project_dir: str | Path | None = None) -> bool:
    marks = _read_marks()
    return bool((session_key and session_key in marks["sessions"])
                or (project_dir and _project_marked(project_dir, marks)))


def mark_private(*, session_key: str | None = None, project_dir: str | Path | None = None) -> None:
    """Remember a session or project as private for good."""
    _add_marks(session_key=session_key, project_dir=project_dir)


def _add_marks(*, session_key: str | None = None, project_dir: str | Path | None = None,
               vault_project: bool = False, chat_root: Path | None = None) -> None:
    from mira_engine.utils.locks import atomic_write_text, interprocess_lock
    from mira_engine.utils.private_dirs import open_private_directory

    path = _marks_path()
    project = _project_key(project_dir) if project_dir else None
    with open_private_directory(path.parent), interprocess_lock(path):
        marks = _read_marks()
        changed = False
        if chat_root is not None:
            root = str(chat_root)
            previous = marks["chat_roots"].get(session_key)
            if previous is not None and previous != root:
                raise PermissionError("A private chat's working directory cannot change")
            if previous is None:
                marks["chat_roots"][session_key] = root
                changed = True
        for field, value in (("sessions", session_key), ("projects", project),
                             ("vault_projects", project if vault_project else None)):
            if value and value not in marks[field]:
                marks[field].append(value)
                changed = True
        if changed:
            atomic_write_text(path, json.dumps(marks, ensure_ascii=False, indent=1))
        if project:
            with _upgrade_lock:
                _private_projects.add(_project_identity(project))
        if chat_root is not None:
            with _upgrade_lock:
                _upgraded[session_key] = str(chat_root)


def own_private_chat_dir() -> Path | None:
    """This private turn's own registered or legacy private folder, if it has one.

    It is the only place in the private compartment a turn's tools may write.
    """
    turn = get_turn()
    if not turn.sensitive or not turn.write_root:
        return None
    root = Path(turn.write_root).resolve(strict=False)
    private = _private_dir().resolve(strict=False)
    registered = private_chat_root(turn.chat_id) if turn.channel == "ui" else None
    return root if root == registered or root.parent in (private / "chats", private / "channels") else None


def private_readable(path: Path) -> bool:
    """Whether this turn's file tools may read ``path`` inside ``MIRA_HOME/private``:
    a private turn reads its own folder and the private mind, nothing else."""
    from mira_engine.agent.tools.sandbox import _inside

    if (own := own_private_chat_dir()) is not None and _inside(path, own):
        return True
    return get_turn().sensitive and _inside(path, (_private_dir() / "mind").resolve(strict=False))


def is_private_record(path: Path) -> bool:
    """A private conversation's log (``.mira/sessions/<key>.jsonl``) or a private
    project's history, wherever its workspace is. No agent reads these: they hold
    the whole conversation, and a normal session could pass it on."""
    from mira_engine.utils.helpers import safe_filename

    if path.suffix != ".jsonl":
        return False
    if path.parent.name == "sessions" and path.parent.parent.name == ".mira":
        owner = path.parent.parent.parent
    elif path.name == "history.jsonl" and path.parent.name == "memory":
        owner = path.parent.parent
    else:
        return False
    marks = _read_marks()
    if _project_marked(owner, marks):
        return True
    return path.parent.name == "sessions" and path.stem in {
        safe_filename(key.replace(":", "_")) for key in marks["sessions"]
    }


def private_records_in(root: Path) -> list[Path]:
    """Private conversation logs and the project history within this workspace."""
    sessions = root / ".mira" / "sessions"
    candidates = sorted(sessions.glob("*.jsonl"))
    history = root / "memory" / "history.jsonl"
    if history.is_file():
        candidates.append(history)
    return [p for p in candidates if is_private_record(p)]


def grant_vault_project(project_dir: str | Path) -> None:
    """The user agreed to work on this vault folder as a (private) project."""
    _add_marks(project_dir=project_dir, vault_project=True)


def vault_projects() -> list[str]:
    return _read_marks()["vault_projects"]


def engine_state_in(root: Path) -> tuple[Path, ...]:
    """Files inside a folder the engine acts on later; a private turn may not write them."""
    from mira_engine.config.paths import get_workspace_path

    paths = [root / ".mira"]
    if root.resolve(strict=False) == get_workspace_path(None).resolve(strict=False):
        paths += [root / "cron", root / "HEARTBEAT.md"]
    return tuple(paths)


# Files outside its folder a private session's user allowed it to write, per session.
_write_grants: dict[str, set[str]] = {}


def _engine_state(path: Path) -> bool:
    """Engine state anywhere: a ``.mira`` folder, or the main workspace's cron
    jobs and HEARTBEAT.md. A later normal or scheduled turn acts on these."""
    from mira_engine.agent.tools.sandbox import _inside
    from mira_engine.config.paths import get_workspace_path

    if ".mira" in path.parts:
        return True
    workspace = get_workspace_path(None).resolve(strict=False)
    return any(_inside(path, state.resolve(strict=False)) for state in engine_state_in(workspace))


def needs_write_down(path: Path) -> bool:
    """Whether a private turn writing ``path`` must ask the user first: outside
    its own folder, not engine state (always refused), not already allowed."""
    from mira_engine.agent.tools.sandbox import _inside

    turn = get_turn()
    if not turn.sensitive or not turn.write_root:
        return False
    if _inside(path, Path(turn.write_root).resolve(strict=False)) or _engine_state(path):
        return False  # its own folder, or refused outright by private_write_error
    return str(path) not in _write_grants.get(turn.session_key, set())


def grant_write_down(session_key: str, path: str) -> None:
    _write_grants.setdefault(session_key, set()).add(path)


def private_write_error(path: Path) -> str | None:
    """Why a private turn may not write ``path``, or None."""
    from mira_engine.agent.tools.sandbox import _inside

    turn = get_turn()
    if not turn.sensitive or not turn.write_root:
        return None
    root = Path(turn.write_root).resolve(strict=False)
    if any(_inside(path, state.resolve(strict=False)) for state in engine_state_in(root)) or (
            not _inside(path, root) and _engine_state(path)):
        return f"{path} is Mira's own state; a private session may not change it"
    if not _inside(path, root):
        if str(path) in _write_grants.get(turn.session_key, set()):
            return None
        return (f"{path} is outside this private session's folder ({root}); "
                "writing there needs the user's confirmation, which was not given")
    return None


# ── audit ────────────────────────────────────────────────────────────


def audit(req: OutboundRequest, turn: TurnScope, decision: Decision) -> None:
    """One send-log record per decision. The payload (query, message) is kept for
    private sessions only, like their LLM requests."""
    from mira_engine.security import send_log

    project = turn.session_key.split(":", 2)[1] if turn.session_key.startswith("project:") else ""
    record = {
        "kind": "tool",
        "session": turn.session_key,
        "chat_id": turn.chat_id,
        "channel": turn.channel,
        "project": project,
        "sensitivity": turn.sensitivity,
        "attended": turn.attended,
        "tool": req.tool,
        "outbound_kind": req.kind,
        "target": req.target,
        "attachments": len(req.attachments),
        "decision": decision.action,
        "reason": decision.reason,
    }
    if turn.sensitive:
        record["payload"] = {"summary": req.summary, "attachments": list(req.attachments)}
    send_log.append(record)


async def request(req: OutboundRequest, *, confirmed: str = "confirmed by the user") -> Decision:
    """Decide on ``req``, asking the user when needed, and audit the outcome.

    ``confirmed`` is the reason recorded when the user allows it.
    """
    turn = get_turn()
    # Normal sessions never depend on the host policy file being readable,
    # except to leave the sandbox, where an unreadable policy means strict.
    policy = effective_policy() if turn.sensitive or req.kind == "unsandboxed" else _configured
    decision = decide(req, turn, policy)
    if decision.action == "confirm":
        from mira_engine.security.outbound_confirm import broker

        if await broker.ask(turn, req, policy.confirm_timeout):
            decision = Decision("allow", confirmed)
            if req.kind == "write":
                grant_write_down(turn.session_key, req.target)
        else:
            decision = Decision("deny", "the user did not allow it")
    audit(req, turn, decision)
    return decision


async def check(tool: "Tool", params: dict[str, Any]) -> str | None:
    """``None`` lets the call run; otherwise the error the model sees instead."""
    try:
        req = tool.outbound_request(params)
    except Exception as exc:  # noqa: BLE001 - an unreadable request is treated as outbound
        logger.warning("Cannot describe the outbound request of {}: {}", tool.name, exc)
        req = OutboundRequest(tool=tool.name, kind="network", target="unknown")
    if req is None:
        return None
    decision = await request(req)
    if decision.action == "allow":
        return None
    return (f"Error: blocked by Mira's outbound gate ({decision.reason}). Nothing was sent. "
            "Do not try another way to send it; tell the user what you wanted to send and where.")

