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

The LLM request itself is not an outbound tool call: it is the provider layer's
concern (de-identification, provider terms).
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from loguru import logger

if TYPE_CHECKING:
    from mira_engine.agent.tools.base import Tool
    from mira_engine.config.schema import OutboundConfig

Sensitivity = Literal["normal", "sensitive"]
OutboundKind = Literal["network", "message", "mcp", "install"]
Action = Literal["allow", "confirm", "deny"]

SENSITIVE: Sensitivity = "sensitive"
# What the user is shown must be what is sent; only very long payloads are cut,
# keeping both ends and saying so.
SUMMARY_LIMIT = 8000
AUDIT_MAX_BYTES = 5 * 1024 * 1024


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

    @property
    def sensitive(self) -> bool:
        return self.sensitivity == SENSITIVE


# Set at the start of every turn; tasks the turn starts (spawn, consult)
# copy it, so they inherit the session's sensitivity.
current_turn: ContextVar[TurnScope | None] = ContextVar("mira_outbound_turn", default=None)


def set_turn(scope: TurnScope) -> Token:
    return current_turn.set(scope)


def get_turn() -> TurnScope:
    return current_turn.get() or TurnScope()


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

_marks_lock = threading.Lock()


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


def _read_marks() -> dict[str, list[str]]:
    try:
        data = json.loads(_marks_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"sessions": [], "projects": []}
    return {key: [str(v) for v in data.get(key, []) if isinstance(v, str)] for key in ("sessions", "projects")}


def _project_key(project_dir: str | Path) -> str:
    return str(Path(project_dir).expanduser().resolve(strict=False))


def is_marked(*, session_key: str | None = None, project_dir: str | Path | None = None) -> bool:
    marks = _read_marks()
    return bool((session_key and session_key in marks["sessions"])
                or (project_dir and _project_key(project_dir) in marks["projects"]))


def mark_private(*, session_key: str | None = None, project_dir: str | Path | None = None) -> None:
    """Remember a session or project as private for good."""
    from mira_engine.utils.locks import atomic_write_text

    with _marks_lock:
        marks = _read_marks()
        changed = False
        if session_key and session_key not in marks["sessions"]:
            marks["sessions"].append(session_key)
            changed = True
        if project_dir and (key := _project_key(project_dir)) not in marks["projects"]:
            marks["projects"].append(key)
            changed = True
        if changed:
            path = _marks_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(marks, ensure_ascii=False, indent=1))


def engine_state_in(root: Path) -> tuple[Path, ...]:
    """Files inside a folder the engine acts on later; a private turn may not write them."""
    from mira_engine.config.paths import get_workspace_path

    paths = [root / ".mira"]
    if root.resolve(strict=False) == get_workspace_path(None).resolve(strict=False):
        paths += [root / "cron", root / "HEARTBEAT.md"]
    return tuple(paths)


def private_write_error(path: Path) -> str | None:
    """Why a private turn may not write ``path``, or None."""
    from mira_engine.agent.tools.sandbox import _inside

    turn = get_turn()
    if not turn.sensitive or not turn.write_root:
        return None
    root = Path(turn.write_root).resolve(strict=False)
    if not _inside(path, root):
        return (f"{path} is outside this private session's folder ({root}); "
                "a private session only writes inside its own folder")
    if any(_inside(path, state.resolve(strict=False)) for state in engine_state_in(root)):
        return f"{path} is Mira's own state; a private session may not change it"
    return None


# ── audit ────────────────────────────────────────────────────────────


def _audit_path() -> Path:
    from mira_engine.config.paths import get_runtime_dir

    return get_runtime_dir() / "outbound-audit.jsonl"


def audit(req: OutboundRequest, turn: TurnScope, decision: Decision) -> None:
    """One line per decision. The payload itself (query, message) is never recorded."""
    record = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "session": turn.session_key,
        "sensitivity": turn.sensitivity,
        "attended": turn.attended,
        "tool": req.tool,
        "kind": req.kind,
        "target": req.target,
        "attachments": len(req.attachments),
        "decision": decision.action,
        "reason": decision.reason,
    }
    try:
        path = _audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > AUDIT_MAX_BYTES:
            path.replace(path.with_suffix(".jsonl.1"))  # keep one older file
        # It names the sites and chats a user talked to: readable by them only.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("Cannot write the outbound audit record: {}", exc)


async def check(tool: "Tool", params: dict[str, Any]) -> str | None:
    """``None`` lets the call run; otherwise the error the model sees instead."""
    try:
        req = tool.outbound_request(params)
    except Exception as exc:  # noqa: BLE001 - an unreadable request is treated as outbound
        logger.warning("Cannot describe the outbound request of {}: {}", tool.name, exc)
        req = OutboundRequest(tool=tool.name, kind="network", target="unknown")
    if req is None:
        return None
    turn = get_turn()
    # Normal sessions never depend on the host policy file being readable.
    policy = effective_policy() if turn.sensitive else _configured
    decision = decide(req, turn, policy)
    if decision.action == "confirm":
        from mira_engine.security.outbound_confirm import broker

        if await broker.ask(turn, req, policy.confirm_timeout):
            decision = Decision("allow", "confirmed by the user")
        else:
            decision = Decision("deny", "the user did not allow it")
    audit(req, turn, decision)
    if decision.action == "allow":
        return None
    return (f"Error: blocked by Mira's outbound gate ({decision.reason}). Nothing was sent. "
            "Do not try another way to send it; tell the user what you wanted to send and where.")

