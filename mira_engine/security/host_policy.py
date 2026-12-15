"""Host policy: settings an administrator enforces for every engine on a host.

``/etc/mira/policy.toml`` is owned by root and read by every engine that starts
on the host, whether Mira Server, Remote-SSH or a person started it. Values it
sets are applied on top of the user's ``config.json`` and cannot be changed
through the API. It is not a boundary against the user (who can run any
program as themselves) but protects the user's agent from prompt injection and
lets administrators restrict what agents may do on a shared host::

    [tools]
    restrict_to_workspace = true   # file and shell tools stay in the project
    exec = false                   # disable the shell tool
    mcp = false                    # do not start MCP servers
    plugin_install = false         # refuse skill plugin install/uninstall

    [sandbox]
    mode = "bwrap"                 # run shell commands in the bwrap sandbox ("seatbelt" on macOS)
    network = "none"               # "full" (default), "proxy" or "none"
    allowed_hosts = ["cran.example.org"]  # extra hosts for network = "proxy"
    read_only_paths = ["/data/reference"]
    read_write_paths = ["/scratch"]

    [outbound]                     # what private sessions may send off the machine
    mode = "strict"                # "strict": nothing; "confirm" (default): ask the user
    allowed_hosts = ["pubmed.ncbi.nlm.nih.gov"]  # web_fetch hosts allowed without asking

    [providers]
    mira_account = false           # no Mira Account sign-in, no Mira AI provider

    [vault]                        # where users may keep vault folders
    allowed_roots = ["/home", "/data/clinical"]

    [[groups]]                     # overrides for members of a Unix group,
    name = "mira-trusted"          # applied in file order after the base
    tools.exec = true
    sandbox.network = "full"

Each setting is either enforced or left to the user: ``restrict_to_workspace =
true``, ``exec/mcp/plugin_install = false``, ``mode = "bwrap"/"seatbelt"``, ``network =
"none"/"proxy"`` (``proxy`` only replaces ``full``), ``outbound.mode = "strict"`` and ``mira_account = false`` are enforced; the opposite values (or no value) leave the choice to
the user's own config. A group entry can therefore relax the base policy for
its members. Path lists are combined. ``vault.allowed_roots`` limits the
folders a user can add as a vault (the default ``<MIRA_HOME>/vault`` is always
allowed); without it any folder can be one. An invalid policy file stops the engine
from starting rather than being ignored.
"""

from __future__ import annotations

import os
import sys
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mira_engine.config.schema import Config

POLICY_PATH = Path("/etc/mira/policy.toml")
LOCKED_ERROR_CODE = "locked_by_policy"

_TOOLS_KEYS = {"restrict_to_workspace", "exec", "mcp", "plugin_install"}
_SANDBOX_KEYS = {"mode", "network", "read_only_paths", "read_write_paths", "allowed_hosts"}
_SANDBOX_MODES = {"", "off", "bwrap", "seatbelt"}
_NETWORK_MODES = {"full", "none", "proxy"}
_OUTBOUND_KEYS = {"mode", "allowed_hosts"}
_OUTBOUND_MODES = {"confirm", "strict"}
_PROVIDERS_KEYS = {"mira_account"}
_VAULT_KEYS = {"allowed_roots"}
_MESH_KEYS = {"enabled", "allow_inbound_tools", "allow_vault_access"}

# Config paths (by alias, as written in config.json) the policy can enforce.
RESTRICT_PATH = ("tools", "restrictToWorkspace")
EXEC_ENABLE_PATH = ("tools", "exec", "enable")
SANDBOX_PATH = ("tools", "exec", "sandbox")
SANDBOX_NETWORK_PATH = ("tools", "exec", "sandboxNetwork")
MCP_SERVERS_PATH = ("tools", "mcpServers")
MESH_ENABLED_PATH = ("mesh", "enabled")
MESH_HUB_ENABLED_PATH = ("mesh", "hub", "enabled")
MESH_INBOUND_PATH = ("mesh", "allowInboundTools")
MESH_VAULT_PATH = ("mesh", "allowVaultAccess")


class HostPolicyError(Exception):
    """The policy file exists but cannot be read or is invalid."""


class PolicyLockedError(ValueError):
    """A request tried to change a setting the host policy enforces."""

    code = LOCKED_ERROR_CODE


