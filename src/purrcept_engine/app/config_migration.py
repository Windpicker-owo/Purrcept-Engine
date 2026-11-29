"""配置文件版本迁移（v1 -> v2）与共享原子 TOML 写入/备份工具。

基于 ``tomlkit`` 在保留用户注释、空行与 ``${ENV_VAR}`` 占位符的前提下完成平滑升级，
所有写回操作均先通过完整 Schema 校验并滚动备份原文件，再原子替换磁盘文件。
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
import tomllib
from collections.abc import Mapping, MutableMapping, MutableSequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import tomlkit
from tomlkit.exceptions import ParseError
from tomlkit.items import AoT, Comment, Item, Table, Whitespace

from purrcept_engine.app.config import (
    CURRENT_SCHEMA_VERSION,
    EngineConfig,
    read_config_toml,
)
from purrcept_engine.errors import ConfigError

__all__ = [
    "MigrationResult",
    "build_validation_environ",
    "detect_schema_version",
    "has_legacy_v1_fields",
    "migrate_config_file",
    "migrate_v1_to_v2",
    "needs_migration",
    "save_toml_atomic",
]

_LEGACY_SUBJECT_KEYS = (
    "reflection",
    "reflection_retry",
    "reflection_turn",
    "reflection_batch_seconds",
    "reflection_batch_turns",
    "behavior_review_enabled",
)
_LEGACY_DEFAULT_RETAINED_BYTES = 1_073_741_824  # 旧版默认 1 GiB，升级时收紧至 32 MiB
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """一次配置文件迁移检查或执行的完整结果。"""

    path: Path
    migrated: bool
    from_version: int
    to_version: int
    changes: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    backup_path: Path | None = None
    child_results: tuple[MigrationResult, ...] = ()


@dataclass(frozen=True, slots=True)
class _MigrationPlan:
    """保存已核验的迁移结果与待写回内容，准备阶段不修改文件。"""

    result: MigrationResult
    rendered: str
    backup_dir: Path | None
    children: tuple[_MigrationPlan, ...]


def detect_schema_version(data: Mapping[str, object]) -> int:
    """读取配置字典的 schema_version；缺省时视为旧版 v1。"""
    if "schema_version" not in data:
        return 1
    raw = data["schema_version"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ConfigError("schema_version 必须是正整数（当前支持版本为 2）。")
    return raw


def needs_migration(data: Mapping[str, object]) -> bool:
    """判断配置是否低于当前 schema_version（未写 schema_version 也视为需要升级）。"""
    version = detect_schema_version(data)
    if version > CURRENT_SCHEMA_VERSION:
        raise ConfigError(
            f"配置文件版本（schema_version = {version}）高于当前引擎支持的版本"
            f"（v{CURRENT_SCHEMA_VERSION}），请升级 purrcept-engine。"
        )
    return version < CURRENT_SCHEMA_VERSION


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value)
    return None


def _as_mutable_mapping(value: object) -> MutableMapping[str, object] | None:
    if isinstance(value, MutableMapping):
        return cast(MutableMapping[str, object], value)
    return None


def _doc_get(doc: tomlkit.TOMLDocument, key: str) -> object:
    return cast(Mapping[str, object], doc).get(key)


def has_legacy_v1_fields(data: Mapping[str, object]) -> bool:
    """检查配置中是否存在明确需要迁移的 v1 废弃字段或显式 v1 版本号。"""
    if data.get("schema_version") == 1:
        return True
    if "subjects" in data:
        return False
    if "diagnostics" in data:
        return True
    subject = _as_mapping(data.get("subject"))
    if subject is not None:
        if any(key in subject for key in _LEGACY_SUBJECT_KEYS):
            return True
        attention = subject.get("attention")
        models = _as_mapping(data.get("models"))
        if isinstance(attention, str) and attention.strip() and models is not None:
            target = _as_mapping(models.get(attention))
            if target is not None and target.get("kind", "generation") != "decision":
                return True
    raw_plugins = data.get("plugins")
    if isinstance(raw_plugins, list):
        for item in cast(list[object], raw_plugins):
            plugin_map = _as_mapping(item)
            if plugin_map is not None and plugin_map.get("entry") == "image_generation":
                return True
    return False


def _replace_document(doc: tomlkit.TOMLDocument, rendered: str) -> None:
    """用重排后的 TOML 文本原位刷新文档，避免 doc.clear() 残留顶层注释导致重复。"""
    fresh = tomlkit.parse(rendered)
    dict_cls = cast(type[dict[str, object]], dict)
    doc_map = cast(dict[str, object], doc)
    fresh_map = cast(dict[str, object], fresh)
    dict_cls.clear(doc_map)
    dict_cls.update(doc_map, dict_cls.items(fresh_map))
    doc.__dict__.clear()
    doc.__dict__.update(fresh.__dict__)


def _insert_top_schema_version(doc: tomlkit.TOMLDocument, version: int) -> None:
    """将 schema_version 置于文件顶部（保留开头注释与空行），确保位于根表且索引同步。"""
    if "schema_version" in doc:
        doc["schema_version"] = version
        return
    entries = list(doc.body)
    insert_at = 0
    while insert_at < len(entries) and entries[insert_at][0] is None:
        insert_at += 1

    rebuilt = tomlkit.TOMLDocument(parsed=True)
    for key, item in entries[:insert_at]:
        rebuilt.append(key, item)
    rebuilt.add("schema_version", version)
    if insert_at < len(entries) and isinstance(entries[insert_at][1], (Table, AoT)):
        rebuilt.add(tomlkit.nl())
    for key, item in entries[insert_at:]:
        rebuilt.append(key, item)

    _replace_document(doc, tomlkit.dumps(rebuilt))


def _extract_trailing_table_trivia(table: Table) -> list[Item]:
    """提取表体末尾附着的独立注释与空行，避免删除旧表时误吞紧随其后的用户注释。"""
    body = table.value.body
    idx = len(body)
    while idx > 0:
        key, item = body[idx - 1]
        if key is None and isinstance(item, (Comment, Whitespace)):
            idx -= 1
            continue
        break
    trailing = [item for _, item in body[idx:]]
    if any(isinstance(item, Comment) for item in trailing):
        return trailing
    # 若表末是嵌套子表（如 [diagnostics.extra]），注释会附着在最后一个子表的末尾。
    if idx > 0:
        last_item = body[idx - 1][1]
        if isinstance(last_item, Table):
            return _extract_trailing_table_trivia(last_item)
    return []


def _remove_table_preserving_comments(doc: tomlkit.TOMLDocument, table_key: str) -> None:
    """删除文档顶层表，并将附着在其末尾的独立注释留在原位置。"""
    entries = list(doc.body)
    rebuilt = tomlkit.TOMLDocument(parsed=True)
    for key, item in entries:
        if key is not None and key.key == table_key:
            trailing = _extract_trailing_table_trivia(item) if isinstance(item, Table) else []
            if trailing:
                prev_text = tomlkit.dumps(rebuilt)
                if not prev_text or prev_text.endswith(("\n\n", "\r\n\r\n")):
                    while trailing and isinstance(trailing[0], Whitespace):
                        trailing.pop(0)
                for trivia in trailing:
                    rebuilt.append(None, trivia)
                if not tomlkit.dumps(rebuilt).endswith("\n"):
                    rebuilt.append(None, tomlkit.nl())
            continue
        rebuilt.append(key, item)

    _replace_document(doc, tomlkit.dumps(rebuilt))


def _migrate_diagnostics_to_storage(
    doc: tomlkit.TOMLDocument,
    changes: list[str],
) -> None:
    """将旧版 [diagnostics] 转换为新版人类可读的 [storage] 保留策略。"""
    if "diagnostics" not in doc:
        return
    raw_diag = _as_mutable_mapping(_doc_get(doc, "diagnostics"))
    if raw_diag is None:
        del doc["diagnostics"]
        changes.append("已移除无效的旧版 diagnostics 配置")
        return

    storage = _as_mutable_mapping(_doc_get(doc, "storage"))
    if storage is None:
        storage_tbl = tomlkit.table()
        doc["storage"] = storage_tbl
        storage = cast(MutableMapping[str, object], storage_tbl)

    mapped_notes: list[str] = []
    retention_days = raw_diag.get("retention_days")
    if (
        not isinstance(retention_days, bool)
        and isinstance(retention_days, int)
        and retention_days > 0
        and "debug_trace_ttl_hours" not in storage
    ):
        hours = retention_days * 24
        storage["debug_trace_ttl_hours"] = hours
        mapped_notes.append(f"debug_trace_ttl_hours = {hours}")

    retained_bytes = raw_diag.get("retained_bytes")
    if (
        not isinstance(retained_bytes, bool)
        and isinstance(retained_bytes, int)
        and retained_bytes > 0
        and "debug_trace_max_mb" not in storage
    ):
        if retained_bytes == _LEGACY_DEFAULT_RETAINED_BYTES:
            storage["debug_trace_max_mb"] = 32
            mapped_notes.append("debug_trace_max_mb = 32（由旧默认 1 GiB 收紧以防库膨胀）")
        else:
            mb = max(1, round(retained_bytes / (1024 * 1024)))
            storage["debug_trace_max_mb"] = mb
            mapped_notes.append(f"debug_trace_max_mb = {mb}")

    max_bytes = raw_diag.get("max_bytes")
    if (
        not isinstance(max_bytes, bool)
        and isinstance(max_bytes, int)
        and max_bytes == 0
        and "debug_trace_max_count" not in storage
    ):
        storage["debug_trace_max_count"] = 0
        mapped_notes.append("debug_trace_max_count = 0")

    _remove_table_preserving_comments(doc, "diagnostics")
    detail = f"（已映射：{', '.join(mapped_notes)}）" if mapped_notes else ""
    changes.append(f"已将旧版 [diagnostics] 迁移为 [storage]{detail}")


def migrate_v1_to_v2(doc: tomlkit.TOMLDocument) -> tuple[list[str], list[str]]:
    """在保留注释的前提下将 v1 TOML 文档原位升级至 v2，返回 (改动列表, 警告列表)。"""
    changes: list[str] = []
    warnings: list[str] = []

    raw_data = tomllib.loads(tomlkit.dumps(doc))
    from_version = detect_schema_version(raw_data)
    if from_version > CURRENT_SCHEMA_VERSION:
        raise ConfigError(
            f"配置文件版本（schema_version = {from_version}）高于当前引擎支持的版本"
            f"（v{CURRENT_SCHEMA_VERSION}），请升级 purrcept-engine。"
        )
    if from_version >= CURRENT_SCHEMA_VERSION:
        return changes, warnings

    _insert_top_schema_version(doc, CURRENT_SCHEMA_VERSION)
    changes.append(f"写入 schema_version = {CURRENT_SCHEMA_VERSION}")

    # 多主体根清单只需补充 schema_version（子配置文件由 migrate_config_file 递归迁移）。
    if "subjects" in doc:
        return changes, warnings

    # 1. 清理后台行为审查（reflection / behavior_review）废弃字段
    subject = _as_mutable_mapping(_doc_get(doc, "subject"))
    if subject is not None:
        removed_subject: list[str] = []
        for legacy_key in _LEGACY_SUBJECT_KEYS:
            if legacy_key in subject:
                del subject[legacy_key]
                removed_subject.append(f"subject.{legacy_key}")
        if removed_subject:
            changes.append(f"已移除废弃的行为审查配置：{', '.join(removed_subject)}")

        # 2. 快速注意判断仅支持专用决策模型（kind = "decision"），移除旧版生成模型回退引用
        attention = subject.get("attention")
        models = _as_mutable_mapping(_doc_get(doc, "models"))
        if isinstance(attention, str) and attention.strip() and models is not None:
            att_model = _as_mutable_mapping(models.get(attention))
            if att_model is not None and att_model.get("kind", "generation") != "decision":
                del subject["attention"]
                changes.append(
                    f"已移除指向生成模型 '{attention}' 的 subject.attention（消息改为直接唤醒主脑）"
                )
                warnings.append(
                    f'原 subject.attention = "{attention}" 使用的是对话生成模型；'
                    '新版快速注意判断仅支持专用决策模型（kind = "decision"，如 JEV）。'
                    "当前已自动切换为直连主脑，如需快速筛选请在 [models.attention] "
                    "配置专用决策模型。"
                )

    # 3. 迁移旧版 [diagnostics] -> [storage]
    _migrate_diagnostics_to_storage(doc, changes)

    # 4. 规范化旧版内置插件别名
    plugins = _doc_get(doc, "plugins")
    if isinstance(plugins, (AoT, MutableSequence)):
        renamed_plugins = 0
        for item in cast(MutableSequence[object], plugins):
            table = _as_mutable_mapping(item)
            if table is not None and table.get("entry") == "image_generation":
                table["entry"] = "gpt_image"
                renamed_plugins += 1
        if renamed_plugins:
            changes.append(
                f'已将 {renamed_plugins} 处旧插件入口 "image_generation" 规范为 "gpt_image"'
            )

    return changes, warnings


def save_toml_atomic(
    path: Path,
    content: str | tomlkit.TOMLDocument,
    *,
    backup_dir: Path | None = None,
    keep_backups: int = 5,
    backup_tag: str | None = None,
) -> Path | None:
    """将 TOML 文本原子写回磁盘，可选在写入前滚动备份原文件。

    Args:
        path: 目标 TOML 文件路径。
        content: 待写入的 TOML 字符串或 ``tomlkit.TOMLDocument``。
        backup_dir: 备份目录；为 None 或目标文件尚不存在时不创建备份。
        keep_backups: 滚动保留的最新备份份数，默认保留最近 5 份。
        backup_tag: 可选备份文件名后缀标记（默认使用时间戳与内容哈希前 8 位）。

    Returns:
        本次创建的备份文件路径；未创建备份时返回 None。
    """
    resolved = path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    rendered = content if isinstance(content, str) else tomlkit.dumps(content)
    encoded = rendered.encode("utf-8")

    backup_path: Path | None = None
    if backup_dir is not None and resolved.is_file():
        original_bytes = resolved.read_bytes()
        digest = hashlib.sha256(original_bytes).hexdigest()[:8]
        tag = backup_tag or f"{int(time.time())}-{digest}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        candidate = backup_dir / f"{resolved.name}.{tag}.bak"
        if candidate.exists():
            candidate = backup_dir / f"{resolved.name}.{tag}-{digest}.bak"
        candidate.write_bytes(original_bytes)
        backup_path = candidate
        if keep_backups > 0:
            backups = sorted(
                backup_dir.glob(f"{resolved.name}.*.bak"),
                key=lambda item: (item.stat().st_mtime, item.name),
                reverse=True,
            )
            for stale in backups[keep_backups:]:
                stale.unlink(missing_ok=True)

    fd, temp_name = tempfile.mkstemp(prefix=".purrcept-cfg-", dir=resolved.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, resolved)
    finally:
        Path(temp_name).unlink(missing_ok=True)

    return backup_path


def build_validation_environ(text: str, environ: Mapping[str, str] | None) -> dict[str, str]:
    """为迁移或向导校验补齐未设置的 ${ENV_VAR} 占位值，避免未配环境变量时阻塞校验。"""
    base = dict(os.environ if environ is None else environ)
    for match in _ENV_VAR_RE.finditer(text):
        var_name = match.group(1)
        if not base.get(var_name):
            base[var_name] = "placeholder-for-migration-validation"
    return base


def _default_backup_dir(config_path: Path, raw_data: Mapping[str, object]) -> Path:
    """解析默认备份目录：单主体写入 <data_dir>/config-backups，根清单写入 .purrcept-backups。"""
    if "subjects" in raw_data:
        return config_path.parent / ".purrcept-backups"
    host = _as_mapping(raw_data.get("host"))
    raw_dir = host.get("data_dir") if host is not None else None
    data_dir = (
        Path(raw_dir) if isinstance(raw_dir, str) and raw_dir.strip() else Path(".purrcept-engine")
    )
    resolved_data = data_dir if data_dir.is_absolute() else (config_path.parent / data_dir)
    return resolved_data.resolve() / "config-backups"


def _parse_toml_document(path: Path) -> tuple[tomlkit.TOMLDocument, dict[str, object]]:
    """同时以 tomllib 与 tomlkit 解析文件，语法错误时复用带行列号的可读报错。"""
    raw_data = read_config_toml(path)
    text = path.read_bytes().decode("utf-8-sig")
    try:
        doc = tomlkit.parse(text)
    except ParseError as error:
        raise ConfigError(f"无法以注释保留模式解析 {path.name}：{error}") from None
    return doc, raw_data


def _prepare_migration(
    path: Path,
    *,
    backup_dir: Path | None,
    environ: Mapping[str, str] | None,
    recursive: bool,
    is_child: bool = False,
) -> _MigrationPlan:
    """在任何写回前解析并校验单主体配置或整份根清单。"""
    resolved = path.resolve()
    doc, raw_data = _parse_toml_document(resolved)
    from_version = detect_schema_version(raw_data)
    if from_version > CURRENT_SCHEMA_VERSION:
        raise ConfigError(
            f"配置文件 {resolved.name} 版本（schema_version = {from_version}）高于当前引擎支持的"
            f"版本（v{CURRENT_SCHEMA_VERSION}），请升级 purrcept-engine。"
        )

    is_root = "subjects" in raw_data
    if is_root and is_child:
        raise ConfigError("主体子配置必须是单主体配置。")
    changes: list[str] = []
    warnings: list[str] = []
    if from_version < CURRENT_SCHEMA_VERSION:
        changes, warnings = migrate_v1_to_v2(doc)

    rendered = tomlkit.dumps(doc)
    migrated_raw = tomllib.loads(rendered)
    children: list[_MigrationPlan] = []
    if is_root and (changes or recursive):
        from purrcept_engine.app.manifest import validate_root_manifest

        # 清单中的路径必须按启动时的同一套环境变量规则展开。
        # 写回仍使用原 TOML 文本，保留占位符与注释。
        root = validate_root_manifest(migrated_raw, environ=environ)
        if recursive:
            child_paths: set[Path] = set()
            for key, entry in root.subjects.items():
                child_path = (resolved.parent / entry.config).resolve()
                if child_path in child_paths:
                    raise ConfigError(f"主体 {key} 重复引用配置文件：{child_path}")
                child_paths.add(child_path)
                try:
                    children.append(
                        _prepare_migration(
                            child_path,
                            backup_dir=backup_dir,
                            environ=environ,
                            recursive=False,
                            is_child=True,
                        )
                    )
                except ConfigError as error:
                    raise ConfigError(f"主体 {key}（{child_path}）迁移失败：{error}") from error
    elif changes or is_child:
        EngineConfig.validate(
            migrated_raw,
            base_dir=resolved.parent,
            interpolate_env=True,
            environ=build_validation_environ(rendered, environ),
        )

    child_results = tuple(child.result for child in children)
    any_migrated = bool(changes) or any(child.migrated for child in child_results)
    result = MigrationResult(
        path=resolved,
        migrated=any_migrated,
        from_version=from_version,
        to_version=CURRENT_SCHEMA_VERSION if changes else from_version,
        changes=tuple(changes),
        warnings=tuple(warnings),
        child_results=child_results,
    )
    target_backup_dir = (
        (backup_dir or _default_backup_dir(resolved, migrated_raw)) if changes else None
    )
    return _MigrationPlan(result, rendered, target_backup_dir, tuple(children))


def _write_migration(plan: _MigrationPlan) -> MigrationResult:
    """写回已完整校验的配置，所有子配置就绪后才更新根清单。"""
    children = tuple(_write_migration(child) for child in plan.children)
    result = plan.result
    backup_path: Path | None = None
    if result.changes:
        backup_path = save_toml_atomic(
            result.path,
            plan.rendered,
            backup_dir=plan.backup_dir,
            backup_tag=f"v{result.from_version}-{int(time.time())}",
        )
    return replace(result, backup_path=backup_path, child_results=children)


def migrate_config_file(
    path: Path,
    *,
    dry_run: bool = False,
    backup_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    recursive: bool = True,
) -> MigrationResult:
    """预先校验整份配置及子配置，再备份并逐个原子写回，或返回迁移预览。"""
    plan = _prepare_migration(path, backup_dir=backup_dir, environ=environ, recursive=recursive)
    return plan.result if dry_run else _write_migration(plan)
