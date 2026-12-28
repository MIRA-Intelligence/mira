"""Configuration schema using Pydantic."""

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel
from pydantic_settings import BaseSettings

from mira_engine.cron.types import CronSchedule
from mira_engine.security.gateway_auth import DEFAULT_ALLOWED_ORIGINS


def _default_workspace() -> str:
    """Default workspace path, resolved under the active MIRA home dir.

    Imported lazily to avoid a circular import with ``config.loader``.
    """
    from mira_engine.config.loader import get_home_dir

    return str(get_home_dir() / "workspace")


def normalize_model_candidates(value: str | list[str] | None) -> list[str]:
    """Normalize a model or model-candidates value to a de-duplicated list."""
    if value is None:
        return []
    items = [value] if isinstance(value, str) else list(value)
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        candidate = item.strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        result.append(candidate)
    return result


def primary_model_candidate(value: str | list[str] | None, fallback: str | None = None) -> str | None:
    """Return the first valid model candidate, with optional fallback."""
    candidates = normalize_model_candidates(value)
    if candidates:
        return candidates[0]
    return fallback


class Base(BaseModel):
    """Base model that accepts both camelCase and snake_case keys."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

class ChannelsConfig(Base):
    """Configuration for chat channels.

    Built-in and plugin channel configs are stored as extra fields (dicts).
    Each channel parses its own config in __init__.
    Per-channel "streaming": true enables streaming output (requires send_delta impl).
    """

    model_config = ConfigDict(extra="allow")

    send_progress: bool = True  # stream agent's text progress to the channel
    send_tool_hints: bool = False  # stream tool-call hints (e.g. read_file("…"))
    send_max_retries: int = Field(default=3, ge=0, le=10)  # Max delivery attempts (initial send included)
    transcription_provider: str = "groq"  # Voice transcription backend: "groq" or "openai"
    _enable_builtin_access: bool = False
    # Built-in sections created only because code read them; see unchanged_defaults().
    _filled_defaults: dict[str, Any] = PrivateAttr(default_factory=dict)

    @classmethod
    def builtin_channel_names(cls) -> tuple[str, ...]:
        return (
            "telegram",
            "whatsapp",
            "discord",
            "feishu",
            "mochat",
            "dingtalk",
            "email",
            "slack",
            "qq",
            "matrix",
            "ui",
        )

    def _ensure_builtin(self, name: str) -> Any:
        extras = self.model_extra
        if extras is None:
            extras = {}
            object.__setattr__(self, "__pydantic_extra__", extras)
        current = extras.get(name)
        if current is not None:
            return current
        defaults: dict[str, Any] = {
            "telegram": TelegramConfig(),
            "whatsapp": WhatsAppConfig(),
            "discord": DiscordConfig(),
            "feishu": FeishuConfig(),
            "mochat": MochatConfig(),
            "dingtalk": DingTalkConfig(),
            "email": EmailConfig(),
            "slack": SlackConfig(),
            "qq": QQConfig(),
            "matrix": MatrixConfig(),
            "ui": UiChannelConfig(),
        }
        value = defaults[name]
        extras[name] = value
        self._filled_defaults[name] = value.model_dump(by_alias=True)
        return value

    def unchanged_defaults(self) -> list[str]:
        """Sections filled in by a read and never changed: they are not the user's to save.

        An absent ``ui`` section means "on" to the gateway, while the filled-in
        default says ``enabled: false``; writing it back would turn the UI off.
        """
        extras = self.model_extra or {}
        return [
            name
            for name, dumped in self._filled_defaults.items()
            if isinstance(extras.get(name), BaseModel) and extras[name].model_dump(by_alias=True) == dumped
        ]

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            return super().__getattr__(item)  # pydantic private attributes
        if item in self.builtin_channel_names() and object.__getattribute__(self, "_enable_builtin_access"):
            return self._ensure_builtin(item)
        extras = self.model_extra or {}
        if item in extras:
            return extras[item]
        raise AttributeError(item)


class ChannelConfig(Base):
    """Common channel config fields."""

    model_config = ConfigDict(extra="allow")
    enabled: bool = False
    allow_from: list[str] = Field(default_factory=list)


class TelegramConfig(ChannelConfig):
    token: str = ""
    proxy: str | None = None
    reply_to_message: bool = False
    react_emoji: str = "👀"
    group_policy: Literal["open", "mention"] = "mention"
    connection_pool_size: int = 32
    pool_timeout: float = 5.0
    streaming: bool = True
    stream_edit_interval: float = Field(default=0.6, ge=0.1)


class WhatsAppConfig(ChannelConfig):
    bridge_url: str = "ws://localhost:3001"
    bridge_token: str = ""
    group_policy: Literal["open", "mention"] = "open"


class DiscordConfig(ChannelConfig):
    token: str = ""
    gateway_url: str = "wss://gateway.discord.gg/?v=10&encoding=json"
    intents: int = 37377  # GUILDS + GUILD_MESSAGES + DIRECT_MESSAGES + MESSAGE_CONTENT
    group_policy: Literal["open", "mention"] = "mention"


class FeishuConfig(ChannelConfig):
    app_id: str = ""
    app_secret: str = ""
    encrypt_key: str = ""
    verification_token: str = ""
    react_emoji: str = "THUMBSUP"
    group_policy: Literal["open", "mention"] = "mention"
    reply_to_message: bool = False
    streaming: bool = True


class MochatMentionConfig(Base):
    require_in_groups: bool = False


class MochatGroupRule(Base):
    require_mention: bool = False


class MochatConfig(ChannelConfig):
    base_url: str = "https://mochat.io"
    socket_url: str = ""
    socket_path: str = "/socket.io"
    socket_disable_msgpack: bool = False
    socket_reconnect_delay_ms: int = 1000
    socket_max_reconnect_delay_ms: int = 10000
    socket_connect_timeout_ms: int = 10000
    refresh_interval_ms: int = 30000
    watch_timeout_ms: int = 25000
    watch_limit: int = 100
    retry_delay_ms: int = 500
    max_retry_attempts: int = 0
    claw_token: str = ""
    agent_user_id: str = ""
    sessions: list[str] = Field(default_factory=list)
    panels: list[str] = Field(default_factory=list)
    mention: MochatMentionConfig = Field(default_factory=MochatMentionConfig)
    groups: dict[str, MochatGroupRule] = Field(default_factory=dict)
    reply_delay_mode: Literal["off", "non-mention"] = "non-mention"
    reply_delay_ms: int = 120000


class DingTalkConfig(ChannelConfig):
    client_id: str = ""
    client_secret: str = ""


class EmailConfig(ChannelConfig):
    consent_granted: bool = False
    poll_interval_seconds: int = 30
    imap_host: str = ""
    imap_port: int = 993
    imap_username: str = ""
    imap_password: str = ""
    imap_use_ssl: bool = True
    imap_mailbox: str = "INBOX"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    from_address: str = ""
    mark_seen: bool = True
    max_body_chars: int = 12000
    subject_prefix: str = "Re: "
    auto_reply_enabled: bool = True
    verify_dkim: bool = False
    verify_spf: bool = False
    allowed_attachment_types: list[str] = Field(default_factory=list)
    max_attachment_size: int = 10 * 1024 * 1024
    max_attachments_per_email: int = 5


class SlackConfig(ChannelConfig):
    bot_token: str = ""
    app_token: str = ""
    mode: str = "socket"
    react_emoji: str = "eyes"
    dm: "SlackDMConfig" = Field(default_factory=lambda: SlackDMConfig())
    group_policy: Literal["open", "mention", "allowlist"] = "mention"
    group_allow_from: list[str] = Field(default_factory=list)
    reply_in_thread: bool = True


class QQConfig(ChannelConfig):
    app_id: str = ""
    secret: str = ""
    ack_message: str = "⏳ Processing..."
    msg_format: Literal["text", "markdown", "plain"] = "text"


class SlackDMConfig(Base):
    enabled: bool = True
    policy: Literal["open", "allowlist"] = "open"
    allow_from: list[str] = Field(default_factory=list)


class MatrixConfig(ChannelConfig):
    homeserver: str = "https://matrix.org"
    user_id: str = ""
    password: str = ""
    access_token: str = ""
    device_id: str = ""
    e2ee_enabled: bool = Field(default=True, alias="e2eeEnabled")
    sync_stop_grace_seconds: int = 2
    max_media_bytes: int = 20 * 1024 * 1024
    group_policy: Literal["open", "mention", "allowlist"] = "open"
    group_allow_from: list[str] = Field(default_factory=list)
    allow_room_mentions: bool = False
    streaming: bool = False


class UiFeedbackConfig(Base):
    """Optional backend relay configuration for in-app feedback."""

    feishu_webhook_url: str = ""
    feishu_secret: str = ""
    feishu_invite_url: str = ""
    feishu_mention_open_id: str = ""
    feishu_mention_name: str = ""

class UiChannelConfig(Base):
    """UI channel runtime configuration (WebSocket + HTTP for desktop/browser clients)."""

    enabled: bool = False
    allow_from: list[str] = Field(default_factory=list)
    # Browser origins allowed to call the gateway; "*" accepts any site (unsafe).
    cors_origins: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_ORIGINS))
    feedback: UiFeedbackConfig = Field(default_factory=UiFeedbackConfig)
    project_storage: Literal["user_selectable", "managed"] = "user_selectable"
    managed_project_root: str | None = None


# Legacy alias kept for downstream imports that reference the previous name.
# New code should use ``UiChannelConfig`` directly.
WebChannelConfig = UiChannelConfig


class DreamConfig(Base):
    """Dream memory consolidation configuration."""

    _HOUR_MS = 3_600_000

    interval_h: int = Field(default=2, ge=1)  # Every 2 hours by default
    cron: str | None = Field(default=None, exclude=True)  # Legacy compatibility override
    model_override: str | None = Field(
        default=None,
        validation_alias=AliasChoices("modelOverride", "model", "model_override"),
    )  # Optional Dream-specific model override
    max_batch_size: int = Field(default=20, ge=1)  # Max history entries per run
    max_iterations: int = Field(default=10, ge=1)  # Max tool calls per Phase 2

    def build_schedule(self, timezone: str) -> CronSchedule:
        """Build the runtime schedule, preferring the legacy cron override if present."""
        if self.cron:
            return CronSchedule(kind="cron", expr=self.cron, tz=timezone)
        return CronSchedule(kind="every", every_ms=self.interval_h * self._HOUR_MS)

    def describe_schedule(self) -> str:
        """Return a human-readable summary for logs and startup output."""
        if self.cron:
            return f"cron {self.cron} (legacy)"
        hours = self.interval_h
        return f"every {hours}h"


class AgentDefaults(Base):
    """Default agent configuration."""

    workspace: str = Field(default_factory=_default_workspace)
    model: str = "anthropic/claude-opus-4-5"
    model_candidates: list[str] = Field(default_factory=list, exclude=True)
    provider: str = (
        "auto"  # Provider name (e.g. "anthropic", "openrouter") or "auto" for auto-detection
    )
    # ``team`` profile role models. Each role may target a different provider
    # and model (e.g. critic on Anthropic, student on DeepSeek). ``*_provider``
    # defaults to "auto" (resolve provider from the model prefix/keyword); set
    # it explicitly to pin a role to a provider even when the global
    # ``provider`` above is forced. Unset ``*_model`` falls back to ``model``.
    supervisor_provider: str = "auto"
    supervisor_model: str | None = None
    supervisor_model_candidates: list[str] = Field(default_factory=list, exclude=True)
    student_provider: str = "auto"
    student_model: str | None = None
    student_model_candidates: list[str] = Field(default_factory=list, exclude=True)
    critic_provider: str = "auto"
    critic_model: str | None = None
    critic_model_candidates: list[str] = Field(default_factory=list, exclude=True)
    max_tokens: int = 8192
    context_window_tokens: int = 65_536
    context_block_limit: int | None = None
    temperature: float | None = 0.1  # None => omit the parameter entirely
    max_tool_iterations: int = 500
    # Hard cap on auto-mode continuation rounds before the research loop stops
    # itself. Guards against runaway auto-runs; surfaced/editable from the UI.
    auto_max_rounds: int = 100
    max_tool_result_chars: int = 16_000
    provider_retry_mode: Literal["standard", "persistent"] = "standard"
    reasoning_effort: str | None = None  # Preferred level when supported by the actual model route.
    timezone: str = "UTC"  # IANA timezone, e.g. "Asia/Shanghai", "America/New_York"
    unified_session: bool = False  # Share one session across all channels (single-user multi-device)
    dream: DreamConfig = Field(default_factory=DreamConfig)

    @model_validator(mode="before")
    @classmethod
    def _normalize_candidates_input(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        # model key -> (input aliases, provider-source field). Role models use
        # their own ``*_provider`` field for prefixing; when that is "auto"
        # they inherit the global ``provider``.
        aliases: dict[str, tuple[tuple[str, ...], str]] = {
            "model": (("model",), "provider"),
            "supervisor_model": (("supervisor_model", "supervisorModel"), "supervisor_provider"),
            "student_model": (("student_model", "studentModel"), "student_provider"),
            "critic_model": (("critic_model", "criticModel"), "critic_provider"),
        }

        def _provider_for(provider_key: str) -> str:
            # ``mode="before"`` runs prior to alias conversion, so the input may
            # carry either snake_case or camelCase provider keys.
            camel = provider_key
            if "_" in provider_key:
                head, *rest = provider_key.split("_")
                camel = head + "".join(part.title() for part in rest)
            for candidate_key in (provider_key, camel):
                value = payload.get(candidate_key)
                if isinstance(value, str) and value.strip() and value != "auto":
                    return value
            if provider_key != "provider":
                global_provider = payload.get("provider", "auto")
                if isinstance(global_provider, str) and global_provider != "auto":
                    return global_provider
            return "auto"

        for key, (key_aliases, provider_key) in aliases.items():
            found = False
            value = None
            matched_alias = None
            for alias in key_aliases:
                if alias in payload:
                    value = payload.get(alias)
                    found = True
                    matched_alias = alias
                    break
            if found:
                candidates = normalize_model_candidates(value)

                # Prepend provider prefix if missing and provider is specified
                provider = _provider_for(provider_key)
                if provider != "auto":
                    from mira_engine.providers.registry import find_by_name

                    spec = find_by_name(provider)
                    if spec and spec.litellm_prefix:
                        prefix = f"{spec.litellm_prefix}/"
                        candidates = [
                            f"{prefix}{c}" if "/" not in c else c for c in candidates
                        ]

                payload[f"{key}_candidates"] = candidates
                primary = candidates[0] if candidates else None
                payload[key] = primary
                if matched_alias:
                    payload[matched_alias] = primary
        if payload.get("model") is None:
            payload["model"] = "anthropic/claude-opus-4-5"
            payload["model_candidates"] = [payload["model"]]
        return payload

    @property
    def primary_model(self) -> str:
        return self.model

    @property
    def default_model_candidates(self) -> list[str]:
        return self.model_candidates or [self.model]

    def role_model(self, role: str) -> str:
        """Return the model for a ``team`` role, falling back to ``model``."""
        value = getattr(self, f"{role}_model", None)
        return value or self.primary_model

    def role_model_candidates(self, role: str) -> list[str]:
        """Return the candidate models for a ``team`` role, with fallback."""
        candidates = getattr(self, f"{role}_model_candidates", None) or []
        if candidates:
            return list(candidates)
        value = getattr(self, f"{role}_model", None)
        return [value] if value else self.default_model_candidates

    def role_provider(self, role: str) -> str:
        """Return the explicit provider override for a role ('auto' if none)."""
        value = getattr(self, f"{role}_provider", None)
        return value if isinstance(value, str) and value.strip() else "auto"


class AgentsConfig(Base):
    """Agent configuration."""

    defaults: AgentDefaults = Field(default_factory=AgentDefaults)


class DataTermsConfig(Base):
    """What the provider does with what it is sent (providers/data_terms.py)."""

    training: Literal["no", "yes", "depends", "unknown", "local"] = "unknown"
    retention_days: int | None = Field(default=None, ge=0)  # 0: zero retention
    note: str = ""  # e.g. the agreement this rests on
    source: str = ""  # link to the terms


class ProviderTimeouts(Base):
    """Optional per-provider limits in seconds. Missing values inherit environment defaults."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    connect: float | None = Field(default=None, gt=0)
    first_response_soft: float | None = Field(default=None, gt=0)
    first_response_hard: float | None = Field(default=None, gt=0)
    stream_idle_soft: float | None = Field(default=None, gt=0)
    stream_idle_hard: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def check_intervals(self) -> "ProviderTimeouts":
        for soft, hard in ((self.first_response_soft, self.first_response_hard),
                           (self.stream_idle_soft, self.stream_idle_hard)):
            if soft is not None and hard is not None and soft >= hard:
                raise ValueError("Soft timeout must be shorter than hard timeout")
        return self


