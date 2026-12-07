"""Validated configuration for the foundation and later modules."""

from __future__ import annotations

import warnings
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from typing import Annotated, Literal

from pydantic import (BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, field_validator,
                      model_validator)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _valid_timezone(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("unknown time zone") from exc
    return value


class CoreConfig(StrictModel):
    mode: str = "operator"
    language: str = "auto"
    local_first: bool = True
    timezone: str | None = None  # IANA name, e.g. "Asia/Karachi"; None = system zone

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        return _valid_timezone(value)


class PathConfig(StrictModel):
    data_dir: Path | None = None
    state_dir: Path | None = None
    config_dir: Path | None = None


class LocalModelConfig(StrictModel):
    provider: str = "ollama"
    base_url: HttpUrl = Field(
        default_factory=lambda: TypeAdapter(HttpUrl).validate_python("http://127.0.0.1:11434")
    )
    model: str = "qwen2.5:7b-instruct-q4_K_M"


class RouterModelConfig(StrictModel):
    model: str = "qwen2.5:3b-instruct"


class CloudFallbackConfig(StrictModel):
    enabled: bool = False
    provider: str = "openai_compatible"
    api_key_env: str = "HIVE_CLOUD_API_KEY"
    base_url: HttpUrl | None = None
    model: str | None = None


class ModelsConfig(StrictModel):
    local: LocalModelConfig = Field(default_factory=LocalModelConfig)
    router: RouterModelConfig = Field(default_factory=RouterModelConfig)
    cloud_fallback: CloudFallbackConfig = Field(default_factory=CloudFallbackConfig)


class MultiAgentConfig(StrictModel):
    enabled: bool = True
    max_active_agents: int = Field(default=3, ge=1)
    max_executing_agents: int = Field(default=2, ge=1)
    max_local_llm_requests: int = Field(default=1, ge=1)
    max_cloud_llm_requests: int = Field(default=2, ge=1)


class RetryConfig(StrictModel):
    max_retries: int = Field(default=2, ge=0, le=2)
    initial_delay_seconds: float = Field(default=2, ge=0)
    backoff_multiplier: float = Field(default=2, ge=1)
    jitter: bool = True


class ResourceManagementConfig(StrictModel):
    enforce_cleanup: bool = True
    cleanup_timeout_seconds: int = Field(default=10, gt=0)
    watchdog_interval_seconds: int = Field(default=15, gt=0)
    retain_failed_artifacts: bool = True


class ApprovalConfig(StrictModel):
    require_plan_approval: bool = True
    require_high_risk_approval: bool = True
    approval_expiry_minutes: int = Field(default=30, gt=0)


class PerformanceConfig(StrictModel):
    cache_enabled: bool = True
    stream_llm_output: bool = True
    lazy_load_modules: bool = True
    max_parallel_web_requests: int = Field(default=4, ge=1)


class ObservabilityConfig(StrictModel):
    structured_logs: bool = True
    metrics_enabled: bool = True
    audit_log: bool = True


class SecurityConfig(StrictModel):
    block_forbidden_by_default: bool = True
    redact_secrets: bool = True
    sandbox_experiments: bool = True


class BrowserConfig(StrictModel):
    enabled: bool = False
    isolated_profile: Literal[True] = True
    visible: bool = True
    max_tabs_per_agent: int = Field(default=5, ge=1)
    browser_name: Literal["chromium", "firefox", "webkit"] = "chromium"
    max_download_mb: int = Field(default=25, ge=1, le=200)


class GuiConfig(StrictModel):
    enabled: bool = False
    confidence_threshold: float = Field(default=0.9, ge=0.0, le=1.0)


class VoiceConfig(StrictModel):
    enabled: bool = False
    stt_engine: str = "faster_whisper"
    tts_engine: str = "piper"
    language_mode: str = "auto"
    stt_model: str = "base"
    stt_model_dir: Path | None = None
    tts_voice_en: Path | None = None
    tts_voice_ur: Path | None = None
    record_seconds: int = Field(default=8, ge=1, le=60)
    silence_seconds: float = Field(default=1.0, ge=0.3, le=5.0)
    max_utterance_seconds: int = Field(default=30, ge=5, le=120)
    speak_replies: bool = True
    max_spoken_chars: int = Field(default=500, ge=100, le=3000)


class TimeoutConfig(StrictModel):
    llm_request_seconds: int = Field(default=120, gt=0)
    web_request_seconds: int = Field(default=30, gt=0)
    command_default_seconds: int = Field(default=300, gt=0)
    sudo_prompt_seconds: int = Field(default=120, gt=0)
    approval_expiry_minutes: int = Field(default=30, gt=0)


class MemoryConfig(StrictModel):
    session_summaries: bool = True
    persistent_preference_memory: bool = False
    skill_memory: bool = True
    entity_memory: bool = True
    require_approval_for_new_skill: Literal[True] = True
    require_approval_for_skill_update: Literal[True] = True
    max_skill_versions: int = Field(default=20, ge=2)


class TriggerConfig(StrictModel):
    enabled: bool = True
    require_approval_for_high_risk: Literal[True] = True
    shutdown_command: Literal["systemctl poweroff"] = "systemctl poweroff"
    reboot_command: Literal["systemctl reboot"] = "systemctl reboot"
    suspend_command: Literal["systemctl suspend"] = "systemctl suspend"


NotifyChannel = Literal["desktop", "chat", "voice"]
ProviderName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")]


def _reject_duplicates(values: list[str], message: str) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError(message)
    return values


_QUIET = r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$"


class AwarenessConfig(StrictModel):
    daily_brief_time: str = Field(default="08:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    daily_brief_enabled: bool = True
    brief_use_model: bool = True          # word the brief with a connected model, else plain text
    notify_channels: list[NotifyChannel] = Field(default_factory=lambda: ["desktop", "chat"])
    quiet_hours: str | None = Field(default=None, pattern=_QUIET)   # "22:30-07:00", may wrap midnight
    approval_nag_minutes: int = Field(default=60, ge=0, le=1440)    # 0 = off
    snapshot_max_chars: int = Field(default=1200, ge=200, le=8000)

    @field_validator("daily_brief_time", mode="before")
    @classmethod
    def _sexagesimal_int(cls, value: object) -> object:
        # YAML 1.1 reads an unquoted 10:30 as the integer 630.
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 1440:
            return f"{value // 60:02d}:{value % 60:02d}"
        return value

    @field_validator("notify_channels")
    @classmethod
    def _unique_channels(cls, value: list[str]) -> list[str]:
        return _reject_duplicates(value, "duplicate channel")

    @field_validator("quiet_hours")
    @classmethod
    def _quiet_not_empty(cls, value: str | None) -> str | None:
        if value is not None and value[:5] == value[6:]:
            raise ValueError("quiet_hours start and end must differ")
        return value


class ManagerConfig(StrictModel):
    provider_order: list[ProviderName] = Field(
        default_factory=lambda: ["claude_cli", "gemini_free"], min_length=1)
    max_tool_steps: int = Field(default=8, ge=1, le=30)
    private: bool = True                                  # manager requests are private
    history_max_turns: int = Field(default=40, ge=6, le=500)
    history_keep_turns: int = Field(default=12, ge=2, le=100)
    history_max_chars: int = Field(default=30000, ge=2000, le=400000)
    max_reply_tokens: int = Field(default=1500, ge=64, le=8192)

    @field_validator("provider_order")
    @classmethod
    def _unique_providers(cls, value: list[str]) -> list[str]:
        return _reject_duplicates(value, "duplicate provider")

    @model_validator(mode="after")
    def _keep_smaller(self) -> "ManagerConfig":
        if self.history_keep_turns >= self.history_max_turns:
            raise ValueError("history_keep_turns must be smaller than history_max_turns")
        return self


class PrivacyConfig(StrictModel):
    allowed_private_providers: list[ProviderName] = Field(
        default_factory=lambda: ["claude_cli"])

    @field_validator("allowed_private_providers")
    @classmethod
    def _unique_providers(cls, value: list[str]) -> list[str]:
        return _reject_duplicates(value, "duplicate provider")


ProviderKind = Literal["claude_cli", "openai_compatible"]
PresetName = Literal["gemini", "openrouter", "groq", "deepseek"]
SecretName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]


class ProviderEntryConfig(StrictModel):
    kind: ProviderKind
    enabled: bool = True
    preset: PresetName | None = None
    base_url: HttpUrl | None = None
    model: str | None = Field(default=None, min_length=1, max_length=200)
    api_key_secret: SecretName | None = None
    timeout_seconds: int | None = Field(default=None, gt=0, le=1800)
    command: str = Field(default="claude", pattern=r"^[A-Za-z0-9_./-]+$")

    @model_validator(mode="after")
    def _check_kind(self) -> "ProviderEntryConfig":
        if self.kind == "claude_cli" and (
                self.preset is not None or self.base_url is not None
                or self.api_key_secret is not None):
            raise ValueError("claude_cli does not use preset, base_url or api_key_secret")
        if self.kind == "openai_compatible" and self.preset is None and self.base_url is None:
            raise ValueError("openai_compatible needs preset or base_url")
        return self


def _default_provider_entries() -> dict[str, ProviderEntryConfig]:
    return {"claude_cli": ProviderEntryConfig(kind="claude_cli"),
            "gemini_free": ProviderEntryConfig(kind="openai_compatible", preset="gemini")}


class ProvidersConfig(StrictModel):
    rate_limit_cooldown_seconds: int = Field(default=60, ge=1, le=86400)
    usage_limit_cooldown_seconds: int = Field(default=3600, ge=1, le=86400)
    entries: dict[ProviderName, ProviderEntryConfig] = Field(default_factory=_default_provider_entries)


class SubagentsConfig(StrictModel):
    provider_order: list[ProviderName] = Field(
        default_factory=lambda: ["gemini_free", "claude_cli"], min_length=1)
    timeout_seconds: int = Field(default=300, ge=10, le=1800)
    queue_wait_seconds: int = Field(default=600, ge=0, le=3600)
    max_pending_jobs: int = Field(default=10, ge=1, le=100)

    @field_validator("provider_order")
    @classmethod
    def _unique_providers(cls, value: list[str]) -> list[str]:
        return _reject_duplicates(value, "duplicate provider")


class RegisterConfig(StrictModel):
    default_snooze_minutes: int = Field(default=60, ge=1, le=10080)


class DaemonConfig(StrictModel):
    tick_seconds: int = Field(default=30, ge=5, le=300)
    restart_seconds: int = Field(default=10, ge=1, le=600)        # RestartSec= in the unit
    backoff_max_seconds: int = Field(default=900, ge=30, le=3600)
    cleanup_minutes: int = Field(default=10, ge=1, le=1440)
    model_timeout_seconds: int = Field(default=90, ge=10, le=600)
    max_reminders_per_tick: int = Field(default=20, ge=1, le=200)


# 'register' (spec M10a) shadows ABCMeta.register on the model class; harmless, so silence it.
warnings.filterwarnings("ignore", message='Field name "register" in "HiveConfig"')


class HiveConfig(StrictModel):
    core: CoreConfig = Field(default_factory=CoreConfig)
    paths: PathConfig = Field(default_factory=PathConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    multi_agent: MultiAgentConfig = Field(default_factory=MultiAgentConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    resource_management: ResourceManagementConfig = Field(default_factory=ResourceManagementConfig)
    approval: ApprovalConfig = Field(default_factory=ApprovalConfig)
    performance: PerformanceConfig = Field(default_factory=PerformanceConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    gui: GuiConfig = Field(default_factory=GuiConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    timeouts: TimeoutConfig = Field(default_factory=TimeoutConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    triggers: TriggerConfig = Field(default_factory=TriggerConfig)
    awareness: AwarenessConfig = Field(default_factory=AwarenessConfig)
    register: RegisterConfig = Field(default_factory=RegisterConfig)
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)
    manager: ManagerConfig = Field(default_factory=ManagerConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig)
    subagents: SubagentsConfig = Field(default_factory=SubagentsConfig)
