"""The command sandbox as the user controls it: Settings → Sandbox and ``/sandbox``.

Normal sessions run commands in a sandbox only when the user turns it on
(``tools.exec.sandbox`` = the platform's backend: Seatbelt on macOS, bwrap on
Linux); private sessions always do. This module reads and changes that switch,
the sandbox network (``sandboxNetwork``), the egress-proxy allowlist
(``sandboxAllowedHosts``) and whether a stopped command may be offered a run
outside the sandbox (``sandboxAskOutside``). It refuses what the host policy
enforces, writes config.json, and applies the change to the running engine.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from mira_engine.agent.tools.sandbox import BWRAP, SEATBELT

if TYPE_CHECKING:
    from mira_engine.config.schema import Config

# The backend the switch turns on; Windows has none.
PLATFORM_BACKEND = SEATBELT if sys.platform == "darwin" else BWRAP if sys.platform.startswith("linux") else ""
NETWORK_MODES = ("full", "proxy", "none")

# Applies a saved config to the running engine (the gateway's runtime reload);
# installed by the UI channel.
_applier: Callable[["Config"], Awaitable[None]] | None = None


class SettingsError(Exception):
    """A change that was refused; ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def set_applier(applier: Callable[["Config"], Awaitable[None]] | None) -> None:
    global _applier
    _applier = applier


def _config_path():
    from mira_engine.config import loader

    return loader.get_config_path().expanduser().resolve()


def load() -> "Config":
    from mira_engine.config import loader

    return loader.load_config(_config_path())


def _policy_sandbox() -> str:
    """The sandbox the host policy requires ("" for none); unreadable counts as locked."""
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    try:
        return load_host_policy().sandbox
    except HostPolicyError:
        return "unknown"


def status(config: "Config | None" = None) -> dict[str, Any]:
    """Everything Settings → Sandbox and ``/sandbox`` show."""
    from mira_engine.agent.tools.shell import private_sandbox_available
    from mira_engine.security import egress

    config = config or load()
    exec_config = config.tools.exec
    data = egress.status(config)
    backend = exec_config.sandbox or PLATFORM_BACKEND
    if not backend:
        available, reason = False, "this platform has no command sandbox"
    else:
        available, reason = private_sandbox_available(backend)
    data.update({
        "enabled": bool(exec_config.sandbox),
        "backend": backend or None,
        "available": available,
        "reason": reason or None,
        "locked_by_policy": bool(_policy_sandbox()),
        "ask_outside": exec_config.sandbox_ask_outside,
    })
    return data


async def update(*, enabled: bool | None = None, network: str | None = None,
                 hosts: list[object] | None = None, ask_outside: bool | None = None) -> "Config":
    """Validate, save and apply a change; raises :class:`SettingsError`."""
    from mira_engine.agent.tools.shell import private_sandbox_available
    from mira_engine.security import egress
    from mira_engine.security.host_policy import LOCKED_ERROR_CODE
    from mira_engine.utils.locks import atomic_write_text

    updates: dict[str, Any] = {}
    if enabled is not None:
        current = load().tools.exec.sandbox
        if _policy_sandbox():
            if bool(current) != enabled:
                raise SettingsError("the host policy sets the command sandbox", 403, LOCKED_ERROR_CODE)
        elif enabled:
            if not PLATFORM_BACKEND:
                raise SettingsError("this platform has no command sandbox")
            ok, reason = private_sandbox_available(PLATFORM_BACKEND)
            if not ok:
                raise SettingsError(f"the {PLATFORM_BACKEND} sandbox cannot run here: {reason}")
            updates["sandbox"] = current or PLATFORM_BACKEND
        else:
            updates["sandbox"] = ""
    if network is not None:
        if network not in NETWORK_MODES:
            raise SettingsError("network must be full, proxy or none")
        if network not in egress.network_choices():
            raise SettingsError(f"the host policy does not allow sandbox network {network!r}", 403,
                                LOCKED_ERROR_CODE)
        updates["sandboxNetwork"] = network
    if hosts is not None:
        try:
            updates["sandboxAllowedHosts"] = egress.validate_hosts(hosts)
        except ValueError as exc:
            raise SettingsError(str(exc)) from None
    if ask_outside is not None:
        updates["sandboxAskOutside"] = bool(ask_outside)
    if not updates:
        return load()

    path = _config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError) as exc:
        raise SettingsError(f"cannot read {path}: {exc}", 500) from None
    if not isinstance(data, dict):
        data = {}
    tools = data.get("tools") if isinstance(data.get("tools"), dict) else {}
    exec_section = tools.get("exec") if isinstance(tools.get("exec"), dict) else {}
    data["tools"] = {**tools, "exec": {**exec_section, **updates}}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))
    except OSError as exc:
        raise SettingsError(f"cannot save {path}: {exc}", 500) from None
    config = load()
    # The exec tool picks up the sandbox, its network and the ask option through
    # the runtime reload; the allowlist alone only needs the proxy policy.
    if set(updates) - {"sandboxAllowedHosts"} and _applier is not None:
        try:
            await _applier(config)
        except Exception as exc:  # noqa: BLE001 - reported to the user
            raise SettingsError(f"saved, but failed to apply: {exc}", 500) from None
    else:
        egress.configure(config)
    return config


def describe(state: dict[str, Any]) -> str:
    """``/sandbox`` status as plain text, in Chinese and English."""
    on = state["enabled"]
    backend = state.get("backend") or "-"
    lines = [
        f"命令沙箱 / Command sandbox: {'开 on' if on else '关 off'} ({backend})",
    ]
    if not state["available"]:
        lines.append(f"  不可用 / unavailable: {state.get('reason') or '-'}")
    if state["locked_by_policy"]:
        lines.append("  由管理员策略设定 / set by the host policy")
    network = state.get("network") or "full"
    lines.append(f"沙箱网络 / Network: {network}"
                 + (f" — 白名单 {len(state.get('hosts') or [])} 个 / {len(state.get('hosts') or [])} allowlisted"
                    if network == "proxy" else ""))
    if len(state.get("network_choices") or []) < len(NETWORK_MODES):
        lines.append(f"  管理员只允许 / the host policy allows only: {', '.join(state.get('network_choices') or []) or '-'}")
    lines.append(f"被沙箱阻止时询问是否在沙箱外运行 / Ask to run outside when blocked: "
                 f"{'开 on' if state['ask_outside'] else '关 off'}")
    lines.append("私密对话始终在断网沙箱中运行命令 / Private chats always run commands in an offline sandbox.")
    if not on:
        lines.append("沙箱关闭时网络与白名单设置不生效 / Network and allowlist apply only when the sandbox is on.")
    lines.append(USAGE)
    return "\n".join(lines)


USAGE = ("用法 / Usage: /sandbox [on|off] · /sandbox network full|proxy|none · /sandbox ask on|off")