class ProviderConfig(Base):
    """LLM provider configuration."""

    timeouts: ProviderTimeouts | None = Field(default=None, exclude_if=lambda value: value is None)

    api_key: str = ""
    api_base: str | None = None
    extra_headers: dict[str, str] | None = None  # Custom headers (e.g. APP-Code for AiHubMix)
    models: list[str] = Field(default_factory=list)  # User-curated model ids for this provider
    # Endpoint -> exact model ID -> manual effort levels. Omit empty maps in existing configs.
    reasoning_levels: dict[str, dict[str, list[str]]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    # Explicit on/off toggle from the Providers UI. ``None`` (the default) means
    # "auto": the provider is treated as enabled whenever it is configured
    # (has a credential/endpoint/model list, or is local/OAuth). ``True``/``False``
    # force the state regardless of configuration.
    enabled: bool | None = None
    # User-chosen display name. Only custom (OpenAI-compatible) providers use it;
    # names are labels, not identifiers, so two providers may share one.
    name: str | None = None
    # Overrides Mira's built-in data terms for this provider (e.g. a zero-retention agreement).
    data_terms: DataTermsConfig | None = None

    def effort_overrides(self, provider: str) -> dict[str, list[str]]:
        if not self.reasoning_levels:
            return {}
        from mira_engine.providers.model_fetch import catalogue_base

        return self.reasoning_levels.get(catalogue_base(provider, self.api_base), {})


# Ids of additional custom providers under ``providers.customProviders``. The
# built-in ``custom`` entry keeps its own id.
CUSTOM_PROVIDER_ID_PATTERN = re.compile(r"^custom_[a-z0-9]{1,32}$")


def is_custom_provider_id(name: str | None) -> bool:
    """True for ``custom`` and for additional custom provider ids (``custom_<suffix>``)."""
    return bool(name) and (name == "custom" or bool(CUSTOM_PROVIDER_ID_PATTERN.match(name)))


class ModelParamRule(Base):
    """A user-defined, provider-agnostic per-model request-parameter rule.

    ``pattern`` is matched against the model name (case-insensitive): a glob
    (``*``/``?``/``[]``) is matched with fnmatch against the full model id and
    its short form, otherwise it is treated as a substring. ``params`` maps
    request kwargs to values; a ``null`` value drops that parameter entirely
    (for models that reject it). These rules layer on top of mira's built-in
    defaults and win on conflict, and default to an empty list.
    """

    pattern: str = ""
    params: dict[str, Any] = Field(default_factory=dict)


class ProvidersConfig(Base):
    """Configuration for LLM providers."""

    proxy: str | None = None  # Global proxy for LLM provider HTTP calls.
    # User-editable per-model parameter rules (see ModelParamRule). Empty by
    # default; surfaced and edited from the Providers UI.
    model_params: list[ModelParamRule] = Field(default_factory=list)
    custom: ProviderConfig = Field(default_factory=ProviderConfig)  # Any OpenAI-compatible endpoint
    # Additional OpenAI-compatible endpoints, keyed by a stable id ("custom_<suffix>").
    custom_providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    azure_openai: ProviderConfig = Field(default_factory=ProviderConfig)  # Azure OpenAI (model = deployment name)
    anthropic: ProviderConfig = Field(default_factory=ProviderConfig)
    openai: ProviderConfig = Field(default_factory=ProviderConfig)
    openrouter: ProviderConfig = Field(default_factory=ProviderConfig)
    deepseek: ProviderConfig = Field(default_factory=ProviderConfig)
    nvidia: ProviderConfig = Field(default_factory=ProviderConfig)
    groq: ProviderConfig = Field(default_factory=ProviderConfig)
    xai: ProviderConfig = Field(default_factory=ProviderConfig)  # xAI (Grok)
    zhipu: ProviderConfig = Field(default_factory=ProviderConfig)
    zhipu_coding_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # GLM Coding Plan (智谱 / Z.ai)
    dashscope: ProviderConfig = Field(default_factory=ProviderConfig)
    dashscope_token_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # Bailian Token Plan (阿里云百炼)
    vllm: ProviderConfig = Field(default_factory=ProviderConfig)
    ollama: ProviderConfig = Field(default_factory=ProviderConfig)  # Ollama local models
    ovms: ProviderConfig = Field(default_factory=ProviderConfig)  # OpenVINO Model Server (OVMS)
    gemini: ProviderConfig = Field(default_factory=ProviderConfig)
    moonshot: ProviderConfig = Field(default_factory=ProviderConfig)
    kimi_code: ProviderConfig = Field(default_factory=ProviderConfig)  # Kimi Code (Kimi membership)
    minimax: ProviderConfig = Field(default_factory=ProviderConfig)
    minimax_token_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # MiniMax Token Plan
    mistral: ProviderConfig = Field(default_factory=ProviderConfig)
    stepfun: ProviderConfig = Field(default_factory=ProviderConfig)  # Step Fun (阶跃星辰)
    xiaomi_mimo: ProviderConfig = Field(default_factory=ProviderConfig)  # Xiaomi MIMO (小米)
    aihubmix: ProviderConfig = Field(default_factory=ProviderConfig)  # AiHubMix API gateway
    siliconflow: ProviderConfig = Field(default_factory=ProviderConfig)  # SiliconFlow (硅基流动)
    volcengine: ProviderConfig = Field(default_factory=ProviderConfig)  # VolcEngine (火山引擎)
    volcengine_coding_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # VolcEngine Coding Plan
    volcengine_agent_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # VolcEngine Agent Plan
    byteplus: ProviderConfig = Field(default_factory=ProviderConfig)  # BytePlus (VolcEngine international)
    byteplus_coding_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # BytePlus Coding Plan
    openai_codex: ProviderConfig = Field(default_factory=ProviderConfig)  # OpenAI Codex (OAuth)
    github_copilot: ProviderConfig = Field(default_factory=ProviderConfig)  # Github Copilot (OAuth)
    mira_ai: ProviderConfig = Field(default_factory=ProviderConfig)  # Mira AI (Mira Account sign-in)
    qianfan: ProviderConfig = Field(default_factory=ProviderConfig)  # Qianfan (百度千帆)

    @model_serializer(mode="wrap")
    def _omit_empty_signin_providers(self, handler: Any) -> dict[str, Any]:
        """Omit empty sign-in provider stubs, but preserve curated models/settings."""
        data = handler(self)
        default_provider = ProviderConfig()
        for name in ("openai_codex", "github_copilot", "mira_ai"):
            if getattr(self, name) == default_provider:
                data.pop(name, None)
                data.pop(to_camel(name), None)
        return data

    def entry(self, name: str) -> ProviderConfig | None:
        """Return the config for a provider id, including additional custom providers."""
        if name in self.custom_providers:
            return self.custom_providers[name]
        if name in {"proxy", "model_params", "custom_providers"}:
            return None
        value = getattr(self, name, None)
        return value if isinstance(value, ProviderConfig) else None


DEFAULT_ACCOUNT_BASE = "https://account.mira-intelligence.com"
DEFAULT_GATEWAY_BASE = "https://api.mira-intelligence.com/v1"


class AccountConfig(Base):
    """Mira Account sign-in and the Mira AI gateway (mira_engine/account).

    The endpoints are for development and end-to-end tests
    (``MIRA_ACCOUNT__ACCOUNT_BASE``, ``MIRA_ACCOUNT__GATEWAY_BASE``); hosts
    outside mira-intelligence.com are ignored unless
    ``MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS=1`` (see account/store.py).
    """

    enabled: bool = True
    account_base: str = DEFAULT_ACCOUNT_BASE
    gateway_base: str = DEFAULT_GATEWAY_BASE

    @model_serializer(mode="wrap")
    def _omit_defaults(self, handler: Any) -> dict[str, Any]:
        # Saving the defaults would pin them in config.json, where they beat
        # the environment overrides and outlive a change of the defaults.
        data = handler(self)
        for name, info in type(self).model_fields.items():
            if getattr(self, name) == info.default:
                data.pop(name, None)
                data.pop(info.alias or name, None)
        return data


class HeartbeatConfig(Base):
    """Heartbeat service configuration."""

    enabled: bool = True
    interval_s: int = 30 * 60  # 30 minutes
    keep_recent_messages: int = 8


class ApiConfig(Base):
    """OpenAI-compatible API server configuration."""

    host: str = "127.0.0.1"  # Safer default: local-only bind.
    port: int = 8900
    timeout: float = 120.0  # Per-request timeout in seconds.
    # Bearer keys for /v1; env MIRA_API_KEYS wins. Empty falls back to the gateway token.
    keys: list[str] = Field(default_factory=list)
    # Browser origins allowed to call /v1; requests with any other Origin get 403.
    cors_origins: list[str] = Field(default_factory=list)


class GatewayConfig(Base):
    """Gateway/server configuration."""

    host: str = "127.0.0.1"  # Local-only by default; servers opt in to 0.0.0.0.
    port: int = 18790
    # Overrides the generated <MIRA_HOME>/runtime/gateway-token; env MIRA_GATEWAY_TOKEN wins.
    auth_token: str = ""
    heartbeat: HeartbeatConfig = Field(default_factory=HeartbeatConfig)


class WebSearchConfig(Base):
    """Web search tool configuration."""

    provider: str = "duckduckgo"  # brave, tavily, duckduckgo, searxng, jina
    api_key: str = ""
    base_url: str = ""  # SearXNG base URL
    max_results: int = 5
    timeout: int = 30  # Wall-clock timeout (seconds) for search operations


class WebToolsConfig(Base):
    """Web tools configuration."""

    enable: bool = True
    proxy: str | None = (
        None  # HTTP/SOCKS5 proxy URL, e.g. "http://127.0.0.1:7890" or "socks5://127.0.0.1:1080"
    )
    search: WebSearchConfig = Field(default_factory=WebSearchConfig)


class PythonRuntimeConfig(Base):
    """Per-project Python runtime configuration for the exec tool.

    When ``manager == "uv"`` and ``auto_bootstrap`` is true, the exec tool
    creates a project-local ``.venv`` (configurable via ``venv_dir``) on the
    first python-related command and prepends it to PATH for every subsequent
    subprocess. With ``manager == "off"`` the exec tool keeps
    its legacy behaviour and resolves ``python`` against the parent process
    environment, leaving environment management entirely to the user.

    See the milestone ``Per-project Python environments`` for design context.
    """

    # ``off`` keeps the historical behaviour. ``uv`` enables per-project venv
    # auto-bootstrap. ``system`` is reserved for a future passthrough mode
    # (no venv, but with explicit interpreter pinning).
    manager: Literal["off", "uv", "system"] = "uv"

    # Whether to lazily create the project venv the first time the agent runs
    # a python-shaped command (python, pip, pytest, jupyter, ipython, uv).
    auto_bootstrap: bool = True

    # Project-relative directory for the venv. Resolved against the project
    # working directory at exec time, not against the global workspace.
    venv_dir: str = ".venv"

    # Override for ``$UV_CACHE_DIR``. Empty means "let uv choose its default
    # (``~/.cache/uv`` on Unix, ``%LOCALAPPDATA%\\uv\\cache`` on Windows)".
    cache_dir: str = ""

    # uv link mode for hardlinking wheels from the cache into the venv.
    # ``hardlink`` is the most disk-efficient and is uv's default; ``clone``
    # uses APFS / btrfs reflinks (CoW); ``copy`` is the safe fallback.
    link_mode: Literal["hardlink", "clone", "symlink", "copy"] = "hardlink"

    # Packages to install into a freshly bootstrapped venv that has no
    # ``pyproject.toml`` / ``requirements.txt``. Empty means "create the venv
    # but install nothing extra; agent will add packages on demand".
    baseline_requirements: list[str] = Field(default_factory=list)

    # Pinned interpreter version, e.g. ``3.11``, ``3.12``, ``3.11.10``.
    # Defaults to the project minimum so uv never picks an old system
    # interpreter (e.g. macOS' 3.9) and can download a standalone build on
    # hosts with no Python at all (typical Windows desktop install).
    # Empty means "let uv pick any compatible interpreter".
    python_version: str = "3.11"

    # Opt-in: when True and ``manager == "uv"``, the exec tool rewrites
    # ``pip install ...`` and ``python -m pip install ...`` into
    # ``uv pip install ...`` before spawning the subprocess. This is a
    # safety net for agents that "forget" the prompt convention; defaults
    # to off so agents that legitimately need bare pip (e.g. testing pip
    # itself) aren't second-guessed. ``pip list``, ``pip show`` and
    # other read-only subcommands are never rewritten.
    rewrite_pip_install: bool = False


class ExecToolConfig(Base):
    """Shell exec tool configuration."""

    enable: bool = True
    timeout: int = 120
    path_append: str = ""
    sandbox: str = ""  # sandbox backend: "" (none), "bwrap" (Linux) or "seatbelt" (macOS)
    # "none": no network inside the sandbox; "proxy": only allowlisted hosts,
    # through the engine's egress proxy (security/egress.py)
    sandbox_network: Literal["full", "none", "proxy"] = "full"
    # Hosts a "proxy" sandbox may reach besides the built-in research preset.
    # Model provider hosts are refused even when listed.
    sandbox_allowed_hosts: list[str] = Field(default_factory=list)
    # When a sandbox the user turned on stops a command, ask in Mira whether to
    # run it once outside the sandbox (never for one the host policy requires).
    sandbox_ask_outside: bool = True
    # Extra host paths visible read-only inside the sandbox (e.g. a conda
    # install). Paths inside the Mira home (config, tokens) are never mounted.
    sandbox_read_only_paths: list[str] = Field(default_factory=list)
    python: PythonRuntimeConfig = Field(default_factory=PythonRuntimeConfig)


class MCPServerConfig(Base):
    """MCP server connection configuration (stdio or HTTP)."""

    enabled: bool = True  # False: keep the entry but do not connect
    catalog_id: str = ""  # MCP catalog entry this server was installed from, if any
    type: Literal["stdio", "sse", "streamableHttp"] | None = None  # auto-detected if omitted
    description: str = ""  # short user-facing summary shown on the MCP page
    command: str = ""  # Stdio: command to run (e.g. "npx")
    args: list[str] = Field(default_factory=list)  # Stdio: command arguments
    env: dict[str, str] = Field(default_factory=dict)  # Stdio: extra env vars
    cwd: str = ""  # Stdio: working directory; empty = the engine's
    bundle: str = ""  # Folder under MIRA_HOME/mcp/ this server was installed into from a bundle
    url: str = ""  # HTTP/SSE: endpoint URL
    headers: dict[str, str] = Field(default_factory=dict)  # HTTP/SSE: custom headers
    tool_timeout: int = 30  # seconds before a tool call is cancelled
    enabled_tools: list[str] = Field(default_factory=lambda: ["*"])  # Only register these tools; accepts raw MCP names or wrapped mcp_<server>_<tool> names; ["*"] = all tools; [] = no tools
    permission: Literal["auto", "confirm", "blocked"] = "auto"  # auto: call directly; confirm: ask in the UI; blocked: never register
    permission_overrides: dict[str, Literal["auto", "confirm", "blocked"]] = Field(default_factory=dict)  # raw or wrapped tool name -> policy
    manifest: dict[str, Any] | str | None = None  # inline mira.ui.json, or a path to one

class KnowledgeConfig(Base):
    """User-level knowledge bases (~/.mira/knowledge) searchable by the agent."""

    enabled: bool = True
    max_upload_mb: int = 200  # per uploaded file
    max_code_files: int = 20000  # per code source (zip, directory or git repo)
    max_file_kb: int = 1024  # code files larger than this are skipped


class OutboundConfig(Base):
    """What a private session may send off the machine (security/outbound.py)."""

    mode: Literal["confirm", "strict"] = "confirm"  # "strict": private sessions send nothing
    allowed_hosts: list[str] = Field(default_factory=list)  # web_fetch hosts allowed without asking
    confirm_timeout_seconds: int = Field(default=120, ge=10, le=3600)  # unanswered means deny
    send_log_retention_days: int = Field(default=30, ge=1, le=3650)  # 发送记录 older than this is deleted


class VaultConfig(Base):
    """Folders of private files that only the ``vault`` tool reads (security/vault.py).

    ``<MIRA_HOME>/vault`` is always a vault; ``paths`` adds more (e.g.
    ``~/Documents/patients``). Only the user changes them, in Mira's settings.
    """

    paths: list[str] = Field(default_factory=list)


DEFAULT_MESH_EXPOSED_TOOLS: tuple[str, ...] = (
    "exec",
    "bg",
    "read_file",
    "write_file",
    "edit_file",
    "list_dir",
    "grep",
    "glob",
)


class MeshHubConfig(Base):
    """Embedded or standalone LAN Mesh Hub listener settings."""

    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = Field(default=18795, ge=1, le=65535)
    tls_cert: str = ""
    tls_key: str = ""
    pair_code_ttl_s: int = Field(default=300, ge=30, le=3600)


class MeshConfig(Base):
    """LAN Mesh networking configuration (symmetric peer tool execution)."""

    enabled: bool = False
    node_id: str = ""
    display_name: str = ""
    tags: list[str] = Field(default_factory=list)
    hub_url: str = ""
    token: str = ""
    account_auto_join: bool = True
    relay_url: str = ""
    require_e2ee_on_relay: bool = True
    allow_inbound_tools: bool = False
    allow_vault_access: bool = False
    exposed_tools: list[str] = Field(default_factory=lambda: list(DEFAULT_MESH_EXPOSED_TOOLS))
    allowed_callers: list[str] = Field(default_factory=list)
    max_concurrent_calls: int = Field(default=8, ge=1, le=64)
    default_tool_timeout_s: int = Field(default=300, ge=5, le=3600)
    max_transfer_mb: int = Field(default=20, ge=1, le=200)
    tls_ca: str = ""
    hub: MeshHubConfig = Field(default_factory=MeshHubConfig)


class ToolsConfig(Base):
    """Tools configuration."""

    web: WebToolsConfig = Field(default_factory=WebToolsConfig)
    exec: ExecToolConfig = Field(default_factory=ExecToolConfig)
    restrict_to_workspace: bool = False  # restrict all tool access to workspace directory
    mcp_servers: dict[str, MCPServerConfig] = Field(default_factory=dict)
    ssrf_whitelist: list[str] = Field(default_factory=list)  # CIDR ranges to exempt from SSRF blocking (e.g. ["100.64.0.0/10"] for Tailscale)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    outbound: OutboundConfig = Field(default_factory=OutboundConfig)


class Config(BaseSettings):
    """Root configuration for mira."""

    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    account: AccountConfig = Field(default_factory=AccountConfig)
    vault: VaultConfig = Field(default_factory=VaultConfig)
    mesh: MeshConfig = Field(default_factory=MeshConfig)

    # The user's own values of settings the host policy overrides
    # (security/host_policy.py), keyed by config.json path; save_config writes
    # these instead of the enforced values.
    _policy_user_values: dict[tuple[str, ...], Any] = PrivateAttr(default_factory=dict)
    # What the Mira Server team layer changed (config/team_layer.py), so
    # save_config can take it back out.
    _team_values: Any = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _enable_channel_builtin_access(self) -> "Config":
        object.__setattr__(self.channels, "_enable_builtin_access", True)
        for name in ChannelsConfig.builtin_channel_names():
            self.channels._ensure_builtin(name)
        return self

    @property
    def workspace_path(self) -> Path:
        """Get expanded workspace path."""
        return Path(self.agents.defaults.workspace).expanduser()

    def _match_provider(
        self, model: str | None = None, provider_override: str | None = None
    ) -> tuple["ProviderConfig | None", str | None]:
        """Match provider config and its registry name. Returns (config, spec_name).

        ``provider_override`` lets a caller (e.g. a ``team`` role) pin a
        specific provider regardless of the global ``agents.defaults.provider``
        setting. Pass ``"auto"`` to explicitly force auto-detection even when a
        global provider is configured; pass ``None`` to inherit the global.
        """
        from mira_engine.providers.registry import PROVIDERS, find_by_name

        def _normalized_provider_name(value: str | None) -> str | None:
            if not value:
                return None
            normalized = value.replace("-", "_")
            chars: list[str] = []
            for i, ch in enumerate(normalized):
                if ch.isupper() and i > 0 and normalized[i - 1] != "_":
                    chars.append("_")
                chars.append(ch.lower())
            return "".join(chars)

        if provider_override is not None:
            forced = provider_override
        else:
            forced = self.agents.defaults.provider
        if forced != "auto":
            if forced in self.providers.custom_providers:
                return self.providers.custom_providers[forced], forced
            forced_normalized = _normalized_provider_name(forced)
            spec = find_by_name(forced_normalized or forced)
            if spec:
                p = getattr(self.providers, spec.name, None)
                return (p, spec.name) if p else (None, None)
            return None, None

        model_lower = (model or self.agents.defaults.model).lower()
        model_normalized = model_lower.replace("-", "_")
        model_prefix = model_lower.split("/", 1)[0] if "/" in model_lower else ""
        normalized_prefix = model_prefix.replace("-", "_")

        def _kw_matches(kw: str) -> bool:
            kw = kw.lower()
            return kw in model_lower or kw.replace("-", "_") in model_normalized

        # Explicit provider prefix wins — prevents `github-copilot/...codex` matching openai_codex.
        for spec in PROVIDERS:
            p = getattr(self.providers, spec.name, None)
            if p and model_prefix and normalized_prefix == spec.name:
                if spec.is_oauth or spec.is_local or p.api_key:
                    return p, spec.name

        # Match by keyword (order follows PROVIDERS registry)
        for spec in PROVIDERS:
            p = getattr(self.providers, spec.name, None)
            if p and any(_kw_matches(kw) for kw in spec.keywords):
                if spec.is_oauth or spec.is_local or p.api_key:
                    return p, spec.name

        # Fallback: configured local providers can route models without
        # provider-specific keywords (for example plain "llama3.2" on Ollama).
        # Prefer providers whose detect_by_base_keyword matches the configured api_base
        # (e.g. Ollama's "11434" in "http://localhost:11434") over plain registry order.
        local_fallback: tuple[ProviderConfig, str] | None = None
        for spec in PROVIDERS:
            if not spec.is_local:
                continue
            p = getattr(self.providers, spec.name, None)
            if not (p and p.api_base):
                continue
            if spec.detect_by_base_keyword and spec.detect_by_base_keyword in p.api_base:
                return p, spec.name
            if local_fallback is None:
                local_fallback = (p, spec.name)
        if local_fallback:
            return local_fallback

        # Fallback: gateways first, then others (follows registry order)
        # OAuth providers are NOT valid fallbacks — they require explicit model selection
        for spec in PROVIDERS:
            if spec.is_oauth:
                continue
            p = getattr(self.providers, spec.name, None)
            if p and p.api_key:
                return p, spec.name
        return None, None

    def get_provider(
        self, model: str | None = None, provider_override: str | None = None
    ) -> ProviderConfig | None:
        """Get matched provider config (api_key, api_base, extra_headers). Falls back to first available."""
        p, _ = self._match_provider(model, provider_override)
        return p

    def get_provider_name(
        self, model: str | None = None, provider_override: str | None = None
    ) -> str | None:
        """Get the registry name of the matched provider (e.g. "deepseek", "openrouter")."""
        _, name = self._match_provider(model, provider_override)
        return name

    def get_api_key(
        self, model: str | None = None, provider_override: str | None = None
    ) -> str | None:
        """Get API key for the given model. Falls back to first available key."""
        p = self.get_provider(model, provider_override)
        return p.api_key if p else None

    def get_api_base(
        self, model: str | None = None, provider_override: str | None = None
    ) -> str | None:
        """Get API base URL for the given model. Applies default URLs for gateway/local providers."""
        from mira_engine.providers.registry import find_by_name

        p, name = self._match_provider(model, provider_override)
        if p and p.api_base:
            return p.api_base
        # Only gateways get a default api_base here. Standard providers
        # resolve their base URL from the registry in the provider constructor.
        if name:
            spec = find_by_name(name)
            if spec and (spec.is_gateway or spec.is_local) and spec.default_api_base:
                return spec.default_api_base
        return None

    model_config = ConfigDict(env_prefix="MIRA_", env_nested_delimiter="__", extra="ignore")
