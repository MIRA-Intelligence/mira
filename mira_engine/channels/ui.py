"""UI channel – exposes a WebSocket + HTTP API for browser/Electron clients.

Historical note: this module was previously named ``web``. It has been renamed
to ``ui`` to better reflect its purpose (the channel that fronts Mira's
desktop/browser UI). The underlying transport is still WebSocket + HTTP.
The ``web`` channel name remains accepted on inbound config and on disk for
backward compatibility – see ``mira_engine/config/loader.py`` and the
session-key fallback in :class:`UiChannel`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote
from uuid import uuid4

from aiohttp import ClientError, ClientSession, ClientTimeout, WSCloseCode, web
from loguru import logger

from mira_engine import __version__, deliveries
from mira_engine.agent.skill_plugins import SkillPluginError, SkillPluginManager
from mira_engine.agent.tools.sandbox import sandbox_status
from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.bus.events import OutboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.chats import chat_workdir, ensure_chat_workdir, ensure_private_chat_workdir
from mira_engine.channels.base import BaseChannel
from mira_engine.cli.agent_service import _current_engine_identity
from mira_engine.config import loader as config_loader
from mira_engine.config import team_layer
from mira_engine.config.paths import get_runtime_subdir, get_workspace_path
from mira_engine.config.schema import Config, KnowledgeConfig, UiChannelConfig, is_custom_provider_id
from mira_engine.knowledge import PROJECT_META_KEY, clean_kb_ids
from mira_engine.knowledge.api import KnowledgeHttpApi
from mira_engine.knowledge.service import KnowledgeService
from mira_engine.account.api import AccountHttpApi
from mira_engine.account.speech import SpeechHttpApi
from mira_engine.mcp_hub.api import McpHttpApi
from mira_engine.mesh.api import MeshHttpApi
from mira_engine.utils.slide_decks import deck_response, is_deck_file
from mira_engine.config.ui_runtime import (
    apply_ui_runtime_update,
    build_ui_runtime_payload,
    save_ui_runtime_update,
)
from mira_engine.modules import module_system_instructions
from mira_engine.organization import ORGANIZATION_FILENAME, OrganizationStore
from mira_engine.projects import (
    PROJECT_DIR_INDEX_FILENAME,
    PROJECT_META_DEFAULT_AGENT_PROFILE,
    PROJECT_META_DEFAULT_CONTRACT_VERSION,
    PROJECT_META_DEFAULT_RUN_MODE,
    PROJECT_META_STRICT_CONTRACT_VERSION,
    PROJECT_WORKSPACE_FILENAME,
    ProjectDirectoryExistsError,
    ProjectRef,
    ProjectRegistry,
    slugify_project_id,
    validate_project_id,
)
from mira_engine.providers import subscription_quota
from mira_engine.providers.oauth_api import ProviderOAuthApi
from mira_engine.providers.model_fetch import (
    ModelCache,
    ModelFetchError,
    cache_matches_route,
    fetch_models_to_cache,
    fetch_provider_models,
    read_model_cache,
)
from mira_engine.providers.registry import find_by_name
from mira_engine.security.gateway_auth import (
    EXEMPT_PATHS as GATEWAY_EXEMPT_PATHS,
    allowed_origins,
    origin_allowed,
    presented_token,
    resolve_gateway_token,
    token_matches,
    warn_if_exposed,
)
from mira_engine.security.host_policy import (
    LOCKED_ERROR_CODE,
    HostPolicyError,
    PolicyLockedError,
    load_host_policy,
)
from mira_engine.security.outbound import SENSITIVE, TurnScope, is_marked, mark_private, normalize_sensitivity
from mira_engine.security.command_leases import PrivateFolderBusyError
from mira_engine.security.outbound_confirm import broker as outbound_broker
from mira_engine.session.manager import SessionManager
from mira_engine.task_plan.guardrails import (
    get_task_plan_contract,
    guard_task_plan_file,
    reconcile_task_plan_data,
)
from mira_engine.workflows.auto_decide import AUTO_DECIDE_SECONDS, AutoDecider
from mira_engine.workflows.http import WorkflowHttpApi
from mira_engine.workflows.input_paths import resolve_input_path

PLAN_FILENAME = "task_plan.json"
# Sentinel session id used by the UI to manage globally-scoped skill plugins
# without a selected project. Mirrors GLOBAL_SKILLS_SESSION_ID in the frontend.
_GLOBAL_SKILLS_SESSION_ID = "__global__"


def _resolve_ui_provider_name(config: Config, name: str) -> str | None:
    """Map a provider id from the UI to its config name (additional custom ids included)."""
    if not name:
        return None
    if name in config.providers.custom_providers:
        return name
    spec = find_by_name(name)
    return spec.name if spec else None


def host_policy_payload() -> dict[str, Any]:
    """The host policy summary for clients (locked settings, source)."""
    try:
        return load_host_policy().summary()
    except HostPolicyError as exc:
        return {"source": None, "groups": [], "locked": [], "plugin_install": False, "error": str(exc)}


def sandbox_status_payload(exec_config: Any | None = None) -> dict[str, Any]:
    if exec_config is None:
        try:
            exec_config = config_loader.load_config().tools.exec
        except Exception as exc:  # noqa: BLE001 - status must not fail
            return {"mode": None, "available": False, "reason": str(exc)}
    return sandbox_status(exec_config.sandbox, network=exec_config.sandbox_network)


def vault_protection_payload(sandbox_mode: str | None = None) -> dict[str, Any]:
    """Whether private sessions' commands run in a sandbox without network here.

    Where they cannot (Windows, or no working sandbox), every command in a
    private session needs the user's confirmation, or is refused in strict mode.
    """
    from mira_engine.agent.tools.shell import private_sandbox_available

    if sys.platform == "win32":
        return {"complete": False, "reason": "Windows has no command sandbox"}
    try:
        mode = config_loader.load_config().tools.exec.sandbox
    except Exception:  # noqa: BLE001 - status must not fail
        mode = ""
    ok, reason = private_sandbox_available(mode)
    return {"complete": ok, "reason": reason or None}


def _knowledge_config() -> KnowledgeConfig:
    try:
        return config_loader.load_config().tools.knowledge
    except Exception:  # noqa: BLE001 - fall back to defaults on a broken config
        return KnowledgeConfig()


def _web_proxy() -> str | None:
    try:
        return config_loader.load_config().tools.web.proxy or None
    except Exception:  # noqa: BLE001
        return None


def plugin_install_refusal() -> web.Response | None:
    """403 when the host policy forbids installing or removing skill plugins."""
    try:
        policy = load_host_policy()
    except HostPolicyError as exc:
        return web.json_response({"error": str(exc), "code": LOCKED_ERROR_CODE}, status=403)
    if policy.plugin_install_disabled:
        return web.json_response(
            {"error": f"installing skill plugins is disabled by the host policy ({policy.source})",
             "code": LOCKED_ERROR_CODE},
            status=403,
        )
    return None
_PROJECT_AUDIT_REL_PATH = Path(".mira") / "logs" / "actions.jsonl"
_GLOBAL_AUDIT_FILENAME = "project_actions.jsonl"
_PROJECT_EXPERIMENT_SNAPSHOT_REL_DIR = Path(".mira") / "snapshots" / "experiments"
_RECOVERED_CONCLUSION_PLACEHOLDER = "Recovered completed experiment artifacts from workspace."
_API_CONTRACT_VERSION = "v1"
_FEEDBACK_CONFIG_FILENAME = "mira-engine.feedback.json"
_FEEDBACK_TIMEOUT_SECONDS = 8
_FEEDBACK_AGENT_HANDLE = "@MIRAI"
_FEEDBACK_AGENT_DISPLAY_NAME = "MIRAI"


@dataclass(frozen=True)
class _FeedbackRelayConfig:
    feishu_webhook_url: str = ""
    feishu_secret: str = ""
    feishu_invite_url: str = ""
    feishu_mention_open_id: str = ""
    feishu_mention_name: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.feishu_webhook_url.strip())


def _string_value(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _first_present(*values: Any) -> str:
    for value in values:
        text = _string_value(value)
        if text:
            return text
    return ""


def _feedback_sidecar_candidates() -> list[Path]:
    candidates: list[Path] = []
    configured = os.environ.get("MIRA_FEEDBACK_CONFIG_PATH")
    if configured:
        candidates.append(Path(configured).expanduser())
    try:
        candidates.append(Path(sys.executable).resolve().with_name(_FEEDBACK_CONFIG_FILENAME))
    except (OSError, ValueError):
        pass
    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str) and meipass:
        candidates.append(Path(meipass) / _FEEDBACK_CONFIG_FILENAME)
    return candidates


def _load_feedback_sidecar() -> dict[str, Any]:
    for path in _feedback_sidecar_candidates():
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logger.warning("Ignoring invalid feedback relay config at {}", path)
            continue
        return raw if isinstance(raw, dict) else {}
    return {}


def _feedback_sidecar_sha256() -> str | None:
    for path in _feedback_sidecar_candidates():
        if not path.is_file():
            continue
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
    return None


def _nested_value(data: dict[str, Any], *keys: str) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _camel_key(key: str) -> str:
    parts = key.split("_")
    return parts[0] + "".join(part.capitalize() for part in parts[1:])


def _config_value(config: Any, key: str) -> Any:
    camel_key = _camel_key(key)
    if isinstance(config, dict):
        for candidate in (key, camel_key):
            if candidate in config:
                return config[candidate]
        return None
    return getattr(config, key, getattr(config, camel_key, None))


def _resolve_feedback_config(config: UiChannelConfig | Any) -> _FeedbackRelayConfig:
    configured = _config_value(config, "feedback")
    sidecar = _load_feedback_sidecar()
    feishu = sidecar.get("feishu") if isinstance(sidecar.get("feishu"), dict) else {}
    return _FeedbackRelayConfig(
        feishu_webhook_url=_first_present(
            os.environ.get("MIRA_FEISHU_WEBHOOK_URL"),
            _config_value(configured, "feishu_webhook_url"),
            _nested_value(feishu, "webhookUrl"),
            _nested_value(feishu, "webhook_url"),
        ),
        feishu_secret=_first_present(
            os.environ.get("MIRA_FEISHU_WEBHOOK_SECRET"),
            _config_value(configured, "feishu_secret"),
            _nested_value(feishu, "secret"),
        ),
        feishu_invite_url=_first_present(
            os.environ.get("MIRA_FEISHU_GROUP_INVITE_URL"),
            _config_value(configured, "feishu_invite_url"),
            _nested_value(feishu, "inviteUrl"),
            _nested_value(feishu, "invite_url"),
        ),
        feishu_mention_open_id=_first_present(
            os.environ.get("MIRA_FEISHU_MENTION_OPEN_ID"),
            _config_value(configured, "feishu_mention_open_id"),
            _nested_value(feishu, "mentionOpenId"),
            _nested_value(feishu, "mention_open_id"),
        ),
        feishu_mention_name=_first_present(
            os.environ.get("MIRA_FEISHU_MENTION_NAME"),
            _config_value(configured, "feishu_mention_name"),
            _nested_value(feishu, "mentionName"),
            _nested_value(feishu, "mention_name"),
        ),
    )


def _escape_feishu_text(input_text: str) -> str:
    return input_text.replace("<", "＜").replace(">", "＞")


def _feedback_text(payload: dict[str, Any], key: str, max_len: int, default: str = "") -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        return default
    return value.strip()[:max_len]


def _sanitize_feedback_payload(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("feedback payload must be an object")
    title = _feedback_text(raw, "title", 120)
    body = _feedback_text(raw, "body", 4000)
    if not title or not body:
        raise ValueError("title and body are required")

    feedback_type = _feedback_text(raw, "type", 24, "other")
    if feedback_type not in {"bug", "feature", "question", "other"}:
        feedback_type = "other"
    severity = _feedback_text(raw, "severity", 24)
    if severity not in {"blocker", "critical", "normal", "minor"}:
        severity = ""

    contact_raw = raw.get("contact")
    contact = None
    if isinstance(contact_raw, dict):
        kind = _feedback_text(contact_raw, "kind", 24)
        value = _feedback_text(contact_raw, "value", 120)
        if kind in {"wechat", "phone", "email"} and value:
            contact = {"kind": kind, "value": value}

    return {
        "id": _feedback_text(raw, "id", 80, f"fb_{int(time.time())}"),
        "clientHandle": _feedback_text(raw, "clientHandle", 80, "anonymous"),
        "type": feedback_type,
        "severity": severity or None,
        "title": title,
        "body": body,
        "contact": contact,
        "appVersion": _feedback_text(raw, "appVersion", 80, __version__),
        "os": _feedback_text(raw, "os", 80, "unknown"),
        "route": _feedback_text(raw, "route", 200, "/"),
        "locale": _feedback_text(raw, "locale", 20, "unknown"),
        "createdAt": _feedback_text(raw, "createdAt", 80, datetime.utcnow().isoformat() + "Z"),
    }


def _build_feedback_agent_text(
    payload: dict[str, Any],
    mention_open_id: str = "",
    mention_name: str = "",
) -> str:
    type_label = {
        "bug": "Bug",
        "feature": "Feature",
        "question": "Question",
        "other": "Other",
    }
    severity_label = {
        "blocker": "阻塞",
        "critical": "严重",
        "normal": "一般",
        "minor": "轻微",
    }
    lines: list[str] = []
    if mention_open_id:
        display_name = mention_name or _FEEDBACK_AGENT_DISPLAY_NAME
        lines.append(
            f'<at user_id="{mention_open_id}">{_escape_feishu_text(display_name)}</at> '
            "请处理这条 MIRA feedback。"
        )
        lines.append("")
    else:
        lines.append(f"{_FEEDBACK_AGENT_HANDLE} 请处理这条 MIRA feedback。")
        lines.append("")

    lines.extend([
        f"【MIRA Feedback】{type_label[payload['type']]}",
        f"mira_feedback  tag={_escape_feishu_text(payload['type'])}  feedback_id={_escape_feishu_text(payload['id'])}",
        "",
        f"标题：{_escape_feishu_text(payload['title'])}",
        "",
        "内容：",
        _escape_feishu_text(payload["body"]),
        "",
        "元信息：",
        f"- 用户：{_escape_feishu_text(payload['clientHandle'])}",
        f"- 版本：{_escape_feishu_text(payload['appVersion'])}",
        f"- OS：{_escape_feishu_text(payload['os'])}",
        f"- 页面：{_escape_feishu_text(payload['route'])}",
        f"- 语言：{_escape_feishu_text(payload['locale'])}",
        f"- 时间：{_escape_feishu_text(payload['createdAt'])}",
    ])
    if payload.get("severity"):
        lines.insert(3, f"严重度：{severity_label[payload['severity']]}")
    contact = payload.get("contact")
    if isinstance(contact, dict):
        lines.append(
            f"- 联系：{_escape_feishu_text(contact['kind'])} · {_escape_feishu_text(contact['value'])}"
        )
    return "\n".join(lines)


def _feishu_sign(timestamp_sec: str, secret: str) -> str:
    key = f"{timestamp_sec}\n{secret}".encode("utf-8")
    digest = hmac.new(key, b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _resolve_project_dir_index_path() -> Path:
    """Locate the project-dirs index file, migrating from the legacy ``web`` dir.

    Until v0.4 the UI channel stored its project-dir index under
    ``~/.mira/web/project-dirs.json``. After the channel was renamed to ``ui``
    we prefer ``~/.mira/ui/project-dirs.json`` but transparently migrate any
    pre-existing legacy file so users keep their project list.
    """
    new_path = get_runtime_subdir("ui") / PROJECT_DIR_INDEX_FILENAME
    if new_path.exists():
        return new_path
    legacy_path = get_runtime_subdir("web") / PROJECT_DIR_INDEX_FILENAME
    if legacy_path.exists():
        try:
            new_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy_path), str(new_path))
            logger.info(
                "Migrated UI channel project-dir index from {} to {}",
                legacy_path,
                new_path,
            )
        except Exception:
            logger.exception("Failed to migrate legacy project-dir index")
            return legacy_path
    return new_path


def _resolve_project_workspace_path() -> Path:
    return get_runtime_subdir("ui").parent / PROJECT_WORKSPACE_FILENAME


def _resolve_organization_path() -> Path:
    return _resolve_project_workspace_path().with_name(ORGANIZATION_FILENAME)


def _normalize_run_mode(value: Any) -> str:
    """Normalize UI run mode with a conservative fallback."""
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in {"manual", "auto"}:
            return mode
    return "manual"


def _normalize_loop_mode(value: Any) -> str:
    """Normalize the UI's high-level app mode."""
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in {"normal", "project"}:
            return mode
    return "project"


def _normalize_agent_profile(value: Any) -> str:
    """Normalize UI agent profile (built-in or ``custom:<slug>``)."""
    from mira_engine.profiles import is_custom_profile_id, normalize_agent_profile_id, read_custom_profile_agents_md

    profile = normalize_agent_profile_id(value)
    if is_custom_profile_id(profile) and not read_custom_profile_agents_md(profile):
        return "research"
    return profile


def _set_project_profile(meta: dict[str, Any], selection: str) -> None:
    """Remember a manual choice while Auto controls the next turn."""
    previous = meta.get("agent_profile")
    if selection != "auto":
        meta.pop("manual_agent_profile", None)
    elif previous and previous != "auto":
        meta["manual_agent_profile"] = previous
    meta["agent_profile"] = selection


def _normalize_workflow_selection(value: Any) -> dict[str, Any] | None:
    """Keep the deliverable the user selected in the UI, if it is well formed."""
    if not isinstance(value, dict):
        return None
    selection: dict[str, Any] = {}
    for key in ("run_id", "item_id", "label"):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            selection[key] = item.strip()[:200]
    artifact_ids = value.get("artifact_ids")
    if isinstance(artifact_ids, list):
        selection["artifact_ids"] = [
            item for item in artifact_ids if isinstance(item, str) and item.strip()
        ][:20]
    return selection or None


def _workflow_run_instructions(run: Any, run_id: str) -> str:
    """Module instructions, plus the latest answer when the Run resumes from a form."""
    parts = [module_system_instructions(run.module_type, run_id)]
    interaction = run.module_data.get("interaction")
    if isinstance(interaction, dict) and interaction.get("response") is not None:
        parts.append(
            "The latest structured interaction has been resolved. "
            "Continue from this authoritative response:\n"
            + json.dumps(
                {
                    "interaction_id": interaction.get("interaction_id"),
                    "interaction_type": interaction.get("interaction_type"),
                    "response": interaction.get("response"),
                },
                ensure_ascii=False,
            )
        )
    return "\n\n".join(parts)


def _chat_revision_instructions(run: Any, repository: Any) -> str | None:
    """Tell the agent how a follow-up message on a completed Run may revise it."""
    requests = run.module_data.get("revision_requests")
    if not isinstance(requests, list) or not requests or not isinstance(requests[-1], dict):
        return None
    request = requests[-1]
    deliverables = []
    for artifact_id in request.get("previous_outputs") or []:
        try:
            artifact = repository.load_artifact(artifact_id)
        except (FileNotFoundError, OSError, ValueError):
            continue
        deliverables.append({
            "artifact_id": artifact.artifact_id,
            "label": artifact.label,
            "media_type": artifact.media_type,
            "payload_ref": artifact.payload_ref,
        })
    context = {
        "revision_request": request.get("text"),
        "selected_deliverable": request.get("selection"),
        "current_deliverables": deliverables,
    }
    return (
        "This Run is already completed and stays completed; the user is following up in "
        "the chat. Reply to the message directly. If it is a question or unrelated, just "
        "answer and call no workflow tools. Do not redo the module from scratch. If the "
        "user asks to change a result, apply the change to the existing deliverables (the "
        "selected one when given, otherwise the one the message refers to; if that is "
        "genuinely ambiguous, ask in your reply instead of a workflow interaction). For "
        "file deliverables, publish the revised file with publish_workflow_artifact and "
        "call complete_workflow_run once with output_artifact_ids listing every current "
        "deliverable (the revised artifact in place of the one it replaces, unchanged ones "
        "kept); this updates the deliverables without reopening the Run. For an "
        "initiation research result, record the full revised result with "
        "record_initiation_research_result.\n"
        + json.dumps(context, ensure_ascii=False)
    )


def _normalize_contract_version(value: Any) -> int:
    """Normalize project-level contract version with safe fallback."""
    if isinstance(value, int):
        if value in {PROJECT_META_DEFAULT_CONTRACT_VERSION, PROJECT_META_STRICT_CONTRACT_VERSION}:
            return value
    return PROJECT_META_DEFAULT_CONTRACT_VERSION


def _normalize_automation_policy(value: Any) -> dict[str, Any] | None:
    """Normalize auto-stop policy payload from UI/project meta."""
    if not isinstance(value, dict):
        return None

    logic_raw = value.get("logic")
    logic = "AND"
    if isinstance(logic_raw, str) and logic_raw.strip().upper() in {"AND", "OR"}:
        logic = logic_raw.strip().upper()

    goals: list[dict[str, Any]] = []
    raw_goals = value.get("goals")
    if isinstance(raw_goals, list):
        for item in raw_goals:
            if not isinstance(item, dict):
                continue
            metric = item.get("metric")
            operator = item.get("operator")
            raw_value = item.get("value")
            if not isinstance(metric, str) or not metric.strip():
                continue
            if not isinstance(operator, str) or operator not in {">", ">=", "<", "<=", "=="}:
                continue
            try:
                numeric = float(raw_value)
            except (TypeError, ValueError):
                continue
            goals.append({
                "metric": metric.strip(),
                "operator": operator,
                "value": numeric,
            })

    max_experiments = value.get("maxExperiments")
    if not isinstance(max_experiments, int) or max_experiments <= 0:
        max_experiments = None

    max_tokens = value.get("maxTokens")
    if not isinstance(max_tokens, int) or max_tokens <= 0:
        max_tokens = None

    if not goals and max_experiments is None and max_tokens is None:
        return None

    normalized: dict[str, Any] = {
        "logic": logic,
        "goals": goals,
    }
    if max_experiments is not None:
        normalized["maxExperiments"] = max_experiments
    if max_tokens is not None:
        normalized["maxTokens"] = max_tokens
    return normalized


