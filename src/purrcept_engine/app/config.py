"""声明、插值并校验宿主的启动配置（schema_version = 2）。

支持从 TOML 文件或 Python 字典加载配置，提供以下能力：
1. 字符串字段支持 ``${ENV_VAR}`` 与 ``${ENV_VAR:-默认值}`` 环境变量插值（``$$`` 转义字面量 ``$``）。
2. 本机回环、局域网地址或免密本地推理服务可省略 ``api_key`` 或留空。
3. 模型默认 ``kind = "generation"``，省略 ``subject.attention`` 时
   普通输入合批后唤醒主脑，填写时仅接受 ``kind = "decision"`` 专用快速判断模型。
4. 未知字段自动给出最相近的拼写建议或 v1 -> v2 迁移指引；TOML 语法报错定位到具体行列号。
"""

from __future__ import annotations

import difflib
import ipaddress
import logging
import os
import re
import tomllib
from collections.abc import Collection, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Literal, Self, TypeGuard
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from purrcept_engine.domain.execution.settings import ExecutionSettings
from purrcept_engine.domain.model_requests.models import ContentKind, validate_supported_contents
from purrcept_engine.domain.subject.settings import (
    DEFAULT_BATCH_SECONDS,
    DEFAULT_BATCH_SIZE,
    DEFAULT_IDLE_SECONDS,
    DEFAULT_OBSERVE_LIMIT,
    DEFAULT_TURN_REQUESTS,
    DEFAULT_TURN_SECONDS,
)
from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.logging import redact_secrets
from purrcept_engine.values import JsonObject, decode_object, encode_json

if TYPE_CHECKING:
    from purrcept_engine.app.cohabitation import PeerRoom

__all__ = [
    "BUILTIN_PLUGIN_ENTRIES",
    "CURRENT_SCHEMA_VERSION",
    "DEFAULT_CONTEXT_WINDOW",
    "DEFAULT_DECISION_INPUT",
    "DEFAULT_OUTPUT_TOKENS",
    "MASCOT_PALETTES",
    "MASCOT_VARIANTS",
    "ActivitySettings",
    "CharacterSettings",
    "ContextSettings",
    "DecisionContentKind",
    "DecisionModelSettings",
    "EngineConfig",
    "ExecutionSettings",
    "GenerationModelSettings",
    "HostSettings",
    "LogLevel",
    "LoggingSettings",
    "MascotVariant",
    "ModelSettings",
    "PluginSettings",
    "RetrySettings",
    "StorageSettings",
    "SubjectSettings",
    "TurnSettings",
    "WebSettings",
    "default_output_tokens",
    "expand_env_vars",
    "is_local_or_private_endpoint",
    "load_config",
    "read_config_toml",
    "suggest_unknown_field",
    "validate_schema_version_value",
]

CURRENT_SCHEMA_VERSION = 2
DEFAULT_CONTEXT_WINDOW = 64_000
DEFAULT_OUTPUT_TOKENS = 16_384
DEFAULT_DECISION_INPUT = 12_000