@dataclass(frozen=True)
class HostPolicy:
    source: Path | None = None
    groups: tuple[str, ...] = ()
    restrict_to_workspace: bool = False
    exec_disabled: bool = False
    mcp_disabled: bool = False
    plugin_install_disabled: bool = False
    sandbox: str = ""
    network_disabled: bool = False
    network_proxy: bool = False  # only allowlisted hosts, through the egress proxy
    sandbox_allowed_hosts: tuple[str, ...] = ()
    read_only_paths: tuple[str, ...] = ()
    read_write_paths: tuple[str, ...] = ()
    outbound_strict: bool = False
    outbound_allowed_hosts: tuple[str, ...] = ()
    mira_account_disabled: bool = False
    vault_allowed_roots: tuple[str, ...] = ()
    mesh_disabled: bool = False
    mesh_inbound_disabled: bool = False
    mesh_vault_disabled: bool = False

    @property
    def active(self) -> bool:
        return self.source is not None

    def locked_settings(self) -> list[str]:
        """Dotted config keys (as in config.json) that the policy enforces."""
        paths = []
        if self.restrict_to_workspace:
            paths.append(RESTRICT_PATH)
        if self.exec_disabled:
            paths.append(EXEC_ENABLE_PATH)
        if self.sandbox:
            paths.append(SANDBOX_PATH)
        if self.network_disabled or self.network_proxy:
            paths.append(SANDBOX_NETWORK_PATH)
        if self.mcp_disabled:
            paths.append(MCP_SERVERS_PATH)
        if self.mesh_disabled:
            paths.append(MESH_ENABLED_PATH)
            paths.append(MESH_HUB_ENABLED_PATH)
        if self.mesh_inbound_disabled:
            paths.append(MESH_INBOUND_PATH)
        if self.mesh_vault_disabled:
            paths.append(MESH_VAULT_PATH)
        return [".".join(path) for path in paths]

    def summary(self) -> dict[str, Any]:
        """What clients (UI, status) may show; contains no secrets."""
        return {
            "source": str(self.source) if self.source else None,
            "groups": list(self.groups),
            "locked": self.locked_settings(),
            "plugin_install": not self.plugin_install_disabled,
            "outbound_strict": self.outbound_strict,
            "mira_account": not self.mira_account_disabled,
            "vault_allowed_roots": list(self.vault_allowed_roots),
            "mesh_disabled": self.mesh_disabled,
            "mesh_inbound_disabled": self.mesh_inbound_disabled,
            "mesh_vault_disabled": self.mesh_vault_disabled,
        }


_EMPTY = HostPolicy()
_lock = threading.Lock()
_cached: tuple[Path, float | None, HostPolicy] | None = None


def _require(condition: bool, path: Path, message: str) -> None:
    if not condition:
        raise HostPolicyError(f"{path}: {message}")


def _check_section(table: Any, keys: set[str], where: str, path: Path) -> dict[str, Any]:
    _require(isinstance(table, dict), path, f"[{where}] must be a table")
    unknown = sorted(set(table) - keys)
    _require(not unknown, path, f"unknown key(s) in [{where}]: {', '.join(unknown)}")
    return table


def _bool(value: Any, name: str, path: Path) -> bool:
    _require(isinstance(value, bool), path, f"{name} must be true or false")
    return value


def _paths(value: Any, name: str, path: Path) -> list[str]:
    _require(isinstance(value, list) and all(isinstance(item, str) for item in value),
             path, f"{name} must be a list of absolute paths")
    for item in value:
        _require(os.path.isabs(item), path, f"{name}: {item!r} is not an absolute path")
    return [os.path.normpath(item) for item in value]