def _stringify_history_content(content: Any) -> str:
    """Flatten session content into a UI-friendly text payload."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif item.get("type") == "image_url":
                parts.append("[image]")
        return "\n".join(part for part in parts if part).strip()
    if content is None:
        return ""
    if isinstance(content, (dict, list)):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def _render_chat_context_attachment(
    source_session_id: str,
    entries: list[dict[str, Any]],
) -> tuple[str, int]:
    """Render user-visible chat turns as a project context attachment."""
    lines = [
        "# Conversation Context",
        "",
        f"Source chat: `{source_session_id}`",
        "",
        "This file preserves the conversation that preceded this project. "
        "Use the user messages and Mira responses as context for identifying the project's objective.",
    ]
    message_count = 0
    for entry in entries:
        if entry.get("type") != "response":
            continue
        content = _stringify_history_content(entry.get("content")).strip()
        if not content:
            continue
        metadata = entry.get("metadata")
        is_user = isinstance(metadata, dict) and metadata.get("_user") is True
        role = "User" if is_user else "Mira"
        timestamp = _string_value(entry.get("timestamp"))
        heading = f"## {role}"
        if timestamp:
            heading += f" — {timestamp}"
        lines.extend(["", heading, "", content])
        message_count += 1
    return "\n".join(lines).rstrip() + "\n", message_count


def _format_tool_call(tool_call: dict[str, Any]) -> str:
    """Render a tool call in the same compact form shown in logs."""
    fn = tool_call.get("function") if isinstance(tool_call, dict) else None
    if isinstance(fn, dict):
        name = fn.get("name") or "tool"
        args = fn.get("arguments")
    else:
        name = tool_call.get("name") or "tool"
        args = tool_call.get("arguments")

    if isinstance(args, str):
        args_str = args.strip()
    elif args is None:
        args_str = ""
    else:
        args_str = json.dumps(args, ensure_ascii=False)

    return f"{name}({args_str})" if args_str else f"{name}()"


def _load_json_file(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _extract_plan_experiment_ids(project_dir: Path) -> list[str]:
    """Load task_plan experiment ids in order, best effort."""
    payload = _load_json_file(project_dir / PLAN_FILENAME)
    if not isinstance(payload, dict):
        return []
    experiments = payload.get("experiments")
    if not isinstance(experiments, list):
        return []
    ids: list[str] = []
    for item in experiments:
        if isinstance(item, dict):
            exp_id = item.get("id")
            if isinstance(exp_id, str) and exp_id.strip():
                ids.append(exp_id.strip())
            else:
                ids.append("")
        else:
            ids.append("")
    return ids


def _detect_guard_id_reassignments(
    before_ids: list[str],
    after_ids: list[str],
) -> list[tuple[int, str, str]]:
    """Return 1-based index id replacements made by guardrails."""
    reassignments: list[tuple[int, str, str]] = []
    for idx, (before_id, after_id) in enumerate(zip(before_ids, after_ids), start=1):
        if before_id and after_id and before_id != after_id:
            reassignments.append((idx, before_id, after_id))
    return reassignments


def _build_task_plan_guard_notice(
    reassignments: list[tuple[int, str, str]],
) -> str | None:
    """Build an LLM-facing notice about guardrail id corrections."""
    if not reassignments:
        return None
    lines = [
        "Task-plan guardrails auto-corrected duplicate/invalid experiment IDs before this turn.",
        "Use the new IDs as canonical and do not refer to retired IDs.",
        "ID remapping:",
    ]
    for idx, old_id, new_id in reassignments[:8]:
        lines.append(f"- item #{idx}: {old_id} -> {new_id}")
    return "\n".join(lines)


def _snapshot_from_experiment(exp: dict[str, Any], *, source: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "captured_at": f"{datetime.utcnow().isoformat()}Z",
        "source": source,
    }
    for key in (
        "title",
        "question",
        "hypothesis",
        "prediction",
        "method",
        "results",
        "conclusion",
        "next",
        "commit",
        "theoretical_proof",
        "isolation_test",
        "post_mortem",
        "evidence_refs",
    ):
        if key in exp:
            payload[key] = exp.get(key)
    return payload


def _is_snapshot_candidate(exp: dict[str, Any]) -> bool:
    if exp.get("status") != "completed":
        return False
    results = exp.get("results")
    findings = results.get("findings") if isinstance(results, dict) else None
    conclusion = exp.get("conclusion")
    has_findings = isinstance(findings, str) and bool(findings.strip())
    has_conclusion = (
        isinstance(conclusion, str)
        and bool(conclusion.strip())
        and conclusion.strip() != _RECOVERED_CONCLUSION_PLACEHOLDER
    )
    if has_findings or has_conclusion:
        return True

    has_metrics = (
        isinstance(results, dict)
        and isinstance(results.get("metrics"), dict)
        and bool(results.get("metrics"))
    )
    has_artifacts = (
        isinstance(results, dict)
        and isinstance(results.get("artifacts"), list)
        and bool(results.get("artifacts"))
    )
    return has_metrics and has_artifacts and not (
        isinstance(conclusion, str)
        and conclusion.strip() == _RECOVERED_CONCLUSION_PLACEHOLDER
    )


def _collect_output_artifacts(project_dir: Path, exp_id: str) -> list[str]:
    output_dir = project_dir / "outputs" / exp_id.lower()
    if not output_dir.is_dir():
        return []
    return sorted(
        path.relative_to(project_dir).as_posix()
        for path in output_dir.rglob("*")
        if path.is_file()
    )


def _latest_experiment_commit(project_dir: Path, exp_id: str) -> str | None:
    if not (project_dir / ".git").is_dir():
        return None
    try:
        result = subprocess.run(
            ["git", "log", "--format=%H", "--grep", exp_id, "-i", "-n", "1"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    commit = result.stdout.strip().splitlines()
    if not commit:
        return None
    return commit[0][:7]


def _safe_upload_name(filename: str) -> str:
    """Normalize incoming filenames to a basename-only safe value."""
    return Path(filename).name.strip().replace("\x00", "")


def _safe_upload_relative_parts(filename: str) -> list[str] | None:
    """Normalize a browser-provided upload path without allowing traversal."""
    normalized = filename.replace("\\", "/").replace("\x00", "")
    if len(normalized) >= 3 and normalized[1] == ":" and normalized[2] == "/":
        return None
    raw = Path(normalized)
    if raw.is_absolute():
        return None

    safe_parts: list[str] = []
    for part in raw.parts:
        clean = part.strip()
        if clean in {"", "."}:
            continue
        if clean == "..":
            return None
        safe_parts.append(clean)
    if not safe_parts:
        return None
    return safe_parts


def _next_available_path(base_dir: Path, filename: str) -> Path:
    """Return a non-colliding destination path inside *base_dir*."""
    candidate = base_dir / filename
    if not candidate.exists():
        return candidate

    stem = Path(filename).stem or "file"
    suffix = Path(filename).suffix
    idx = 1
    while True:
        alt = base_dir / f"{stem}_{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


def _resolve_upload_destination(
    upload_dir: Path,
    filename: str,
    *,
    preserve_relative_path: bool,
) -> Path | None:
    """Return a safe destination for a multipart upload part."""
    if not preserve_relative_path:
        safe_name = _safe_upload_name(filename)
        return _next_available_path(upload_dir, safe_name) if safe_name else None

    safe_parts = _safe_upload_relative_parts(filename)
    if not safe_parts:
        return None

    parent = upload_dir.joinpath(*safe_parts[:-1])
    root_resolved = upload_dir.resolve()
    try:
        parent_resolved = parent.resolve(strict=False)
        parent_resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return None

    return _next_available_path(parent, safe_parts[-1])


_PROJECT_FILE_LIST_SKIP_DIRS = frozenset({".mira", "__pycache__", ".git", "node_modules"})
_PROJECT_FILE_LIST_LIMIT = 5000
_BROWSE_LIST_LIMIT = 2000


def _collect_project_file_entries(
    project_dir: Path,
    limit: int = _PROJECT_FILE_LIST_LIMIT,
) -> tuple[list[dict[str, Any]], bool]:
    """Walk a project directory and return file rows for the UI explorer.

    Skipped directories are pruned rather than walked, symlinked directories are
    not followed, and files that resolve outside the project are left out because
    the artifacts endpoint would refuse to serve them. Returns the rows and
    whether *limit* cut the listing short.
    """
    root = project_dir.resolve()
    entries: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _PROJECT_FILE_LIST_SKIP_DIRS)
        current = Path(dirpath)
        for name in sorted(filenames):
            if name == ".DS_Store":
                continue
            path = current / name
            try:
                if path.is_symlink():
                    path.resolve().relative_to(root)
                stat = path.stat()
            except (OSError, ValueError):
                continue
            if len(entries) >= limit:
                return entries, True
            entries.append({
                "name": name,
                "path": path.relative_to(root).as_posix(),
                "size": stat.st_size,
                "mtime": int(stat.st_mtime),
                "is_dir": False,
            })
    return entries, False


def _list_directory(
    directory: Path,
    *,
    show_hidden: bool = False,
    limit: int = _BROWSE_LIST_LIMIT,
) -> tuple[list[dict[str, Any]], bool]:
    """One level of *directory* for the explorer: folders first, then files by name."""
    rows: list[dict[str, Any]] = []
    for child in directory.iterdir():
        name = child.name
        if name == ".DS_Store" or (name.startswith(".") and not show_hidden):
            continue
        try:
            stat = child.stat()
        except OSError:  # broken symlink or no permission
            continue
        is_dir = child.is_dir()
        rows.append({
            "name": name,
            "path": str(child),
            "is_dir": is_dir,
            "size": 0 if is_dir else stat.st_size,
            "mtime": int(stat.st_mtime),
        })
    rows.sort(key=lambda row: (not row["is_dir"], row["name"].lower()))
    return rows[:limit], len(rows) > limit


def _attachment_disposition(filename: str) -> str:
    """Content-Disposition for a download, keeping non-ASCII names intact (RFC 6266)."""
    fallback = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in filename)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def _next_available_dir(base_dir: Path, dirname: str) -> Path:
    """Return a non-colliding directory path inside *base_dir*."""
    candidate = base_dir / dirname
    if not candidate.exists():
        return candidate

    base_name = dirname or "archive"
    idx = 1
    while True:
        alt = base_dir / f"{base_name}_{idx}"
        if not alt.exists():
            return alt
        idx += 1


def _resolve_zip_member_path(extract_root: Path, member_name: str) -> Path | None:
    """Resolve one zip member path safely under *extract_root*."""
    normalized = member_name.replace("\\", "/")
    raw = Path(normalized)
    if raw.is_absolute():
        return None

    safe_parts: list[str] = []
    for part in raw.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            return None
        safe_parts.append(part)
    if not safe_parts:
        return None

    root_resolved = extract_root.resolve()
    candidate = (extract_root / Path(*safe_parts)).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate


_MAX_UPLOAD_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_UPLOAD_FILES = 1000
_MAX_REF_ZIP_ENTRIES = 5000
_MAX_REF_ZIP_EXTRACTED_BYTES = 512 * 1024 * 1024


def _extract_zip_into_references(
    archive_path: Path,
    references_dir: Path,
    project_dir: Path,
) -> list[dict[str, Any]]:
    """Extract a ZIP archive into references/<zip_stem>/ with traversal, entry, and byte-budget checks."""
    stem = Path(archive_path.name).stem.strip() or "archive"
    extract_root = _next_available_dir(references_dir, stem)
    extracted: list[dict[str, Any]] = []
    archive_rel = archive_path.relative_to(project_dir).as_posix()

    try:
        with zipfile.ZipFile(archive_path) as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_REF_ZIP_ENTRIES:
                raise ValueError(f"zip archive exceeds {_MAX_REF_ZIP_ENTRIES} entries")
            total_written = 0
            for member in infos:
                if (member.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError(f"zip archive contains symlink: {member.filename}")
                if member.is_dir():
                    continue
                target = _resolve_zip_member_path(extract_root, member.filename)
                if target is None:
                    raise ValueError(f"unsafe zip entry: {member.filename}")
                target.parent.mkdir(parents=True, exist_ok=True)
                file_written = 0
                with zf.open(member, "r") as src, target.open("wb") as dst:
                    while chunk := src.read(65536):
                        total_written += len(chunk)
                        if total_written > _MAX_REF_ZIP_EXTRACTED_BYTES:
                            raise ValueError(
                                f"zip archive exceeds extracted size limit ({_MAX_REF_ZIP_EXTRACTED_BYTES} bytes)"
                            )
                        dst.write(chunk)
                        file_written += len(chunk)
                extracted.append({
                    "archive": archive_rel,
                    "path": target.relative_to(project_dir).as_posix(),
                    "size": file_written,
                })
    except zipfile.BadZipFile as exc:
        shutil.rmtree(extract_root, ignore_errors=True)
        raise ValueError("invalid zip archive") from exc
    except BaseException:
        shutil.rmtree(extract_root, ignore_errors=True)
        raise

    return extracted


def _merge_recovered_results(existing: Any, recovered_metrics: Any, artifacts: list[str]) -> dict[str, Any]:
    results = dict(existing) if isinstance(existing, dict) else {}

    if recovered_metrics is not None and "metrics" not in results:
        if isinstance(recovered_metrics, dict) and any(
            key in recovered_metrics for key in ("metrics", "findings", "artifacts")
        ):
            for key, value in recovered_metrics.items():
                results.setdefault(key, value)
        else:
            results["metrics"] = recovered_metrics

    existing_artifacts = results.get("artifacts")
    artifact_list = list(existing_artifacts) if isinstance(existing_artifacts, list) else []
    merged_artifacts = sorted({*artifact_list, *artifacts})
    if merged_artifacts:
        results["artifacts"] = merged_artifacts

    if not results.get("findings") and recovered_metrics is not None:
        results["findings"] = "Recovered experiment output from existing workspace artifacts."

    return results


_WS_CLOSE_TIMEOUT_S = 2.0
_HTTP_SHUTDOWN_TIMEOUT_S = 3.0


class UiChannel(BaseChannel):
    """WebSocket + REST channel for frontend clients (desktop/browser UI)."""

    name = "ui"

    def __init__(
        self,
        config: UiChannelConfig,
        bus: MessageBus,
        workspace: Path | None = None,
        bind_host: str | None = None,
        bind_port: int | None = None,
        restrict_to_workspace: bool = True,
        on_runtime_config_updated: Callable[[Config, Path], Awaitable[None]] | None = None,
        auth_token: str | None = None,
        mesh_runtime: Any = None,
    ):
        super().__init__(config, bus)
        self.config: UiChannelConfig = config
        self.workspace: Path | None = workspace
        legacy_host = getattr(config, "host", None)
        legacy_port = getattr(config, "port", None)
        self.bind_host: str = (
            bind_host
            or (legacy_host if isinstance(legacy_host, str) and legacy_host.strip() else "127.0.0.1")
        )
        self.bind_port: int = (
            bind_port if bind_port is not None else (legacy_port if isinstance(legacy_port, int) else 18790)
        )
        self.restrict_to_workspace: bool = restrict_to_workspace
        self._runtime_update_lock = asyncio.Lock()
        self._on_runtime_config_updated = on_runtime_config_updated
        if on_runtime_config_updated is not None:
            from mira_engine.security import sandbox_settings

            # /sandbox changes settings from a turn; they apply like the Settings page's.
            sandbox_settings.set_applier(lambda config: on_runtime_config_updated(config, self.projects_root))
        # Resolved lazily when the app is built so constructing a channel never touches MIRA_HOME.
        self._configured_auth_token = auth_token
        self._auth_token: str | None = None
        storage_mode = getattr(config, "project_storage", "user_selectable")
        managed_root = getattr(config, "managed_project_root", None)
        from mira_engine.config.loader import get_home_dir

        default_root = (
            Path(managed_root)
            if storage_mode == "managed" and isinstance(managed_root, str) and managed_root.strip()
            else workspace or get_home_dir() / "workspace"
        )
        self.projects_root: Path = default_root.expanduser().resolve()
        self.project_registry = ProjectRegistry(
            self.projects_root,
            workspace_path=_resolve_project_workspace_path(),
            legacy_index_path=_resolve_project_dir_index_path(),
        )
        self._project_workspace_path: Path = self.project_registry.workspace_path
        self._project_dir_index_path: Path = self.project_registry.legacy_index_path
        self.organization_store = OrganizationStore(_resolve_organization_path())
        # Compatibility attributes used by existing tests and helper methods.
        # The registry owns the underlying mutable objects.
        self._project_dirs: dict[str, Path] = self.project_registry.project_dirs
        self._known_project_roots: set[Path] = self.project_registry.known_project_roots
        self._boot_ts: float = time.monotonic()
        # Snapshot the engine identity at boot so the desktop UI can detect
        # an in-place binary swap (DMG re-install) even before our process
        # exits. ``_current_engine_identity`` reads the on-disk manifest,
        # which the new bundle overwrites in place — re-reading it on every
        # ``/version`` would make the old, still-running engine appear to
        # match the new bundled identity and skip the reinstall flow.
        self._engine_identity: dict[str, Any] = _current_engine_identity()
        self._clients: dict[str, web.WebSocketResponse] = {}
        # Every open WebSocket, bound to a session or not, so shutdown can close them all.
        self._sockets: set[web.WebSocketResponse] = set()
        # Sockets whose client understands turn_started/turn_finished; older
        # clients would render them as empty messages.
        self._interaction_sockets: set[web.WebSocketResponse] = set()
        self._turn_event_sockets: set[web.WebSocketResponse] = set()
        self._client_project_dirs: dict[str, Path | None] = {}
        # Accumulates streamed assistant text chunks per (session, stream_id)
        # so multi-speaker group chats (supervisor / critic / student) never
        # collide while persisting each completed turn on stream end.
        self._stream_buffers: dict[tuple[str, str], list[str]] = {}
        # Bounded cache of SessionManager instances per root to avoid repeated
        # directory creation overhead on every UI event append.
        self._session_managers: OrderedDict[Path, SessionManager] = OrderedDict()
        # Turns the agent has started and not yet finished, per session and
        # workflow run, so a reconnecting client can drop a stale "thinking".
        self._active_turns: dict[str, dict[str, dict[str, Any]]] = {}
        self._app: web.Application | None = None
        self._workflow_api = WorkflowHttpApi(self.project_registry)
        self._knowledge = KnowledgeService(config=_knowledge_config, proxy=_web_proxy)
        self._knowledge_api = KnowledgeHttpApi(
            self._knowledge,
            audit=lambda action, details: self._audit(source="ui", action=action, details=details),
        )
        self._mcp_api = McpHttpApi(
            apply_cors=self._apply_cors_headers,
            on_config_updated=self._apply_mcp_config,
            audit=lambda action, details: self._audit(source="ui", action=action, details=details),
            resolve_attachment=self._resolve_mcp_attachment,
        )
        self._account_api = AccountHttpApi(
            apply_runtime=self._apply_account_runtime,
            audit=lambda action, details: self._audit(source="ui", action=action, details=details),
        )
        self._speech_api = SpeechHttpApi(self._resolve_project_dir)
        self._mesh_api = MeshHttpApi(mesh_runtime)
        self._workflow_executor_id = uuid4().hex
        # Auto-mode experiment forms answer themselves with the recommended choice.
        self._auto_decider = AutoDecider(
            self._workflow_api._service,
            self._start_auto_decided_turn,
            is_busy=self._run_turn_active,
        )
        self._workflow_api.add_event_observer(self._auto_decider.observe)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | web.SockSite | None = None
        self._migrate_global_to_project()

    @staticmethod
    def _preview(value: Any, *, limit: int = 300) -> str:
        """Render a compact, log-friendly preview for arbitrary values."""
        if isinstance(value, str):
            text = value
        else:
            try:
                text = json.dumps(value, ensure_ascii=False)
            except TypeError:
                text = str(value)
        if len(text) <= limit:
            return text
        return text[:limit] + "...(truncated)"

    @staticmethod
    def _sanitize_details(details: dict[str, Any] | None) -> dict[str, Any]:
        """Keep audit details JSON-serializable and compact."""
        if not details:
            return {}
        safe: dict[str, Any] = {}
        for key, value in details.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                safe[key] = value if not isinstance(value, str) else UiChannel._preview(value, limit=500)
            else:
                safe[key] = UiChannel._preview(value, limit=500)
        return safe

    @staticmethod
    def _append_jsonl(path: Path, entry: dict[str, Any]) -> None:
        """Append one JSON line to path, creating parent dirs as needed."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _remember_projects_root(self, root: Path) -> Path:
        self._sync_project_registry()
        remembered = self.project_registry.remember_projects_root(root)
        self._known_project_roots = self.project_registry.known_project_roots
        return remembered

    def _sync_project_registry(self) -> None:
        """Keep legacy mutable UI attributes aligned with the shared registry."""

        root = self.projects_root.expanduser().resolve()
        if self.project_registry.projects_root != root:
            self.project_registry.projects_root = root
        if self._known_project_roots is not self.project_registry.known_project_roots:
            self.project_registry._known_project_roots = {
                Path(p).expanduser().resolve() for p in self._known_project_roots
            }
            self._known_project_roots = self.project_registry.known_project_roots
        if self._project_dirs is not self.project_registry.project_dirs:
            self.project_registry._project_dirs = dict(self._project_dirs)
            self._project_dirs = self.project_registry.project_dirs

    def _load_project_dir_index(self) -> None:
        return None

    def _save_project_dir_index(self) -> None:
        self.project_registry.save()
        self.project_registry.save_legacy_index()

    def _register_project_dir(
        self,
        session_id: str,
        project_dir: Path,
        *,
        persist: bool = True,
    ) -> Path:
        return self.project_registry.register_project_dir(
            session_id,
            project_dir,
            persist=persist,
        ).project_dir

    def _drop_project_dir_registration(
        self, session_id: str, *, persist: bool = True, hide: bool = False
    ) -> None:
        self.project_registry.drop_project_dir_registration(
            session_id,
            persist=persist,
            hide=hide,
        )

    def _resolve_project_dir(
        self,
        session_id: str,
        *,
        create: bool = False,
    ) -> Path | None:
        session_key = session_id.strip()
        if not session_key:
            return None
        self._sync_project_registry()
        try:
            return self.project_registry.resolve(
                session_key,
                create=create,
            ).project_dir
        except (FileNotFoundError, ValueError):
            return None

    @staticmethod
    def _chat_is_private(chat_id: str) -> bool:
        return is_marked(session_key=f"ui:{chat_id}")

    def _chat_folder(self, chat_id: str) -> Path:
        """Use the same folder before and after an existing chat becomes private."""
        if self._chat_is_private(chat_id):
            normal = chat_workdir(self.projects_root, chat_id)
            return ensure_private_chat_workdir(chat_id, existing_dir=normal if normal.is_dir() else None)
        return chat_workdir(self.projects_root, chat_id)

    def _ensure_chat_dir(self, chat_id: str, *, private: bool = False) -> Path | None:
        """Create the Quick Chat working directory; ``None`` if the id or disk refuses."""
        try:
            if private or self._chat_is_private(chat_id):
                normal = chat_workdir(self.projects_root, chat_id)
                return ensure_private_chat_workdir(chat_id, existing_dir=normal if normal.is_dir() else None)
            return ensure_chat_workdir(self.projects_root, chat_id)
        except PrivateFolderBusyError:
            raise
        except (OSError, ValueError) as exc:
            logger.warning("No working directory for chat {}: {}", chat_id, exc)
            return None

    def _browse_roots(self) -> list[Path]:
        """Folders the explorer may show: the user's home, plus the workspace if it is elsewhere."""
        roots = [Path.home().resolve()]
        workspace = self.projects_root.expanduser().resolve()
        if not any(workspace == root or root in workspace.parents for root in roots):
            roots.append(workspace)
        return roots

    def _resolve_browse_path(self, raw_path: str) -> tuple[Path | None, web.Response | None]:
        if not raw_path.strip():
            return None, web.json_response({"error": "path required"}, status=400)
        candidate = Path(raw_path.strip()).expanduser()
        if not candidate.is_absolute():
            return None, web.json_response({"error": "path must be absolute"}, status=400)
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            return None, web.json_response({"error": "invalid path"}, status=400)
        if any(resolved == root or root in resolved.parents for root in self._browse_roots()):
            return resolved, None
        return None, web.json_response({"error": "path is outside the browsable folders"}, status=403)

    def _project_dir_from_metadata(
        self,
        session_id: str | None,
        metadata: dict[str, Any],
    ) -> Path | None:
        if not session_id:
            return None
        raw_project_dir = metadata.get("project_dir")
        if not isinstance(raw_project_dir, str) or not raw_project_dir.strip():
            return None
        try:
            project_dir = Path(raw_project_dir).expanduser().resolve()
        except OSError:
            return None
        if not project_dir.is_dir():
            return None
        try:
            return self._register_project_dir(session_id, project_dir)
        except ValueError:
            return project_dir

    def _audit(
        self,
        *,
        source: str,
        action: str,
        session_id: str | None = None,
        project_dir: Path | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Write action audit logs to global and per-project log streams."""
        entry: dict[str, Any] = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "source": source,
            "action": action,
            "session_id": session_id,
            "details": self._sanitize_details(details),
        }
        resolved_project_dir = project_dir
        if resolved_project_dir is None and session_id:
            resolved_project_dir = self._resolve_project_dir(session_id)
        if project_dir is not None:
            entry["project_dir"] = str(project_dir)
        elif resolved_project_dir is not None:
            entry["project_dir"] = str(resolved_project_dir)

        try:
            global_log = self.projects_root / "logs" / _GLOBAL_AUDIT_FILENAME
            self._append_jsonl(global_log, entry)
        except OSError as exc:
            logger.warning("Failed to append global audit log: {}", exc)

        target = resolved_project_dir
        if target and target.is_dir():
            try:
                self._append_jsonl(target / _PROJECT_AUDIT_REL_PATH, entry)
            except OSError as exc:
                logger.warning("Failed to append project audit log for {}: {}", session_id, exc)

    # ── migration ──────────────────────────────────────────────────

    def _migrate_global_to_project(self) -> None:
        """One-time migration: move global sessions into per-project dirs.

        Scans workspace_root/sessions/ for files named web_PRJ-XXXX.jsonl and
        moves them into PRJ-XXXX/sessions/. Global memory is not a project's:
        it lives in MIRA_HOME/mind.
        """
        root = self.projects_root
        global_sessions = root / "sessions"

        if global_sessions.is_dir():
            for f in list(global_sessions.iterdir()):
                if not f.name.endswith(".jsonl"):
                    continue
                stem = f.stem  # e.g. "web_PRJ-0001"
                project_id = stem.replace("web_", "", 1)  # "PRJ-0001"
                proj_dir = root / project_id
                if not proj_dir.is_dir():
                    continue
                dest_dir = proj_dir / "sessions"
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / f.name
                if not dest.exists():
                    try:
                        shutil.move(str(f), str(dest))
                        logger.info("Migrated session {} → {}", f.name, dest)
                    except OSError as e:
                        logger.warning("Failed to migrate session {}: {}", f.name, e)
            if not any(global_sessions.iterdir()):
                try:
                    global_sessions.rmdir()
                except OSError:
                    pass

    # ── lifecycle ────────────────────────────────────────────────────

    def _free_port_from_stale_engine(self) -> None:
        """Before binding, stop a leftover engine for this MIRA_HOME that still holds our port.

        Raises :class:`~mira_engine.cli.port_guard.PortInUseError` when anything
        else holds it; such a process is never signalled.
        """
        from mira_engine.cli.port_guard import free_port_from_stale_engine

        free_port_from_stale_engine(self.bind_host, self.bind_port)

    def _build_app(self) -> web.Application:
        from mira_engine.observability import request_middleware

        if self._auth_token is None:
            self._auth_token = resolve_gateway_token(self._configured_auth_token)
        # CORS outermost so 401/403 stay readable by browser clients; auth innermost so
        # rejected requests are still logged (by route template, never by query string).
        self._app = web.Application(
            middlewares=[self._cors_middleware, request_middleware(), self._auth_middleware],
        )
        self._app.router.add_get("/ws", self._ws_handler)
        self._app.router.add_get("/health", self._handle_health)
        self._app.router.add_get("/version", self._handle_version)
        self._app.router.add_get("/api/health", self._handle_health)
        self._app.router.add_get("/api/version", self._handle_version)
        self._app.router.add_get("/api/status", self._handle_status)
        self._app.router.add_get("/api/sessions", self._handle_sessions)
        self._app.router.add_get("/api/sessions/{session_id}/history", self._handle_history)
        self._app.router.add_get("/api/sessions/{session_id}/attachments/{id}", self._handle_attachment)
        self._app.router.add_get("/api/sessions/{session_id}/skills", self._handle_skill_history)
        self._app.router.add_get("/api/sessions/{session_id}/usage", self._handle_token_usage)
        self._app.router.add_get("/api/sessions/{session_id}/send-log", self._handle_send_log)
        self._app.router.add_get("/api/sessions/{session_id}/send-log/{record_id}", self._handle_send_log_record)
        self._app.router.add_get("/api/send-log/export", self._handle_send_log_export)
        self._app.router.add_get("/api/vault", self._handle_get_vault)
        self._app.router.add_put("/api/vault", self._handle_put_vault)
        self._app.router.add_get("/api/sandbox/allowlist", self._handle_get_sandbox_allowlist)
        self._app.router.add_put("/api/sandbox/allowlist", self._handle_put_sandbox_allowlist)
        self._app.router.add_get("/api/private-memory", self._handle_private_memory)
        self._app.router.add_post("/api/private-memory/promote", self._handle_promote_private_memory)
        self._app.router.add_get("/api/sessions/{session_id}/turns", self._handle_active_turns)
        self._app.router.add_get("/api/sessions/{session_id}/command-output", self._handle_command_output)
        self._app.router.add_get(
            "/api/sessions/{session_id}/context-preview",
            self._handle_chat_context_preview,
        )
        self._app.router.add_post(
            "/api/sessions/{session_id}/context-preview",
            self._handle_chat_context_preview,
        )
        self._app.router.add_get("/api/plan", self._handle_plan)
        self._app.router.add_get("/api/plan/contract", self._handle_plan_contract)
        self._app.router.add_get("/api/plan/lint", self._handle_plan_lint)
        self._app.router.add_get("/api/config", self._handle_get_config)
        self._app.router.add_post("/api/config", self._handle_config)
        self._app.router.add_get("/api/providers/{name}/models", self._handle_provider_models)
        self._app.router.add_post("/api/providers/{name}/test", self._handle_provider_test)
        self._app.router.add_post("/api/chat/quick-ask", self._handle_quick_ask)
        self._app.router.add_get("/api/profiles", self._handle_list_profiles)
        self._app.router.add_post("/api/profiles", self._handle_create_profile)
        self._app.router.add_put("/api/profiles/{slug}", self._handle_update_profile)
        self._app.router.add_delete("/api/profiles/{slug}", self._handle_delete_profile)
        self._app.router.add_put("/api/team/layer", self._handle_team_layer)
        self._app.router.add_get("/api/subscription/usage", self._handle_subscription_usage)
        self._app.router.add_get("/api/feedback/config", self._handle_feedback_config)
        self._app.router.add_post("/api/feedback", self._handle_feedback)
        self._app.router.add_get("/api/projects", self._handle_list_projects)
        self._app.router.add_post("/api/projects", self._handle_create_project)
        self._app.router.add_get("/api/organization", self._handle_organization)
        self._app.router.add_post("/api/organization/folders", self._handle_create_folder)
        self._app.router.add_patch("/api/organization/folders/{folder_id}", self._handle_rename_folder)
        self._app.router.add_delete("/api/organization/folders/{folder_id}", self._handle_delete_folder)
        self._app.router.add_patch(
            "/api/organization/items/{kind}/{item_id}/folder",
            self._handle_assign_folder,
        )
        self._app.router.add_post("/api/organization/chats/import", self._handle_import_chats)
        self._app.router.add_patch("/api/organization/chats/{chat_id}", self._handle_update_chat)
        self._app.router.add_delete("/api/organization/chats/{chat_id}", self._handle_delete_chat)
        self._app.router.add_post("/api/data-path/validate", self._handle_validate_data_path)
        self._app.router.add_patch("/api/projects/{session_id}/meta", self._handle_project_meta)
        self._app.router.add_post("/api/projects/{session_id}/remove", self._handle_remove_project)
        self._app.router.add_delete("/api/projects", self._handle_delete_project)
        self._app.router.add_get("/api/projects/{session_id}/files", self._handle_list_project_files)
        self._app.router.add_post("/api/projects/{session_id}/files", self._handle_upload_project_files)
        self._app.router.add_post(
            "/api/projects/{session_id}/context/from-chat",
            self._handle_attach_chat_context,
        )
        self._app.router.add_get("/api/projects/{session_id}/artifacts", self._handle_project_artifact)
        self._app.router.add_get("/api/chats/{chat_id}/workdir", self._handle_chat_workdir)
        self._app.router.add_get("/api/fs/list", self._handle_fs_list)
        self._app.router.add_get("/api/fs/file", self._handle_fs_file)
        self._app.router.add_post("/api/fs/upload", self._handle_fs_upload)
        self._app.router.add_get("/api/projects/{session_id}/skill-plugins", self._handle_skill_plugins_list)
        self._app.router.add_post("/api/projects/{session_id}/skill-plugins/install", self._handle_skill_plugins_install)
        self._app.router.add_post("/api/projects/{session_id}/skill-plugins/state", self._handle_skill_plugins_state)
        self._app.router.add_delete("/api/projects/{session_id}/skill-plugins/{plugin_id}", self._handle_skill_plugins_uninstall)
        self._workflow_api.add_routes(self._app)
        self._mcp_api.add_routes(self._app)
        ProviderOAuthApi().add_routes(self._app)
        self._account_api.add_routes(self._app)
        self._speech_api.add_routes(self._app)
        self._app.router.add_post("/api/interactions/{interaction_id}/answer", self._handle_interaction_answer)
        self._mesh_api.add_routes(self._app)
        if _knowledge_config().enabled:
            self._knowledge_api.add_routes(self._app)
            self._app.router.add_get("/api/projects/{session_id}/knowledge", self._handle_project_knowledge)
            self._app.router.add_put("/api/projects/{session_id}/knowledge", self._handle_project_knowledge)
        return self._app

    async def _send_outbound_confirm(self, turn: TurnScope, frame: dict[str, Any]) -> bool:
        """Show an outbound confirmation in the session's window; False if none is open."""
        ws = self._clients.get(turn.chat_id) if turn.channel == self.name else None
        if ws is None or ws.closed:
            return False
        # Sent directly, not through send(): it is not part of the chat history.
        await ws.send_json({"type": "outbound_confirm_request", "session_id": turn.chat_id, "content": "", **frame})
        return True

    async def start(self) -> None:
        outbound_broker.set_sender(self._send_outbound_confirm)
        from mira_engine.cli import desktop_session
        listener = desktop_session.take_listener()
        if listener is None:
            self._free_port_from_stale_engine()
        self._build_app()
        if _knowledge_config().enabled:
            self._knowledge.start()  # resume sources interrupted by the last shutdown

        # The access log would record request lines, including ?access_token=.
        # A short shutdown_timeout keeps in-flight requests from stalling engine shutdown.
        self._runner = web.AppRunner(self._app, access_log=None, shutdown_timeout=_HTTP_SHUTDOWN_TIMEOUT_S)
        await self._runner.setup()
        self._site = web.SockSite(self._runner, listener) if listener else web.TCPSite(
            self._runner, self.bind_host, self.bind_port,
            reuse_address=True,
        )
        await self._site.start()
        self._running = True
        desktop_session.report("listening", port=self.bind_port)
        self._auto_decider.rearm(ref.project_id for ref in self.project_registry.list_projects())
        logger.info(
            "UI channel listening on {}:{} (WebSocket + HTTP)",
            self.bind_host,
            self.bind_port,
        )
        warn_if_exposed(self.bind_host, self._allowed_origins())

        # Keep the channel alive until stopped
        try:
            while self._running:
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    async def stop(self) -> None:
        self._running = False
        if outbound_broker.sender_is(self._send_outbound_confirm):
            outbound_broker.set_sender(None)
            outbound_broker.cancel_all()

        # Stop accepting connections first, then tell clients the engine is going away.
        if self._site:
            await self._site.stop()
            self._site = None
        sockets = {*self._sockets, *self._clients.values()}
        self._clients.clear()
        self._client_project_dirs.clear()
        await self._close_sockets(sockets, code=WSCloseCode.GOING_AWAY, message=b"engine shutting down")
        self._auto_decider.close()
        await self._workflow_api.close()
        await self._knowledge.close()

        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._app = None
        logger.info("UI channel stopped")

    def _run_turn_active(self, project_id: str, run_id: str) -> bool:
        return any(
            turn.get("workflow_run_id") == run_id
            for turn in self._active_turns.get(project_id, {}).values()
        )

    async def _start_auto_decided_turn(
        self, project_id: str, run_id: str, decision: dict[str, Any]
    ) -> None:
        """Continue a Run whose form the engine answered with the recommended choice.

        Same path as a desktop message, so the turn streams to an open window and
        lands in the Run's history when none is open.
        """
        project_dir = self._resolve_project_dir(project_id)
        if project_dir is None:
            return
        meta = self._ensure_project_meta(project_dir)
        agent_profile = _normalize_agent_profile(meta.get("agent_profile"))
        service = self._workflow_api._service(project_id)
        receipt = service.claim_run(
            run_id,
            lease_owner=f"ui:{self._workflow_executor_id}:ui_user",
            agent_profile=agent_profile,
        )
        if receipt and receipt.event and receipt.event.event_type == "run.recovery_required":
            return
        run = service.repository.load_run(run_id)
        session_key = f"ui:{project_id}:run:{run_id}"
        content = (
            f"No answer within {AUTO_DECIDE_SECONDS}s, so the recommended option "
            f"\"{decision['label']}\" was selected for \"{decision['title']}\". Continue execution."
        )
        # The desktop renders the localized notice from ``_auto_decided``; content is for the model.
        notice_meta = {
            "_user": True,
            "_auto_decided": {
                "label": decision["label"],
                "title": decision["title"],
                "selection": decision["selection"],
                "seconds": AUTO_DECIDE_SECONDS,
            },
        }
        self._get_session_manager(project_dir).append_ui_event(
            key=session_key,
            role="user",
            content=content,
            msg_type="response",
            metadata=notice_meta,
        )
        ws = self._clients.get(project_id)
        if ws is not None and not ws.closed:
            try:
                await ws.send_json({
                    "type": "response",
                    "session_id": project_id,
                    "content": content,
                    "metadata": {**notice_meta, "project_id": project_id, "workflow_run_id": run_id},
                })
            except Exception as exc:  # noqa: BLE001 - the notice is in the history either way
                logger.debug("Auto-decide notice delivery deferred to history: {}", exc)
        metadata: dict[str, Any] = {
            "source": "ui",
            "loop_mode": "project",
            "run_mode": "manual",
            "agent_profile": agent_profile,
            "contract_version": _normalize_contract_version(meta.get("contract_version")),
            "_allow_result_write": False,
            "turn_id": uuid4().hex,
            "selected_skill_ids": [],
            "_wants_stream": True,
            "project_id": project_id,
            "project_dir": str(project_dir),
            "workflow_run_id": run_id,
            "workflow_module_type": run.module_type,
            "_ui_system_instructions": _workflow_run_instructions(run, run_id),
            "_workflow_chat_instructions": (
                "Auto mode: the user did not answer the form in time, so the recommended "
                "choice was selected on their behalf. Treat it as their answer and continue."
            ),
            # Started by a timer because nobody answered: nobody can confirm either.
            "_unattended": True,
        }
        policy = _normalize_automation_policy(meta.get("automation_policy"))
        if policy:
            metadata["automation_policy"] = policy
        await self._handle_message(
            sender_id="ui_user",
            chat_id=project_id,
            content=content,
            media=[],
            metadata=metadata,
            session_key=session_key,
        )

    async def _close_active_clients(self) -> None:
        clients = set(self._clients.values())
        self._clients.clear()
        self._client_project_dirs.clear()
        await self._close_sockets(clients)

    @staticmethod
    async def _close_sockets(
        sockets: set[web.WebSocketResponse], *, code: int = WSCloseCode.OK, message: bytes = b"",
    ) -> None:
        if not sockets:
            return
        # Close in parallel and bounded: an unresponsive client must not hold up the rest.
        closing = asyncio.gather(
            *(ws.close(code=code, message=message) for ws in sockets), return_exceptions=True,
        )
        try:
            await asyncio.wait_for(closing, _WS_CLOSE_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning("Some WebSocket clients did not acknowledge close within {}s", _WS_CLOSE_TIMEOUT_S)

    def _stream_history_dir(
        self, chat_id: str, metadata: dict[str, Any]
    ) -> Path | None:
        """Resolve the session-log directory for a streamed turn (project dir
        when available, else the workspace-level log for Quick Chat)."""
        project_dir = self._project_dir_from_metadata(chat_id, metadata)
        if project_dir is None:
            project_dir = self._resolve_project_dir(chat_id)
        if project_dir is not None and project_dir.is_dir():
            return project_dir
        if self.workspace is not None:
            return self.workspace
        return None

    @staticmethod
    def _ui_history_key(chat_id: str, metadata: dict[str, Any]) -> str:
        run_id = metadata.get("workflow_run_id")
        if isinstance(run_id, str) and run_id:
            return f"ui:{chat_id}:run:{run_id}"
        return f"ui:{chat_id}"

    # Inbound metadata is echoed on every outbound frame. These keys are
    # engine-internal prompt material (the UI instructions blob alone is
    # ~18 KB) and must not ride along on each token or into the session log.
    _WIRE_METADATA_DROP: frozenset[str] = frozenset({"_ui_system_instructions", "_unattended"})

    @classmethod
    def _wire_metadata(cls, metadata: dict[str, Any]) -> dict[str, Any]:
        if not any(key in metadata for key in cls._WIRE_METADATA_DROP):
            return metadata
        return {k: v for k, v in metadata.items() if k not in cls._WIRE_METADATA_DROP}

    async def send(self, msg: OutboundMessage) -> None:
        metadata = msg.metadata or {}
        if metadata.get("_user_interaction"):
            # A blocking question/form from an agent tool. This is a control
            # frame; the answer comes back over POST /api/interactions/{id}/answer.
            ws = self._clients.get(msg.chat_id) if msg.chat_id else None
            frame = metadata["_user_interaction"]
            if ws in self._interaction_sockets and not ws.closed:
                try:
                    await ws.send_json({"type": "user_interaction", "session_id": msg.chat_id,
                                        "content": "", "metadata": {"user_interaction": frame}})
                    return
                except ConnectionError:
                    pass
            INTERACTIONS.unavailable(frame["interaction_id"])
            return
        if "_vault_matches" in metadata:
            # Only the currently bound local window gets these names. Do not add
            # them to session history, workflow activity, audit details or model input.
            ws = self._clients.get(msg.chat_id)
            project = Path(metadata["project_dir"]) if metadata.get("project_dir") else None
            if ws is None or ws.closed or project != self._client_project_dirs.get(msg.chat_id):
                return
            peer = ws.get_extra_info("peername")
            if not isinstance(peer, tuple) or not peer:
                return
            try:
                if not ipaddress.ip_address(peer[0]).is_loopback:
                    return
            except ValueError:
                return
            matches = metadata["_vault_matches"]
            lines = [f"{ref}  {json.dumps(path, ensure_ascii=False)}" for ref, path in matches.items()]
            try:
                await ws.send_json({"type": "progress", "session_id": msg.chat_id,
                                    "content": f"Vault · {len(lines)} filename matches\n" + "\n".join(lines)})
            except ConnectionError:
                pass  # Private filenames are never queued for replay.
            return
        if metadata.get("_turn_event"):
            await self._send_turn_event(msg)
            return
        if metadata.get("_usage_only"):
            # Do not append a chat message, toggle streaming, or refresh workflow state.
            ws = self._clients.get(msg.chat_id)
            if ws is not None and not ws.closed:
                try:
                    await ws.send_json({"type": "token_usage", "session_id": msg.chat_id,
                                        "content": "", "metadata": {"token_usage": metadata.get("token_usage")}})
                except Exception:
                    logger.debug("Token usage delivery deferred to snapshot")
            return

        workflow_run_id = metadata.get("workflow_run_id")
        workflow_project_id = metadata.get("project_id")
        if (
            isinstance(workflow_run_id, str)
            and isinstance(workflow_project_id, str)
            and not metadata.get("_audit_only")
            and not metadata.get("_activity_phase")
        ):
            if (
                metadata.get("_activity_ping")
                or metadata.get("_tool_hint")
                or metadata.get("_progress")
            ):
                await self._workflow_api.broadcast_activity(
                    workflow_project_id,
                    workflow_run_id,
                    msg.content,
                )
            elif metadata.get("_stream_end") or not metadata.get("_stream_delta"):
                await self._workflow_api.broadcast_activity(
                    workflow_project_id,
                    workflow_run_id,
                    "",
                )
        if metadata.get("_audit_only"):
            action = metadata.get("_audit_event")
            details = metadata.get("_audit_details")
            if action == "skill_loaded" and isinstance(details, dict):
                details = {
                    **details,
                    "turn_id": metadata.get("turn_id"),
                    "workflow_run_id": metadata.get("workflow_run_id") or details.get("run_id"),
                    "module_type": metadata.get("workflow_module_type") or details.get("module_type"),
                }
            if isinstance(action, str) and action:
                project_dir = self._project_dir_from_metadata(msg.chat_id, metadata)
                self._audit(
                    source="agent",
                    action=action,
                    session_id=msg.chat_id,
                    project_dir=project_dir,
                    details=details if isinstance(details, dict) else {},
                )
            if action == "skill_loaded" and (event := self._skill_history_event(details)):
                ws = self._clients.get(msg.chat_id)
                if ws is not None and not ws.closed:
                    try:
                        await ws.send_json({
                            "type": "skill_loaded", "session_id": msg.chat_id, "content": "",
                            "metadata": {"skill_event": event},
                        })
                    except Exception as exc:
                        logger.debug("Skill event delivery deferred to history: {}", exc)
            return

        metadata = self._wire_metadata(msg.metadata or {})

        stream_id = str(metadata.get("stream_id") or "main")
        stream_owner = self._ui_history_key(msg.chat_id, metadata) if workflow_run_id else msg.chat_id
        stream_key = (stream_owner, stream_id) if msg.chat_id else None

        # A provider retry or model fallback restarted generation: withdraw the
        # partial reply (both the client's live bubble and our pending buffer).
        if metadata.get("_stream_reset"):
            if stream_key is not None:
                self._stream_buffers.pop(stream_key, None)
                ws = self._clients.get(msg.chat_id)
                if ws is not None and not ws.closed:
                    try:
                        await ws.send_json({
                            "type": "stream_reset",
                            "session_id": msg.chat_id,
                            "content": "",
                            "metadata": metadata,
                        })
                    except Exception as e:  # noqa: BLE001
                        logger.warning("Failed to send stream reset to {}: {}", msg.chat_id, e)
            return

        # Streaming token deltas: forward to the client live and accumulate so
        # the completed turn can be persisted on stream end. Deltas/end markers
        # are never written to the history log individually.
        if metadata.get("_stream_delta"):
            if stream_key is not None and msg.content:
                self._stream_buffers.setdefault(stream_key, []).append(msg.content)
                ws = self._clients.get(msg.chat_id)
                if ws is not None and not ws.closed:
                    try:
                        await ws.send_json({
                            "type": "stream_delta",
                            "session_id": msg.chat_id,
                            "content": msg.content,
                            "metadata": metadata,
                        })
                    except Exception as e:  # noqa: BLE001
                        logger.warning("Failed to stream delta to {}: {}", msg.chat_id, e)
            return

        if metadata.get("_stream_end"):
            chunks = self._stream_buffers.pop(stream_key, None) if stream_key is not None else None
            joined = "".join(chunks) if chunks else ""
            if joined and msg.chat_id:
                history_dir = self._stream_history_dir(msg.chat_id, metadata)
                if history_dir is not None:
                    self._get_session_manager(history_dir).append_ui_event(
                        key=self._ui_history_key(msg.chat_id, metadata),
                        role="assistant",
                        content=joined,
                        msg_type="response",
                        metadata={k: v for k, v in metadata.items() if not k.startswith("_stream")},
                    )
            ws = self._clients.get(msg.chat_id)
            if ws is not None and not ws.closed:
                try:
                    await ws.send_json({
                        "type": "stream_end",
                        "session_id": msg.chat_id,
                        "content": "",
                        "metadata": metadata,
                    })
                except Exception as e:  # noqa: BLE001
                    logger.warning("Failed to send stream end to {}: {}", msg.chat_id, e)
            return

        project_dir = (
            self._project_dir_from_metadata(msg.chat_id, metadata)
            if msg.chat_id
            else None
        )
        if project_dir is None:
            project_dir = self._resolve_project_dir(msg.chat_id) if msg.chat_id else None
        is_progress = metadata.get("_progress", False)
        is_activity_ping = bool(metadata.get("_activity_ping", False))
        is_error = bool(metadata.get("_error", False))
        is_stop_ack = bool(metadata.get("_stop_ack", False))
        is_skill_fallback = bool(metadata.get("_skill_fallback_required", False))
        msg_type = (
            "stop_ack" if is_stop_ack
            else "skill_fallback_required" if is_skill_fallback
            else "error" if is_error
            else "progress" if is_progress
            else "response"
        )
        if is_stop_ack and msg.chat_id:
            for key in [
                k for k in self._stream_buffers
                if k == stream_owner or (isinstance(k, tuple) and k[0] == stream_owner)
            ]:
                self._stream_buffers.pop(key, None)
        common_details = {
            "type": msg_type,
            "tool_hint": bool(metadata.get("_tool_hint", False)),
            "content_preview": self._preview(msg.content),
        }
        history_dir: Path | None = (
            project_dir if (project_dir and project_dir.is_dir()) else None
        )
        if history_dir is None and self.workspace is not None and msg.chat_id:
            # Quick-chat (no project): persist assistant turns under the
            # workspace-level session log so the chat history reloads.
            history_dir = self.workspace
        if history_dir is not None and not is_activity_ping and not is_stop_ack:
            self._get_session_manager(history_dir).append_ui_event(
                key=self._ui_history_key(msg.chat_id, metadata),
                role="assistant",
                content=msg.content,
                msg_type=msg_type,
                metadata=metadata,
            )
        ws = self._clients.get(msg.chat_id)
        if ws is None or ws.closed:
            self._audit(
                source="agent",
                action="ws_outbound_dropped",
                session_id=msg.chat_id,
                project_dir=project_dir,
                details={**common_details, "reason": "no_active_client"},
            )
            logger.debug("No active WebSocket for chat_id={}", msg.chat_id)
            return
        bound_project_dir = self._client_project_dirs.get(msg.chat_id)
        if (
            project_dir is not None
            and bound_project_dir is not None
            and project_dir != bound_project_dir
        ):
            self._audit(
                source="agent",
                action="ws_outbound_dropped",
                session_id=msg.chat_id,
                project_dir=project_dir,
                details={
                    **common_details,
                    "reason": "client_bound_to_different_project",
                    "bound_project_dir": str(bound_project_dir),
                },
            )
            logger.debug(
                "Dropped UI outbound for {} from {} because client is bound to {}",
                msg.chat_id,
                project_dir,
                bound_project_dir,
            )
            return

        payload = {
            "type": msg_type,
            "session_id": msg.chat_id,
            "content": msg.content,
            "media": msg.media,
            "metadata": metadata,
        }

        try:
            await ws.send_json(payload)
            self._audit(
                source="agent",
                action="ws_outbound_sent",
                session_id=msg.chat_id,
                project_dir=project_dir,
                details=common_details,
            )
        except Exception as e:
            self._audit(
                source="agent",
                action="ws_outbound_failed",
                session_id=msg.chat_id,
                project_dir=project_dir,
                details={**common_details, "error": self._preview(str(e), limit=400)},
            )
            logger.warning("Failed to send to {}: {}", msg.chat_id, e)

    def _reconcile_plan_data(self, project_dir: Path, data: dict[str, Any]) -> bool:
        normalized, changed = reconcile_task_plan_data(data, project_dir)
        if changed:
            data.clear()
            data.update(normalized)
        return changed

    @staticmethod
    def _snapshot_filename(exp_id: str) -> str:
        safe = "".join(ch for ch in exp_id.strip() if ch.isalnum() or ch in {"-", "_"})
        return safe or "experiment"

    def _experiment_snapshot_path(self, project_dir: Path, exp_id: str) -> Path:
        return (
            project_dir
            / _PROJECT_EXPERIMENT_SNAPSHOT_REL_DIR
            / f"{self._snapshot_filename(exp_id)}.json"
        )

    def _load_experiment_snapshot(self, project_dir: Path, exp_id: str) -> dict[str, Any] | None:
        payload = _load_json_file(self._experiment_snapshot_path(project_dir, exp_id))
        return payload if isinstance(payload, dict) else None

    def _save_experiment_snapshot(
        self, project_dir: Path, exp_id: str, payload: dict[str, Any]
    ) -> None:
        snapshot_path = self._experiment_snapshot_path(project_dir, exp_id)
        try:
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            snapshot_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Failed to write experiment snapshot {}: {}", snapshot_path, exc)

    @staticmethod
    def _read_git_head_marker(project_dir: Path) -> str | None:
        """Read current git HEAD hash without spawning a subprocess whenever possible."""
        git_dir = project_dir / ".git"
        if not git_dir.is_dir():
            return None
        head_file = git_dir / "HEAD"
        try:
            head_text = head_file.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if head_text.startswith("ref: "):
            ref_name = head_text[5:].strip()
            ref_file = git_dir / ref_name
            try:
                if ref_file.is_file():
                    return ref_file.read_text(encoding="utf-8").strip()
            except OSError:
                pass
            packed_refs = git_dir / "packed-refs"
            try:
                if packed_refs.is_file():
                    for line in packed_refs.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line or line.startswith(("#", "^")):
                            continue
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref_name:
                            return parts[0]
            except OSError:
                pass
            return ref_name
        return head_text or None

    def _recover_snapshots_from_git_history(
        self, project_dir: Path, exp_ids: list[str]
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Recover snapshots for multiple experiments in one git-history pass.

        Returns ``(recovered_by_exp_id, had_transient_error)``. Callers must not
        negatively cache misses when ``had_transient_error`` is ``True``.
        """
        wanted = {eid for eid in exp_ids if eid}
        if not wanted or not (project_dir / ".git").is_dir():
            return {}, False
        try:
            log_result = subprocess.run(
                ["git", "log", "--format=%H", "-n", "40", "--", PLAN_FILENAME],
                cwd=project_dir,
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {}, True
        if log_result.returncode != 0:
            return {}, True

        recovered: dict[str, dict[str, Any]] = {}
        had_transient_error = False
        commits = [line.strip() for line in log_result.stdout.splitlines() if line.strip()]
        for commit in commits:
            if not wanted:
                break
            try:
                show_result = subprocess.run(
                    ["git", "show", f"{commit}:{PLAN_FILENAME}"],
                    cwd=project_dir,
                    capture_output=True,
                    text=True,
                    timeout=6,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                had_transient_error = True
                continue
            if show_result.returncode != 0:
                continue
            try:
                plan = json.loads(show_result.stdout)
            except json.JSONDecodeError:
                continue
            if not isinstance(plan, dict):
                continue
            experiments = plan.get("experiments")
            if not isinstance(experiments, list):
                continue
            for item in experiments:
                if not isinstance(item, dict):
                    continue
                exp_id = item.get("id")
                if not isinstance(exp_id, str) or exp_id not in wanted:
                    continue
                if _is_snapshot_candidate(item):
                    recovered[exp_id] = _snapshot_from_experiment(item, source=f"git:{commit[:7]}")
                    wanted.discard(exp_id)
        return recovered, had_transient_error

    def _recover_snapshot_from_git_history(
        self, project_dir: Path, exp_id: str
    ) -> dict[str, Any] | None:
        recovered, _ = self._recover_snapshots_from_git_history(project_dir, [exp_id])
        return recovered.get(exp_id)

    def _attach_experiment_snapshots(
        self,
        project_dir: Path,
        data: dict[str, Any],
        *,
        plan_sig: tuple[int, int] | None = None,
        saved_only: bool = False,
    ) -> None:
        experiments = data.get("experiments")
        if not isinstance(experiments, list):
            return

        missing_items: list[tuple[str, dict[str, Any]]] = []
        for item in experiments:
            if not isinstance(item, dict):
                continue
            exp_id = item.get("id")
            if not isinstance(exp_id, str) or not exp_id.strip():
                continue

            snapshot = self._load_experiment_snapshot(project_dir, exp_id)
            if snapshot is None:
                if _is_snapshot_candidate(item):
                    snapshot = _snapshot_from_experiment(item, source="task_plan")
                    if not saved_only:
                        self._save_experiment_snapshot(project_dir, exp_id, snapshot)
                elif item.get("status") == "completed":
                    missing_items.append((exp_id, item))
                    continue
            if snapshot is not None:
                item["snapshot"] = snapshot

        if saved_only or not missing_items or not (project_dir / ".git").is_dir():
            return

        head_marker = self._read_git_head_marker(project_dir)
        miss_cache: dict[tuple[str, str, tuple[int, int] | None, str], bool] = getattr(
            self, "_git_snapshot_miss_cache", {}
        )
        if not hasattr(self, "_git_snapshot_miss_cache"):
            self._git_snapshot_miss_cache = miss_cache
        proj_key = str(project_dir.resolve())

        uncached: list[tuple[str, dict[str, Any]]] = []
        for exp_id, item in missing_items:
            if head_marker is not None and (proj_key, head_marker, plan_sig, exp_id) in miss_cache:
                continue
            uncached.append((exp_id, item))

        if not uncached:
            return

        if "_recover_snapshot_from_git_history" in self.__dict__:
            recovered = {}
            for exp_id, _ in uncached:
                snap = self._recover_snapshot_from_git_history(project_dir, exp_id)
                if snap is not None:
                    recovered[exp_id] = snap
            had_transient_error = False
        else:
            recovered, had_transient_error = self._recover_snapshots_from_git_history(
                project_dir, [exp_id for exp_id, _ in uncached]
            )
        for exp_id, item in uncached:
            snapshot = recovered.get(exp_id)
            if snapshot is not None:
                self._save_experiment_snapshot(project_dir, exp_id, snapshot)
                item["snapshot"] = snapshot
            elif head_marker is not None and not had_transient_error:
                if len(miss_cache) >= 2048:
                    miss_cache.clear()
                miss_cache[(proj_key, head_marker, plan_sig, exp_id)] = True

    def _load_plan_data(self, session_id: str, *, reconcile: bool = True) -> dict[str, Any] | None:
        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None:
            return None
        plan_path = project_dir / PLAN_FILENAME
        if not plan_path.is_file():
            return None

        try:
            st = plan_path.stat()
            before_sig = (st.st_mtime_ns, st.st_size)
            data = json.loads(plan_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise ValueError(f"Failed to read {plan_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Unexpected non-object JSON in {plan_path}")

        if reconcile and self._reconcile_plan_data(project_dir, data):
            try:
                from mira_engine.utils.locks import atomic_write_text, interprocess_lock

                with interprocess_lock(plan_path):
                    cur_st = plan_path.stat()
                    if (cur_st.st_mtime_ns, cur_st.st_size) == before_sig:
                        atomic_write_text(
                            plan_path,
                            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                        )
                        new_st = plan_path.stat()
                        before_sig = (new_st.st_mtime_ns, new_st.st_size)
            except OSError as exc:
                logger.warning("Failed to write reconciled {}: {}", plan_path, exc)

        self._attach_experiment_snapshots(project_dir, data, plan_sig=before_sig)
        return data

    def _persist_plan_patch(self, project_dir: Path, patch: dict[str, Any]) -> None:
        """Merge ``patch`` into the task_plan.json ``plan`` block, creating it if needed.

        Used to record interactive plan answers / revision feedback coming from
        the UI before the agent is re-triggered to act on them.
        """
        plan_path = project_dir / PLAN_FILENAME
        try:
            if plan_path.is_file():
                data = json.loads(plan_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            else:
                data = {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read {} for plan patch: {}", plan_path, exc)
            return
        block = data.get("plan")
        if not isinstance(block, dict):
            block = {}
        block.update(patch)
        data["plan"] = block
        if not isinstance(data.get("schema_version"), int):
            data["schema_version"] = 1
        try:
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            plan_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Failed to write plan patch to {}: {}", plan_path, exc)

    # ── CORS / auth middleware ───────────────────────────────────────

    def _allowed_origins(self) -> list[str]:
        return allowed_origins(getattr(self.config, "cors_origins", None))

    @web.middleware
    async def _auth_middleware(
        self,
        request: web.Request,
        handler: Any,
    ) -> web.StreamResponse:
        """Reject foreign browser origins and requests without the gateway token."""
        if request.method == "OPTIONS" or (
            request.method in {"GET", "HEAD"} and request.path in GATEWAY_EXEMPT_PATHS
        ):
            return await handler(request)
        if not origin_allowed(request.headers.get("Origin"), self._allowed_origins()):
            return web.json_response({"error": "origin not allowed"}, status=403)
        if not token_matches(self._auth_token or "", presented_token(request)):
            return web.json_response(
                {"error": "unauthorized"}, status=401, headers={"WWW-Authenticate": "Bearer"},
            )
        return await handler(request)

    def _apply_cors_headers(self, request: web.Request, resp: web.StreamResponse) -> None:
        if resp.prepared:
            return
        origin = request.headers.get("Origin", "*")
        allowed = self._allowed_origins()
        if "*" in allowed:
            resp.headers["Access-Control-Allow-Origin"] = origin
        elif origin in allowed:
            resp.headers["Access-Control-Allow-Origin"] = origin

        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Mira-Request-Id"
        resp.headers["Access-Control-Expose-Headers"] = "X-Mira-Request-Id"

    @web.middleware
    async def _cors_middleware(
        self,
        request: web.Request,
        handler: Any,
    ) -> web.StreamResponse:
        if request.method == "OPTIONS":
            resp: web.StreamResponse = web.Response(status=204)
        else:
            try:
                resp = await handler(request)
            except web.HTTPException as exc:
                # aiohttp raises unmatched-route and method errors before a
                # handler can build a response. Keep CORS headers on those
                # responses so browser clients can inspect the HTTP status.
                resp = exc

        self._apply_cors_headers(request, resp)
        return resp

    # ── WebSocket handler ────────────────────────────────────────────

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        from mira_engine.observability import correlation_id, emit_event

        connection_id = correlation_id()
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        emit_event("websocket.connected", connection_id=connection_id)
        self._sockets.add(ws)
        if request.query.get("interactions") == "1":
            self._interaction_sockets.add(ws)
        if request.query.get("turn_events") == "1":
            self._turn_event_sockets.add(ws)

        # Older clients must receive a final error instead of an invisible pause.
        recovery_enabled = ws in self._turn_event_sockets and request.query.get("model_recovery") == "1"
        session_id: str | None = None

        try:
            async for raw in ws:
                if raw.type != web.WSMsgType.TEXT:
                    continue

                try:
                    data: dict = json.loads(raw.data)
                except (json.JSONDecodeError, TypeError, RecursionError):
                    await ws.send_json({"type": "error", "content": "Invalid JSON"})
                    continue
                if not isinstance(data, dict):
                    await ws.send_json({"type": "error", "content": "Invalid JSON"})
                    continue

                msg_type = data.get("type")
                data["request_id"] = correlation_id(data.get("request_id"))
                emit_event("websocket.received", connection_id=connection_id,
                           request_id=data["request_id"], operation=msg_type if isinstance(msg_type, str) and msg_type in {
                               "stop", "skill_fallback_response", "message", "user_input", "chat", "bind", "plan_decision", "plan_answer",
                               "set_mode", "outbound_confirm_response",
                           } else "unknown")

                if msg_type == "model_recovery":
                    if not recovery_enabled:
                        continue
                    # Never queue a control behind the turn it is meant to wake.
                    chat, turn = data.get("session_id"), data.get("turn_id")
                    if isinstance(chat, str) and isinstance(turn, str) and self._clients.get(chat) is ws:
                        recovery = self.bus.model_recoveries.get((chat, turn))
                        if recovery:
                            recovery.resolve(data.get("recovery_id"), data.get("model"))
                    continue

                if msg_type == "outbound_confirm_response":
                    # Answered here, not as a turn: the turn that asked is still
                    # running and holds the loop.
                    confirmation_id = data.get("confirmation_id")
                    answered_for = data.get("session_id")
                    if (isinstance(confirmation_id, str) and isinstance(answered_for, str)
                            and self._clients.get(answered_for) is ws):
                        outbound_broker.resolve(confirmation_id, data.get("decision") == "allow",
                                                chat_id=answered_for)
                    continue

                if msg_type == "stop":
                    session_id = data.get("session_id", session_id)
                    if session_id is None:
                        await ws.send_json({"type": "error", "content": "session_id required"})
                        continue
                    loop_mode = _normalize_loop_mode(data.get("loop_mode"))
                    run_id = data.get("workflow_run_id")
                    if run_id is not None and (loop_mode != "project" or not isinstance(run_id, str) or not run_id):
                        await ws.send_json({"type": "error", "content": "invalid workflow_run_id"})
                        continue
                    project_dir_path = (
                        self._resolve_project_dir(session_id, create=False)
                        if loop_mode == "project"
                        else None
                    )
                    self._clients[session_id] = ws
                    self._client_project_dirs[session_id] = project_dir_path
                    metadata: dict[str, Any] = {
                        "source": "ui",
                        "loop_mode": loop_mode,
                        "_stop_request_id": data.get("request_id"),
                        "turn_id": data.get("turn_id"),
                    }
                    if run_id:
                        metadata["workflow_run_id"] = run_id
                    if project_dir_path is not None:
                        metadata.update({
                            "project_id": session_id,
                            "project_dir": str(project_dir_path),
                        })
                    await self._handle_message(
                        sender_id=data.get("user_id", "ui_user"),
                        chat_id=session_id,
                        content="/stop",
                        media=[],
                        metadata={**metadata, "_diagnostic_request_id": data["request_id"]},
                        session_key=self._ui_history_key(session_id, metadata),
                    )
                elif msg_type == "skill_fallback_response":
                    session_id = data.get("session_id", session_id)
                    if session_id is None:
                        await ws.send_json({"type": "error", "content": "session_id required"})
                        continue
                    approved = bool(data.get("approved"))
                    loop_mode = _normalize_loop_mode(data.get("loop_mode"))
                    run_id = data.get("workflow_run_id")
                    if run_id is not None and (loop_mode != "project" or not isinstance(run_id, str) or not run_id):
                        await ws.send_json({"type": "error", "content": "invalid workflow_run_id"})
                        continue
                    run_scope = {"workflow_run_id": run_id} if run_id else {}
                    selected_skill_ids = data.get("selected_skill_ids")
                    if not isinstance(selected_skill_ids, list):
                        selected_skill_ids = []
                    selected_skill_ids = [
                        str(item).strip() for item in selected_skill_ids
                        if isinstance(item, str) and str(item).strip()
                    ][:8]
                    if not approved:
                        self._audit(
                            source="ui",
                            action="skill_fallback_rejected",
                            session_id=session_id,
                            project_dir=self._resolve_project_dir(session_id),
                            details={"selected_skill_ids": selected_skill_ids},
                        )
                        await ws.send_json({
                            "type": "response",
                            "session_id": session_id,
                            "content": "Skill fallback cancelled.",
                            "metadata": {"_skill_fallback_cancelled": True, **run_scope},
                        })
                        continue
                    project_dir_path = (
                        self._resolve_project_dir(session_id, create=False)
                        if loop_mode == "project"
                        else None
                    )
                    if run_id and not project_dir_path:
                        await ws.send_json({"type": "error", "content": "project not found", "metadata": run_scope})
                        continue
                    self._clients[session_id] = ws
                    self._client_project_dirs[session_id] = project_dir_path
                    self._audit(
                        source="ui",
                        action="skill_fallback_approved",
                        session_id=session_id,
                        project_dir=project_dir_path,
                        details={"selected_skill_ids": selected_skill_ids},
                    )
                    metadata = {
                        "source": "ui",
                        "loop_mode": loop_mode,
                        "agent_profile": _normalize_agent_profile(data.get("agent_profile")),
                        **run_scope,
                        "turn_id": data.get("turn_id"),
                        "selected_skill_ids": selected_skill_ids,
                        "_skill_fallback_approved": True,
                        "_wants_stream": True,
                        **({"_supports_model_recovery": True} if recovery_enabled else {}),
                    }
                    if project_dir_path is not None:
                        metadata.update({
                            "project_id": session_id,
                            "project_dir": str(project_dir_path),
                        })
                    await self._handle_message(
                        sender_id=data.get("user_id", "ui_user"),
                        chat_id=session_id,
                        content="The user approved the proposed Skill fallback. Continue only with that fallback.",
                        media=[],
                        metadata={**metadata, "_diagnostic_request_id": data["request_id"]},
                        session_key=self._ui_history_key(session_id, metadata),
                    )
                elif msg_type == "message":
                    session_id = data.get("session_id", session_id)
                    user_id = data.get("user_id", session_id or "anonymous")
                    content = data.get("content", "")
                    media = data.get("media", [])
                    loop_mode = _normalize_loop_mode(data.get("loop_mode"))
                    run_mode = _normalize_run_mode(data.get("mode"))
                    agent_profile = _normalize_agent_profile(data.get("agent_profile"))
                    contract_version = (
                        _normalize_contract_version(data.get("contract_version"))
                        if "contract_version" in data
                        else None
                    )
                    incoming_policy = _normalize_automation_policy(data.get("automation_policy"))
                    workflow_run_id = data.get("workflow_run_id")
                    workflow_run = None
                    chat_commands: list[str] = []
                    allow_result_write = bool(data.get("allow_result_write"))
                    turn_id = data.get("turn_id")
                    busy_action = data.get("busy_action")
                    target_turn_id = data.get("target_turn_id")
                    if busy_action is not None and (
                        loop_mode != "normal" or busy_action not in ("ask", "steer", "queue", "interrupt")
                        or (busy_action == "interrupt" and (not target_turn_id or workflow_run_id))
                        or (target_turn_id is not None and not isinstance(target_turn_id, str))
                    ):
                        await ws.send_json({"type": "error", "content": "invalid busy action or target"})
                        continue
                    selected_skill_ids = data.get("selected_skill_ids")
                    if not isinstance(selected_skill_ids, list):
                        selected_skill_ids = []
                    selected_skill_ids = [
                        str(item).strip() for item in selected_skill_ids
                        if isinstance(item, str) and str(item).strip()
                    ][:8]
                    # Token streaming is opt-in per message. Default on so clients
                    # that omit the flag still get a responsive experience.
                    stream_pref = data.get("stream")
                    wants_stream = True if stream_pref is None else bool(stream_pref)

                    if session_id is None:
                        await ws.send_json(
                            {"type": "error", "content": "session_id required"}
                        )
                        continue

                    project_dir_path: Path | None = None
                    project_dir: str | None = None
                    meta: dict[str, Any] = {
                        "contract_version": PROJECT_META_DEFAULT_CONTRACT_VERSION,
                        "automation_policy": None,
                    }
                    if loop_mode == "project":
                        project_dir_path = self._resolve_project_dir(
                            session_id, create=True
                        )
                        if project_dir_path is None:
                            await ws.send_json(
                                {"type": "error", "content": "project_dir resolution failed"}
                            )
                            continue
                        project_dir = str(project_dir_path)
                        if "agent_profile" not in data:
                            agent_profile = _normalize_agent_profile(
                                self._ensure_project_meta(project_dir_path).get("agent_profile")
                            )
                        meta = self._persist_project_runtime_preferences(
                            project_dir_path,
                            run_mode=run_mode,
                            agent_profile=agent_profile,
                            contract_version=contract_version,
                            automation_policy=incoming_policy,
                        )
                        if workflow_run_id is not None:
                            if not isinstance(workflow_run_id, str) or not workflow_run_id:
                                await ws.send_json({"type": "error", "content": "invalid workflow_run_id"})
                                continue
                            # Errors carry the Run so the UI shows them in that conversation.
                            run_error_scope = {
                                "session_id": session_id,
                                "metadata": {"workflow_run_id": workflow_run_id},
                            }
                            try:
                                workflow_service = self._workflow_api._service(session_id)
                                chat_commands = workflow_service.prepare_for_chat(
                                    workflow_run_id,
                                    text=(
                                        content.strip()
                                        if isinstance(content, str) and content.strip()
                                        else "(The user sent attachments without text.)"
                                    ),
                                    selection=_normalize_workflow_selection(
                                        data.get("workflow_selection")
                                    ),
                                )
                                # A follow-up on a completed Run talks to it without
                                # claiming it, so it stays completed.
                                claim_receipt = None if "request_revision" in chat_commands else (
                                    workflow_service.claim_run(
                                        workflow_run_id,
                                        lease_owner=f"ui:{self._workflow_executor_id}:{user_id}",
                                        agent_profile=agent_profile,
                                    )
                                )
                                workflow_run = workflow_service.repository.load_run(
                                    workflow_run_id
                                )
                                if (
                                    claim_receipt
                                    and claim_receipt.event
                                    and claim_receipt.event.event_type
                                    == "run.recovery_required"
                                ):
                                    await ws.send_json({
                                        "type": "error",
                                        "content": (
                                            "MIRA restarted while this module was running. "
                                            "The Run is paused to avoid repeating uncertain work; "
                                            "review it and choose Resume to continue."
                                        ),
                                        **run_error_scope,
                                    })
                                    continue
                            except Exception as exc:
                                await ws.send_json({"type": "error", "content": str(exc), **run_error_scope})
                                continue
                    elif workflow_run_id is not None:
                        await ws.send_json({
                            "type": "error",
                            "content": "workflow_run_id is valid only in project mode",
                        })
                        continue
                    self._clients[session_id] = ws
                    self._client_project_dirs[session_id] = project_dir_path
                    effective_policy = _normalize_automation_policy(meta.get("automation_policy"))
                    plan_ids_before = (
                        _extract_plan_experiment_ids(project_dir_path)
                        if project_dir_path and workflow_run is None
                        else []
                    )
                    guard = (
                        guard_task_plan_file(project_dir_path, auto_fix=True)
                        if project_dir_path and workflow_run is None
                        else {"fixed": False, "blocking": False}
                    )
                    guard_notice: str | None = None
                    if guard.get("fixed"):
                        plan_ids_after = _extract_plan_experiment_ids(project_dir_path) if project_dir_path else []
                        reassignments = _detect_guard_id_reassignments(plan_ids_before, plan_ids_after)
                        guard_notice = _build_task_plan_guard_notice(reassignments)
                    if guard.get("fixed"):
                        self._audit(
                            source="system",
                            action="task_plan_guard_auto_fix_applied",
                            session_id=session_id,
                            project_dir=project_dir_path,
                            details={"issues_after_fix": guard.get("issues", [])[:5]},
                        )
                        if guard_notice:
                            self._audit(
                                source="system",
                                action="task_plan_guard_id_reassigned",
                                session_id=session_id,
                                project_dir=project_dir_path,
                                details={"notice": guard_notice},
                            )
                    elif guard.get("blocking"):
                        self._audit(
                            source="system",
                            action="task_plan_guard_blocking_issue",
                            session_id=session_id,
                            project_dir=project_dir_path,
                            details={"issues": guard.get("issues", [])[:5]},
                        )
                    self._audit(
                        source="ui",
                        action="ws_message_received",
                        session_id=session_id,
                        project_dir=project_dir_path,
                        details={
                            "user_id": user_id,
                            "loop_mode": loop_mode,
                            "run_mode": run_mode,
                            "agent_profile": agent_profile,
                            "contract_version": _normalize_contract_version(
                                meta.get("contract_version")
                            ),
                            "has_automation_policy": bool(effective_policy),
                            "sensitive": normalize_sensitivity(data.get("sensitivity")) == SENSITIVE,
                            "goal_count": len(effective_policy.get("goals", [])) if effective_policy else 0,
                            "allow_result_write": allow_result_write,
                            "content_preview": self._preview(content),
                            "media_count": len(media) if isinstance(media, list) else 0,
                        },
                    )
                    if project_dir_path:
                        proj_user_meta: dict[str, Any] = {"_user": True}
                        if agent_profile == "team":
                            proj_user_meta["speaker"] = "user"
                        self._get_session_manager(project_dir_path).append_ui_event(
                            key=(
                                f"ui:{session_id}:run:{workflow_run_id}"
                                if workflow_run is not None
                                else f"ui:{session_id}"
                            ),
                            role="user",
                            content=content,
                            msg_type="response",
                            metadata=proj_user_meta,
                        )
                    elif loop_mode == "normal" and self.workspace is not None:
                        # Quick-chat sessions have no project dir; persist the user
                        # turn under the workspace-level session log so history loads.
                        normal_sessions = self._get_session_manager(self.workspace)
                        if "agent_profile" not in data:
                            saved = normal_sessions.get_or_create(f"ui:{session_id}").metadata
                            agent_profile = _normalize_agent_profile(saved.get("agent_profile"))
                        user_event_meta: dict[str, Any] = {"_user": True}
                        if busy_action:
                            user_event_meta.update(busy_action=busy_action, turn_id=turn_id)
                        if agent_profile == "team":
                            user_event_meta["speaker"] = "user"
                        if "agent_profile" in data and not busy_action and not self._active_turns.get(session_id):
                            sess = normal_sessions.get_or_create(f"ui:{session_id}")
                            if sess.metadata.get("agent_profile") != agent_profile:
                                # Refresh only when changing a selection. The agent can
                                # have saved its Auto decision via another manager.
                                normal_sessions.invalidate(sess.key)
                                sess = normal_sessions.get_or_create(sess.key)
                                sess.metadata["agent_profile"] = agent_profile
                                normal_sessions.save(sess)
                        normal_sessions.append_ui_event(
                            key=f"ui:{session_id}",
                            role="user",
                            content=content,
                            msg_type="response",
                            metadata=user_event_meta,
                        )
                    metadata: dict[str, Any] = {
                        "source": "ui",
                        "loop_mode": loop_mode,
                        "run_mode": run_mode,
                        "agent_profile": agent_profile,
                        "contract_version": _normalize_contract_version(
                            meta.get("contract_version")
                        ),
                        "_allow_result_write": allow_result_write,
                        "turn_id": turn_id,
                        "selected_skill_ids": selected_skill_ids,
                    }
                    if busy_action:
                        metadata["busy_action"] = busy_action
                        if target_turn_id:
                            metadata["target_turn_id"] = target_turn_id
                    if agent_profile == "team":
                        metadata["team_group_chat"] = True
                    if wants_stream:
                        metadata["_wants_stream"] = True
                    if recovery_enabled:
                        metadata["_supports_model_recovery"] = True
                    if isinstance(data.get("selected_kb_ids"), list):
                        # An explicit choice (even empty) overrides the project's bases.
                        metadata["selected_kb_ids"] = clean_kb_ids(data["selected_kb_ids"])
                    if normalize_sensitivity(data.get("sensitivity")) == SENSITIVE:
                        # Only ever raised: the engine keeps a private session private.
                        metadata["sensitivity"] = SENSITIVE
                    if project_dir is not None:
                        metadata["project_id"] = session_id
                        metadata["project_dir"] = project_dir
                    elif loop_mode == "normal":
                        try:
                            chat_dir = self._ensure_chat_dir(
                                session_id, private=metadata.get("sensitivity") == SENSITIVE,
                            )
                        except PrivateFolderBusyError as exc:
                            await ws.send_json({"type": "error", "session_id": session_id, "content": str(exc)})
                            continue
                        if chat_dir is not None:
                            metadata["chat_dir"] = str(chat_dir)
                    if workflow_run is not None:
                        metadata["workflow_run_id"] = workflow_run_id
                        metadata["workflow_module_type"] = workflow_run.module_type
                        # The legacy research loop's auto mode assumes one mandatory
                        # four-stage task_plan. ModuleRuns control their own lifecycle.
                        metadata["run_mode"] = "manual"
                    if effective_policy:
                        metadata["automation_policy"] = effective_policy
                    if loop_mode == "project":
                        if workflow_run is not None:
                            instruction_parts = [
                                _workflow_run_instructions(workflow_run, workflow_run_id)
                            ]
                            # NativeModuleRuntime replaces _ui_system_instructions with
                            # the executor's; these notes ride on their own key.
                            chat_notes: list[str] = []
                            if "answer_in_chat" in chat_commands:
                                chat_notes.append(
                                    "The user answered the pending interaction by typing in the "
                                    "chat instead of using the form; their message is this turn's "
                                    "input. Reply to it directly: answer a question, or take it as "
                                    "the requested change. It is never an approval: if a module "
                                    "execution brief still needs approval, revise the brief as "
                                    "needed and request that confirmation again."
                                )
                            if "request_revision" in chat_commands:
                                revision = _chat_revision_instructions(
                                    workflow_run, workflow_service.repository
                                )
                                if revision:
                                    chat_notes.append(revision)
                            if chat_notes:
                                metadata["_workflow_chat_instructions"] = "\n\n".join(chat_notes)
                            metadata["_ui_system_instructions"] = "\n\n".join(instruction_parts)
                    if guard_notice:
                        metadata["_task_plan_guard_notice"] = guard_notice
                    await self._handle_message(
                        sender_id=user_id,
                        chat_id=session_id,
                        content=content,
                        media=media,
                        metadata={**metadata, "_diagnostic_request_id": data["request_id"]},
                        session_key=(
                            f"ui:{session_id}:run:{workflow_run_id}"
                            if workflow_run is not None
                            else f"ui:{session_id}"
                        ),
                    )
                elif msg_type == "set_mode":
                    session_id = data.get("session_id", session_id)
                    user_id = data.get("user_id", session_id or "anonymous")
                    run_mode = _normalize_run_mode(data.get("mode"))

                    if session_id is None:
                        await ws.send_json(
                            {"type": "error", "content": "session_id required"}
                        )
                        continue

                    project_dir_path = self._resolve_project_dir(
                        session_id, create=True
                    )
                    if project_dir_path is None:
                        await ws.send_json(
                            {"type": "error", "content": "project_dir resolution failed"}
                        )
                        continue
                    self._clients[session_id] = ws
                    self._client_project_dirs[session_id] = project_dir_path
                    project_dir = str(project_dir_path)
                    self._audit(
                        source="ui",
                        action="ws_set_mode_received",
                        session_id=session_id,
                        project_dir=project_dir_path,
                        details={
                            "user_id": user_id,
                            "run_mode": run_mode,
                        },
                    )
                    metadata = {
                        "source": "ui",
                        "project_id": session_id,
                        "project_dir": project_dir,
                        "run_mode": run_mode,
                        "_control": "set_mode",
                    }
                    await self._handle_message(
                        sender_id=user_id,
                        chat_id=session_id,
                        content="__set_mode__",
                        media=[],
                        metadata={**metadata, "_diagnostic_request_id": data["request_id"]},
                        session_key=f"ui:{session_id}",
                    )
                elif msg_type == "plan_answer":
                    session_id = data.get("session_id", session_id)
                    user_id = data.get("user_id", session_id or "anonymous")
                    answers = data.get("answers")
                    if not isinstance(answers, dict):
                        answers = {}
                    if session_id is None:
                        await ws.send_json(
                            {"type": "error", "content": "session_id required"}
                        )
                        continue
                    project_dir_path = self._resolve_project_dir(session_id, create=True)
                    if project_dir_path is None:
                        await ws.send_json(
                            {"type": "error", "content": "project_dir resolution failed"}
                        )
                        continue
                    self._clients[session_id] = ws
                    self._client_project_dirs[session_id] = project_dir_path
                    project_dir = str(project_dir_path)
                    run_mode = _normalize_run_mode(data.get("mode"))
                    agent_profile = _normalize_agent_profile(data.get("agent_profile"))
                    meta = self._persist_project_runtime_preferences(
                        project_dir_path,
                        run_mode=run_mode,
                        agent_profile=agent_profile,
                        contract_version=None,
                        automation_policy=_normalize_automation_policy(
                            data.get("automation_policy")
                        ),
                    )
                    effective_policy = _normalize_automation_policy(meta.get("automation_policy"))
                    self._persist_plan_patch(project_dir_path, {"answers": answers})
                    self._audit(
                        source="ui",
                        action="ws_plan_answer_received",
                        session_id=session_id,
                        project_dir=project_dir_path,
                        details={"user_id": user_id, "answer_count": len(answers)},
                    )
                    metadata = {
                        "source": "ui",
                        "loop_mode": "project",
                        "run_mode": run_mode,
                        "agent_profile": agent_profile,
                        "contract_version": _normalize_contract_version(
                            meta.get("contract_version")
                        ),
                        "project_dir": project_dir,
                        "_wants_stream": True,
                        **({"_supports_model_recovery": True} if recovery_enabled else {}),
                        "_plan_event": "answer",
                    }
                    if effective_policy:
                        metadata["automation_policy"] = effective_policy
                    await self._handle_message(
                        sender_id=user_id,
                        chat_id=session_id,
                        content="__plan_answer__",
                        media=[],
                        metadata={**metadata, "_diagnostic_request_id": data["request_id"]},
                        session_key=f"ui:{session_id}",
                    )
                elif msg_type == "plan_decision":
                    session_id = data.get("session_id", session_id)
                    user_id = data.get("user_id", session_id or "anonymous")
                    raw_decision = data.get("decision")
                    decision = raw_decision.strip().lower() if isinstance(raw_decision, str) else ""
                    if decision not in {"approve", "revise"}:
                        await ws.send_json(
                            {"type": "error", "content": "decision must be 'approve' or 'revise'"}
                        )
                        continue
                    raw_feedback = data.get("feedback")
                    feedback = raw_feedback.strip() if isinstance(raw_feedback, str) else ""
                    if session_id is None:
                        await ws.send_json(
                            {"type": "error", "content": "session_id required"}
                        )
                        continue
                    project_dir_path = self._resolve_project_dir(session_id, create=True)
                    if project_dir_path is None:
                        await ws.send_json(
                            {"type": "error", "content": "project_dir resolution failed"}
                        )
                        continue
                    self._clients[session_id] = ws
                    self._client_project_dirs[session_id] = project_dir_path
                    project_dir = str(project_dir_path)
                    run_mode = _normalize_run_mode(data.get("mode"))
                    agent_profile = _normalize_agent_profile(data.get("agent_profile"))
                    meta = self._persist_project_runtime_preferences(
                        project_dir_path,
                        run_mode=run_mode,
                        agent_profile=agent_profile,
                        contract_version=None,
                        automation_policy=_normalize_automation_policy(
                            data.get("automation_policy")
                        ),
                    )
                    effective_policy = _normalize_automation_policy(meta.get("automation_policy"))
                    if decision == "revise":
                        self._persist_plan_patch(project_dir_path, {"feedback": feedback})
                    self._audit(
                        source="ui",
                        action="ws_plan_decision_received",
                        session_id=session_id,
                        project_dir=project_dir_path,
                        details={"user_id": user_id, "decision": decision},
                    )
                    metadata = {
                        "source": "ui",
                        "loop_mode": "project",
                        "run_mode": run_mode,
                        "agent_profile": agent_profile,
                        "contract_version": _normalize_contract_version(
                            meta.get("contract_version")
                        ),
                        "project_dir": project_dir,
                        "_wants_stream": True,
                        **({"_supports_model_recovery": True} if recovery_enabled else {}),
                        "_plan_event": "decision",
                        "_plan_decision": decision,
                    }
                    if feedback:
                        metadata["_plan_feedback"] = feedback
                    if effective_policy:
                        metadata["automation_policy"] = effective_policy
                    await self._handle_message(
                        sender_id=user_id,
                        chat_id=session_id,
                        content="__plan_decision__",
                        media=[],
                        metadata={**metadata, "_diagnostic_request_id": data["request_id"]},
                        session_key=f"ui:{session_id}",
                    )
                elif msg_type == "bind":
                    session_id = data.get("session_id", session_id)
                    user_id = data.get("user_id", session_id or "anonymous")
                    if session_id is None:
                        await ws.send_json(
                            {"type": "error", "content": "session_id required"}
                        )
                        continue
                    project_dir_path = self._resolve_project_dir(session_id)
                    self._clients[session_id] = ws
                    self._client_project_dirs[session_id] = project_dir_path
                    if data.get("include_privacy") is True and is_marked(
                        session_key=f"ui:{session_id}", project_dir=project_dir_path
                    ):
                        await ws.send_json({"type": "session_private", "session_id": session_id, "content": ""})
                    for pending in INTERACTIONS.pending_for_session(session_id):
                        if ws in self._interaction_sockets:
                            await ws.send_json({"type": "user_interaction", "session_id": session_id,
                                                "content": "", "metadata": {"user_interaction": pending.payload}})
                        else:
                            INTERACTIONS.unavailable(pending.id)
                    # A window opened while a turn waits for an answer gets the question too.
                    for frame in outbound_broker.pending_frames(self.name, session_id):
                        await ws.send_json({"type": "outbound_confirm_request", "session_id": session_id,
                                            "content": "", **frame})
                    self._audit(
                        source="ui",
                        action="ws_bind_received",
                        session_id=session_id,
                        project_dir=project_dir_path,
                        details={"user_id": user_id},
                    )
        finally:
            # Runs on errors too, so a crashed loop cannot leave a stale client bound.
            emit_event("websocket.disconnected", connection_id=connection_id, code=getattr(ws, "close_code", None))
            self._sockets.discard(ws)
            self._interaction_sockets.discard(ws)
            for bound_session, client in self._clients.items():
                if client is ws:
                    for pending in INTERACTIONS.pending_for_session(bound_session):
                        INTERACTIONS.unavailable(pending.id)
            self._turn_event_sockets.discard(ws)
            if session_id and self._clients.get(session_id) is ws:
                del self._clients[session_id]
                self._client_project_dirs.pop(session_id, None)
                outbound_broker.cancel_chat(self.name, session_id)
                logger.info("WebSocket client disconnected: {}", session_id)

        return ws

    # ── REST endpoints ───────────────────────────────────────────────

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "status": "ok",
            "service": "mira-gateway",
            "channel": self.name,
            "running": self._running,
            "connected_clients": len(self._clients),
        })

    async def _handle_version(self, _request: web.Request) -> web.Response:
        # Return the identity snapshot captured at boot — see __init__. Using
        # a live ``_current_engine_identity()`` here would let an in-place
        # binary swap masquerade as "already matching" and the desktop UI
        # would skip the reinstall.
        #
        # ``engine_sha256_at_boot`` is the authoritative identity field for
        # the desktop UI's fast path: it is *only* exposed by engines that
        # cache the manifest at startup, so its presence proves to the UI
        # that ``engine_sha256`` is a real boot snapshot rather than a stale
        # disk re-read. Older engines that pre-date this change still set
        # ``engine_sha256`` but lack ``engine_sha256_at_boot``, and the UI
        # treats those as untrusted and forces a one-time reinstall.
        identity = self._engine_identity
        return web.json_response({
            "service": "mira-gateway",
            "agent_version": __version__,
            "diagnostics_contract": 1,
            "api_contract": _API_CONTRACT_VERSION,
            "uptime_seconds": int(max(time.monotonic() - self._boot_ts, 0)),
            "engine_sha256": identity.get("engine_sha256"),
            "engine_sha256_at_boot": identity.get("engine_sha256"),
            "engine_manifest": identity.get("engine_manifest"),
            "engine_executable": identity.get("engine_executable"),
            "feedback_config_sha256": _feedback_sidecar_sha256(),
        })

    def _get_session_manager(self, root: Path) -> SessionManager:
        resolved = root.resolve()
        mgr = self._session_managers.get(resolved)
        if mgr is not None:
            self._session_managers.move_to_end(resolved)
            return mgr
        mgr = SessionManager(resolved)
        self._session_managers[resolved] = mgr
        while len(self._session_managers) > 64:
            self._session_managers.popitem(last=False)
        return mgr

    async def _handle_status(self, _request: web.Request) -> web.Response:
        exec_config = None
        sandbox_mode: str | None = None
        try:
            exec_config = config_loader.load_config().tools.exec
            sandbox_mode = exec_config.sandbox
        except Exception:  # noqa: BLE001 - status must not fail
            exec_config = None
        return web.json_response({
            "channel": self.name,
            "running": self._running,
            "connected_clients": len(self._clients),
            "uptime_host": f"{self.bind_host}:{self.bind_port}",
            "projects_root": str(self.projects_root),
            "policy": host_policy_payload(),
            "sandbox": sandbox_status_payload(exec_config=exec_config),
            "vault_protection": vault_protection_payload(sandbox_mode=sandbox_mode),
        })

    async def _handle_sessions(self, _request: web.Request) -> web.Response:
        sessions = [
            {"session_id": sid, "connected": not ws.closed}
            for sid, ws in self._clients.items()
        ]
        return web.json_response({"sessions": sessions})

    @staticmethod
    def _history_entry_key(entry: dict[str, Any]) -> tuple[str, str, bool, str]:
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        return (
            str(entry.get("timestamp", "")),
            str(entry.get("type", "")),
            bool(metadata.get("_user", False)),
            str(entry.get("content", "")),
        )

    @staticmethod
    def _history_entry_soft_key(entry: dict[str, Any]) -> tuple[str, str, bool]:
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        return (
            str(entry.get("timestamp", "")),
            str(entry.get("type", "")),
            bool(metadata.get("_user", False)),
        )

    @staticmethod
    def _load_audit_history_entries(session_id: str, project_dir: Path) -> list[dict[str, Any]]:
        """Best-effort fallback for older sessions missing persisted chat messages."""
        audit_file = project_dir / _PROJECT_AUDIT_REL_PATH
        if not audit_file.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            for idx, line in enumerate(audit_file.read_text(encoding="utf-8").splitlines()):
                if not line.strip():
                    continue
                item = json.loads(line)
                action = item.get("action")
                details = item.get("details") if isinstance(item.get("details"), dict) else {}
                if action == "ws_message_received":
                    content = details.get("content_preview")
                    if not isinstance(content, str) or not content:
                        continue
                    rows.append({
                        "id": f"audit-{session_id}-u-{idx}",
                        "timestamp": item.get("timestamp") or "",
                        "content": content,
                        "type": "response",
                        "metadata": {"_user": True},
                    })
                elif action in {"ws_outbound_sent", "ws_outbound_dropped"}:
                    content = details.get("content_preview")
                    if not isinstance(content, str) or not content:
                        continue
                    raw_type = details.get("type")
                    entry_type = raw_type if raw_type in {"response", "progress", "tool_call", "error"} else "response"
                    rows.append({
                        "id": f"audit-{session_id}-a-{idx}",
                        "timestamp": item.get("timestamp") or "",
                        "content": content,
                        "type": entry_type,
                        "metadata": {},
                    })
        except (json.JSONDecodeError, OSError):
            return []
        return rows

    def _load_history_entries(
        self, session_id: str, *, workflow_run_id: str | None = None,
        profile_info: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        project_dir = self._resolve_project_dir(session_id)
        return self._read_history(
            session_id, project_dir, self.workspace, workflow_run_id=workflow_run_id, profile_info=profile_info,
        )

    def _read_history(
        self, session_id: str, project_dir: Path | None, workspace: Path | None, *,
        workflow_run_id: str | None = None, profile_info: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if project_dir is not None and project_dir.is_dir():
            manager = SessionManager(project_dir)
        elif workspace is not None:
            # Quick-chat (no project): read from the workspace-level session log.
            manager = SessionManager(workspace)
        else:
            return []
        session_key = (
            f"ui:{session_id}:run:{workflow_run_id}"
            if workflow_run_id
            else f"ui:{session_id}"
        )
        session = manager.get_or_create(session_key)
        if profile_info is not None and not workflow_run_id:
            if project_dir is None and isinstance(session.metadata.get("agent_profile"), str):
                profile_info["agent_profile"] = _normalize_agent_profile(session.metadata["agent_profile"])
            if isinstance(session.metadata.get("auto_profile"), str):
                profile_info["auto_profile"] = session.metadata["auto_profile"]
        ui_entries = manager.get_ui_history(session_key)
        for entry in ui_entries:
            meta = entry.get("metadata") or {}
            if "attachments" not in meta:
                continue
            entry["metadata"] = meta = dict(meta)
            raw = meta.pop("attachments")
            if not deliveries.enabled() or meta.get("_user") or not isinstance(raw, list):
                continue
            active = str(meta.get("turn_id")) in self._active_turns.get(session_id, {})
            cards = [deliveries.describe(item, session.metadata, active) for item in raw[:deliveries.MAX_ATTACHMENTS]]
            if any(cards):
                meta["attachments"] = [card for card in cards if card]
        merged: list[dict[str, Any]] = list(ui_entries)
        seen_exact = {self._history_entry_key(entry) for entry in merged}
        seen_soft = {self._history_entry_soft_key(entry) for entry in merged}

        # Always keep tool-call trace from session messages; it's not persisted in UI events.
        for idx, msg in enumerate(session.messages):
            if msg.get("role") != "assistant":
                continue
            timestamp = msg.get("timestamp") or ""
            for tool_idx, tool_call in enumerate(msg.get("tool_calls") or []):
                if not isinstance(tool_call, dict):
                    continue
                tool_meta: dict[str, Any] = {}
                if isinstance(msg.get("speaker"), str) and msg.get("speaker"):
                    tool_meta["speaker"] = msg["speaker"]
                entry = {
                    "id": f"history-{session_id}-{idx}-tool-{tool_idx}",
                    "timestamp": timestamp,
                    "content": _format_tool_call(tool_call),
                    "type": "tool_call",
                    "metadata": tool_meta,
                }
                exact_key = self._history_entry_key(entry)
                if exact_key in seen_exact:
                    continue
                seen_exact.add(exact_key)
                seen_soft.add(self._history_entry_soft_key(entry))
                merged.append(entry)

        # Legacy fallback: only synthesize user/assistant from session messages when
        # no UI-level history exists.
        if not ui_entries:
            for idx, msg in enumerate(session.messages):
                timestamp = msg.get("timestamp") or ""
                role = msg.get("role")
                if role == "user":
                    content = _stringify_history_content(msg.get("content"))
                    if not content:
                        continue
                    entry = {
                        "id": f"history-{session_id}-{idx}-user",
                        "timestamp": timestamp,
                        "content": content,
                        "type": "response",
                        "metadata": {"_user": True},
                    }
                elif role == "assistant":
                    content = _stringify_history_content(msg.get("content"))
                    if not content:
                        continue
                    assistant_meta: dict[str, Any] = {}
                    for key in ("speaker", "speaker_model", "message_kind", "task_id", "task_label"):
                        if key in msg and msg[key] is not None:
                            assistant_meta[key] = msg[key]
                    entry = {
                        "id": f"history-{session_id}-{idx}-assistant",
                        "timestamp": timestamp,
                        "content": content,
                        "type": "response",
                        "metadata": assistant_meta,
                    }
                else:
                    continue
                exact_key = self._history_entry_key(entry)
                soft_key = self._history_entry_soft_key(entry)
                if exact_key in seen_exact or soft_key in seen_soft:
                    continue
                seen_exact.add(exact_key)
                seen_soft.add(soft_key)
                merged.append(entry)

        # Audit preview fallback is strictly for very old/sparse sessions.
        if not merged and project_dir is not None and not workflow_run_id:
            for entry in self._load_audit_history_entries(session_id, project_dir):
                exact_key = self._history_entry_key(entry)
                soft_key = self._history_entry_soft_key(entry)
                if exact_key in seen_exact or soft_key in seen_soft:
                    continue
                seen_exact.add(exact_key)
                seen_soft.add(soft_key)
                merged.append(entry)

        merged.sort(key=lambda item: (str(item.get("timestamp", "")), str(item.get("id", ""))))
        return merged

    @staticmethod
    def _skill_history_event(details: object) -> dict[str, Any] | None:
        if not isinstance(details, dict) or details.get("loaded") is not True:
            return None
        if not all(isinstance(details.get(key), str) and details[key] for key in ("event_id", "timestamp", "skill_name", "source")):
            return None
        return {
            "id": details["event_id"], "loaded_at": details["timestamp"],
            "skill_name": details["skill_name"], "source": details["source"],
            "partial": bool(details.get("partial")),
            "run_id": details.get("workflow_run_id"), "module_type": details.get("module_type"),
            "turn_id": details.get("turn_id"), "agent": details.get("agent"),
        }

    async def _send_turn_event(self, msg: OutboundMessage) -> None:
        """Track a turn's start/finish and tell a client that asked for it; never persisted."""
        metadata = msg.metadata or {}
        event = metadata.get("_turn_event")
        turn_id = metadata.get("turn_id")
        run_id = metadata.get("workflow_run_id") if isinstance(metadata.get("workflow_run_id"), str) else ""
        if not msg.chat_id or event not in {"started", "finished"} or not isinstance(turn_id, str):
            return
        turns = self._active_turns.setdefault(msg.chat_id, {})
        if event == "started":
            turns[turn_id] = {
                "turn_id": turn_id,
                "workflow_run_id": run_id or None,
                "started_at": int(time.time()),
            }
        else:
            turns.pop(turn_id, None)
            if not turns:
                self._active_turns.pop(msg.chat_id, None)
        payload = {
            "turn_id": turn_id,
            **({"workflow_run_id": run_id} if run_id else {}),
            **({"stop_reason": metadata["stop_reason"]} if metadata.get("stop_reason") else {}),
            # Lets a client restore a private session's lock after a reload.
            **({"sensitivity": metadata["sensitivity"]} if metadata.get("sensitivity") else {}),
        }
        ws = self._clients.get(msg.chat_id)
        if ws is not None and not ws.closed and ws in self._turn_event_sockets:
            try:
                await ws.send_json({
                    "type": f"turn_{event}",
                    "session_id": msg.chat_id,
                    "content": "",
                    "metadata": payload,
                })
            except Exception as exc:  # noqa: BLE001
                logger.debug("Turn event delivery deferred to /turns: {}", exc)

    async def _handle_command_output(self, request: web.Request) -> web.Response:
        owner = (request.match_info["session_id"], request.query.get("workflow_run_id", ""),
                 request.query.get("turn_id", ""))
        streams = await self.bus.command_outputs.read(request.query.get("output_id", ""), owner)
        if streams is None:
            raise web.HTTPNotFound()
        return web.json_response(streams, headers={"Cache-Control": "no-store"})

    async def _handle_active_turns(self, request: web.Request) -> web.Response:
        """List the session's running turns so a reconnecting client can resync."""
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        turns = []
        for turn_id, turn in self._active_turns.get(session_id, {}).items():
            recovery = self.bus.model_recoveries.get((session_id, turn_id))
            if recovery and recovery.snapshot:
                turn = {**turn, "recovery": recovery.status()}
            turns.append(turn)
        return web.json_response({"session_id": session_id, "active": turns})

    async def _handle_token_usage(self, request: web.Request) -> web.Response:
        from mira_engine.agent.token_usage import TokenUsageStore

        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        directory = self._resolve_project_dir(session_id) or self.workspace
        if directory is None:
            return web.json_response({"error": "workspace unavailable"}, status=503)
        try:
            snapshot = await asyncio.to_thread(TokenUsageStore(directory).snapshot, session_id)
        except Exception:
            return web.json_response({"error": "usage unavailable"}, status=503)
        return web.json_response(snapshot)

    async def _handle_send_log(self, request: web.Request) -> web.Response:
        """发送记录 of one conversation, newest first; payloads are fetched one by one."""
        from mira_engine.security import send_log

        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        try:
            offset = int(request.query.get("offset", "0"))
            limit = int(request.query.get("limit", "100"))
            if offset < 0 or not 1 <= limit <= 500:
                raise ValueError
        except (ValueError, TypeError):
            return web.json_response({"error": "invalid offset or limit"}, status=400)
        page = await asyncio.to_thread(send_log.session_page, session_id, offset=offset, limit=limit)
        return web.json_response({"session_id": session_id, **page})

    async def _handle_send_log_record(self, request: web.Request) -> web.Response:
        from mira_engine.security import send_log

        session_id = request.match_info.get("session_id", "").strip()
        record_id = request.match_info.get("record_id", "").strip()
        record = await asyncio.to_thread(send_log.find, session_id, record_id) if session_id and record_id else None
        if record is None:
            return web.json_response({"error": "record not found"}, status=404)
        return web.json_response(record)

    async def _handle_send_log_export(self, request: web.Request) -> web.Response:
        """All records for a day range, a conversation or a project, as JSONL or CSV."""
        from datetime import date as _date

        from mira_engine.security import send_log

        query = request.query
        fmt = query.get("format", "jsonl")
        try:
            since = _date.fromisoformat(query["from"]) if query.get("from") else None
            until = _date.fromisoformat(query["to"]) if query.get("to") else None
            if fmt not in {"jsonl", "csv"}:
                raise ValueError
        except ValueError:
            return web.json_response({"error": "invalid format or date"}, status=400)

        def build() -> str:
            rows = send_log.records(since=since, until=until,
                                    chat_id=query.get("session") or None,
                                    project=query.get("project") or None)
            return send_log.export_csv(rows) if fmt == "csv" else send_log.export_jsonl(rows)

        text = await asyncio.to_thread(build)
        stamp = "-".join(part for part in (query.get("from"), query.get("to")) if part) or "all"
        return web.Response(
            text=text,
            content_type="text/csv" if fmt == "csv" else "application/x-ndjson",
            charset="utf-8",
            headers={"Content-Disposition": _attachment_disposition(f"mira-send-log-{stamp}.{fmt}")},
        )

    async def _handle_get_vault(self, request: web.Request) -> web.Response:
        """The vault folders with what the settings page warns about."""
        from mira_engine.security import vault

        return web.json_response(await asyncio.to_thread(vault.status))

    async def _handle_put_vault(self, request: web.Request) -> web.Response:
        """Replace ``vault.paths``; the only way they change (agents cannot write the config)."""
        from mira_engine.config.schema import VaultConfig
        from mira_engine.security import vault
        from mira_engine.security.host_policy import HostPolicyError
        from mira_engine.utils.locks import atomic_write_text

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)
        paths = body.get("paths") if isinstance(body, dict) else None
        if not isinstance(paths, list):
            return web.json_response({"error": "body must be {\"paths\": [folder, ...]}"}, status=400)
        config_path = config_loader.get_config_path().expanduser().resolve()
        try:
            cleaned = vault.validate_paths(paths, config_loader.load_config(config_path))
        except (ValueError, HostPolicyError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        try:
            data = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
        except (OSError, ValueError) as exc:
            return web.json_response({"error": f"cannot read {config_path}: {exc}"}, status=500)
        if not isinstance(data, dict):
            data = {}
        data["vault"] = {**(data.get("vault") if isinstance(data.get("vault"), dict) else {}), "paths": cleaned}
        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False))
        except OSError as exc:
            return web.json_response({"error": f"cannot save {config_path}: {exc}"}, status=500)
        vault.configure(VaultConfig(paths=cleaned))
        self._audit(source="ui", action="api_vault_updated", details={"paths": cleaned})
        return web.json_response(await asyncio.to_thread(vault.status))

    async def _handle_get_sandbox_allowlist(self, request: web.Request) -> web.Response:
        """The command sandbox: on/off, its network and the hosts it may reach through the egress proxy."""
        from mira_engine.security import sandbox_settings

        return web.json_response(await asyncio.to_thread(sandbox_settings.status))

    async def _handle_put_sandbox_allowlist(self, request: web.Request) -> web.Response:
        """Change ``{enabled, network, hosts, askOutside}``; saved to config.json and applied at once."""
        from mira_engine.security import sandbox_settings

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)
        keys = {"enabled", "network", "hosts", "askOutside"}
        if not isinstance(body, dict) or not (keys & set(body)):
            return web.json_response(
                {"error": "body must have enabled, network, hosts and/or askOutside"}, status=400)
        if "hosts" in body and not isinstance(body["hosts"], list):
            return web.json_response({"error": "hosts must be a list"}, status=400)
        for key in ("enabled", "askOutside"):
            if key in body and not isinstance(body[key], bool):
                return web.json_response({"error": f"{key} must be true or false"}, status=400)
        try:
            config = await sandbox_settings.update(
                enabled=body.get("enabled"), network=body.get("network"),
                hosts=body.get("hosts"), ask_outside=body.get("askOutside"))
        except sandbox_settings.SettingsError as exc:
            payload: dict[str, Any] = {"error": str(exc)}
            if exc.code:
                payload["code"] = exc.code
            return web.json_response(payload, status=exc.status)
        self._audit(source="ui", action="api_sandbox_settings_updated",
                    details={key: body[key] for key in keys if key in body})
        return web.json_response(await asyncio.to_thread(sandbox_settings.status, config))

    async def _handle_private_memory(self, request: web.Request) -> web.Response:
        """The private MEMORY.md (what the private Dream learned), for the user to review."""
        from mira_engine.security.outbound import private_mind_dir

        path = private_mind_dir() / "MEMORY.md"
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            content = ""
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        facts = [line.strip() for line in content.splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        return web.json_response({"content": content, "facts": facts})

    async def _handle_promote_private_memory(self, request: web.Request) -> web.Response:
        """Move one private fact into the shared memory. Only the user does this."""
        from mira_engine.agent.memory import promote_private_fact

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str):
            return web.json_response({"error": "body must be {\"text\": line}"}, status=400)
        try:
            await asyncio.to_thread(promote_private_fact, text)
        except LookupError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        self._audit(source="ui", action="api_private_memory_promoted", details={"characters": len(text)})
        return await self._handle_private_memory(request)

    async def _handle_skill_history(self, request: web.Request) -> web.Response:
        """Page backwards through persisted load facts, never infer success from old audits."""
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        try:
            cursor = int(request.query["cursor"]) if "cursor" in request.query else None
            limit = int(request.query.get("limit", "100"))
            if (cursor is not None and cursor < 0) or not 1 <= limit <= 500:
                raise ValueError
        except (ValueError, TypeError):
            return web.json_response({"error": "invalid cursor or limit"}, status=400)
        project_dir = self._resolve_project_dir(session_id)
        path = project_dir / _PROJECT_AUDIT_REL_PATH if project_dir else self.projects_root / "logs" / _GLOBAL_AUDIT_FILENAME

        def read_page():
            records = deque(maxlen=limit + 1)
            if path.is_file():
                with path.open(encoding="utf-8") as stream:
                    for index, line in enumerate(stream):
                        if cursor is not None and index >= cursor:
                            break
                        try:
                            entry = json.loads(line)
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(entry, dict) or entry.get("session_id") != session_id or entry.get("action") != "skill_loaded":
                            continue
                        event = self._skill_history_event(entry.get("details"))
                        if event:
                            records.append((index, event))
            more = len(records) > limit
            if more:
                records.popleft()
            return {"events": [event for _, event in records], "next_cursor": records[0][0] if more else None}

        try:
            page = await asyncio.to_thread(read_page)
        except OSError:
            return web.json_response({"error": "skill history unavailable"}, status=500)
        return web.json_response({"session_id": session_id, **page})

    async def _attachment(self, session_id: str, attachment_id: str) -> tuple[Path, dict]:
        """Resolve by recorded assistant message, never by a path supplied by a card."""
        missing = web.HTTPNotFound(text='{"error":"Attachment not found"}', content_type="application/json")
        if not deliveries.enabled():
            raise missing
        try:
            if validate_project_id(session_id) != session_id:
                raise ValueError
            project = self._resolve_project_dir(session_id)
            root = project or self._chat_folder(session_id)
        except (ValueError, OSError, RuntimeError):
            raise missing from None
        history = project or self.workspace
        if not history:
            raise missing
        # The coordinator commits gate results after sending the message. Never
        # resolve an installation against the UI writer's pre-gate cache.
        session = await asyncio.to_thread(lambda: SessionManager(history).get_or_create(f"ui:{session_id}"))
        for entry in reversed(session.ui_events):
            if entry.get("role") != "assistant" or entry.get("type") != "response":
                continue
            meta = entry.get("metadata")
            if not isinstance(meta, dict) or meta.get("_user") or not isinstance(meta.get("attachments"), list):
                continue
            for raw in meta["attachments"][:deliveries.MAX_ATTACHMENTS]:
                if not isinstance(raw, dict) or raw.get("id") != attachment_id:
                    continue
                active = str(meta.get("turn_id")) in self._active_turns.get(session_id, {})
                card = deliveries.describe(raw, session.metadata, active)
                if card:
                    return root, card
        raise missing

    async def _resolve_mcp_attachment(self, session_id: str, attachment_id: str) -> tuple[Path, str]:
        root, card = await self._attachment(session_id, attachment_id)
        if (card["kind"] != "mcp_bundle" or card["verification"] != "verified"
                or self._chat_is_private(session_id) or is_marked(project_dir=root)):
            raise web.HTTPForbidden(text='{"error":"No verified MCP delivery for this session"}',
                                    content_type="application/json")
        try:
            path = deliveries.local_file(root, card["path"])
        except (OSError, ValueError, RuntimeError):
            raise web.HTTPConflict(text='{"error":"Attachment changed or missing"}',
                                   content_type="application/json") from None
        # The installer verifies the digest while copying into its private staging area.
        return path, card["sha256"]

    async def _handle_attachment(self, request: web.Request) -> web.StreamResponse:
        root, card = await self._attachment(request.match_info["session_id"], request.match_info["id"])
        stream, status = await asyncio.to_thread(deliveries.checked_file, root, card)
        download = request.query.get("download") == "1"
        contents = request.query.get("contents") == "1"
        headers = {"Cache-Control": "no-store"}
        if not stream:
            return web.json_response(status, headers=headers, status=409 if download or contents else 200)
        with stream:
            if contents:
                if card["kind"] != "mcp_bundle" or download:
                    return web.json_response({"error": "Not a bundle preview"}, status=400)
                try:
                    listing = await asyncio.to_thread(deliveries.archive_contents, stream)
                except (OSError, ValueError, zipfile.BadZipFile):
                    return web.json_response({"error": "Cannot read archive"}, status=409)
                return web.json_response(listing, headers=headers)
            if not download:
                if status["kind"] == "mcp_bundle" and status["verification"] == "verified":
                    job = self._mcp_api.attachment_job(request.match_info["session_id"], status["id"])
                    if job:
                        status["install_job_id"] = job
                return web.json_response(status, headers=headers)
            # Send the same open file that was hashed, even if its path is replaced.
            response = web.StreamResponse(headers={
                **headers, "Content-Disposition": _attachment_disposition(card["name"]),
                "Content-Type": "application/octet-stream", "X-Content-Type-Options": "nosniff",
                "Content-Length": str(card["size"]),
            })
            await response.prepare(request)
            if request.method != "HEAD":
                while chunk := await asyncio.to_thread(stream.read, 256 * 1024):
                    await response.write(chunk)
            await response.write_eof()
            return response

    async def _handle_history(self, request: web.Request) -> web.Response:
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        raw_workflow_run_id = request.query.get("workflow_run_id")
        workflow_run_id = (
            raw_workflow_run_id.strip()
            if isinstance(raw_workflow_run_id, str) and raw_workflow_run_id.strip()
            else None
        )
        if workflow_run_id:
            try:
                run = self._workflow_api._service(session_id).repository.load_run(workflow_run_id)
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=404)
            if run.project_id != session_id:
                return web.json_response({"error": "Run belongs to another Project"}, status=409)
        response_payload: dict[str, Any] = {"session_id": session_id}
        # Resolve against the current registry before yielding. Large project logs
        # must not block health checks or change roots during a workspace switch.
        response_payload["entries"] = await asyncio.to_thread(
            self._read_history, session_id, self._resolve_project_dir(session_id), self.workspace,
            workflow_run_id=workflow_run_id, profile_info=response_payload,
        )
        if workflow_run_id:
            response_payload["workflow_run_id"] = workflow_run_id
        return web.json_response(response_payload)

    async def _handle_chat_context_preview(self, request: web.Request) -> web.Response:
        """Preview the same conversation text used by project promotion."""
        source_session_id = request.match_info.get("session_id", "").strip()
        if not source_session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        entries: list[dict[str, Any]] | None = None
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"error": "expected JSON body"}, status=400)
            raw_entries = body.get("entries") if isinstance(body, dict) else None
            if not isinstance(raw_entries, list):
                return web.json_response({"error": "entries must be a list"}, status=400)
            entries = [entry for entry in raw_entries if isinstance(entry, dict)]
        transcript, message_count = _render_chat_context_attachment(
            source_session_id,
            entries if entries is not None else self._load_history_entries(source_session_id),
        )
        if message_count == 0:
            return web.json_response({"error": "source chat has no messages"}, status=404)
        return web.json_response({
            "source_session_id": source_session_id,
            "content": transcript,
            "message_count": message_count,
        })

    async def _handle_get_config(self, _request: web.Request) -> web.Response:
        config_path = config_loader.get_config_path().expanduser().resolve()
        runtime_config = config_loader.load_config(config_path)
        payload = build_ui_runtime_payload(
            runtime_config,
            projects_root=self.projects_root,
            config_path=config_path,
            persisted=False,
        )
        payload["project_location"] = self._project_location_payload()
        payload["policy"] = host_policy_payload()
        return web.json_response(payload)

    async def _handle_config(self, request: web.Request) -> web.Response:
        """Allow the UI to inspect and update the active runtime config."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)

        if not isinstance(body, dict):
            return web.json_response({"error": "config payload must be an object"}, status=400)

        payload, status = await self._apply_config_update(body)
        return web.json_response(payload, status=status)

    async def _apply_account_runtime(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """A runtime switch from the account API, answered in the ``GET /api/config`` shape."""
        payload, status = await self._apply_config_update(body)
        if status == 200:
            payload["policy"] = host_policy_payload()
        return payload, status

    async def _apply_config_update(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """Validate, save and apply a ``POST /api/config`` body; returns (payload, HTTP status).

        Every runtime change goes through here (settings saves, switching to
        Mira AI on sign-in), so host policy and team locks always apply.
        """
        async with self._runtime_update_lock:
            return await self._apply_config_update_locked(body)

    async def _apply_config_update_locked(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        config_path = config_loader.get_config_path().expanduser().resolve()
        previous_config = config_loader.load_config(config_path)
        runtime_config = previous_config.model_copy(deep=True)
        previous_root = self.projects_root.expanduser().resolve()

        runtime_body = body.get("runtime")
        requests_root_change = "projects_root" in body or (
            isinstance(runtime_body, dict) and "workspace" in runtime_body
        )
        if requests_root_change and not self._custom_project_dirs_allowed():
            return {"error": "project root is managed by server configuration"}, 400

        try:
            next_root, changed = apply_ui_runtime_update(
                runtime_config,
                body,
                current_projects_root=previous_root,
            )
        except PolicyLockedError as exc:
            return {"error": str(exc), "code": exc.code}, 403
        except ValueError as exc:
            return {"error": str(exc)}, 400

        switching = next_root != previous_root
        reload_runtime = self._on_runtime_config_updated
        if switching:
            # Run the same filesystem initialization as gateway startup. A busy
            # agent can defer its own workspace swap until after this request.
            from mira_engine.utils.helpers import sync_workspace_templates

            try:
                sync_workspace_templates(next_root, silent=True)
            except OSError as exc:
                return {
                    "error": f"failed to initialize workspace: {exc}",
                    "projects_root": str(previous_root),
                    "config_path": str(config_path),
                }, 500
            await self._close_active_clients()
            self._sync_project_registry()
            self.project_registry.discover_workspace_projects()

        persisted = False
        if changed:
            # Never make a rejected workspace the bootstrap path on disk. Other
            # settings retain their normal persist-then-reload ordering.
            action = "apply runtime config"
            try:
                if switching and reload_runtime is not None:
                    await reload_runtime(runtime_config, next_root)
                action = "persist workspace config"
                save_ui_runtime_update(
                    runtime_config,
                    body,
                    current_projects_root=previous_root,
                    config_path=config_path,
                )
                persisted = True
                if not switching and reload_runtime is not None:
                    action = "apply runtime config"
                    await reload_runtime(runtime_config, next_root)
            except (Exception, asyncio.CancelledError) as exc:
                logger.exception("Failed to {}", action)
                error = f"failed to {action}: {exc}"
                if switching and reload_runtime is not None:
                    try:
                        await reload_runtime(previous_config, previous_root)
                    except Exception:
                        logger.exception("Failed to restore the previous runtime")
                        error += ". Restart MIRA Engine to restore the saved workspace."
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return {
                    "error": error,
                    "projects_root": str(previous_root),
                    "config_path": str(config_path),
                }, 500

        if switching:
            self.projects_root = next_root
            # Quick chats and their history use workspace, not the project registry.
            # Publish both only after the runtime swap and config save have succeeded.
            self.workspace = next_root
            self._sync_project_registry()
            self.project_registry.discover_workspace_projects()
            self._audit(
                source="ui",
                action="api_projects_root_updated",
                details={"projects_root": str(next_root)},
            )
            logger.info("Projects root updated to {}", next_root)

        payload = build_ui_runtime_payload(
            runtime_config,
            projects_root=self.projects_root,
            config_path=config_path,
            persisted=persisted,
        )
        payload["project_location"] = self._project_location_payload()
        return payload, 200

    async def _handle_interaction_answer(self, request: web.Request) -> web.Response:
        """Resolve one pending ask_user / MCP form / confirmation."""
        interaction_id = request.match_info.get("interaction_id", "").strip()
        if not interaction_id:
            return web.json_response({"error": "interaction_id is required"}, status=400)
        body = await McpHttpApi._json(request)
        if "response" not in body:
            return web.json_response({"error": "response is required"}, status=400)
        if not INTERACTIONS.resolve(interaction_id, body["response"]):
            return web.json_response(
                {"error": "interaction is not pending (expired or already answered)"},
                status=404,
            )
        return web.json_response({"ok": True, "interaction_id": interaction_id})

    async def _apply_mcp_config(self, config: Config) -> None:
        """Hand an MCP server change to the live agent, like a settings save does."""
        if self._on_runtime_config_updated is not None:
            await self._on_runtime_config_updated(config, self.projects_root)

    async def _handle_team_layer(self, request: web.Request) -> web.Response:
        """Mira Server pushes the team layer (config/team_layer.py) here."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(body, dict) or "layer" not in body:
            return web.json_response({"error": "body must be {\"layer\": object or null}"}, status=400)
        try:
            layer = team_layer.parse_layer(body["layer"])
        except team_layer.TeamLayerError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if team_layer.set_team_layer(layer):
            self._audit(source="ui", action="api_team_layer_updated", details=layer.summary())
            logger.info("Team layer updated (revision {})", layer.revision or "-")
            if self._on_runtime_config_updated is not None:
                config_path = config_loader.get_config_path().expanduser().resolve()
                runtime_config = config_loader.load_config(config_path)
                try:
                    await self._on_runtime_config_updated(runtime_config, self.projects_root)
                except Exception as exc:
                    logger.exception("Failed to apply the team layer")
                    return web.json_response({"error": f"failed to apply the team layer: {exc}"}, status=500)
        return web.json_response({"ok": True, "revision": layer.revision})

    async def _handle_subscription_usage(self, _request: web.Request) -> web.Response:
        """Subscription plans' reported usage windows and the team caps on them."""
        return web.json_response(subscription_quota.status())

    @staticmethod
    def _provider_models_response(cache: ModelCache) -> dict[str, Any]:
        return {
            "provider": cache.provider,
            "api_base": cache.api_base,
            "fetched_at": cache.fetched_at,
            "models": [model.config_model for model in cache.models],
            "model_details": [
                {
                    # Provider extras first (Mira AI: family, tier, allowed, recommended, pricing).
                    **model.metadata,
                    "id": model.id,
                    "config_model": model.config_model,
                    "display_name": model.display_name,
                    "context_window_tokens": model.context_window_tokens,
                }
                for model in cache.models
            ],
        }

    async def _handle_provider_models(self, request: web.Request) -> web.Response:
        """Fetch (or read cached) available models for a provider."""
        raw_provider_name = request.match_info.get("name", "").strip()
        if not is_custom_provider_id(raw_provider_name) and find_by_name(raw_provider_name or "_") is None:
            return web.json_response({"error": f"unknown provider: {raw_provider_name}"}, status=400)
        config_path = config_loader.get_config_path().expanduser().resolve()
        runtime_config = config_loader.load_config(config_path)
        provider_name = _resolve_ui_provider_name(runtime_config, raw_provider_name)
        if provider_name is None:
            return web.json_response({"error": f"unknown provider: {raw_provider_name}"}, status=400)

        refresh = request.query.get("refresh", "").lower() in ("1", "true", "yes")

        if not refresh:
            cache = read_model_cache(provider_name, config_path)
            provider_cfg = runtime_config.providers.entry(provider_name)
            if cache_matches_route(cache, provider_name, provider_cfg.api_base if provider_cfg else None):
                payload = self._provider_models_response(cache)
                payload["cached"] = True
                return web.json_response(payload)

        try:
            cache, _ = await fetch_models_to_cache(runtime_config, provider_name, config_path)
        except ModelFetchError as exc:
            return web.json_response({"error": str(exc)}, status=502)
        except Exception as exc:  # noqa: BLE001 - surface as actionable error
            logger.warning("Provider model fetch failed for {}: {}", provider_name, exc)
            return web.json_response({"error": f"model fetch failed: {exc}"}, status=502)

        payload = self._provider_models_response(cache)
        payload["cached"] = False
        return web.json_response(payload)

    async def _handle_provider_test(self, request: web.Request) -> web.Response:
        """Validate provider connectivity using optional transient credentials."""
        raw_provider_name = request.match_info.get("name", "").strip()

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            body = {}
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"error": "request body must be an object"}, status=400)

        config_path = config_loader.get_config_path().expanduser().resolve()
        runtime_config = config_loader.load_config(config_path)
        provider_name = _resolve_ui_provider_name(runtime_config, raw_provider_name)
        provider_cfg = runtime_config.providers.entry(provider_name) if provider_name else None
        if provider_name is None or provider_cfg is None:
            return web.json_response({"error": f"unknown provider: {raw_provider_name}"}, status=400)

        # Apply transient overrides to the in-memory config only (never persisted).
        api_key = body.get("api_key")
        if isinstance(api_key, str) and api_key.strip():
            provider_cfg.api_key = api_key.strip()
        if "api_base" in body:
            api_base = body["api_base"]
            provider_cfg.api_base = None if api_base in (None, "") else str(api_base).strip()

        try:
            cache = await fetch_provider_models(runtime_config, provider_name)
        except ModelFetchError as exc:
            return web.json_response({"ok": False, "message": str(exc)})
        except Exception as exc:  # noqa: BLE001 - report failure to the UI
            return web.json_response({"ok": False, "message": f"connection failed: {exc}"})

        return web.json_response(
            {
                "ok": True,
                "message": "Connection succeeded",
                "model_count": len(cache.models),
            }
        )

    async def _handle_quick_ask(self, request: web.Request) -> web.StreamResponse:
        """Ephemeral side-question chat that never touches session history, memory, or tools."""
        from mira_engine.providers.factory import make_provider
        from mira_engine.security import outbound

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "request body must be an object"}, status=400)

        raw_messages = body.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return web.json_response({"error": "messages must be a non-empty list"}, status=400)
        if len(raw_messages) > 16:
            return web.json_response({"error": "too many messages (max 16)"}, status=400)

        cleaned_messages: list[dict[str, str]] = []
        for item in raw_messages:
            if not isinstance(item, dict):
                return web.json_response({"error": "each message must be an object"}, status=400)
            role = item.get("role")
            content = item.get("content")
            if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
                return web.json_response(
                    {"error": "each message needs role ('user'|'assistant') and non-empty content"},
                    status=400,
                )
            cleaned_messages.append({"role": role, "content": content.strip()[:8000]})

        if cleaned_messages[-1]["role"] != "user":
            return web.json_response({"error": "last message must be from user"}, status=400)

        lang = "zh" if str(body.get("lang") or "").lower().startswith("zh") else "en"
        selected_text = str(body.get("selected_text") or "").strip()[:2000]
        context_excerpt = str(body.get("context_excerpt") or "").strip()[:1500]
        stream = bool(body.get("stream", True))
        sensitive = normalize_sensitivity(body.get("sensitivity")) == SENSITIVE

        if lang == "zh":
            system_lines = [
                "你是 Mira 的轻量侧边快捷问答助手。",
                "请直接、清晰、简洁地回答用户对选中片段的疑问（使用中文，除非用户另行指定）。",
                "本次问答与主会话完全隔离，不会修改任何文件或调用工具。",
            ]
            if selected_text:
                system_lines.append(f"\n用户选中的原文片段：\n\"\"\"\n{selected_text}\n\"\"\"")
            if context_excerpt and context_excerpt != selected_text:
                system_lines.append(f"\n所在局部上下文（仅供参考）：\n\"\"\"\n{context_excerpt}\n\"\"\"")
        else:
            system_lines = [
                "You are Mira's lightweight side-question assistant.",
                "Give a direct, clear, concise answer to the user's question about their selected text.",
                "This side chat is completely isolated from the main conversation and uses no tools.",
            ]
            if selected_text:
                system_lines.append(f"\nSelected text:\n\"\"\"\n{selected_text}\n\"\"\"")
            if context_excerpt and context_excerpt != selected_text:
                system_lines.append(f"\nSurrounding excerpt (for context):\n\"\"\"\n{context_excerpt}\n\"\"\"")

        llm_messages: list[dict[str, Any]] = [
            {"role": "system", "content": "\n".join(system_lines)},
            *cleaned_messages,
        ]

        config_path = config_loader.get_config_path().expanduser().resolve()
        runtime_config = config_loader.load_config(config_path)
        model = runtime_config.agents.defaults.primary_model
        try:
            provider = make_provider(runtime_config, model)
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(exc)}, status=503)

        turn_token = outbound.set_turn(
            TurnScope(
                channel=self.name,
                chat_id="quick-ask",
                sensitivity=SENSITIVE if sensitive else "normal",
            )
        )
        try:
            if not stream:
                resp = await provider.chat(
                    messages=llm_messages,
                    tools=None,
                    model=model,
                    max_tokens=1536,
                    temperature=0.3,
                )
                if resp.finish_reason == "error":
                    return web.json_response({"ok": False, "error": resp.content or "Model request failed"}, status=502)
                return web.json_response({"ok": True, "content": resp.content or "", "model": model})

            sse = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "text/event-stream; charset=utf-8",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
            self._apply_cors_headers(request, sse)
            await sse.prepare(request)

            async def _send_event(payload: dict[str, Any]) -> None:
                chunk = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                await sse.write(chunk)

            streamed_parts: list[str] = []

            async def _on_delta(delta: str) -> None:
                if not delta:
                    return
                streamed_parts.append(delta)
                await _send_event({"delta": delta})

            try:
                if hasattr(provider, "chat_stream"):
                    resp = await provider.chat_stream(
                        messages=llm_messages,
                        tools=None,
                        model=model,
                        max_tokens=1536,
                        temperature=0.3,
                        on_content_delta=_on_delta,
                    )
                else:
                    resp = await provider.chat(
                        messages=llm_messages,
                        tools=None,
                        model=model,
                        max_tokens=1536,
                        temperature=0.3,
                    )
                if resp.finish_reason == "error":
                    await _send_event({"error": resp.content or "Model request failed"})
                else:
                    final_text = resp.content or "".join(streamed_parts)
                    if not streamed_parts and final_text:
                        await _send_event({"delta": final_text})
                    await _send_event({"done": True, "content": final_text, "model": model})
            except (asyncio.CancelledError, ConnectionResetError):
                pass
            except Exception as exc:  # noqa: BLE001
                try:
                    await _send_event({"error": str(exc)})
                except Exception:  # noqa: BLE001
                    pass
            finally:
                try:
                    await sse.write_eof()
                except Exception:  # noqa: BLE001
                    pass
            return sse
        finally:
            outbound.current_turn.reset(turn_token)

    async def _handle_list_profiles(self, _request: web.Request) -> web.Response:
        from mira_engine.profiles import (
            BUILTIN_PROFILE_DESCRIPTIONS,
            BUILTIN_PROFILES,
            DEFAULT_CUSTOM_AGENTS_TEMPLATE_EN,
            DEFAULT_CUSTOM_AGENTS_TEMPLATE_ZH,
            auto_profile_descriptions,
            list_custom_profiles,
        )

        custom = await asyncio.to_thread(list_custom_profiles)
        return web.json_response(
            {
                "builtin": list(BUILTIN_PROFILES),
                "auto_profiles": list(auto_profile_descriptions(custom)),
                "auto_profile_scope": "session",
                "builtin_descriptions": BUILTIN_PROFILE_DESCRIPTIONS,
                "custom": custom,
                "templates": {
                    "zh": DEFAULT_CUSTOM_AGENTS_TEMPLATE_ZH,
                    "en": DEFAULT_CUSTOM_AGENTS_TEMPLATE_EN,
                },
            }
        )

    async def _handle_create_profile(self, request: web.Request) -> web.Response:
        from mira_engine.profiles import save_custom_profile

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "request body must be an object"}, status=400)

        name = body.get("name")
        content = body.get("content")
        description = body.get("description", "")
        slug = body.get("slug")
        if not isinstance(name, str) or not isinstance(content, str):
            return web.json_response({"error": "name and content are required strings"}, status=400)
        if not isinstance(description, str):
            return web.json_response({"error": "description must be a string"}, status=400)
        if slug is not None and not isinstance(slug, str):
            return web.json_response({"error": "slug must be a string"}, status=400)

        try:
            profile = save_custom_profile(
                name=name,
                content=content,
                slug=slug,
                description=description,
                allow_overwrite=False,
            )
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.json_response({"profile": profile}, status=201)

    async def _handle_update_profile(self, request: web.Request) -> web.Response:
        from mira_engine.profiles import get_custom_profile, save_custom_profile

        slug = request.match_info.get("slug", "").strip()
        existing = get_custom_profile(slug)
        if existing is None:
            return web.json_response({"error": f"profile '{slug}' not found"}, status=404)

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "request body must be an object"}, status=400)

        name = body.get("name", existing["name"])
        content = body.get("content", existing["content"])
        description = body.get("description", existing.get("description", ""))
        if not isinstance(name, str) or not isinstance(content, str) or not isinstance(description, str):
            return web.json_response({"error": "name, content, and description must be strings"}, status=400)

        try:
            profile = save_custom_profile(
                name=name,
                content=content,
                slug=existing["slug"],
                description=description,
                allow_overwrite=True,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.json_response({"profile": profile})

    async def _handle_delete_profile(self, request: web.Request) -> web.Response:
        from mira_engine.profiles import CUSTOM_PROFILE_PREFIX, delete_custom_profile

        slug = request.match_info.get("slug", "").strip()
        try:
            deleted = delete_custom_profile(slug)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if not deleted:
            return web.json_response({"error": f"profile '{slug}' not found"}, status=404)
        return web.json_response({"ok": True, "id": f"{CUSTOM_PROFILE_PREFIX}{slug}"})

    async def _handle_feedback_config(self, _request: web.Request) -> web.Response:
        relay = _resolve_feedback_config(self.config)
        return web.json_response({
            "configured": relay.configured,
            "invite_url": relay.feishu_invite_url or None,
        })

    async def _submit_feishu_feedback(
        self,
        relay: _FeedbackRelayConfig,
        payload: dict[str, Any],
    ) -> None:
        await self._post_feishu_webhook(relay, {
            "msg_type": "text",
            "content": {
                "text": _build_feedback_agent_text(
                    payload,
                    mention_open_id=relay.feishu_mention_open_id,
                    mention_name=relay.feishu_mention_name,
                ),
            },
        })

    async def _post_feishu_webhook(
        self,
        relay: _FeedbackRelayConfig,
        body: dict[str, Any],
    ) -> None:
        timestamp_sec = str(int(time.time()))
        body = dict(body)
        if relay.feishu_secret:
            body["timestamp"] = timestamp_sec
            body["sign"] = _feishu_sign(timestamp_sec, relay.feishu_secret)

        # Feedback carries what the user wrote: never send it without verifying the server.
        try:
            await self._post_feishu_webhook_once(relay, body)
        except (ClientError, asyncio.TimeoutError) as exc:
            raise RuntimeError(f"feishu webhook request failed: {exc}") from exc

    async def _post_feishu_webhook_once(self, relay: _FeedbackRelayConfig, body: dict[str, Any]) -> None:
        timeout = ClientTimeout(total=_FEEDBACK_TIMEOUT_SECONDS)
        async with ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.post(
                relay.feishu_webhook_url,
                json=body,
                headers={"Content-Type": "application/json"},
            ) as resp:
                text = await resp.text()
                if not 200 <= resp.status < 300:
                    raise RuntimeError(f"feishu webhook returned {resp.status}")
                if text:
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        parsed = None
                    if isinstance(parsed, dict) and parsed.get("code") not in {None, 0}:
                        raise RuntimeError(
                            f"feishu webhook error {parsed.get('code')}: {parsed.get('msg') or 'unknown'}"
                        )

    async def _handle_feedback(self, request: web.Request) -> web.Response:
        relay = _resolve_feedback_config(self.config)
        if not relay.configured:
            return web.json_response({"error": "not_configured"}, status=503)

        try:
            body = await request.json()
            payload = _sanitize_feedback_payload(body)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

        try:
            await self._submit_feishu_feedback(relay, payload)
        except RuntimeError as exc:
            logger.warning("Failed to submit UI feedback to Feishu: {}", exc)
            return web.json_response({"error": str(exc)}, status=502)

        return web.json_response({
            "ok": True,
            "channel": "feishu",
            "invite_url": relay.feishu_invite_url or None,
        })

    def _workspace_root_for_access(self) -> Path:
        """Return the root path used for workspace access checks."""
        return self.projects_root.expanduser().resolve()

    def _project_storage_mode(self) -> str:
        mode = getattr(self.config, "project_storage", "user_selectable")
        return "managed" if mode == "managed" else "user_selectable"

    def _custom_project_dirs_allowed(self) -> bool:
        return self._project_storage_mode() != "managed"

    def _project_location_payload(self) -> dict[str, Any]:
        return {
            "mode": self._project_storage_mode(),
            "custom_dir_allowed": self._custom_project_dirs_allowed(),
            "default_parent_dir": str(self.project_registry.default_project_parent),
            "workspace_file": str(self._project_workspace_path),
        }

    def _resolve_probe_path(self, raw_path: str) -> tuple[Path | None, str | None]:
        """Resolve a UI-provided data path using agent-like workspace rules."""
        path_text = raw_path.strip()
        if not path_text:
            return None, "path required"

        root = self._workspace_root_for_access()
        candidate = Path(path_text).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            return None, f"invalid path: {exc}"

        if self.restrict_to_workspace:
            try:
                resolved.relative_to(root)
            except ValueError:
                return None, f"path is outside workspace: {root}"
        return resolved, None

    async def _handle_validate_data_path(self, request: web.Request) -> web.Response:
        """Validate whether a server-side data path is visible to the agent."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)

        raw_path = body.get("path") if isinstance(body, dict) else None
        if not isinstance(raw_path, str):
            return web.json_response({"ok": False, "error": "path must be a string"})

        if body.get("purpose") == "experiment_input":
            # A read-only user-facing probe, not an enduring grant. Authority is
            # recorded only when the user creates the experiment Run.
            try:
                resolved = await asyncio.to_thread(resolve_input_path, raw_path)
            except (OSError, ValueError, RuntimeError) as exc:
                return web.json_response({"ok": False, "error": str(exc)})
            return web.json_response({
                "ok": True,
                "kind": "directory" if resolved.is_dir() else "file",
                "resolved_path": str(resolved),
                "outside_workspace": not resolved.is_relative_to(self._workspace_root_for_access().resolve()),
                "restrict_to_workspace": self.restrict_to_workspace,
            })

        resolved, err = self._resolve_probe_path(raw_path)
        if err or resolved is None:
            return web.json_response({"ok": False, "error": err or "invalid path"})

        if not resolved.exists():
            return web.json_response({
                "ok": False,
                "error": "path not found",
                "resolved_path": str(resolved),
            })

        if resolved.is_file():
            try:
                with resolved.open("rb"):
                    pass
            except OSError as exc:
                return web.json_response({
                    "ok": False,
                    "error": f"file is not readable: {exc}",
                    "resolved_path": str(resolved),
                })
            return web.json_response({
                "ok": True,
                "kind": "file",
                "resolved_path": str(resolved),
            })

        if resolved.is_dir():
            try:
                next(resolved.iterdir(), None)
            except OSError as exc:
                return web.json_response({
                    "ok": False,
                    "error": f"directory is not readable: {exc}",
                    "resolved_path": str(resolved),
                })
            return web.json_response({
                "ok": True,
                "kind": "directory",
                "resolved_path": str(resolved),
            })

        return web.json_response({
            "ok": False,
            "error": "path is neither a regular file nor directory",
            "resolved_path": str(resolved),
        })

    async def _handle_plan(self, request: web.Request) -> web.Response:
        """Serve a legacy-compatible read model, never write Run records to a plan."""
        session_id = request.query.get("session_id")
        if not session_id:
            return web.json_response(None)

        project_dir = self._resolve_project_dir(session_id)
        if request.query.get("view") == "saved":
            # Opening and polling projects must not perform a full-disk/Git repair,
            # nor rewrite the user's old plan. Capture the directory before awaiting.
            if project_dir is None:
                return web.json_response(None)

            def _read_saved() -> dict[str, Any] | None:
                from mira_engine.workflows.legacy import read_saved_plan

                plan = read_saved_plan(project_dir)
                if plan is not None:
                    self._attach_experiment_snapshots(project_dir, plan, saved_only=True)
                return plan

            data = await asyncio.to_thread(_read_saved)
        else:
            try:
                data = await asyncio.to_thread(self._load_plan_data, session_id)
            except ValueError as exc:
                logger.warning(str(exc))
                return web.json_response({"error": str(exc)}, status=500)
        if project_dir is not None:
            def _load_workflow_records() -> list[dict[str, Any]]:
                from mira_engine.workflows import JsonWorkflowRepository
                from mira_engine.workflows.experiments import project_experiments
                from mira_engine.workflows.legacy import LegacyProjectImporter, link_legacy_experiments

                repository = JsonWorkflowRepository(project_dir, session_id)
                LegacyProjectImporter(repository).import_if_needed()
                records = project_experiments(repository)
                if data is not None:
                    # Old experiments stay as served from task_plan.json; imported Runs only link to them.
                    records = link_legacy_experiments(data, records)
                return records

            records = await asyncio.to_thread(_load_workflow_records)
            if records:
                data = {**(data or {}), "experiments": [*(data or {}).get("experiments", []), *records]}
        if data is None:
            return web.json_response(None)
        return web.json_response(data)

    async def _handle_plan_contract(self, request: web.Request) -> web.Response:
        """Serve resolved task-plan contract requirements for one project."""
        session_id = (request.query.get("session_id") or "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None or not project_dir.is_dir():
            return web.json_response({"error": "project not found"}, status=404)

        meta = self._ensure_project_meta(project_dir)
        profile = _normalize_agent_profile(meta.get("agent_profile"))
        contract_version = _normalize_contract_version(meta.get("contract_version"))
        contract = get_task_plan_contract(
            profile=profile, contract_version=contract_version
        )
        return web.json_response(contract)

    async def _handle_plan_lint(self, request: web.Request) -> web.Response:
        """Validate and optionally auto-fix a project's task plan."""
        session_id = (request.query.get("session_id") or "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)

        auto_fix = (request.query.get("auto_fix", "1") or "1").strip().lower() not in {"0", "false", "no"}
        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None or not project_dir.is_dir():
            return web.json_response({"error": "project not found"}, status=404)

        result = guard_task_plan_file(project_dir, auto_fix=auto_fix)
        self._audit(
            source="ui",
            action="api_plan_lint",
            session_id=session_id,
            project_dir=project_dir,
            details={
                "auto_fix": auto_fix,
                "ok": result.get("ok"),
                "fixed": result.get("fixed"),
                "blocking": result.get("blocking"),
                "issue_count": len(result.get("issues", [])),
            },
        )
        return web.json_response(result)

    def _project_meta_path(self, project_dir: Path) -> Path:
        return self.project_registry.project_meta_path(project_dir)

    def _is_project_dir(self, project_dir: Path) -> bool:
        return (
            project_dir.is_dir()
            and (
                self.project_registry.is_registered_project_dir(project_dir)
                or self.project_registry.is_legacy_project_dir(project_dir)
            )
        )

    def _load_project_meta(self, project_dir: Path) -> dict[str, Any]:
        return self.project_registry.load_project_meta(project_dir)

    def _default_project_meta(self, project_dir: Path) -> dict[str, Any]:
        project_id = self.project_registry.project_id_for_dir(project_dir) or project_dir.name
        return self.project_registry.default_project_meta(project_id, project_dir)

    def _write_project_meta(self, project_dir: Path, meta: dict[str, Any]) -> None:
        self.project_registry.write_project_meta(project_dir, meta)

    def _ensure_project_meta(self, project_dir: Path) -> dict[str, Any]:
        project_dir = project_dir.expanduser().resolve()
        project_id = self.project_registry.project_id_for_dir(project_dir) or project_dir.name
        try:
            return self.project_registry.ensure_project_meta(project_id, project_dir)
        except ValueError:
            return self.project_registry.ensure_project_meta(
                slugify_project_id(project_id),
                project_dir,
                display_name=project_id,
            )

    def _persist_project_runtime_preferences(
        self,
        project_dir: Path,
        *,
        run_mode: str,
        agent_profile: str,
        contract_version: int | None,
        automation_policy: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Persist runtime preferences for websocket-driven project sessions."""
        project_id = self.project_registry.project_id_for_dir(project_dir) or project_dir.name
        project_dir = self._register_project_dir(project_id, project_dir)
        project_dir.mkdir(parents=True, exist_ok=True)
        meta = self._ensure_project_meta(project_dir)
        changed = False

        if meta.get("run_mode") != run_mode:
            meta["run_mode"] = run_mode
            changed = True
        if meta.get("agent_profile") != agent_profile:
            _set_project_profile(meta, agent_profile)
            changed = True
        if contract_version is not None:
            normalized_contract = _normalize_contract_version(contract_version)
            if _normalize_contract_version(meta.get("contract_version")) != normalized_contract:
                meta["contract_version"] = normalized_contract
                changed = True

        normalized_policy = _normalize_automation_policy(automation_policy)
        if meta.get("automation_policy") != normalized_policy:
            meta["automation_policy"] = normalized_policy
            changed = True

        if changed:
            meta["updated_at"] = f"{datetime.utcnow().isoformat()}Z"
            self._write_project_meta(project_dir, meta)
        return meta

    @staticmethod
    def _project_info(ref: ProjectRef) -> dict[str, Any]:
        """Read only the saved summary. Full artifact and Git recovery belongs to /api/plan."""
        project_id = ref.project_id
        project_dir = ref.project_dir
        meta = ref.metadata
        info: dict[str, Any] = {
            "id": project_id,
            "display_name": str(meta.get("display_name", project_id)),
            "project_dir": str(project_dir),
            "run_mode": str(meta.get("run_mode", PROJECT_META_DEFAULT_RUN_MODE)),
            "agent_profile": str(
                meta.get("agent_profile", PROJECT_META_DEFAULT_AGENT_PROFILE)
            ),
            "contract_version": int(
                _normalize_contract_version(meta.get("contract_version"))
            ),
            "automation_policy": _normalize_automation_policy(
                meta.get("automation_policy")
            ),
            "has_meta": True,
        }
        if info["agent_profile"] == "auto" and meta.get("manual_agent_profile"):
            info["manual_agent_profile"] = meta["manual_agent_profile"]
        plan_file = project_dir / PLAN_FILENAME
        if plan_file.is_file():
            try:
                plan = json.loads(plan_file.read_text(encoding="utf-8"))
                if not isinstance(plan, dict):
                    raise ValueError(f"Unexpected non-object JSON in {plan_file}")
                info["title"] = plan.get("title", "")
                info["status"] = plan.get("status", "in_progress")
                info["core_question"] = plan.get("core_question", "")
                info["started_at"] = plan.get("started_at", "")
                info["has_plan"] = True
            except (ValueError, json.JSONDecodeError, OSError):
                info["has_plan"] = False
        else:
            info["has_plan"] = False
        return info

    async def _handle_list_projects(self, _request: web.Request) -> web.Response:
        """List registered projects and projects discovered in the current workspace."""
        refs = self.project_registry.list_projects()
        # Discovery updates the registry. Only pass resolved references to the worker
        # so slow plan reads cannot starve config, health checks or WebSocket frames.
        projects = await asyncio.to_thread(lambda: [self._project_info(ref) for ref in refs])
        return web.json_response({"projects": projects})

    async def _organization_json_body(self, request: web.Request) -> dict[str, Any] | None:
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return None
        return body if isinstance(body, dict) else None

    async def _handle_organization(self, _request: web.Request) -> web.Response:
        return web.json_response(self.organization_store.snapshot())

    async def _handle_create_folder(self, request: web.Request) -> web.Response:
        body = await self._organization_json_body(request)
        if body is None:
            return web.json_response({"error": "invalid JSON object"}, status=400)
        try:
            folder = self.organization_store.create_folder(body.get("name"), body.get("kind"))
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(folder, status=201)

    async def _handle_rename_folder(self, request: web.Request) -> web.Response:
        body = await self._organization_json_body(request)
        if body is None:
            return web.json_response({"error": "invalid JSON object"}, status=400)
        folder_id = request.match_info.get("folder_id", "")
        try:
            folder = self.organization_store.rename_folder(folder_id, body.get("name"))
        except KeyError:
            return web.json_response({"error": "folder not found"}, status=404)
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(folder)

    async def _handle_delete_folder(self, request: web.Request) -> web.Response:
        folder_id = request.match_info.get("folder_id", "")
        try:
            self.organization_store.delete_folder(folder_id)
        except KeyError:
            return web.json_response({"error": "folder not found"}, status=404)
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"deleted": True, "folder_id": folder_id})

    async def _handle_assign_folder(self, request: web.Request) -> web.Response:
        body = await self._organization_json_body(request)
        if body is None:
            return web.json_response({"error": "invalid JSON object"}, status=400)
        kind = request.match_info.get("kind", "")
        item_id = request.match_info.get("item_id", "")
        snapshot = self.organization_store.snapshot()
        if kind == "chat":
            exists = any(chat.get("id") == item_id for chat in snapshot["chats"])
            if not exists:
                try:
                    self.organization_store.upsert_chats([{"id": item_id, "title": ""}])
                    exists = True
                except (OSError, ValueError):
                    exists = False
        elif kind == "project":
            exists = self._resolve_project_dir(item_id) is not None
        else:
            return web.json_response({"error": "kind must be chat or project"}, status=400)
        if not exists:
            return web.json_response({"error": f"{kind} not found"}, status=404)
        try:
            self.organization_store.assign(kind, item_id, body.get("folder_id"))
        except KeyError:
            return web.json_response({"error": "folder not found"}, status=404)
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"kind": kind, "item_id": item_id, "folder_id": body.get("folder_id")})

    async def _handle_import_chats(self, request: web.Request) -> web.Response:
        body = await self._organization_json_body(request)
        if body is None:
            return web.json_response({"error": "invalid JSON object"}, status=400)
        try:
            chats = self.organization_store.upsert_chats(body.get("chats"))
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"chats": chats})

    async def _handle_update_chat(self, request: web.Request) -> web.Response:
        body = await self._organization_json_body(request)
        if body is None:
            return web.json_response({"error": "invalid JSON object"}, status=400)
        chat_id = request.match_info.get("chat_id", "")
        try:
            chat = self.organization_store.update_chat(
                chat_id,
                title=body.get("title") if "title" in body else None,
                touch=body.get("touch") is True,
            )
        except KeyError:
            return web.json_response({"error": "chat not found"}, status=404)
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(chat)

    async def _handle_delete_chat(self, request: web.Request) -> web.Response:
        """Remove a chat from the list; with ``delete_files=1`` also delete its folder."""
        chat_id = request.match_info.get("chat_id", "")
        files_deleted = False
        if request.query.get("delete_files") == "1":
            # Files go first: if that fails the chat stays listed and the user can retry.
            try:
                folder = self._chat_folder(chat_id)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            if self.project_registry.project_id_for_dir(folder) is not None:
                return web.json_response({"error": "folder belongs to a project"}, status=409)
            if folder.is_dir():
                try:
                    await asyncio.to_thread(shutil.rmtree, folder)
                except OSError as exc:
                    logger.warning("Failed to delete chat folder {}: {}", folder, exc)
                    return web.json_response({"error": f"could not delete {folder}: {exc}"}, status=500)
                files_deleted = True
                self._audit(
                    source="ui",
                    action="api_chat_files_deleted",
                    session_id=chat_id,
                    details={"chat_dir": str(folder)},
                )
        try:
            self.organization_store.delete_chat(chat_id)
        except KeyError:
            return web.json_response({"error": "chat not found"}, status=404)
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"deleted": True, "chat_id": chat_id, "files_deleted": files_deleted})

    async def _handle_create_project(self, request: web.Request) -> web.Response:
        """Create/register a project in the workspace file."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        raw_display_name = body.get("display_name") or body.get("name") or body.get("title")
        display_name = raw_display_name.strip() if isinstance(raw_display_name, str) else ""
        raw_project_id = body.get("project_id") or body.get("id")
        project_id = raw_project_id.strip() if isinstance(raw_project_id, str) else ""
        if not project_id:
            project_id = slugify_project_id(display_name)

        try:
            project_id = validate_project_id(project_id)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        project_dir = body.get("project_dir")
        project_parent_dir = body.get("project_parent_dir")
        if not self._custom_project_dirs_allowed():
            project_dir = None
            project_parent_dir = None
        else:
            if project_dir is not None and not isinstance(project_dir, str):
                return web.json_response({"error": "project_dir must be a string"}, status=400)
            if project_parent_dir is not None and not isinstance(project_parent_dir, str):
                return web.json_response({"error": "project_parent_dir must be a string"}, status=400)

        # A project folder in the vault becomes read-write and private, so the
        # user has to agree first; the rest of the vault stays closed.
        from mira_engine.security import vault

        target = None
        if project_dir:
            target = vault.resolve(project_dir)
        elif project_parent_dir:
            target = vault.resolve(Path(project_parent_dir) / project_id)
        vault_root = vault.root_of(target) if target is not None else None
        if vault_root is not None:
            if target == vault_root:
                return web.json_response({"error": f"{vault_root} is a whole vault folder; choose a folder inside it"},
                                         status=400)
            if body.get("vault_consent") is not True:
                return web.json_response({
                    "error": f"{target} is in the vault {vault_root}",
                    "code": "vault_consent_required",
                    "vault": str(vault_root),
                    "project_dir": str(target),
                }, status=409)

        try:
            ref = self.project_registry.create_project(
                project_id=project_id,
                display_name=display_name or project_id,
                project_dir=project_dir,
                project_parent_dir=project_parent_dir,
                allow_existing_dir=body.get("allow_existing_dir") is True,
            )
        except ProjectDirectoryExistsError as exc:
            return web.json_response({
                "error": str(exc),
                "code": "project_directory_exists",
                "project_dir": str(exc.project_dir),
            }, status=409)
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except (OSError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

        if vault_root is not None:
            from mira_engine.security.outbound import grant_vault_project

            grant_vault_project(ref.project_dir)
            self._audit(source="ui", action="api_vault_project_granted", project_dir=ref.project_dir,
                        details={"vault": str(vault_root)})
        meta = self._ensure_project_meta(ref.project_dir)
        changed = False
        if vault_root is not None:
            meta["sensitivity"] = SENSITIVE
            changed = True
        run_mode = body.get("run_mode")
        if isinstance(run_mode, str):
            meta["run_mode"] = _normalize_run_mode(run_mode)
            changed = True
        agent_profile = body.get("agent_profile")
        if isinstance(agent_profile, str):
            _set_project_profile(meta, _normalize_agent_profile(agent_profile))
            changed = True
        contract_version = body.get("contract_version")
        if isinstance(contract_version, int):
            meta["contract_version"] = _normalize_contract_version(contract_version)
            changed = True
        automation_policy = body.get("automation_policy")
        if isinstance(automation_policy, (dict, type(None))):
            meta["automation_policy"] = _normalize_automation_policy(automation_policy)
            changed = True
        if changed:
            meta["updated_at"] = f"{datetime.utcnow().isoformat()}Z"
            self._write_project_meta(ref.project_dir, meta)
            self.project_registry.save()

        self._audit(
            source="ui",
            action="api_project_created",
            session_id=ref.project_id,
            project_dir=ref.project_dir,
            details={
                "display_name": meta.get("display_name"),
                "storage_mode": self._project_storage_mode(),
            },
        )

        created = ProjectRef(ref.project_id, ref.project_dir, meta)
        return web.json_response(self._project_info(created), status=201)

    async def _handle_project_meta(self, request: web.Request) -> web.Response:
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)

        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None or not self._is_project_dir(project_dir):
            return web.json_response({"error": "project not found"}, status=404)

        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        has_display_name = "display_name" in body
        has_run_mode = "run_mode" in body
        has_agent_profile = "agent_profile" in body
        has_contract_version = "contract_version" in body
        has_automation_policy = "automation_policy" in body
        has_sensitivity = "sensitivity" in body
        if not any((
            has_display_name,
            has_run_mode,
            has_agent_profile,
            has_contract_version,
            has_automation_policy,
            has_sensitivity,
        )):
            return web.json_response(
                {
                    "error": (
                        "at least one of display_name/run_mode/agent_profile/"
                        "contract_version/automation_policy/sensitivity is required"
                    )
                },
                status=400,
            )
        if has_sensitivity and body.get("sensitivity") != SENSITIVE:
            # A private project stays private; there is no way back.
            return web.json_response({"error": "sensitivity can only be set to \"sensitive\""}, status=400)

        display_name = body.get("display_name")
        if has_display_name and not isinstance(display_name, str):
            return web.json_response(
                {"error": "display_name must be a string"}, status=400
            )

        run_mode = body.get("run_mode")
        if has_run_mode and not isinstance(run_mode, str):
            return web.json_response({"error": "run_mode must be a string"}, status=400)

        agent_profile = body.get("agent_profile")
        if has_agent_profile and not isinstance(agent_profile, str):
            return web.json_response(
                {"error": "agent_profile must be a string"}, status=400
            )

        contract_version = body.get("contract_version")
        if has_contract_version and not isinstance(contract_version, int):
            return web.json_response(
                {"error": "contract_version must be an integer"}, status=400
            )

        automation_policy = body.get("automation_policy")
        if has_automation_policy and not isinstance(automation_policy, (dict, type(None))):
            return web.json_response(
                {"error": "automation_policy must be an object or null"}, status=400
            )

        meta = self._ensure_project_meta(project_dir)
        if has_display_name:
            meta["display_name"] = (display_name or "").strip() or session_id
        if has_run_mode:
            meta["run_mode"] = _normalize_run_mode(run_mode)
        if has_agent_profile:
            _set_project_profile(meta, _normalize_agent_profile(agent_profile))
        if has_contract_version:
            meta["contract_version"] = _normalize_contract_version(contract_version)
        if has_automation_policy:
            meta["automation_policy"] = _normalize_automation_policy(automation_policy)
        if has_sensitivity:
            meta["sensitivity"] = SENSITIVE
            mark_private(project_dir=project_dir)  # the engine's own record; project.json is the agent's to edit
        meta["updated_at"] = f"{datetime.utcnow().isoformat()}Z"
        self._write_project_meta(project_dir, meta)

        self._audit(
            source="ui",
            action="api_project_meta_updated",
            session_id=session_id,
            project_dir=project_dir,
            details={
                "display_name": meta.get("display_name"),
                "run_mode": meta.get("run_mode"),
                "agent_profile": meta.get("agent_profile"),
                "contract_version": meta.get("contract_version"),
                "automation_policy": meta.get("automation_policy"),
            },
        )
        return web.json_response(
            {
                "id": session_id,
                "display_name": meta.get("display_name"),
                "run_mode": meta.get("run_mode"),
                "agent_profile": meta.get("agent_profile"),
                "contract_version": meta.get("contract_version"),
                "automation_policy": meta.get("automation_policy"),
                "meta": meta,
            }
        )

    async def _handle_delete_project(self, request: web.Request) -> web.Response:
        """Delete a project directory from disk."""
        session_id = request.query.get("session_id")
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)

        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None or not project_dir.is_dir():
            self._audit(
                source="ui",
                action="api_delete_project_missing",
                session_id=session_id,
                details={"reason": "not found"},
            )
            return web.json_response({"deleted": False, "removed": False, "reason": "not found"})

        try:
            self._audit(
                source="ui",
                action="api_delete_project_requested",
                session_id=session_id,
                project_dir=project_dir,
            )
            await asyncio.to_thread(shutil.rmtree, project_dir)
            self._session_managers.pop(project_dir.resolve(), None)
            self._drop_project_dir_registration(session_id)
            try:
                self.organization_store.remove_project(session_id)
            except OSError as exc:
                logger.warning("Failed to clean organization mapping for {}: {}", session_id, exc)
            self._client_project_dirs.pop(session_id, None)
            self._audit(
                source="ui",
                action="api_delete_project_completed",
                session_id=session_id,
            )
            logger.info("Deleted project directory: {}", project_dir)
            return web.json_response({"deleted": True, "removed": True})
        except OSError as exc:
            self._audit(
                source="ui",
                action="api_delete_project_failed",
                session_id=session_id,
                details={"error": self._preview(str(exc), limit=400)},
            )
            logger.warning("Failed to delete {}: {}", project_dir, exc)
            return web.json_response({"error": str(exc)}, status=500)

    async def _handle_remove_project(self, request: web.Request) -> web.Response:
        """Remove a project from the UI registry without deleting local files."""
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        try:
            session_id = validate_project_id(session_id)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        project_dir = self._resolve_project_dir(session_id)
        self._audit(
            source="ui",
            action="api_remove_project_requested",
            session_id=session_id,
            project_dir=project_dir,
        )
        try:
            self._drop_project_dir_registration(session_id, hide=True)
            try:
                self.organization_store.remove_project(session_id)
            except OSError as exc:
                logger.warning("Failed to clean organization mapping for {}: {}", session_id, exc)
            self._client_project_dirs.pop(session_id, None)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        self._audit(
            source="ui",
            action="api_remove_project_completed",
            session_id=session_id,
            project_dir=project_dir,
            details={"files_preserved": True},
        )
        return web.json_response({"deleted": False, "removed": True})

    async def _handle_list_project_files(self, request: web.Request) -> web.Response:
        """List files under projects_root/<session_id> for the UI resource explorer."""
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)

        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None or not project_dir.is_dir():
            return web.json_response({"error": "project not found"}, status=404)

        files, truncated = await asyncio.to_thread(_collect_project_file_entries, project_dir)
        return web.json_response({
            "session_id": session_id,
            "files": files,
            "truncated": truncated,
        })

    async def _save_uploads(
        self,
        request: web.Request,
        upload_dir: Path,
        *,
        relative_to: Path | None = None,
    ) -> tuple[list[dict[str, Any]], web.Response | None]:
        """Write the request's ``files`` parts into *upload_dir*, never overwriting.

        Browser folder uploads keep their relative paths. Returned paths are
        relative to *relative_to*, or absolute without it.
        """
        try:
            multipart = await request.multipart()
        except Exception:
            return [], web.json_response({"error": "expected multipart/form-data"}, status=400)
        uploaded: list[dict[str, Any]] = []
        created_paths: list[Path] = []
        total_bytes = 0

        def _cleanup_created() -> None:
            for p in reversed(created_paths):
                p.unlink(missing_ok=True)

        while True:
            part = await multipart.next()
            if part is None:
                break
            if part.name != "files" or not part.filename:
                await part.release()
                continue
            if len(uploaded) >= _MAX_UPLOAD_FILES:
                await part.release()
                _cleanup_created()
                return [], web.json_response({"error": f"too many files (limit {_MAX_UPLOAD_FILES})"}, status=400)
            destination = _resolve_upload_destination(upload_dir, part.filename, preserve_relative_path=True)
            if destination is None:
                await part.release()
                _cleanup_created()
                return [], web.json_response({"error": f"unsafe upload path: {part.filename}"}, status=400)
            size = 0
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("wb") as f:
                    created_paths.append(destination)
                    while chunk := await part.read_chunk():
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_UPLOAD_TOTAL_BYTES:
                            f.close()
                            await part.release()
                            _cleanup_created()
                            return [], web.json_response(
                                {"error": f"upload exceeds size limit ({_MAX_UPLOAD_TOTAL_BYTES} bytes)"},
                                status=413,
                            )
                        f.write(chunk)
                        size += len(chunk)
            except OSError as exc:
                _cleanup_created()
                logger.warning("Failed to write uploaded file {}: {}", destination, exc)
                return [], web.json_response({"error": str(exc)}, status=500)
            uploaded.append({
                "name": destination.name,
                "path": destination.relative_to(relative_to).as_posix() if relative_to else str(destination),
                "size": size,
            })
        if not uploaded:
            return [], web.json_response({"error": "no files uploaded"}, status=400)
        return uploaded, None

    async def _upload_into_project_folder(
        self, request: web.Request, session_id: str, folder: str
    ) -> web.Response:
        """Upload into a folder of the project chosen in the explorer ('' is the project root)."""
        project_dir = self._resolve_project_dir(session_id, create=True)
        if project_dir is None:
            return web.json_response({"error": "project not found"}, status=404)
        root = project_dir.resolve()
        upload_dir = (root / folder.strip().strip("/\\")).resolve()
        if upload_dir != root and root not in upload_dir.parents:
            return web.json_response({"error": "dir is outside the project"}, status=400)
        if upload_dir.exists() and not upload_dir.is_dir():
            return web.json_response({"error": "dir is not a folder"}, status=400)
        try:
            upload_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        uploaded, error = await self._save_uploads(request, upload_dir, relative_to=root)
        if error is not None:
            return error
        relative_dir = upload_dir.relative_to(root).as_posix()
        self._audit(
            source="ui",
            action="api_project_files_uploaded",
            session_id=session_id,
            project_dir=project_dir,
            details={
                "dir": relative_dir,
                "count": len(uploaded),
                "files": [item["path"] for item in uploaded],
            },
        )
        return web.json_response({
            "session_id": session_id,
            "dir": "" if relative_dir == "." else relative_dir,
            "uploaded": uploaded,
            "extracted": [],
        })

    async def _handle_fs_upload(self, request: web.Request) -> web.Response:
        """Upload into a folder the explorer is browsing (Quick Chat), under the user's home or workspace."""
        directory, error = self._resolve_browse_path(request.query.get("dir", ""))
        if error is not None:
            return error
        if directory.exists() and not directory.is_dir():
            return web.json_response({"error": "dir is not a folder"}, status=400)
        try:
            # A new chat's folder may not exist before its first turn.
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        uploaded, error = await self._save_uploads(request, directory)
        if error is not None:
            return error
        self._audit(
            source="ui",
            action="api_fs_files_uploaded",
            details={"dir": str(directory), "count": len(uploaded), "files": [item["path"] for item in uploaded]},
        )
        return web.json_response({"dir": str(directory), "uploaded": uploaded})

    async def _handle_upload_project_files(self, request: web.Request) -> web.Response:
        """Upload files into projects_root/<session_id>/data for web clients.

        With ``dir`` (a folder relative to the project, '' for its root) files
        go there instead, and ``target`` is ignored.
        """
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        if "dir" in request.query:
            return await self._upload_into_project_folder(request, session_id, request.query["dir"])
        target = (request.query.get("target") or "data").strip().lower()
        if target not in {"data", "references"}:
            return web.json_response(
                {"error": "target must be one of: data, references"}, status=400
            )

        try:
            multipart = await request.multipart()
        except Exception:
            return web.json_response({"error": "expected multipart/form-data"}, status=400)

        project_dir = self._resolve_project_dir(session_id, create=True)
        if project_dir is None:
            return web.json_response({"error": "project not found"}, status=404)
        upload_dir = project_dir / target
        try:
            upload_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("Failed to create upload directory {}: {}", upload_dir, exc)
            return web.json_response({"error": str(exc)}, status=500)

        uploaded: list[dict[str, Any]] = []
        extracted: list[dict[str, Any]] = []
        created_paths: list[Path] = []
        total_bytes = 0

        def _cleanup_created() -> None:
            for p in reversed(created_paths):
                p.unlink(missing_ok=True)

        while True:
            part = await multipart.next()
            if part is None:
                break
            if part.name != "files":
                await part.release()
                continue
            if not part.filename:
                await part.release()
                continue
            if len(uploaded) >= _MAX_UPLOAD_FILES:
                await part.release()
                _cleanup_created()
                return web.json_response(
                    {"error": f"too many files (limit {_MAX_UPLOAD_FILES})"},
                    status=400,
                )

            preserve_relative_path = target == "data"
            destination = _resolve_upload_destination(
                upload_dir,
                part.filename,
                preserve_relative_path=preserve_relative_path,
            )
            if destination is None:
                await part.release()
                if preserve_relative_path:
                    _cleanup_created()
                    return web.json_response(
                        {"error": f"unsafe upload path: {part.filename}"},
                        status=400,
                    )
                continue
            if target == "references":
                suffix = destination.suffix.lower()
                if suffix not in {".pdf", ".zip"}:
                    await part.release()
                    _cleanup_created()
                    return web.json_response(
                        {
                            "error": (
                                "references uploads only support .pdf and .zip files"
                            )
                        },
                        status=400,
                    )

            size = 0
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("wb") as f:
                    created_paths.append(destination)
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_UPLOAD_TOTAL_BYTES:
                            f.close()
                            await part.release()
                            _cleanup_created()
                            return web.json_response(
                                {"error": f"upload exceeds size limit ({_MAX_UPLOAD_TOTAL_BYTES} bytes)"},
                                status=413,
                            )
                        f.write(chunk)
                        size += len(chunk)
            except OSError as exc:
                _cleanup_created()
                logger.warning("Failed to write uploaded file {}: {}", destination, exc)
                return web.json_response({"error": str(exc)}, status=500)

            uploaded.append({
                "name": destination.name,
                "path": destination.relative_to(project_dir).as_posix(),
                "size": size,
            })
            if target == "references" and destination.suffix.lower() == ".zip":
                try:
                    extracted.extend(
                        await asyncio.to_thread(
                            _extract_zip_into_references, destination, upload_dir, project_dir
                        )
                    )
                except ValueError as exc:
                    _cleanup_created()
                    return web.json_response({"error": str(exc)}, status=400)
                except OSError as exc:
                    _cleanup_created()
                    logger.warning(
                        "Failed to extract reference archive {}: {}",
                        destination,
                        exc,
                    )
                    return web.json_response({"error": str(exc)}, status=500)

        if not uploaded:
            return web.json_response({"error": "no files uploaded"}, status=400)

        self._audit(
            source="ui",
            action="api_project_files_uploaded",
            session_id=session_id,
            project_dir=project_dir,
            details={
                "target": target,
                "count": len(uploaded),
                "files": [item.get("path", "") for item in uploaded],
                "extracted": [item.get("path", "") for item in extracted],
            },
        )

        return web.json_response({
            "session_id": session_id,
            "target": target,
            "uploaded": uploaded,
            "extracted": extracted,
        })

    async def _handle_project_knowledge(self, request: web.Request) -> web.Response:
        """Read or replace the knowledge bases attached to a project."""
        session_id = request.match_info.get("session_id", "").strip()
        project_dir = self._resolve_project_dir(session_id) if session_id else None
        if project_dir is None or not self._is_project_dir(project_dir):
            return web.json_response({"error": "project not found"}, status=404)
        meta = self._ensure_project_meta(project_dir)
        if request.method == "PUT":
            try:
                body = await request.json()
            except (json.JSONDecodeError, TypeError):
                return web.json_response({"error": "invalid JSON"}, status=400)
            raw = body.get("knowledge_bases") if isinstance(body, dict) else None
            if not isinstance(raw, list):
                return web.json_response({"error": "knowledge_bases must be a list"}, status=400)
            kb_ids = clean_kb_ids(raw)
            known = {kb.id for kb in self._knowledge.store.list()}
            unknown = [kb_id for kb_id in kb_ids if kb_id not in known]
            if unknown:
                return web.json_response({"error": f"unknown knowledge bases: {', '.join(unknown)}"}, status=400)
            meta[PROJECT_META_KEY] = kb_ids
            meta["updated_at"] = f"{datetime.utcnow().isoformat()}Z"
            self._write_project_meta(project_dir, meta)
            self._audit(
                source="ui", action="project_knowledge_updated", session_id=session_id,
                project_dir=project_dir, details={"knowledge_bases": kb_ids},
            )
        return web.json_response({"session_id": session_id, "knowledge_bases": clean_kb_ids(meta.get(PROJECT_META_KEY))})

    async def _handle_attach_chat_context(self, request: web.Request) -> web.Response:
        """Save a Quick Chat transcript as a readable project context file."""
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "expected JSON body"}, status=400)
        source_session_id = _string_value(
            body.get("source_session_id") if isinstance(body, dict) else None
        )
        if not source_session_id:
            return web.json_response({"error": "source_session_id required"}, status=400)
        if source_session_id == session_id:
            return web.json_response(
                {"error": "source session must differ from project session"}, status=400
            )

        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None or not project_dir.is_dir():
            return web.json_response({"error": "project not found"}, status=404)

        raw_entries = body.get("entries") if isinstance(body, dict) else None
        if raw_entries is not None and not isinstance(raw_entries, list):
            return web.json_response({"error": "entries must be a list"}, status=400)
        entries = (
            [entry for entry in raw_entries if isinstance(entry, dict)]
            if isinstance(raw_entries, list)
            else self._load_history_entries(source_session_id)
        )
        transcript, message_count = _render_chat_context_attachment(
            source_session_id,
            entries,
        )
        if message_count == 0:
            return web.json_response({"error": "source chat has no messages"}, status=404)

        source_slug = slugify_project_id(source_session_id)[:48]
        source_hash = hashlib.sha256(source_session_id.encode("utf-8")).hexdigest()[:8]
        context_dir = project_dir / "context"
        destination = context_dir / f"quick-chat-{source_slug}-{source_hash}.md"
        try:
            context_dir.mkdir(parents=True, exist_ok=True)
            destination.write_text(transcript, encoding="utf-8")
        except OSError as exc:
            logger.warning("Failed to save chat context {}: {}", destination, exc)
            return web.json_response({"error": str(exc)}, status=500)

        relative_path = destination.relative_to(project_dir).as_posix()
        self._audit(
            source="ui",
            action="api_project_chat_context_attached",
            session_id=session_id,
            project_dir=project_dir,
            details={
                "source_session_id": source_session_id,
                "path": relative_path,
                "message_count": message_count,
            },
        )
        return web.json_response({
            "session_id": session_id,
            "source_session_id": source_session_id,
            "path": relative_path,
            "message_count": message_count,
        }, status=201)

    async def _handle_project_artifact(self, request: web.Request) -> web.Response:
        """Serve a project file under projects_root/<session_id> by relative path."""
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)

        rel_path = request.query.get("path", "").strip()
        if not rel_path:
            return web.json_response({"error": "path required"}, status=400)

        project_dir = self._resolve_project_dir(session_id)
        if project_dir is None or not project_dir.is_dir():
            return web.json_response({"error": "project not found"}, status=404)

        candidate = (project_dir / rel_path).resolve()
        try:
            candidate.relative_to(project_dir)
        except ValueError:
            return web.json_response({"error": "invalid artifact path"}, status=400)

        if not candidate.is_file():
            return web.json_response({"error": "artifact not found"}, status=404)

        if request.query.get("download") == "1":
            # The UI and engine are usually different origins, where the
            # browser ignores <a download>, so the header has to ask for it.
            return web.FileResponse(
                candidate,
                headers={"Content-Disposition": _attachment_disposition(candidate.name)},
            )
        if is_deck_file(candidate):
            return deck_response(candidate, edit=request.query.get("mode") == "edit")
        return web.FileResponse(candidate)

    async def _handle_chat_workdir(self, request: web.Request) -> web.Response:
        """Where a Quick Chat keeps its files; the folder may not exist before the first turn."""
        chat_id = request.match_info.get("chat_id", "")
        try:
            path = self._chat_folder(chat_id)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({
            "chat_id": chat_id,
            "path": str(path),
            "exists": path.is_dir(),
            "home": str(self._browse_roots()[0]),
        })

    async def _handle_fs_list(self, request: web.Request) -> web.Response:
        """List one folder under the user's home (or the workspace) for the explorer."""
        directory, error = self._resolve_browse_path(request.query.get("path", ""))
        if error is not None:
            return error
        if not directory.is_dir():
            return web.json_response({"error": "directory not found"}, status=404)
        try:
            entries, truncated = await asyncio.to_thread(
                _list_directory, directory, show_hidden=request.query.get("hidden") == "1"
            )
        except PermissionError:
            return web.json_response({"error": "permission denied"}, status=403)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        roots = self._browse_roots()
        return web.json_response({
            "path": str(directory),
            "parent": None if directory in roots else str(directory.parent),
            "home": str(roots[0]),
            "entries": entries,
            "truncated": truncated,
        })

    async def _handle_fs_file(self, request: web.Request) -> web.StreamResponse:
        """Serve a file under the user's home (or the workspace) for preview or download."""
        candidate, error = self._resolve_browse_path(request.query.get("path", ""))
        if error is not None:
            return error
        if not candidate.is_file():
            return web.json_response({"error": "file not found"}, status=404)
        if request.query.get("download") == "1":
            return web.FileResponse(
                candidate,
                headers={"Content-Disposition": _attachment_disposition(candidate.name)},
            )
        if is_deck_file(candidate):
            return deck_response(candidate, edit=request.query.get("mode") == "edit")
        return web.FileResponse(candidate)

    def _skill_plugin_manager(self, session_id: str) -> SkillPluginManager:
        # Skills are managed at a single global scope. The UI sends a sentinel
        # session id so plugins can be listed/installed without first selecting
        # a project; route it to the global workspace (plugins + global state
        # already live there regardless of the manager's workspace argument).
        if session_id == _GLOBAL_SKILLS_SESSION_ID:
            return SkillPluginManager(get_workspace_path(None))
        project_dir = self._resolve_project_dir(session_id, create=True)
        if project_dir is None:
            raise SkillPluginError(f"project not found: {session_id}")
        return SkillPluginManager(project_dir)

    async def _handle_skill_plugins_list(self, request: web.Request) -> web.Response:
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        manager = self._skill_plugin_manager(session_id)
        return web.json_response({"plugins": manager.list_plugins()})

    async def _handle_skill_plugins_install(self, request: web.Request) -> web.Response:
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        if refusal := plugin_install_refusal():
            return refusal
        manager = self._skill_plugin_manager(session_id)

        content_type = request.headers.get("Content-Type", "").lower()
        try:
            if content_type.startswith("multipart/form-data"):
                multipart = await request.multipart()
                zip_path: Path | None = None
                zip_name: str | None = None
                while True:
                    part = await multipart.next()
                    if part is None:
                        break
                    if part.name != "zip":
                        await part.release()
                        continue
                    if not part.filename:
                        await part.release()
                        continue
                    zip_name = part.filename
                    with tempfile.NamedTemporaryFile(
                        prefix="skill-plugin-",
                        suffix=".zip",
                        delete=False,
                    ) as tmp:
                        while True:
                            chunk = await part.read_chunk()
                            if not chunk:
                                break
                            tmp.write(chunk)
                        zip_path = Path(tmp.name)
                if zip_path is None:
                    return web.json_response({"error": "zip file field 'zip' is required"}, status=400)
                try:
                    installed = manager.install_from_zip(zip_path, archive_name_hint=zip_name)
                finally:
                    try:
                        zip_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            else:
                try:
                    body = await request.json()
                except (json.JSONDecodeError, TypeError):
                    return web.json_response({"error": "invalid JSON"}, status=400)
                source_path = body.get("path") if isinstance(body, dict) else None
                if not isinstance(source_path, str) or not source_path.strip():
                    return web.json_response({"error": "directory path is required"}, status=400)
                installed = manager.install_from_directory(Path(source_path))
        except SkillPluginError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.json_response({
            "installed": installed,
            "plugins": manager.list_plugins(),
        })

    async def _handle_skill_plugins_state(self, request: web.Request) -> web.Response:
        session_id = request.match_info.get("session_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return web.json_response({"error": "invalid JSON"}, status=400)

        scope = body.get("scope")
        target_type = body.get("target_type")
        plugin_id = body.get("plugin_id")
        enabled = body.get("enabled")
        target_id = body.get("target_id")
        if not isinstance(enabled, bool):
            return web.json_response({"error": "enabled must be a boolean"}, status=400)

        manager = self._skill_plugin_manager(session_id)
        try:
            manager.set_enabled(
                scope=scope,
                plugin_id=plugin_id,
                target_type=target_type,
                enabled=enabled,
                target_id=target_id,
            )
        except SkillPluginError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.json_response({"plugins": manager.list_plugins()})

    async def _handle_skill_plugins_uninstall(self, request: web.Request) -> web.Response:
        session_id = request.match_info.get("session_id", "").strip()
        plugin_id = request.match_info.get("plugin_id", "").strip()
        if not session_id:
            return web.json_response({"error": "session_id required"}, status=400)
        if not plugin_id:
            return web.json_response({"error": "plugin_id required"}, status=400)
        if refusal := plugin_install_refusal():
            return refusal

        manager = self._skill_plugin_manager(session_id)
        try:
            manager.uninstall(plugin_id)
        except SkillPluginError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.json_response({"uninstalled": plugin_id, "plugins": manager.list_plugins()})
