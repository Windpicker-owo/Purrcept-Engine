"""后台配置编辑器：读取、校验、脱敏并使用 tomlkit 原子写回 schema_version = 2 的 purrcept.toml。"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterator, Mapping, MutableMapping, MutableSequence
from pathlib import Path
from typing import Literal, TypeGuard, cast

import tomlkit
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.items import AoT, Array, Comment, InlineTable, Item, Table, Trivia, Whitespace

from purrcept_engine.app.config import (
    CURRENT_SCHEMA_VERSION,
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_DECISION_INPUT,
    DEFAULT_OUTPUT_TOKENS,
    MASCOT_PALETTES,
    MASCOT_VARIANTS,
    EngineConfig,
    MascotPalette,
    MascotVariant,
    RetrySettings,
    StorageSettings,
    SubjectSettings,
    TurnSettings,
    default_output_tokens,
)
from purrcept_engine.app.config_migration import detect_schema_version, save_toml_atomic
from purrcept_engine.app.onboarding import PLUGIN_GUIDES, find_config_placeholders
from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.locking import InstanceLock
from purrcept_engine.plugins.live2d.models import ModelProfile
from purrcept_engine.values import JsonObject, JsonValue

_SUBJECT_DEFAULTS = SubjectSettings(foreground="main")
_MASKED_SECRET = "********"
_ENV_REFERENCE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\}")
_CREDENTIAL_FIELDS = {
    "api_key",
    "access_token",
    "asr_api_key",
    "authorization",
    "cookie",
    "password",
}
_LEGACY_SUBJECT_KEYS = (
    "reflection",
    "reflection_retry",
    "reflection_turn",
    "reflection_batch_seconds",
    "reflection_batch_turns",
    "behavior_review_enabled",
)


def is_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def is_str_dict(value: object) -> TypeGuard[Mapping[str, object]]:
    if not is_mapping(value):
        return False
    return all(isinstance(k, str) for k in value)


def is_obj_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


class CharacterPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    name: str = ""
    one_line: str = ""
    persona: str = ""
    relationship: str = ""
    speech_style: str = ""
    notes: str = ""
    mascot_variant: MascotVariant = "classic"
    mascot_palette: MascotPalette = "cobalt"


class GeneralPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    data_dir: str = Field(min_length=1, max_length=512)
    console: bool = True
    web_enabled: bool = False
    web_port: int = Field(ge=0, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"


class SubjectPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    foreground: str = Field(min_length=1, max_length=64)
    attention: str = ""
    proactive_thinking: bool = False
    proactive_idle_seconds: float = Field(
        default=_SUBJECT_DEFAULTS.proactive_idle_seconds, gt=0, allow_inf_nan=False
    )
    attention_batch_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    attention_batch_size: int | None = Field(default=None, gt=0)
    observe_inbox_per_source_limit: int | None = Field(default=None, gt=0)
    foreground_turn: TurnSettings | None = None
    foreground_retry: RetrySettings | None = None
    character: CharacterPayload = Field(default_factory=CharacterPayload)


class StoragePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    history_retention_days: int = Field(default=60, gt=0)
    evidence_ttl_hours: int = Field(default=24, gt=0)
    evidence_max_mb: int = Field(default=32, gt=0)
    media_retention_days: int = Field(default=14, gt=0)
    audio_retention_days: int = Field(default=3, gt=0)
    media_max_mb: int = Field(default=512, gt=0)
    debug_trace_max_count: int = Field(default=100, ge=0)
    debug_trace_max_mb: int = Field(default=32, ge=0)
    debug_trace_ttl_hours: int = Field(default=48, gt=0)
    maintenance_interval_minutes: int = Field(default=15, gt=0)


class ModelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    kind: Literal["generation", "decision"] = "generation"
    model: str = Field(min_length=1, max_length=256)
    api_base: str = Field(default="", max_length=512)
    proxy: str | None = Field(default=None, max_length=512)
    api_key: str = ""
    keep_existing_key: bool = True
    supports_contents: list[Literal["text", "image", "audio", "video"]] | None = None
    context_window: int = Field(default=DEFAULT_CONTEXT_WINDOW, gt=0)
    max_output_tokens: int = Field(default=DEFAULT_OUTPUT_TOKENS, gt=0)
    input_limit: int | None = Field(default=None, gt=0)
    reasoning_effort: str | None = Field(default=None, max_length=32)


class PluginPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    instance_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    entry: str = Field(min_length=1, max_length=256)
    enabled: bool = True
    config: JsonObject = Field(default_factory=lambda: dict[str, JsonValue]())


class VisualSave(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    mode: Literal["visual"]
    revision: str = Field(min_length=1, max_length=128)
    general: GeneralPayload
    subject: SubjectPayload
    storage: StoragePayload | None = None
    models: list[ModelPayload] = Field(min_length=1, max_length=32)
    plugins: list[PluginPayload] = Field(
        default_factory=lambda: list[PluginPayload](), max_length=64
    )


class RawSave(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    mode: Literal["raw"]
    revision: str = Field(min_length=1, max_length=128)
    raw_toml: str = Field(min_length=1, max_length=200_000)


def _mask_key_hint(raw_key: str) -> tuple[str, str | None, bool]:
    stripped = raw_key.strip()
    if not stripped:
        return "免密 / 未填写", None, False
    if _ENV_REFERENCE.fullmatch(stripped):
        return f"环境变量：{stripped}", stripped, True
    return "已设置（已隐藏）", None, True


def _table_child(container: tomlkit.TOMLDocument | Table, key: str) -> Table | None:
    if key not in container:
        return None
    item = container.item(key)
    return item if isinstance(item, Table) else None


def _ensure_table(container: tomlkit.TOMLDocument | Table, key: str) -> Table:
    existing = _table_child(container, key)
    if existing is not None:
        return existing
    created = tomlkit.table()
    container[key] = created
    return created


def _credential_fields(
    node: object, path: tuple[str | int, ...] = ()
) -> Iterator[tuple[tuple[str | int, ...], MutableMapping[str, object], str, str]]:
    """遍历 TOML 表及内联表。插件按实例与入口匹配，以便列表重排后仍能还原凭据。"""
    if isinstance(node, MutableMapping):
        table = cast(MutableMapping[str, object], node)
        for key, value in table.items():
            location = (*path, key)
            if key.lower() in _CREDENTIAL_FIELDS and isinstance(value, str):
                yield location, table, key, value
            else:
                yield from _credential_fields(value, location)
    elif isinstance(node, MutableSequence):
        for index, item in enumerate(cast(MutableSequence[object], node)):
            if path == ("plugins",) and is_str_dict(item):
                location = (*path, str(item.get("instance_id")), str(item.get("entry")))
            else:
                location = (*path, index)
            yield from _credential_fields(item, location)


def _config_secret_view(text: str, *, original: str | None = None) -> str:
    """读取时仅公开独立环境引用，保存时按同一字段身份还原未修改的掩码。"""
    doc = tomlkit.parse(text)
    previous = (
        {path: value for path, _, _, value in _credential_fields(tomlkit.parse(original))}
        if original is not None
        else {}
    )
    for path, table, key, value in _credential_fields(doc):
        if original is None:
            if value and not _ENV_REFERENCE.fullmatch(value):
                table[key] = _MASKED_SECRET
        elif value == _MASKED_SECRET:
            if path not in previous:
                raise ConfigError("新增或更名的模型、插件凭据需要重新填写。")
            table[key] = previous[path]
    return tomlkit.dumps(doc)


def _to_json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if is_obj_list(value):
        return [_to_json_value(item) for item in value]
    if is_str_dict(value):
        return {k: _to_json_value(v) for k, v in value.items()}
    return str(value)


def _read_int(mapping: Mapping[str, object], key: str, default: int) -> int:
    raw = mapping.get(key, default)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else default


def _read_storage_view(raw_data: Mapping[str, object]) -> JsonObject:
    defaults = StorageSettings()
    sec = raw_data.get("storage")
    mapping: Mapping[str, object] = sec if is_str_dict(sec) else {}
    return {
        "history_retention_days": _read_int(
            mapping, "history_retention_days", defaults.history_retention_days
        ),
        "evidence_ttl_hours": _read_int(mapping, "evidence_ttl_hours", defaults.evidence_ttl_hours),
        "evidence_max_mb": _read_int(mapping, "evidence_max_mb", defaults.evidence_max_mb),
        "media_retention_days": _read_int(
            mapping, "media_retention_days", defaults.media_retention_days
        ),
        "audio_retention_days": _read_int(
            mapping, "audio_retention_days", defaults.audio_retention_days
        ),
        "media_max_mb": _read_int(mapping, "media_max_mb", defaults.media_max_mb),
        "debug_trace_max_count": _read_int(
            mapping, "debug_trace_max_count", defaults.debug_trace_max_count
        ),
        "debug_trace_max_mb": _read_int(mapping, "debug_trace_max_mb", defaults.debug_trace_max_mb),
        "debug_trace_ttl_hours": _read_int(
            mapping, "debug_trace_ttl_hours", defaults.debug_trace_ttl_hours
        ),
        "maintenance_interval_minutes": _read_int(
            mapping, "maintenance_interval_minutes", defaults.maintenance_interval_minutes
        ),
    }


def _read_mascot_variant(char_dict: Mapping[str, object]) -> str:
    raw = str(char_dict.get("mascot_variant", "classic") or "classic")
    return raw if raw in MASCOT_VARIANTS else "classic"


def _read_mascot_palette(char_dict: Mapping[str, object]) -> str:
    raw = str(char_dict.get("mascot_palette", "cobalt") or "cobalt")
    return raw if raw in MASCOT_PALETTES else "cobalt"


def read_config_view(config_path: Path | None) -> JsonObject:
    """读取并生成供 WebUI 双模配置编辑器使用的脱敏视图（含校验状态、占位警告与 13 插件向导）。"""
    if config_path is None or not config_path.is_file():
        return {
            "available": False,
            "message": "当前以嵌入式模式运行，未绑定 purrcept.toml 配置文件。",
        }
    raw_bytes = config_path.read_bytes()
    revision = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8-sig")
    masked_text = _config_secret_view(text)
    raw_loaded: object = tomllib.loads(masked_text)
    raw_data: Mapping[str, object] = raw_loaded if is_str_dict(raw_loaded) else {}

    schema_version = CURRENT_SCHEMA_VERSION
    try:
        schema_version = detect_schema_version(raw_data)
    except ConfigError:
        schema_version = CURRENT_SCHEMA_VERSION

    validation_error: str | None = None
    placeholder_warnings: list[JsonValue] = []
    schedule: JsonObject = {}
    try:
        validated = EngineConfig.validate(
            tomllib.loads(text), base_dir=config_path.parent, interpolate_env=True
        )
        placeholder_warnings = list(find_config_placeholders(validated))
        # 下发解析后的有效预算。配置无效时不给可视化页填一组可能覆盖原文的猜测值。
        subject = validated.subject
        schedule = {
            "attention_batch_seconds": subject.attention_batch_seconds,
            "attention_batch_size": subject.attention_batch_size,
            "observe_inbox_per_source_limit": subject.observe_inbox_per_source_limit,
            "foreground_turn": subject.foreground_turn.model_dump(),
            "foreground_retry": subject.foreground_retry.model_dump(),
        }
    except ConfigError as error:
        validation_error = str(error)

    host_sec = raw_data.get("host")
    data_dir = (
        str(host_sec.get("data_dir", ".purrcept-engine"))
        if is_str_dict(host_sec)
        else ".purrcept-engine"
    )
    console_val = raw_data.get("console")
    console_enabled = console_val if isinstance(console_val, bool) else True

    web_sec = raw_data.get("web")
    web_enabled = bool(web_sec.get("enabled", False)) if is_str_dict(web_sec) else False
    web_port = _read_int(web_sec, "port", 8765) if is_str_dict(web_sec) else 8765

    log_sec = raw_data.get("logging")
    log_level_raw = log_sec.get("level", "INFO") if is_str_dict(log_sec) else "INFO"
    log_level = log_level_raw if log_level_raw in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO"

    subj_sec = raw_data.get("subject")
    subj_dict: Mapping[str, object] = subj_sec if is_str_dict(subj_sec) else {}
    char_sec = subj_dict.get("character")
    char_dict: Mapping[str, object] = char_sec if is_str_dict(char_sec) else {}
    idle_raw = subj_dict.get("proactive_idle_seconds")
    idle_seconds = (
        float(idle_raw)
        if isinstance(idle_raw, (int, float))
        else _SUBJECT_DEFAULTS.proactive_idle_seconds
    )

    models_out: list[JsonValue] = []
    models_sec = raw_data.get("models")
    if is_str_dict(models_sec):
        for name, item in models_sec.items():
            if not is_str_dict(item):
                continue
            kind = "decision" if item.get("kind") == "decision" else "generation"
            raw_key = str(item.get("api_key", ""))
            hint, env_expr, has_key = _mask_key_hint(raw_key)
            window = _read_int(item, "context_window", DEFAULT_CONTEXT_WINDOW)
            output = _read_int(item, "max_output_tokens", default_output_tokens(window))
            il_raw = item.get("input_limit")
            if isinstance(il_raw, int) and not isinstance(il_raw, bool) and il_raw > 0:
                input_limit: int | None = il_raw
            else:
                input_limit = DEFAULT_DECISION_INPUT if kind == "decision" else None
            raw_contents = item.get("supports_contents")
            if is_obj_list(raw_contents) and all(isinstance(v, str) for v in raw_contents):
                supports_contents: list[JsonValue] = [str(v) for v in raw_contents]
            else:
                supports_contents = ["text", "image"] if kind == "decision" else ["text"]
            effort_raw = item.get("reasoning_effort")
            reasoning_effort = str(effort_raw).strip() if isinstance(effort_raw, str) else ""
            models_out.append(
                {
                    "name": name,
                    "kind": kind,
                    "model": str(item.get("model", "")),
                    "api_base": str(item.get("api_base", "")),
                    "proxy": str(item.get("proxy", "")),
                    "api_key_hint": hint,
                    "env_expr": env_expr,
                    "has_api_key": has_key,
                    "supports_contents": supports_contents,
                    "context_window": window,
                    "max_output_tokens": output,
                    "input_limit": input_limit,
                    "reasoning_effort": reasoning_effort,
                }
            )

    plugins_out: list[JsonValue] = []
    plugins_sec = raw_data.get("plugins")
    if is_obj_list(plugins_sec):
        for p in plugins_sec:
            if not is_str_dict(p):
                continue
            cfg_raw = p.get("config")
            cfg_obj: JsonObject = (
                {k: _to_json_value(v) for k, v in cfg_raw.items()} if is_str_dict(cfg_raw) else {}
            )
            plugins_out.append(
                {
                    "instance_id": str(p.get("instance_id", "")),
                    "entry": str(p.get("entry", "")),
                    "enabled": bool(p.get("enabled", True)),
                    "config": cfg_obj,
                }
            )

    catalog_out: list[JsonValue] = []
    for guide in PLUGIN_GUIDES:
        snippet_cfg: JsonObject = {}
        try:
            parsed_snippet: object = tomllib.loads(guide.toml_snippet)
            arr = parsed_snippet.get("plugins") if is_str_dict(parsed_snippet) else None
            if is_obj_list(arr) and arr and is_str_dict(arr[0]):
                first = arr[0]
                raw_c = first.get("config")
                if is_str_dict(raw_c):
                    snippet_cfg = {k: _to_json_value(v) for k, v in raw_c.items()}
        except tomllib.TOMLDecodeError:
            snippet_cfg = {}
        catalog_out.append(
            {
                "name": guide.entry,
                "title": guide.title,
                "capability_prefix": guide.capability_prefix,
                "extra": guide.extra,
                "summary": guide.summary,
                "key_fields": [[field, desc] for field, desc in guide.key_fields],
                "default_config": snippet_cfg,
                "snippet": guide.toml_snippet,
            }
        )

    return {
        "available": True,
        "schema_version": schema_version,
        "config_name": config_path.name,
        "revision": revision,
        "validation_error": validation_error,
        "placeholder_warnings": placeholder_warnings,
        "general": {
            "data_dir": data_dir,
            "console": console_enabled,
            "web_enabled": web_enabled,
            "web_port": web_port,
            "log_level": log_level,
        },
        "subject": {
            "foreground": str(subj_dict.get("foreground", "")),
            "attention": str(subj_dict.get("attention", "")),
            "proactive_thinking": bool(subj_dict.get("proactive_thinking", False)),
            "proactive_idle_seconds": idle_seconds,
            **schedule,
            "character": {
                "name": str(char_dict.get("name", "") or ""),
                "one_line": str(char_dict.get("one_line", "") or ""),
                "persona": str(char_dict.get("persona", "") or ""),
                "relationship": str(char_dict.get("relationship", "") or ""),
                "speech_style": str(char_dict.get("speech_style", "") or ""),
                "notes": str(char_dict.get("notes", "") or ""),
                "mascot_variant": _read_mascot_variant(char_dict),
                "mascot_palette": _read_mascot_palette(char_dict),
            },
        },
        "storage": _read_storage_view(raw_data),
        "models": models_out,
        "plugins": plugins_out,
        "plugin_catalog": catalog_out,
        "raw_toml": masked_text,
    }


def _take_plugin_tail(table: Table) -> list[Comment | Whitespace]:
    body = table.value.body
    end = len(body)
    while end and body[end - 1][0] is None:
        end -= 1
    tail = [item for _, item in body[end:] if isinstance(item, (Comment, Whitespace))]
    del body[end:]
    if end:
        last = body[end - 1][1]
        if isinstance(last, Table):
            tail = _take_plugin_tail(last) + tail
        elif isinstance(last, AoT) and last:
            tail = _take_plugin_tail(last[-1]) + tail
    return tail


def _plugin_comments(item: Item, *, include_inline: bool = True) -> Iterator[Comment | Whitespace]:
    if isinstance(item, Comment):
        yield item
    elif isinstance(item, Whitespace):
        if "\n" in item.s:
            yield item
    else:
        if include_inline and item.trivia.comment:
            yield Comment(Trivia(indent=item.trivia.indent, comment=item.trivia.comment))
        if isinstance(item, (Table, InlineTable)):
            for _, child in item.value.body:
                yield from _plugin_comments(child)
        elif isinstance(item, AoT):
            for child in item.body:
                yield from _plugin_comments(child)
        elif isinstance(item, Array):
            for child in item._iter_items():  # pyright: ignore[reportPrivateUsage]
                if not isinstance(child, Whitespace):
                    yield from _plugin_comments(child)


def _update_plugin_config(
    target: Table | InlineTable,
    source: JsonObject,
    comments: list[Comment | Whitespace],
    *,
    dotted: bool = False,
) -> None:
    dotted_keys = {key.key for key, _ in target.value.body if key is not None and key.is_dotted()}
    for key in dict.fromkeys((*cast(Mapping[str, object], target), *source)):
        val = source.get(key)
        existing = target.item(key) if key in target else None
        if (
            existing is not None
            and val is not None
            and json.dumps(_to_json_value(existing.unwrap()), sort_keys=True)
            == json.dumps(val, sort_keys=True)
        ):
            continue

        inline = dotted or isinstance(target, InlineTable)
        if isinstance(val, dict) and isinstance(existing, (Table, InlineTable)):
            _update_plugin_config(existing, val, comments, dotted=key in dotted_keys)
            if not (isinstance(existing, Table) and existing.is_super_table() and not existing):
                continue
            inline = inline or key in dotted_keys

        replacement: Item | None = None
        if isinstance(val, dict):
            child = tomlkit.inline_table() if inline else tomlkit.table()
            _update_plugin_config(child, val, comments)
            replacement = child
        elif val is not None:
            replacement = tomlkit.item(val, _parent=tomlkit.inline_table() if dotted else target)

        if isinstance(existing, OutOfOrderTableProxy):
            for item_key, item in target.value.body:
                if item_key is not None and item_key.key == key:
                    comments.extend(_plugin_comments(item))
            del target[key]
        elif isinstance(existing, Item):
            loses_inline = (
                replacement is None
                or isinstance(existing, (Table, AoT))
                or isinstance(replacement, (Table, AoT))
            )
            if loses_inline or isinstance(existing, Array):
                comments.extend(_plugin_comments(existing, include_inline=loses_inline))

        if replacement is None:
            if key in target:
                del target[key]
        else:
            target[key] = replacement


def _update_plugins(doc: tomlkit.TOMLDocument, plugins: list[PluginPayload]) -> None:
    existing = doc.item("plugins") if "plugins" in doc else None
    aot = existing if isinstance(existing, AoT) else tomlkit.aot()
    old_tables = list(aot.body)
    identities = [
        (str(table.get("instance_id")), str(table.get("entry")))
        for table in cast(list[Mapping[str, object]], old_tables)
    ]
    available = set(range(len(old_tables)))
    matches: dict[int, int] = {}
    for match_entry in (True, False):
        for index, plugin in enumerate(plugins):
            if index in matches:
                continue
            for old_index, (instance_id, entry) in enumerate(identities):
                if (
                    old_index in available
                    and instance_id == plugin.instance_id
                    and (not match_entry or entry == plugin.entry)
                ):
                    matches[index] = old_index
                    available.remove(old_index)
                    break

    tails: dict[int, list[Comment | Whitespace]] = {}
    end_comments: list[Comment | Whitespace] = []
    after = end_comments
    for index, table in enumerate(old_tables):
        tail = _take_plugin_tail(table)
        if index in available:
            after.extend(_plugin_comments(table))
        else:
            after = tails[index] = []
        (end_comments if index == len(old_tables) - 1 else after).extend(tail)

    del aot[:]
    for index, plugin in enumerate(plugins):
        old_index = matches.get(index)
        table = old_tables[old_index] if old_index is not None else tomlkit.table()
        values: JsonObject = {
            "instance_id": plugin.instance_id,
            "entry": plugin.entry,
            "enabled": plugin.enabled,
        }
        if plugin.config or "config" in table:
            values["config"] = plugin.config
        config_comments: list[Comment | Whitespace] = []
        _update_plugin_config(table, values, config_comments)

        trailing = config_comments + (tails[old_index] if old_index is not None else [])
        if index == len(plugins) - 1:
            trailing.extend(end_comments)
        if not table.as_string().endswith("\n"):
            table.value.add(tomlkit.ws("\n"))
        for item in trailing:
            if isinstance(item, Comment) and not item.trivia.trail.endswith("\n"):
                item.trivia.trail += "\n"
            table.value.add(item)
        if trailing and not trailing[-1].as_string().endswith("\n"):
            table.value.add(tomlkit.ws("\n"))
        aot.insert(len(aot), table)

    if plugins:
        if existing is not aot:
            doc["plugins"] = aot
    elif isinstance(existing, AoT) or (
        isinstance(existing, Item) and is_obj_list(existing.unwrap())
    ):
        del doc["plugins"]
        if any(isinstance(item, Comment) for item in end_comments):
            if not doc.as_string().endswith("\n"):
                doc.add(tomlkit.ws("\n"))
            for item in end_comments:
                doc.add(item)


def _apply_visual_update(
    original_text: str, payload: VisualSave, *, process_web: bool = False
) -> str:
    """在保留原有 TOML 注释的前提下更新核心配置段、模型、存储策略与插件表。"""
    doc = tomlkit.parse(original_text)
    loaded_orig: object = tomllib.loads(original_text)
    original_raw: Mapping[str, object] = loaded_orig if is_str_dict(loaded_orig) else {}
    orig_models_raw = original_raw.get("models")
    orig_models: Mapping[str, object] = orig_models_raw if is_str_dict(orig_models_raw) else {}

    doc["schema_version"] = CURRENT_SCHEMA_VERSION
    doc["console"] = payload.general.console
    if "diagnostics" in doc:
        del doc["diagnostics"]

    host_tbl = _ensure_table(doc, "host")
    host_tbl["data_dir"] = payload.general.data_dir

    if not process_web:
        web_tbl = _ensure_table(doc, "web")
        web_tbl["enabled"] = payload.general.web_enabled
        web_tbl["port"] = payload.general.web_port

    log_tbl = _ensure_table(doc, "logging")
    log_tbl["level"] = payload.general.log_level

    if payload.storage is not None:
        storage_tbl = _ensure_table(doc, "storage")
        for field_name, field_value in payload.storage.model_dump().items():
            storage_tbl[field_name] = field_value

    models_tbl = _ensure_table(doc, "models")
    new_names = {m.name for m in payload.models}
    for existing in orig_models:
        if existing not in new_names and existing in models_tbl:
            del models_tbl[existing]
    for m in payload.models:
        entry = _ensure_table(models_tbl, m.name)
        raw_previous = orig_models.get(m.name)
        previous: Mapping[str, object] = raw_previous if is_str_dict(raw_previous) else {}
        old_model = str(previous.get("model", ""))
        switched = bool(old_model) and old_model.partition("/")[0] != m.model.partition("/")[0]
        endpoint = m.api_base.strip()
        if (
            switched
            and old_model.startswith("openai/")
            and endpoint == previous.get("api_base")
            and endpoint.rstrip("/") == "https://api.openai.com/v1"
        ):
            endpoint = ""
        entry["kind"] = m.kind
        entry["model"] = m.model
        if endpoint:
            entry["api_base"] = endpoint
        elif "api_base" in entry:
            del entry["api_base"]
        if m.proxy is not None:
            proxy_val = m.proxy.strip()
            if proxy_val:
                entry["proxy"] = proxy_val
            elif "proxy" in entry:
                del entry["proxy"]
        if switched or not m.keep_existing_key or m.api_key.strip():
            entry["api_key"] = m.api_key
        else:
            prev_key = previous.get("api_key")
            if isinstance(prev_key, str):
                entry["api_key"] = prev_key
            elif "api_key" not in entry:
                entry["api_key"] = ""
        if m.supports_contents is not None:
            entry["supports_contents"] = list(m.supports_contents)
        if m.kind == "generation":
            # 未改动的隐式额度继续跟随默认策略，避免只编辑角色也固化旧上限。
            if "context_window" in m.model_fields_set and (
                "context_window" in previous or m.context_window != DEFAULT_CONTEXT_WINDOW
            ):
                entry["context_window"] = m.context_window
            window = _read_int(entry, "context_window", DEFAULT_CONTEXT_WINDOW)
            if "max_output_tokens" in m.model_fields_set and (
                "max_output_tokens" in previous
                or m.max_output_tokens != default_output_tokens(window)
            ):
                entry["max_output_tokens"] = m.max_output_tokens
            if "input_limit" in m.model_fields_set:
                if m.input_limit is not None:
                    entry["input_limit"] = m.input_limit
                elif "input_limit" in entry:
                    del entry["input_limit"]
            if m.reasoning_effort is not None:
                effort_val = m.reasoning_effort.strip()
                if effort_val:
                    entry["reasoning_effort"] = effort_val
                elif "reasoning_effort" in entry:
                    del entry["reasoning_effort"]
        else:
            for extra_key in (
                "context_window",
                "max_output_tokens",
                "reasoning_effort",
                "allowed_openai_params",
                "responses_developer_prefix",
            ):
                if extra_key in entry:
                    del entry[extra_key]
            if "input_limit" in m.model_fields_set:
                if m.input_limit is None:
                    if "input_limit" in entry:
                        del entry["input_limit"]
                elif "input_limit" in previous or m.input_limit != DEFAULT_DECISION_INPUT:
                    entry["input_limit"] = m.input_limit

    subj_tbl = _ensure_table(doc, "subject")
    subj_tbl["foreground"] = payload.subject.foreground
    for legacy_key in _LEGACY_SUBJECT_KEYS:
        if legacy_key in subj_tbl:
            del subj_tbl[legacy_key]
    att_val = payload.subject.attention.strip()
    if att_val:
        subj_tbl["attention"] = att_val
    elif "attention" in subj_tbl:
        del subj_tbl["attention"]
    if "proactive_thinking" in payload.subject.model_fields_set:
        subj_tbl["proactive_thinking"] = payload.subject.proactive_thinking
    for key in (
        "proactive_idle_seconds",
        "attention_batch_seconds",
        "attention_batch_size",
        "observe_inbox_per_source_limit",
    ):
        value = getattr(payload.subject, key)
        if (
            key in payload.subject.model_fields_set
            and value is not None
            and (key in subj_tbl or value != getattr(_SUBJECT_DEFAULTS, key))
        ):
            subj_tbl[key] = value

    # 只更新客户端实际提交的子字段，兼容只改重试次数的旧配置和旧版面板。
    for section, policy, defaults in (
        ("foreground_turn", payload.subject.foreground_turn, _SUBJECT_DEFAULTS.foreground_turn),
        ("foreground_retry", payload.subject.foreground_retry, _SUBJECT_DEFAULTS.foreground_retry),
    ):
        if policy is None:
            continue
        for field, value in policy.model_dump(exclude_unset=True).items():
            if value != getattr(defaults, field) or (
                section in subj_tbl and field in subj_tbl[section]
            ):
                if section not in subj_tbl:
                    subj_tbl[section] = tomlkit.table()
                subj_tbl[section][field] = value

    char_tbl = _ensure_table(subj_tbl, "character")
    char_tbl["name"] = payload.subject.character.name
    char_tbl["one_line"] = payload.subject.character.one_line
    char_tbl["persona"] = payload.subject.character.persona
    char_tbl["relationship"] = payload.subject.character.relationship
    char_tbl["speech_style"] = payload.subject.character.speech_style
    char_tbl["notes"] = payload.subject.character.notes
    char_tbl["mascot_variant"] = payload.subject.character.mascot_variant
    char_tbl["mascot_palette"] = payload.subject.character.mascot_palette

    _update_plugins(doc, payload.plugins)
    return tomlkit.dumps(doc)


def save_config_file(
    config_path: Path | None,
    payload: VisualSave | RawSave,
    *,
    owner_data_dir: Path | None,
    validate_resources: Callable[[EngineConfig], None] | None = None,
) -> JsonObject:
    """校验并原子写回 purrcept.toml，复用共享原子写入与滚动备份（保留最近 5 份）。"""
    if config_path is None or not config_path.is_file():
        raise ConfigError("当前未绑定可写入的 purrcept.toml 配置文件。")
    resolved_path = config_path.resolve()
    original_bytes = resolved_path.read_bytes()
    current_rev = hashlib.sha256(original_bytes).hexdigest()
    if payload.revision != current_rev:
        raise ConfigError("配置文件已在磁盘上被其他操作修改，请点击重新读取后再保存。")

    original_text = original_bytes.decode("utf-8-sig")
    if isinstance(payload, VisualSave):
        proposed = _apply_visual_update(
            original_text, payload, process_web=validate_resources is not None
        )
    else:
        proposed = payload.raw_toml
    proposed = _config_secret_view(proposed, original=original_text)

    parsed_proposed: object = tomllib.loads(proposed)
    validated = EngineConfig.validate(
        parsed_proposed, base_dir=resolved_path.parent, interpolate_env=True
    )

    if validate_resources is not None:
        validate_resources(validated)

    if owner_data_dir is not None and owner_data_dir.resolve() != validated.host.data_dir.resolve():
        raise ConfigError("运行期间不允许更改正在占用的 host.data_dir 目录。")

    lock = InstanceLock(validated.host.data_dir) if owner_data_dir is None else None
    if lock is not None:
        lock.acquire()
    try:
        if resolved_path.read_bytes() != original_bytes:
            raise ConfigError("保存期间配置文件被外部修改，已放弃覆盖。")
        backup_file = save_toml_atomic(
            resolved_path,
            proposed,
            backup_dir=validated.host.data_dir / "config-backups",
            keep_backups=5,
            backup_tag=current_rev[:10],
        )
    finally:
        if lock is not None:
            lock.release()

    updated = read_config_view(resolved_path)
    return {
        **updated,
        "saved": True,
        "restart_required": True,
        "backup_name": backup_file.name if backup_file is not None else "",
    }


def resolve_studio_target(config_path: Path | None) -> tuple[Path, int, str]:
    """解析调音室预设路径、采样率与 ffmpeg 程序；未配置时回退默认路径。"""
    if config_path is None or not config_path.is_file():
        return Path(".purrcept-engine/voice-profile.json").resolve(), 32000, "ffmpeg"
    base = config_path.resolve().parent
    try:
        loaded: object = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError):
        loaded = {}
    raw: Mapping[str, object] = loaded if is_str_dict(loaded) else {}
    plugins = raw.get("plugins")
    if is_obj_list(plugins):
        for p in plugins:
            if not is_str_dict(p) or p.get("entry") != "microphone":
                continue
            cfg = p.get("config")
            if not is_str_dict(cfg):
                continue
            prof = str(cfg.get("postprocess_profile", "")).strip()
            rate_raw = cfg.get("sample_rate", 32000)
            rate = (
                rate_raw
                if isinstance(rate_raw, int) and rate_raw in {16000, 24000, 32000, 44100, 48000}
                else 32000
            )
            exe = str(cfg.get("processing_executable", "ffmpeg")).strip() or "ffmpeg"
            target = (base / (prof or ".purrcept-engine/voice-profile.json")).resolve()
            return target, rate, exe
    return (base / ".purrcept-engine/voice-profile.json").resolve(), 32000, "ffmpeg"


def resolve_live2d_target(config_path: Path | None) -> tuple[Path, str] | None:
    """解析已启用或声明的 Live2D 模型校准文件与偏好文件路径。"""
    if config_path is None or not config_path.is_file():
        return None
    base = config_path.resolve().parent
    try:
        loaded: object = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    raw: Mapping[str, object] = loaded if is_str_dict(loaded) else {}
    plugins = raw.get("plugins")
    if not is_obj_list(plugins):
        return None
    for p in plugins:
        if not is_str_dict(p) or p.get("entry") != "live2d":
            continue
        cfg = p.get("config")
        if not is_str_dict(cfg):
            continue
        prof_rel = str(cfg.get("profile_path", "")).strip()
        if not prof_rel:
            continue
        prof_path = (base / prof_rel).resolve()
        if not prof_path.is_file():
            continue
        try:
            profile = ModelProfile.model_validate_json(prof_path.read_bytes())
        except (OSError, ValidationError, ValueError):
            continue
        pref_rel = str(cfg.get("preferences_path", "")).strip()
        pref_path = (
            (base / pref_rel).resolve() if pref_rel else prof_path.with_suffix(".preferences.json")
        )
        return pref_path, profile.model_id
    return None