def default_output_tokens(context_window: int) -> int:
    """未声明输出额度时，最多预留窗口的三分之一给输出。"""
    return min(DEFAULT_OUTPUT_TOKENS, max(1, context_window // 3))


NonEmptyString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PositiveInt = Annotated[int, Field(gt=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]
PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Fraction = Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
DecisionContentKind = Literal["text", "image"]

_ENV_TOKEN = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_TOML_LINE_COL = re.compile(r"\(at line (\d+),\s*column (\d+)\)")
_LOCAL_NO_AUTH_PLACEHOLDER = "local-no-auth"
_NO_AUTH_DECISION_PROVIDERS = frozenset({"hosted_vllm", "lm_studio", "ollama", "ollama_chat"})
_LEGACY_SUBJECT_FIELDS = frozenset(
    {
        "reflection",
        "reflection_retry",
        "reflection_turn",
        "reflection_batch_seconds",
        "reflection_batch_turns",
        "behavior_review_enabled",
    }
)

_logger = logging.getLogger(__name__)


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _is_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _is_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def is_local_or_private_endpoint(api_base: str) -> bool:
    """判断模型端点是否为本机回环或局域网私有地址（允许免密访问）。"""
    try:
        hostname = (urlsplit(api_base).hostname or "").strip().lower()
    except ValueError:
        return False
    if not hostname:
        return False
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith((".local", ".lan")):
        return True
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def expand_env_vars(
    value: object,
    *,
    environ: Mapping[str, str] | None = None,
    location: str = "config",
) -> object:
    """递归展开配置字符串中的 ``${VAR}`` 与 ``${VAR:-default}`` 环境变量，不修改原容器。"""
    env = os.environ if environ is None else environ
    if isinstance(value, str):
        if "$" not in value:
            return value

        def _replace(match: re.Match[str]) -> str:
            if match.group(0) == "$$":
                return "$"
            var_name = match.group(1)
            fallback = match.group(2)
            resolved = env.get(var_name)
            if resolved is not None and resolved != "":
                return resolved
            if fallback is not None:
                return fallback
            if resolved == "":
                raise ConfigError(
                    f"{location}: 环境变量 ${{{var_name}}} 当前为空；"
                    f"请设置有效值或使用 ${{{var_name}:-默认值}}。"
                )
            raise ConfigError(
                f"{location}: 引用了未设置的环境变量 ${{{var_name}}}；"
                f"请先在终端设置该环境变量，或使用 ${{{var_name}:-默认值}}。"
            )

        return _ENV_TOKEN.sub(_replace, value)
    if _is_mapping(value):
        expanded: dict[object, object] = {}
        for key, item in value.items():
            child_loc = f"{location}.{key}" if location != "config" else str(key)
            expanded[key] = expand_env_vars(item, environ=environ, location=child_loc)
        return expanded
    if _is_list(value):
        return [
            expand_env_vars(item, environ=environ, location=f"{location}[{idx}]")
            for idx, item in enumerate(value)
        ]
    if _is_tuple(value):
        return tuple(
            expand_env_vars(item, environ=environ, location=f"{location}[{idx}]")
            for idx, item in enumerate(value)
        )
    return value


def validate_schema_version_value(value: object) -> int:
    """校验 schema_version 为受支持的配置版本号，对过旧或过新版本给出明确指引。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("schema_version 必须是正整数（当前版本为 2）。")
    if value > CURRENT_SCHEMA_VERSION:
        raise ValueError(
            f"配置文件版本（schema_version = {value}）高于当前引擎支持的版本"
            f"（v{CURRENT_SCHEMA_VERSION}），请升级 purrcept-engine。"
        )
    if value < CURRENT_SCHEMA_VERSION:
        raise ValueError(
            f"配置文件版本过旧（schema_version = {value}），"
            f"请运行 `purrcept-engine migrate` 自动备份并升级至 v{CURRENT_SCHEMA_VERSION}。"
        )
    return value


def suggest_unknown_field(location: str, unknown_key: str, valid_fields: Collection[str]) -> str:
    """为未知配置字段生成带拼写建议的可读报错文案。"""
    candidates = difflib.get_close_matches(unknown_key, sorted(valid_fields), n=3, cutoff=0.5)
    if candidates:
        joined = "、".join(f"`{name}`" for name in candidates)
        return f"{location}: 未知配置项 '{unknown_key}'（你是不是想写：{joined}？）"
    return (
        f"{location}: 未知配置项 '{unknown_key}'"
        "（请检查拼写或运行 `purrcept-engine init --template` 对照模板）"
    )


class _Settings(BaseModel):
    """配置基类：冻结实例、禁止未知字段并避免在报错中回显原始输入。"""

    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class RetrySettings(_Settings):
    """单次逻辑模型请求的重试次数与超时上限。"""

    attempts: PositiveInt = 2
    attempt_seconds: PositiveSeconds = 240.0
    total_seconds: PositiveSeconds = 420.0


class TurnSettings(_Settings):
    """单轮连续思考的最大模型请求轮数与总时长上限。"""

    max_requests: PositiveInt = DEFAULT_TURN_REQUESTS
    total_seconds: PositiveSeconds = DEFAULT_TURN_SECONDS


class HostSettings(_Settings):
    """宿主数据目录与优雅关闭等待时限。"""

    data_dir: Path = Path(".purrcept-engine")
    close_seconds: PositiveSeconds = 30.0

    @field_validator("data_dir", mode="before")
    @classmethod
    def _path_from_toml(cls, value: object) -> object:
        if isinstance(value, str):
            if not value.strip():
                raise ValueError("数据目录路径不能为空")
            return Path(value)
        return value


class StorageSettings(_Settings):
    """SQLite 历史记录、外置媒体与调试日志的自动留存与定期清理策略。"""

    history_retention_days: PositiveInt = 60
    evidence_ttl_hours: PositiveInt = 24
    evidence_max_mb: PositiveInt = 32
    media_retention_days: PositiveInt = 14
    audio_retention_days: PositiveInt = 3
    media_max_mb: PositiveInt = 512
    debug_trace_max_count: NonNegativeInt = 100
    debug_trace_max_mb: NonNegativeInt = 32
    debug_trace_ttl_hours: PositiveInt = 48
    maintenance_interval_minutes: PositiveInt = 15


class LoggingSettings(_Settings):
    """终端与滚动文件日志的级别与保留策略。"""

    level: LogLevel = "INFO"
    retention_days: PositiveInt = 7
    max_bytes: Annotated[int, Field(ge=64)] = 10_485_760
    max_files: PositiveInt = 7

    @field_validator("level", mode="before")
    @classmethod
    def _normalize_level(cls, value: object) -> object:
        if isinstance(value, str):
            upper = value.strip().upper()
            return "WARNING" if upper == "WARN" else upper
        return value


class _ModelSettings(_Settings):
    """模型连接公共字段；proxy 显式选择 HTTP(S) 代理，省略时直连服务商。"""

    model: NonEmptyString
    api_base: NonEmptyString | None = None
    proxy: NonEmptyString | None = None
    api_key: SecretStr = SecretStr("")

    @field_validator("api_base", "proxy")
    @classmethod
    def _explicit_endpoint(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        try:
            parts = urlsplit(value)
            valid = (
                parts.scheme in {"http", "https"}
                and parts.hostname is not None
                and parts.username is None
                and parts.password is None
                and not parts.query
                and not parts.fragment
                and (info.field_name != "proxy" or parts.path in {"", "/"})
            )
            _ = parts.port
        except ValueError:
            raise ValueError(
                f"{info.field_name} 必须是完整的 http(s):// 地址，且不能内嵌账号密码"
            ) from None
        if not valid:
            raise ValueError(f"{info.field_name} 必须是完整的 http(s):// 地址，且不能内嵌账号密码")
        return value

    @model_validator(mode="after")
    def _check_or_fill_credential(self) -> Self:
        raw_key = self.api_key.get_secret_value().strip()
        if not raw_key:
            provider = self.model.partition("/")[0].strip().lower()
            if isinstance(self, DecisionModelSettings) and provider in _NO_AUTH_DECISION_PROVIDERS:
                return self
            if self.api_base is not None and is_local_or_private_endpoint(self.api_base):
                object.__setattr__(self, "api_key", SecretStr(_LOCAL_NO_AUTH_PLACEHOLDER))
            else:
                raise ValueError(
                    "远程模型端点必须提供非空 api_key"
                    "（支持 ${ENV_VAR} 引用环境变量；仅本机或局域网免密服务可留空）"
                )
        return self


class GenerationModelSettings(_ModelSettings):
    """对话生成模型的输入、输出共用上下文窗口；显式额度必须符合端点能力。"""

    kind: Literal["generation"] = "generation"
    supports_contents: tuple[ContentKind, ...] = ("text",)
    # Pydantic 按声明顺序校验，输出默认值依赖已校验的窗口。
    context_window: PositiveInt = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: PositiveInt = Field(
        default_factory=lambda data: default_output_tokens(data["context_window"])
    )
    input_limit: PositiveInt | None = None
    reasoning_effort: NonEmptyString | None = None
    allowed_openai_params: tuple[NonEmptyString, ...] = ()
    responses_developer_prefix: bool = False

    @field_validator("allowed_openai_params", mode="before")
    @classmethod
    def _allowed_openai_params_from_toml(cls, value: object) -> object:
        return tuple(value) if _is_list(value) else value

    @field_validator("supports_contents", mode="before")
    @classmethod
    def _contents_from_toml(cls, value: object) -> object:
        return tuple(value) if _is_list(value) else value

    @field_validator("supports_contents")
    @classmethod
    def _supported_contents(cls, value: tuple[ContentKind, ...]) -> tuple[ContentKind, ...]:
        validate_supported_contents(value)
        return value

    @model_validator(mode="after")
    def _output_fits_window(self) -> Self:
        if self.responses_developer_prefix and not self.model.startswith("openai/"):
            raise ValueError("responses_developer_prefix 仅适用于 openai/ 的 Responses 接口")
        if self.max_output_tokens >= self.context_window:
            raise ValueError(
                f"max_output_tokens ({self.max_output_tokens}) "
                f"必须小于 context_window ({self.context_window})"
            )
        return self


class DecisionModelSettings(_ModelSettings):
    """专用快速判断模型配置（LiteLLM Decisions API，例如 JEV、OpenRouter 或本地判断网关）。"""

    kind: Literal["decision"]
    input_limit: PositiveInt = DEFAULT_DECISION_INPUT
    supports_contents: tuple[DecisionContentKind, ...] = ("text", "image")

    @field_validator("supports_contents", mode="before")
    @classmethod
    def _contents_from_toml(cls, value: object) -> object:
        return tuple(value) if _is_list(value) else value

    @field_validator("supports_contents")
    @classmethod
    def _supported_contents(
        cls, value: tuple[DecisionContentKind, ...]
    ) -> tuple[DecisionContentKind, ...]:
        validate_supported_contents(value)
        if any(item not in ("text", "image") for item in value):
            raise ValueError("专用快速判断模型 supports_contents 仅支持 text 与 image。")
        return value


ModelSettings = Annotated[
    GenerationModelSettings | DecisionModelSettings,
    Field(discriminator="kind"),
]


MASCOT_VARIANTS: tuple[str, ...] = ("classic", "fold", "ahoge", "round", "flop", "lynx")
MascotVariant = Literal["classic", "fold", "ahoge", "round", "flop", "lynx"]
MASCOT_PALETTES: tuple[str, ...] = ("cobalt", "dusk", "coral", "glacial", "ember")
MascotPalette = Literal["cobalt", "dusk", "coral", "glacial", "ember"]


class CharacterSettings(_Settings):
    """角色身份设定与吉祥物形象变体（空字符串自动视为未设置/默认）。"""

    name: str | None = None
    one_line: str | None = None
    persona: str | None = None
    relationship: str | None = None
    speech_style: str | None = None
    notes: str | None = None
    mascot_variant: MascotVariant = "classic"
    mascot_palette: MascotPalette = "cobalt"

    @field_validator(
        "name", "one_line", "persona", "relationship", "speech_style", "notes", mode="before"
    )
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("mascot_variant", mode="before")
    @classmethod
    def _default_mascot_variant(cls, value: object) -> object:
        if value is None or value == "":
            return "classic"
        return value

    @field_validator("mascot_palette", mode="before")
    @classmethod
    def _default_mascot_palette(cls, value: object) -> object:
        if value is None or value == "":
            return "cobalt"
        return value

    def record(self) -> dict[str, str | None]:
        """导出固定顺序的角色卡字典。"""
        return {
            "name": self.name,
            "one_line": self.one_line,
            "persona": self.persona,
            "relationship": self.relationship,
            "speech_style": self.speech_style,
            "notes": self.notes,
        }


_ATTENTION_RETRY = RetrySettings(attempt_seconds=5.0, total_seconds=8.0)


class SubjectSettings(_Settings):
    """主脑对话、摘要压缩、可选专用注意门控与主动思考设置。"""

    foreground: NonEmptyString
    attention: NonEmptyString | None = None
    foreground_retry: RetrySettings = Field(default_factory=RetrySettings)
    summary_retry: RetrySettings = Field(default_factory=RetrySettings)
    attention_retry: RetrySettings = _ATTENTION_RETRY
    foreground_turn: TurnSettings = Field(default_factory=TurnSettings)
    character: CharacterSettings = Field(default_factory=CharacterSettings)
    attention_batch_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = (
        DEFAULT_BATCH_SECONDS
    )
    attention_batch_size: PositiveInt = DEFAULT_BATCH_SIZE
    proactive_thinking: bool = False
    proactive_idle_seconds: PositiveSeconds = DEFAULT_IDLE_SECONDS
    observe_inbox_per_source_limit: PositiveInt | None = DEFAULT_OBSERVE_LIMIT

    @field_validator("attention_retry", mode="before")
    @classmethod
    def _attention_retry_defaults(cls, value: object) -> object:
        """部分覆盖仍沿用短超时，避免普通判断被生成模型的重试预算阻塞。"""
        if _is_mapping(value):
            return {**_ATTENTION_RETRY.model_dump(), **value}
        return value


class ContextSettings(_Settings):
    """上下文摘要触发阈值、历史媒体清理上限与近期轮次保护时长。"""

    summary_trigger: Fraction = 0.8
    summary_target: Fraction = 0.5
    input_reserve_fraction: Annotated[float, Field(ge=0, lt=1, allow_inf_nan=False)] = 0.1
    protected_turns: PositiveInt = 2
    foreground_notes_index_history: bool = False
    media_cleanup_threshold_mb: PositiveInt = 30
    unknown_call_protection_seconds: PositiveSeconds = 86400.0
    page_chars: PositiveInt = 8000
    recall_mode: Literal["off", "shadow", "inject"] = "off"

    @property
    def media_cleanup_threshold_bytes(self) -> int:
        """将历史媒体清理阈值从 MB 换算为字节数（1 MB = 1,000,000 字节）。"""
        return self.media_cleanup_threshold_mb * 1_000_000

    @model_validator(mode="after")
    def _summary_target_precedes_trigger(self) -> Self:
        if self.summary_target >= self.summary_trigger:
            raise ValueError("summary_target（目标比例）必须小于 summary_trigger（触发比例）")
        return self


class ActivitySettings(_Settings):
    """后台持续目标（Activity）并发上限与运行时间额度。"""

    max_active: PositiveInt = 8
    initial_seconds: PositiveSeconds = 3600.0
    max_remaining_seconds: PositiveSeconds = 3600.0
    checkpoint_seconds: PositiveSeconds = 5.0

    @model_validator(mode="after")
    def _initial_grant_fits_balance(self) -> Self:
        if self.initial_seconds > self.max_remaining_seconds:
            raise ValueError("initial_seconds 不能超过 max_remaining_seconds")
        return self


BUILTIN_PLUGIN_ENTRIES: Mapping[str, str] = MappingProxyType(
    {
        "subagent": "purrcept_engine.plugins.subagent:factory",
        "phone": "purrcept_engine.plugins.phone.plugin:factory",
        "notebook": "purrcept_engine.plugins.notebook:factory",
        "clock": "purrcept_engine.plugins.time:factory",
        "bed": "purrcept_engine.plugins.rest:factory",
        "qq": "purrcept_engine.plugins.qq:factory",
        "computer": "purrcept_engine.plugins.computer:factory",
        "browser": "purrcept_engine.plugins.browser.plugin:factory",
        "meme": "purrcept_engine.plugins.meme:factory",
        "gpt_image": "purrcept_engine.plugins.gpt_image:factory",
        # 旧配置别名仍加载同一工厂，供迁移前的平滑兼容。
        "image_generation": "purrcept_engine.plugins.gpt_image:factory",
        "microphone": "purrcept_engine.plugins.audio.plugin:factory",
        "live2d": "purrcept_engine.plugins.live2d.plugin:factory",
        "voice_input": "purrcept_engine.plugins.voice_input:factory",
    }
)
_BUILTIN_ENTRIES = BUILTIN_PLUGIN_ENTRIES


class PluginSettings(_Settings):
    """单个插件实例的启用声明及子配置快照。"""

    model_config = ConfigDict(revalidate_instances="never")

    instance_id: NonEmptyString
    entry: NonEmptyString
    enabled: bool = True
    config_json: str = Field(default="{}", alias="config", repr=False, exclude=True)

    @field_validator("config_json", mode="before")
    @classmethod
    def _freeze_configuration(cls, value: object) -> str:
        encoded = encode_json(value)
        decode_object(encoded)
        return encoded.decode("utf-8")

    @property
    def factory_entry(self) -> str:
        """将内置别名展开为装配与资源校验共用的工厂入口。"""
        return _BUILTIN_ENTRIES.get(self.entry, self.entry)

    def configuration(self) -> JsonObject:
        """返回插件配置对象的独立字典副本，由对应插件的 Settings 模型二次校验。"""
        return decode_object(self.config_json.encode("utf-8"))


class WebSettings(_Settings):
    """本机 Web 后台面板监听配置。"""

    enabled: bool = False
    port: Annotated[int, Field(ge=0, le=65535)] = 8765


class EngineConfig(_Settings):
    """完整的宿主不可变启动配置快照。"""

    schema_version: int = CURRENT_SCHEMA_VERSION
    host: HostSettings = Field(default_factory=HostSettings)
    models: Mapping[NonEmptyString, ModelSettings]
    subject: SubjectSettings
    context: ContextSettings = Field(default_factory=ContextSettings)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    activities: ActivitySettings = Field(default_factory=ActivitySettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    console: bool = True
    web: WebSettings = Field(default_factory=WebSettings)
    plugins: tuple[PluginSettings, ...] = ()
    _plugin_base_dir: Path | None = PrivateAttr(default=None)

    _manifest_dir: Path | None = PrivateAttr(default=None)
    _media_roots: tuple[Path, ...] | None = PrivateAttr(default=None)

    _room: tuple[str, PeerRoom] | None = PrivateAttr(default=None)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _validate_schema_version(cls, value: object) -> int:
        return validate_schema_version_value(value)

    @property
    def room(self) -> tuple[str, PeerRoom] | None:
        return self._room

    def bind_manifest(
        self,
        directory: Path,
        media_roots: tuple[Path, ...],
        room: tuple[str, PeerRoom] | None = None,
    ) -> None:
        """绑定根清单的插件搜索目录、媒体读取范围与同住同伴。"""
        self._room = room
        self._manifest_dir = directory
        self._media_roots = media_roots

    @property
    def manifest_dir(self) -> Path | None:
        return self._manifest_dir

    @property
    def media_roots(self) -> tuple[Path, ...] | None:
        return self._media_roots

    @field_validator("models", mode="before")
    @classmethod
    def _default_model_kind(cls, value: object) -> object:
        """未显式声明 kind 的模型表默认按 generation（对话生成模型）解析。"""
        if not _is_mapping(value):
            return value
        normalized: dict[object, object] = {}
        for name, item in value.items():
            if _is_mapping(item) and "kind" not in item:
                entry: dict[object, object] = dict(item)
                entry["kind"] = "generation"
                normalized[name] = entry
            else:
                normalized[name] = item
        return normalized

    @field_validator("plugins", mode="before")
    @classmethod
    def _plugin_list(cls, value: object) -> object:
        return tuple(value) if _is_list(value) else value

    @model_validator(mode="after")
    def _check_model_references(self) -> Self:
        declared = ", ".join(sorted(self.models.keys())) or "无"
        fg_model = self.models.get(self.subject.foreground)
        if not isinstance(fg_model, GenerationModelSettings):
            raise ValueError(
                f"subject.foreground 引用了 '{self.subject.foreground}'，"
                f"但它不是已声明的生成模型（当前已声明：{declared}）"
            )
        if self.subject.attention is not None:
            att_model = self.models.get(self.subject.attention)
            if att_model is None:
                raise ValueError(
                    f"subject.attention 引用了未声明的模型 '{self.subject.attention}'"
                    f"（当前已声明：{declared}）"
                )
            if not isinstance(att_model, DecisionModelSettings):
                raise ValueError(
                    f"subject.attention 引用了生成模型 '{self.subject.attention}'，"
                    '但快速注意判断仅支持专用决策模型（kind = "decision"，例如 JEV）；'
                    "如不需要快速筛选，请省略 subject.attention（普通消息合批后唤醒主脑），"
                    "或运行 `purrcept-engine migrate` 自动升级旧配置。"
                )
        instance_ids = [item.instance_id for item in self.plugins]
        if len(set(instance_ids)) != len(instance_ids):
            raise ValueError("plugins 中存在重复的 instance_id，请确保每个插件实例名称唯一")

        object.__setattr__(self, "models", MappingProxyType(dict(self.models)))
        return self

    @field_serializer("models")
    def _serialize_models(self, value: Mapping[str, ModelSettings]) -> dict[str, ModelSettings]:
        return dict(value)

    @classmethod
    def validate(
        cls,
        value: object,
        *,
        base_dir: Path | None = None,
        interpolate_env: bool = False,
        environ: Mapping[str, str] | None = None,
    ) -> Self:
        """校验配置字典并按基准目录解析相对路径，失败时给出拼写建议或迁移指引。"""
        prepared = expand_env_vars(value, environ=environ) if interpolate_env else value
        try:
            config = cls.model_validate(prepared)
        except ValidationError as error:
            issues = error.errors(include_input=False, include_context=False, include_url=False)
            descriptions = [_format_validation_issue(issue) for issue in issues]
            raise ConfigError("配置校验未通过：\n  - " + "\n  - ".join(descriptions)) from None
        return config.resolve(base_dir=base_dir)

    def resolve(self, *, base_dir: Path | None = None) -> Self:
        """按给定基准目录将相对路径解析为绝对路径。"""
        data_dir = self.host.data_dir
        if not data_dir.is_absolute():
            if base_dir is None or not base_dir.is_absolute():
                raise ConfigError("host.data_dir 为相对路径时必须提供绝对 base_dir")
            data_dir = base_dir / data_dir

        resolved = type(self)(
            schema_version=self.schema_version,
            host=HostSettings(data_dir=data_dir.resolve(), close_seconds=self.host.close_seconds),
            models=self.models,
            subject=self.subject,
            context=self.context,
            execution=self.execution,
            activities=self.activities,
            storage=self.storage,
            logging=self.logging,
            console=self.console,
            web=self.web,
            plugins=self.plugins,
        )
        plugin_base_dir = base_dir if base_dir is not None else self._plugin_base_dir
        if plugin_base_dir is not None and not plugin_base_dir.is_absolute():
            raise ConfigError("plugins: base_dir 必须是绝对路径")
        if self.plugins and plugin_base_dir is None:
            raise ConfigError("plugins: 程序式插件配置必须提供绝对 base_dir")
        resolved._plugin_base_dir = plugin_base_dir
        resolved._manifest_dir = self._manifest_dir
        resolved._media_roots = self._media_roots
        resolved._room = self._room
        return resolved

    @property
    def plugin_base_dir(self) -> Path:
        """插件解析相对资源路径所用的基准目录。"""
        if self._plugin_base_dir is not None:
            return self._plugin_base_dir
        return self.host.data_dir


_SECTION_FIELDS: dict[tuple[str, ...], frozenset[str]] = {
    (): frozenset(EngineConfig.model_fields),
    ("host",): frozenset(HostSettings.model_fields),
    ("storage",): frozenset(StorageSettings.model_fields),
    ("logging",): frozenset(LoggingSettings.model_fields),
    ("context",): frozenset(ContextSettings.model_fields),
    ("execution",): frozenset(ExecutionSettings.model_fields),
    ("activities",): frozenset(ActivitySettings.model_fields),
    ("web",): frozenset(WebSettings.model_fields),
    ("subject",): frozenset(SubjectSettings.model_fields),
    ("subject", "character"): frozenset(CharacterSettings.model_fields),
    ("subject", "foreground_retry"): frozenset(RetrySettings.model_fields),
    ("subject", "summary_retry"): frozenset(RetrySettings.model_fields),
    ("subject", "attention_retry"): frozenset(RetrySettings.model_fields),
    ("subject", "foreground_turn"): frozenset(TurnSettings.model_fields),
}
_GENERATION_MODEL_FIELDS = frozenset(GenerationModelSettings.model_fields)
_DECISION_MODEL_FIELDS = frozenset(DecisionModelSettings.model_fields)
_PLUGIN_FIELDS = frozenset({"instance_id", "entry", "enabled", "config"})


def _valid_fields_for_parent(parent_loc: tuple[str | int, ...]) -> frozenset[str] | None:
    """根据 Pydantic 错误路径推断该表允许的字段集合，供未知字段拼写纠错使用。"""
    str_parts = tuple(str(part) for part in parent_loc)
    if str_parts in _SECTION_FIELDS:
        return _SECTION_FIELDS[str_parts]
    if len(str_parts) == 3 and str_parts[0] == "models":
        if str_parts[2] == "generation":
            return _GENERATION_MODEL_FIELDS
        if str_parts[2] == "decision":
            return _DECISION_MODEL_FIELDS
    if len(str_parts) == 2 and str_parts[0] == "models":
        return _GENERATION_MODEL_FIELDS | _DECISION_MODEL_FIELDS
    if len(parent_loc) == 2 and parent_loc[0] == "plugins" and isinstance(parent_loc[1], int):
        return _PLUGIN_FIELDS
    return None


def _extract_loc(raw_loc: object) -> tuple[str | int, ...]:
    if _is_tuple(raw_loc) or _is_list(raw_loc):
        return tuple(part for part in raw_loc if isinstance(part, (str, int)))
    return ()


def _format_validation_issue(issue: Mapping[str, object]) -> str:
    loc = _extract_loc(issue.get("loc", ()))
    display_parts = [
        str(part)
        for index, part in enumerate(loc)
        if not (
            index == 2
            and len(loc) >= 3
            and loc[0] == "models"
            and part in {"generation", "decision"}
        )
    ]
    location = ".".join(display_parts) or "config"
    msg = str(issue.get("msg", "配置字段无效"))
    issue_type = str(issue.get("type", ""))

    if location == "knowledge":
        return "knowledge 已移除；向量配置请写在 notebook 插件的 [plugins.config.embedding] 中。"
    if location.startswith("subject.memory_"):
        return (
            f"{location} 已移除；"
            "自动记忆整理请写在 notebook 插件的 [plugins.config.consolidation] 中。"
        )
    if location == "diagnostics":
        return (
            "diagnostics 已在 schema_version = 2 中替换为 [storage]；"
            "请运行 `purrcept-engine migrate` 自动备份并迁移。"
        )
    if len(loc) == 2 and loc[0] == "subject" and str(loc[1]) in _LEGACY_SUBJECT_FIELDS:
        return (
            f"{location} 已随后台行为审查一起移除；"
            "请运行 `purrcept-engine migrate` 自动备份并清理旧字段。"
        )
    if issue_type == "extra_forbidden" and loc:
        bad_key = str(loc[-1])
        valid = _valid_fields_for_parent(loc[:-1])
        if valid is not None:
            return suggest_unknown_field(location, bad_key, valid)
    return f"{location}: {msg}"


def _detect_toml_conflict_hint(raw_bytes: bytes) -> str:
    """检测常见的 TOML 新手陷阱（如同时保留了 plugins = [] 与 [[plugins]]）。"""
    text = raw_bytes.decode("utf-8", errors="ignore")
    has_empty_array = bool(re.search(r"(?m)^\s*plugins\s*=\s*\[", text))
    has_array_table = bool(re.search(r"(?m)^\s*\[\[plugins\]\]", text))
    if has_empty_array and has_array_table:
        return (
            "（提示：文件中同时出现了顶层 `plugins = []` 和 `[[plugins]]`，"
            "请删除顶部的 `plugins = []`）"
        )
    return ""


def load_config(
    path: Path,
    *,
    environ: Mapping[str, str] | None = None,
    auto_migrate: bool = False,
) -> EngineConfig:
    """读取并校验 TOML 配置文件，自动展开 ``${ENV_VAR}`` 并以文件所在目录解析路径。

    当 ``auto_migrate=True`` 且检测到旧版（v1）配置时，先自动备份并原位迁移至 v2 再加载。
    """
    if auto_migrate:
        from purrcept_engine.app.config_migration import migrate_config_file

        result = migrate_config_file(path, dry_run=False, environ=environ, recursive=False)
        if result.migrated:
            backup_note = f"（原文件已备份至 {result.backup_path}）" if result.backup_path else ""
            _logger.info(
                "已自动将配置 %s 从 v%d 迁移至 v%d%s：%s",
                path,
                result.from_version,
                result.to_version,
                backup_note,
                "；".join(result.changes),
            )
            for warning in result.warnings:
                _logger.warning("配置迁移提示：%s", warning)

    return EngineConfig.validate(
        read_config_toml(path),
        base_dir=path.absolute().parent,
        interpolate_env=True,
        environ=environ,
    )


def read_config_toml(path: Path) -> dict[str, object]:
    """解析 TOML 并保留文件及语法错误位置。"""
    config_path = path.absolute()
    try:
        raw_bytes = config_path.read_bytes()
    except FileNotFoundError:
        raise ConfigError(
            f"找不到配置文件：{config_path}（可先运行 `purrcept-engine init` 向导生成配置）"
        ) from None
    except OSError as error:
        detail = error.strerror or type(error).__name__
        raise ConfigError(f"无法读取配置文件 {config_path}：{detail}") from None

    try:
        raw_config = tomllib.loads(raw_bytes.decode("utf-8-sig"))
    except UnicodeDecodeError as error:
        raise ConfigError(
            f"配置文件 {config_path.name} 不是有效的 UTF-8 编码（字节偏移 {error.start}）"
        ) from None
    except tomllib.TOMLDecodeError as error:
        raw_text = redact_secrets(str(error)).strip()
        lineno = getattr(error, "lineno", None)
        colno = getattr(error, "colno", None)
        loc_match = _TOML_LINE_COL.search(raw_text)
        if (lineno is None or colno is None) and loc_match is not None:
            lineno = int(loc_match.group(1))
            colno = int(loc_match.group(2))
            msg = raw_text[: loc_match.start()].strip() or "语法格式不正确"
        else:
            raw_msg = getattr(error, "msg", "")
            msg = redact_secrets(raw_msg) if isinstance(raw_msg, str) and raw_msg else raw_text
        pos = (
            f"第 {lineno} 行第 {colno} 列"
            if isinstance(lineno, int) and isinstance(colno, int)
            else "未知位置"
        )
        hint = _detect_toml_conflict_hint(raw_bytes)
        raise ConfigError(
            f"配置文件 {config_path.name} {pos}存在 TOML 语法错误：{msg}{hint}"
        ) from None

    return raw_config
