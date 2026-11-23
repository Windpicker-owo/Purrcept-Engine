"""为后台编辑器读取、校验并原子保存配置文件，解析调音室与身体插件的配置路径。

源码和表单共用凭据掩码。校验使用展开环境变量的副本，写回时保留 TOML 表达式。
配置在重启时由宿主加载，这里的保存只更新磁盘与备份。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Callable, Iterator, Mapping, MutableMapping, MutableSequence
from pathlib import Path
from typing import Literal, TypeGuard, cast

import tomlkit
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.items import AoT, Array, Comment, InlineTable, Item, Table, Trivia, Whitespace

from purrcept_engine.app.config import EngineConfig
from purrcept_engine.app.onboarding import PLUGIN_GUIDES
from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.locking import InstanceLock
from purrcept_engine.plugins.live2d.models import ModelProfile
from purrcept_engine.values import JsonObject, JsonValue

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


class GeneralPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    data_dir: str = Field(min_length=1, max_length=512)
    console: bool = True
    web_enabled: bool = True
    web_port: int = Field(ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"


class SubjectPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    foreground: str = Field(min_length=1, max_length=64)
    attention: str = ""
    reflection: str = ""
    proactive_thinking: bool = False
    proactive_idle_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    behavior_review_enabled: bool = True
    character: CharacterPayload = Field(default_factory=CharacterPayload)


class ModelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    kind: Literal["generation", "decision"] = "generation"
    model: str = Field(min_length=1, max_length=256)
    api_base: str = Field(default="", max_length=512)
    api_key: str = ""
    keep_existing_key: bool = True
    context_window: int = Field(default=64000, gt=0)
    max_output_tokens: int = Field(default=4096, gt=0)
    input_limit: int = Field(default=16000, gt=0)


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


def read_config_view(config_path: Path | None) -> JsonObject:
    """读取并生成供 WebUI 双模配置编辑器使用的脱敏视图。"""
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

    validation_error: str | None = None
    try:
        EngineConfig.validate(
            tomllib.loads(text), base_dir=config_path.parent, interpolate_env=True
        )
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
    web_port_raw = web_sec.get("port", 8765) if is_str_dict(web_sec) else 8765
    web_port = web_port_raw if isinstance(web_port_raw, int) else 8765

    log_sec = raw_data.get("logging")
    log_level_raw = log_sec.get("level", "INFO") if is_str_dict(log_sec) else "INFO"
    log_level = log_level_raw if log_level_raw in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO"

    subj_sec = raw_data.get("subject")
    subj_dict: Mapping[str, object] = subj_sec if is_str_dict(subj_sec) else {}
    char_sec = subj_dict.get("character")
    char_dict: Mapping[str, object] = char_sec if is_str_dict(char_sec) else {}
    idle_raw = subj_dict.get("proactive_idle_seconds", 300.0)
    idle_seconds = float(idle_raw) if isinstance(idle_raw, (int, float)) else 300.0
    review_en_raw = subj_dict.get("behavior_review_enabled", True)
    review_enabled = review_en_raw if isinstance(review_en_raw, bool) else True

    models_out: list[JsonValue] = []
    models_sec = raw_data.get("models")
    if is_str_dict(models_sec):
        for name, item in models_sec.items():
            if not is_str_dict(item):
                continue
            raw_key = str(item.get("api_key", ""))
            hint, env_expr, has_key = _mask_key_hint(raw_key)
            cw_raw = item.get("context_window", 64000)
            mot_raw = item.get("max_output_tokens", 4096)
            il_raw = item.get("input_limit", 16000)
            models_out.append(
                {
                    "name": name,
                    "kind": "decision" if item.get("kind") == "decision" else "generation",
                    "model": str(item.get("model", "")),
                    "api_base": str(item.get("api_base", "")),
                    "api_key_hint": hint,
                    "env_expr": env_expr,
                    "has_api_key": has_key,
                    "context_window": cw_raw if isinstance(cw_raw, int) else 64000,
                    "max_output_tokens": mot_raw if isinstance(mot_raw, int) else 4096,
                    "input_limit": il_raw if isinstance(il_raw, int) else 16000,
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
                "summary": guide.summary,
                "default_config": snippet_cfg,
                "snippet": guide.toml_snippet,
            }
        )

    fg_str = str(subj_dict.get("foreground", ""))
    refl_str = str(subj_dict.get("reflection", fg_str))
    return {
        "available": True,
        "config_name": config_path.name,
        "revision": revision,
        "validation_error": validation_error,
        "general": {
            "data_dir": data_dir,
            "console": console_enabled,
            "web_enabled": web_enabled,
            "web_port": web_port,
            "log_level": log_level,
        },
        "subject": {
            "foreground": fg_str,
            "attention": str(subj_dict.get("attention", "")),
            "reflection": refl_str,
            "proactive_thinking": bool(subj_dict.get("proactive_thinking", False)),
            "proactive_idle_seconds": idle_seconds,
            "behavior_review_enabled": review_enabled,
            "character": {
                "name": str(char_dict.get("name", "") or ""),
                "one_line": str(char_dict.get("one_line", "") or ""),
                "persona": str(char_dict.get("persona", "") or ""),
                "relationship": str(char_dict.get("relationship", "") or ""),
                "speech_style": str(char_dict.get("speech_style", "") or ""),
                "notes": str(char_dict.get("notes", "") or ""),
            },
        },
        "models": models_out,
        "plugins": plugins_out,
        "plugin_catalog": catalog_out,
        "raw_toml": masked_text,
    }


def _take_plugin_tail(table: Table) -> list[Comment | Whitespace]:
    """取出插件末尾的注释和空行，注释可能挂在最后一个配置子表中。"""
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
    """把即将移除的插件表或配置项中的注释保留为独立注释行。"""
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
            # 数组迭代只返回值；语法项还包含数组行内的注释。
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
    """同步配置键，递归更新现有的标准表及内联表。"""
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
            # 隐式表清空后没有表头，用内联表或显式表保留空对象。
            inline = inline or key in dotted_keys

        replacement: Item | None = None
        if isinstance(val, dict):
            child = tomlkit.inline_table() if inline else tomlkit.table()
            _update_plugin_config(child, val, comments)
            replacement = child
        elif val is not None:
            # 点分键的值仍需写在当前表中，避免生成新的 [[表头]]。
            replacement = tomlkit.item(val, _parent=tomlkit.inline_table() if dotted else target)

        if isinstance(existing, OutOfOrderTableProxy):
            # 逐项删除会改变代理里的分段索引，改为一次替换分散的表段并保留注释。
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
    """按表单顺序写入插件，复用现有表并保留插件间及最后的注释。"""
    existing = doc.item("plugins") if "plugins" in doc else None
    aot = existing if isinstance(existing, AoT) else tomlkit.aot()
    old_tables = list(aot.body)
    identities = [
        (str(table.get("instance_id")), str(table.get("entry")))
        for table in cast(list[Mapping[str, object]], old_tables)
    ]
    available = set(range(len(old_tables)))
    matches: dict[int, int] = {}
    # 先为整个表单匹配完整身份，再用 instance_id 匹配更改入口的实例。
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
    # 被删除的段沿用前一个保留插件的位置，原来的尾部注释仍放在插件区末尾。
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
    """在保留原有 TOML 注释的前提下更新核心配置段、模型与插件表。"""
    doc = tomlkit.parse(original_text)
    loaded_orig: object = tomllib.loads(original_text)
    original_raw: Mapping[str, object] = loaded_orig if is_str_dict(loaded_orig) else {}
    orig_models_raw = original_raw.get("models")
    orig_models: Mapping[str, object] = orig_models_raw if is_str_dict(orig_models_raw) else {}

    doc["console"] = payload.general.console

    host_tbl = _ensure_table(doc, "host")
    host_tbl["data_dir"] = payload.general.data_dir

    if not process_web:
        web_tbl = _ensure_table(doc, "web")
        web_tbl["enabled"] = payload.general.web_enabled
        web_tbl["port"] = payload.general.web_port

    log_tbl = _ensure_table(doc, "logging")
    log_tbl["level"] = payload.general.log_level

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
        # 早期表单把 OpenAI 公共端点写入新条目。切换服务商时收回这项默认值，
        # 自建网关和本次明确修改的地址继续按用户填写的值保存。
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
            # TOML 不表示 null，后台清空地址时删除字段，让服务商选择默认端点。
            del entry["api_base"]
        if switched or not m.keep_existing_key or m.api_key.strip():
            entry["api_key"] = m.api_key
        else:
            prev_key = previous.get("api_key")
            if isinstance(prev_key, str):
                entry["api_key"] = prev_key
            elif "api_key" not in entry:
                entry["api_key"] = ""
        if m.kind == "generation":
            entry["context_window"] = m.context_window
            entry["max_output_tokens"] = m.max_output_tokens
        else:
            for extra_key in ("context_window", "max_output_tokens", "reasoning_effort"):
                if extra_key in entry:
                    del entry[extra_key]
            entry["input_limit"] = m.input_limit

    subj_tbl = _ensure_table(doc, "subject")
    subj_tbl["foreground"] = payload.subject.foreground
    subj_tbl["reflection"] = payload.subject.reflection or payload.subject.foreground
    att_val = payload.subject.attention.strip()
    if att_val:
        subj_tbl["attention"] = att_val
    elif "attention" in subj_tbl:
        del subj_tbl["attention"]
    subj_tbl["proactive_thinking"] = payload.subject.proactive_thinking
    subj_tbl["proactive_idle_seconds"] = payload.subject.proactive_idle_seconds
    subj_tbl["behavior_review_enabled"] = payload.subject.behavior_review_enabled

    char_tbl = _ensure_table(subj_tbl, "character")
    char_tbl["name"] = payload.subject.character.name
    char_tbl["one_line"] = payload.subject.character.one_line
    char_tbl["persona"] = payload.subject.character.persona
    char_tbl["relationship"] = payload.subject.character.relationship
    char_tbl["speech_style"] = payload.subject.character.speech_style
    char_tbl["notes"] = payload.subject.character.notes

    _update_plugins(doc, payload.plugins)

    return tomlkit.dumps(doc)


def save_config_file(
    config_path: Path | None,
    payload: VisualSave | RawSave,
    *,
    owner_data_dir: Path | None,
    validate_resources: Callable[[EngineConfig], None] | None = None,
) -> JsonObject:
    """校验并原子写回 purrcept.toml，自动滚动保留最近 5 份配置备份。"""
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
        backup_dir = validated.host.data_dir / "config-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_file = backup_dir / f"{resolved_path.name}.{current_rev[:10]}.bak"
        if not backup_file.exists():
            backup_file.write_bytes(original_bytes)
        backups = sorted(
            backup_dir.glob(f"{resolved_path.name}.*.bak"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for stale in backups[5:]:
            stale.unlink(missing_ok=True)

        fd, temp_name = tempfile.mkstemp(prefix=".purrcept-cfg-", dir=resolved_path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(proposed.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, resolved_path)
        finally:
            Path(temp_name).unlink(missing_ok=True)
    finally:
        if lock is not None:
            lock.release()

    updated = read_config_view(resolved_path)
    return {
        **updated,
        "saved": True,
        "restart_required": True,
        "backup_name": backup_file.name,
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