def _apply_layer(state: dict[str, Any], layer: dict[str, Any], where: str, path: Path) -> None:
    tools = _check_section(layer.get("tools", {}), _TOOLS_KEYS, f"{where}tools", path)
    for key, value in tools.items():
        state[key] = _bool(value, f"tools.{key}", path)
    sandbox = _check_section(layer.get("sandbox", {}), _SANDBOX_KEYS, f"{where}sandbox", path)
    if "mode" in sandbox:
        mode = sandbox["mode"]
        _require(mode in _SANDBOX_MODES, path, f"sandbox.mode must be one of {sorted(_SANDBOX_MODES)}")
        state["mode"] = "" if mode == "off" else mode
    if "network" in sandbox:
        network = sandbox["network"]
        _require(network in _NETWORK_MODES, path, "sandbox.network must be \"full\", \"proxy\" or \"none\"")
        state["network"] = network
    if "allowed_hosts" in sandbox:
        hosts = sandbox["allowed_hosts"]
        _require(isinstance(hosts, list) and all(isinstance(h, str) and h.strip() for h in hosts),
                 path, "sandbox.allowed_hosts must be a list of host names")
        state["sandbox_allowed_hosts"] = [*state["sandbox_allowed_hosts"], *(h.strip().lower() for h in hosts)]
    for key in ("read_only_paths", "read_write_paths"):
        if key in sandbox:
            state[key] = [*state[key], *_paths(sandbox[key], f"sandbox.{key}", path)]
    outbound = _check_section(layer.get("outbound", {}), _OUTBOUND_KEYS, f"{where}outbound", path)
    if "mode" in outbound:
        _require(outbound["mode"] in _OUTBOUND_MODES, path, "outbound.mode must be \"confirm\" or \"strict\"")
        state["outbound_mode"] = outbound["mode"]
    if "allowed_hosts" in outbound:
        hosts = outbound["allowed_hosts"]
        _require(isinstance(hosts, list) and all(isinstance(h, str) and h.strip() for h in hosts),
                 path, "outbound.allowed_hosts must be a list of host names")
        state["outbound_allowed_hosts"] = [*state["outbound_allowed_hosts"], *(h.strip().lower() for h in hosts)]
    providers = _check_section(layer.get("providers", {}), _PROVIDERS_KEYS, f"{where}providers", path)
    if "mira_account" in providers:
        state["mira_account"] = _bool(providers["mira_account"], "providers.mira_account", path)
    vault = _check_section(layer.get("vault", {}), _VAULT_KEYS, f"{where}vault", path)
    if "allowed_roots" in vault:
        state["vault_allowed_roots"] = [*state["vault_allowed_roots"],
                                        *_paths(vault["allowed_roots"], "vault.allowed_roots", path)]
    mesh = _check_section(layer.get("mesh", {}), _MESH_KEYS, f"{where}mesh", path)
    if "enabled" in mesh:
        state["mesh_enabled"] = _bool(mesh["enabled"], "mesh.enabled", path)
    if "allow_inbound_tools" in mesh:
        state["mesh_allow_inbound_tools"] = _bool(
            mesh["allow_inbound_tools"], "mesh.allow_inbound_tools", path
        )
    if "allow_vault_access" in mesh:
        state["mesh_allow_vault_access"] = _bool(
            mesh["allow_vault_access"], "mesh.allow_vault_access", path
        )


def _user_groups() -> set[str]:
    if sys.platform == "win32":
        return set()
    import grp
    import pwd

    try:
        entry = pwd.getpwuid(os.getuid())
        gids = os.getgrouplist(entry.pw_name, entry.pw_gid)
    except (KeyError, OSError):
        gids = os.getgroups()
    names = set()
    for gid in gids:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue
    return names


def parse_policy(text: str, path: Path, *, groups: set[str] | None = None) -> HostPolicy:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise HostPolicyError(f"{path}: {exc}") from None
    unknown = sorted(set(data) - {"tools", "sandbox", "outbound", "providers", "vault", "mesh", "groups"})
    _require(not unknown, path, f"unknown section(s): {', '.join(unknown)}")
    state: dict[str, Any] = {"read_only_paths": [], "read_write_paths": [], "outbound_allowed_hosts": [],
                             "sandbox_allowed_hosts": [], "vault_allowed_roots": []}
    _apply_layer(state, data, "", path)
    entries = data.get("groups", [])
    _require(isinstance(entries, list), path, "[[groups]] must be an array of tables")
    member_of = _user_groups() if groups is None else groups
    matched: list[str] = []
    for index, entry in enumerate(entries):
        _require(isinstance(entry, dict), path, f"groups[{index}] must be a table")
        unknown = sorted(set(entry) - {"name", "tools", "sandbox", "outbound", "providers", "vault", "mesh"})
        _require(not unknown, path, f"unknown key(s) in groups[{index}]: {', '.join(unknown)}")
        name = entry.get("name")
        _require(isinstance(name, str) and bool(name), path, f"groups[{index}].name must be a group name")
        # Validate every entry, even ones that do not apply to this user.
        layer_state: dict[str, Any] = {"read_only_paths": [], "read_write_paths": [], "outbound_allowed_hosts": [],
                                       "sandbox_allowed_hosts": [], "vault_allowed_roots": []}
        _apply_layer(layer_state, entry, f"groups.{name}.", path)
        if name in member_of:
            matched.append(name)
            _apply_layer(state, entry, f"groups.{name}.", path)
    return HostPolicy(
        source=path,
        groups=tuple(matched),
        restrict_to_workspace=state.get("restrict_to_workspace") is True,
        exec_disabled=state.get("exec") is False,
        mcp_disabled=state.get("mcp") is False,
        plugin_install_disabled=state.get("plugin_install") is False,
        sandbox=state.get("mode", ""),
        network_disabled=state.get("network") == "none",
        network_proxy=state.get("network") == "proxy",
        sandbox_allowed_hosts=tuple(dict.fromkeys(state["sandbox_allowed_hosts"])),
        read_only_paths=tuple(dict.fromkeys(state["read_only_paths"])),
        read_write_paths=tuple(dict.fromkeys(state["read_write_paths"])),
        outbound_strict=state.get("outbound_mode") == "strict",
        outbound_allowed_hosts=tuple(dict.fromkeys(state["outbound_allowed_hosts"])),
        mira_account_disabled=state.get("mira_account") is False,
        vault_allowed_roots=tuple(dict.fromkeys(state["vault_allowed_roots"])),
        mesh_disabled=state.get("mesh_enabled") is False,
        mesh_inbound_disabled=state.get("mesh_allow_inbound_tools") is False,
        mesh_vault_disabled=state.get("mesh_allow_vault_access") is False,
    )


def load_host_policy(path: Path | None = None) -> HostPolicy:
    """The policy for this process's user; re-read when the file changes."""
    global _cached
    target = path or POLICY_PATH
    try:
        mtime: float | None = target.stat().st_mtime
    except FileNotFoundError:
        mtime = None
    except OSError as exc:
        raise HostPolicyError(f"{target}: {exc}") from None
    with _lock:
        if _cached is not None and _cached[0] == target and _cached[1] == mtime:
            return _cached[2]
    if mtime is None:
        policy = _EMPTY
    else:
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise HostPolicyError(f"{target}: cannot read the host policy ({exc})") from None
        policy = parse_policy(text, target)
    with _lock:
        _cached = (target, mtime, policy)
    return policy


def reset_cache() -> None:
    global _cached
    with _lock:
        _cached = None


# ── applying the policy to a Config ──────────────────────────────────


def _dump(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(by_alias=True)
    if isinstance(value, dict):
        return {key: _dump(item) for key, item in value.items()}
    return value


def enforce(config: "Config", policy: HostPolicy | None = None) -> HostPolicy:
    """Apply ``policy`` to ``config`` in place, remembering the user's values.

    ``save_config`` writes the remembered values back, so the policy never ends
    up in the user's config.json.
    """
    policy = policy if policy is not None else load_host_policy()
    remembered: dict[tuple[str, ...], Any] = config._policy_user_values
    tools = config.tools

    def force(path: tuple[str, ...], current: Any, value: Any, setter: Any) -> None:
        if path not in remembered:
            remembered[path] = _dump(current)
        setter(value)

    if policy.restrict_to_workspace:
        force(RESTRICT_PATH, tools.restrict_to_workspace, True,
              lambda v: setattr(tools, "restrict_to_workspace", v))
    if policy.exec_disabled:
        force(EXEC_ENABLE_PATH, tools.exec.enable, False, lambda v: setattr(tools.exec, "enable", v))
    if policy.sandbox:
        force(SANDBOX_PATH, tools.exec.sandbox, policy.sandbox, lambda v: setattr(tools.exec, "sandbox", v))
    if policy.network_disabled:
        force(SANDBOX_NETWORK_PATH, tools.exec.sandbox_network, "none",
              lambda v: setattr(tools.exec, "sandbox_network", v))
    elif policy.network_proxy and tools.exec.sandbox_network == "full":
        force(SANDBOX_NETWORK_PATH, tools.exec.sandbox_network, "proxy",
              lambda v: setattr(tools.exec, "sandbox_network", v))
    if policy.mcp_disabled:
        force(MCP_SERVERS_PATH, tools.mcp_servers, {}, lambda v: setattr(tools, "mcp_servers", v))
    mesh = config.mesh
    if policy.mesh_disabled:
        force(MESH_ENABLED_PATH, mesh.enabled, False, lambda v: setattr(mesh, "enabled", v))
        force(MESH_HUB_ENABLED_PATH, mesh.hub.enabled, False, lambda v: setattr(mesh.hub, "enabled", v))
    if policy.mesh_inbound_disabled:
        force(
            MESH_INBOUND_PATH,
            mesh.allow_inbound_tools,
            False,
            lambda v: setattr(mesh, "allow_inbound_tools", v),
        )
    if policy.mesh_vault_disabled:
        force(
            MESH_VAULT_PATH,
            mesh.allow_vault_access,
            False,
            lambda v: setattr(mesh, "allow_vault_access", v),
        )
    return policy


def restore_user_values(config: "Config", data: dict[str, Any]) -> dict[str, Any]:
    """Put the user's own values back into a ``model_dump(by_alias=True)``."""
    for path, value in config._policy_user_values.items():
        node = data
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    return data


def check_runtime_change(path: tuple[str, ...], current: Any, requested: Any,
                         policy: HostPolicy | None = None) -> None:
    """Raise :class:`PolicyLockedError` when an API request changes an enforced value."""
    policy = policy if policy is not None else load_host_policy()
    if ".".join(path) in policy.locked_settings() and requested != current:
        raise PolicyLockedError(f"{'.'.join(path)} is set by the host policy ({policy.source}) "
                                "and cannot be changed here")
