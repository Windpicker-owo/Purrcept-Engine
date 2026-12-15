"""Notebook 插件：跨平台 Markdown 长期记忆文件管理、分层阅读、检索与插件装配入口。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.domain.context.capacity import estimate_text_tokens
from purrcept_engine.domain.context.home_note import HomeSnapshot
from purrcept_engine.domain.notebook.contracts import (
    BackgroundModel,
    Document,
    ModelRequirement,
    NotebookRequirement,
    NotebookStore,
    Publication,
)
from purrcept_engine.domain.notebook.search import query_terms, search_snippet
from purrcept_engine.domain.notebook.segments import (
    NoteSegment,
    SegmentHit,
    SegmentWork,
    new_segment_id,
    parse_segments,
)
from purrcept_engine.domain.notebook.settings import EmbeddingSettings
from purrcept_engine.errors import EngineError, HostStateError, StorageError
from purrcept_engine.infrastructure.files import DownloadError, download_file
from purrcept_engine.plugin_system import (
    CallContext,
    CallOutcome,
    CapabilityDeclaration,
    EvidencePage,
    EvidencePort,
    EvidenceSnapshot,
    FunctionCapability,
    ObjectDeclaration,
    PluginBlueprint,
    PluginFactory,
    PluginPorts,
    PluginRuntime,
    typed_factory,
)
from purrcept_engine.plugins.notebook_memory import ConsolidationSettings, NotebookMemory
from purrcept_engine.plugins.skills import ParsedNote, note_overview, note_preview, parse_note
from purrcept_engine.values import JsonObject, JsonValue, decode_object, encode_json

_SUFFIXES = frozenset({".md", ".markdown"})
_DOCUMENT_TITLE = re.compile(r"\s*# [^\n]*")
_NOTES_PER_COLLECTION = 4
_INVALID_SEGMENT = re.compile(r'[\x00-\x1f<>:"|?*]')
_DEVICE_NAME = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.IGNORECASE)
_DATE_ARCHIVE = re.compile(r"(?:19|20)\d{2}(?:[-_.年]\d{1,2}[-_.月]\d{1,2}|\d{4})")
_HOW_TO_REST = """---
name: how-to-rest
description: 想睡觉、打盹或长时间休息时查看。到点不会自动醒来。
---

# 休息

1. 调用 `me.bed.rest(expected_duration_minutes=...)` 躺下。已经在休息时再调用只更新打算时长。
2. 时间到了也不会自动醒来。休息够了调用 `me.bed.leave()`。
3. 醒着时 `leave` 没有副作用。
"""
_JOURNAL = """# 笔记本

这里是普通笔记，没有 when-to-use description，因此不会出现在每轮技能目录里。
可以用来记下今天发生的事、未完成的想法，或整理后的草稿。
"""


class NotebookError(EngineError):
    """文件、路径或版本校验失败时抛出的业务异常。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class NotebookPublicationError(EngineError):
    """原子替换阶段发生系统错误时抛出，携带暂存与目标恢复信息。"""

    def __init__(self, native_error: OSError, recovery: JsonObject) -> None:
        super().__init__(str(native_error) + "；发布结果须核对实际文件，恢复位置见回执。")
        self.native_error = native_error
        self.recovery = recovery


class NotebookRegistrationError(EngineError):
    """磁盘文件已写入但数据库快照或索引登记失败时抛出。"""

    def __init__(self, error: StorageError | NotebookError, result: JsonObject) -> None:
        super().__init__("文件已发布，但快照或索引登记失败；请核对文件，不要重复追加。")
        self.error, self.result = error, result


_DRAFT_ONLY = ContextVar("notebook_draft_only", default=False)


def _is_link(path: Path) -> bool:
    """跨平台判断路径是否为符号链接或 Windows 目录联接（junction）。"""
    return path.is_symlink() or path.is_junction()


def _is_legacy_date_memory(path: str) -> bool:
    """识别旧版按日期平铺在 memory/ 根目录的碎片页，避免挤占自动摘要目录。"""
    parts = path.split("/")
    return (
        len(parts) == 2 and parts[0].casefold() == "memory" and bool(_DATE_ARCHIVE.search(parts[1]))
    )


def normalize_path_parts(raw: str) -> tuple[str, ...]:
    """校验并返回规范化的相对路径片段，拒绝越界、保留设备名与非法字符。"""
    text = raw.strip().replace("\\", "/")
    if not text or text in (".", "./"):
        return ()
    if text.startswith(("/", "~")) or len(text) > 512:
        raise NotebookError("笔记路径须为根目录内的有限相对路径。", code="invalid_path")
    parts = tuple(part for part in text.split("/") if part not in ("", "."))
    if any(
        part == ".."
        or _INVALID_SEGMENT.search(part)
        or _DEVICE_NAME.match(part)
        or part.endswith((".", " "))
        or len(part) > 128
        for part in parts
    ):
        raise NotebookError("笔记路径包含无效、保留或上级目录片段。", code="invalid_path")
    return parts


_parts = normalize_path_parts


def _version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def create_exclusive(staged: Path, target: Path, *, use_link: bool | None = None) -> None:
    """跨平台将暂存文件原子发布为新文件，目标已存在时抛出 FileExistsError。"""
    should_link = (os.name != "nt") if use_link is None else use_link
    if not should_link:
        os.rename(staged, target)
        return
    try:
        os.link(staged, target)
    except FileExistsError:
        raise
    except OSError:
        if target.exists():
            raise FileExistsError(f"目标文件已存在：{target}") from None
        os.rename(staged, target)
    else:
        staged.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class _Scan:
    """一次有界目录扫描的条目、技能目录、笔记列表与缺口记录。"""

    kind: Literal["dir", "file"]
    entries: tuple[JsonValue, ...]
    skills: tuple[JsonObject, ...]
    issues: tuple[JsonObject, ...]
    notes: tuple[ParsedNote, ...] = ()


@dataclass(frozen=True, slots=True)
class _StatEntry:
    """单个 Markdown 路径的轻量 stat 指纹及解析/错误缓存，避免未变文件重复读盘哈希。"""

    signature: tuple[int, int, int, int]
    note: ParsedNote | None
    issue: JsonObject | None


class _Files:
    """跨平台同步文件边界，在工作线程中执行原子读写与根目录边界校验。"""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int,
        max_entries: int,
        max_depth: int,
        file_max_bytes: int,
        home_path: str = "HOME.md",
        home_max_tokens: int = 1200,
    ) -> None:
        self.root = root
        self.max_bytes, self.max_entries, self.max_depth = max_bytes, max_entries, max_depth
        self.file_max_bytes = file_max_bytes
        self.home_path = home_path
        self.home_max_tokens = home_max_tokens
        self._stat_cache: dict[str, _StatEntry] = {}

    def start(self, seed_examples: bool) -> None:
        """初始化并固定解析后的根目录；按需写入缺失的示例笔记。"""
        self.root.mkdir(parents=True, exist_ok=True)
        self.root = self.root.resolve(strict=True)
        if seed_examples:
            for path, content in (("how-to-rest.md", _HOW_TO_REST), ("journal.md", _JOURNAL)):
                if not (self.root / path).exists():
                    self.write(path, content, None)

    def target(self, raw: str, *, note: bool = False) -> Path:
        """将相对路径解析为根目录内的安全目标路径，拒绝逃逸和越权写入。"""
        parts = _parts(raw)
        if note and (not parts or Path(parts[-1]).suffix.lower() not in _SUFFIXES):
            raise NotebookError("正文路径必须是 Markdown 文件。", code="invalid_path")
        if _is_link(self.root):
            raise NotebookError("运行中的笔记根目录已被链接替换。", code="path_escape")
        target = self.root.joinpath(*parts).resolve(strict=False)
        if not target.is_relative_to(self.root):
            raise NotebookError("笔记路径或链接逃出根目录。", code="path_escape")
        if _DRAFT_ONLY.get() and target.is_relative_to((self.root / "memory").resolve()):
            raise NotebookError("草稿不能修改 memory/ 整理区。", code="protected_memory")
        return target

    def relative(self, target: Path) -> str:
        """将根目录内的实际路径转为 POSIX 风格相对路径。"""
        text = target.relative_to(self.root).as_posix()
        return "" if text == "." else text

    def _read_bytes(self, target: Path, *, max_bytes: int | None = None) -> tuple[bytes, float]:
        """单次读取受限大小的文件字节，并在读写前后核验路径边界与 stat 一致性。"""
        limit = self.max_bytes if max_bytes is None else max_bytes
        resolved = target.resolve(strict=True)
        if not resolved.is_relative_to(self.root):
            raise NotebookError("实际打开的文件不在笔记根内。", code="path_escape")
        if _DRAFT_ONLY.get() and resolved.is_relative_to((self.root / "memory").resolve()):
            raise NotebookError("草稿不能修改 memory/ 整理区。", code="protected_memory")
        with open(resolved, "rb") as source:
            before = os.fstat(source.fileno())
            data = source.read(limit + 1)
            after = os.fstat(source.fileno())
            if len(data) > limit:
                raise NotebookError("笔记正文超过配置字节上限。", code="file_too_large")
            if (
                before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or not os.path.samestat(after, target.stat())
            ):
                raise NotebookError(
                    "笔记在稳定读取期间发生变化，请重新读取。", code="version_conflict"
                )
            return data, after.st_mtime

    def cached_mtime_ns(self, rel_path: str) -> int:
        """读取已缓存路径的最近 stat 修改时间（纳秒），未缓存时返回 0。"""
        entry = self._stat_cache.get(rel_path)
        return entry.signature[0] if entry is not None else 0

    def _verify_expected(self, target: Path, expected: str | None) -> None:
        """核验已有文件当前 SHA-256 内容哈希是否与预期版本一致。"""
        if expected is None:
            raise NotebookError(
                "文件版本已变化或未提供，须重新读取后修改。", code="version_conflict"
            )
        limit = (
            self.max_bytes
            if target.suffix.lower() in _SUFFIXES
            and not target.is_relative_to(self.root / "attachments")
            else self.file_max_bytes
        )
        try:
            data, _ = self._read_bytes(target, max_bytes=limit)
        except FileNotFoundError as error:
            raise NotebookError(
                "文件版本已变化或目标已不存在，须重新读取后修改。", code="version_conflict"
            ) from error
        if _version(data) != expected:
            raise NotebookError(
                "文件版本已变化或未提供，须重新读取后修改。", code="version_conflict"
            )

    def attachment_target(self, raw: str) -> Path:
        """校验并返回 attachments/ 目录内的附件保存路径。"""
        parts = _parts(raw)
        if len(parts) < 2 or parts[0] != "attachments":
            raise NotebookError("保存路径必须位于 attachments/ 目录内。", code="invalid_path")
        area = self.root / "attachments"
        target = self.target(raw)
        if _is_link(area) or not target.is_relative_to(area):
            raise NotebookError("附件目录或链接偏离原始附件区域。", code="path_escape")
        return target

    def prepare_attachment(self, raw: str) -> None:
        """下载前校验附件路径合法性并确认目标尚未存在。"""
        target = self.attachment_target(raw)
        if target.exists():
            raise NotebookError("保存目标已经存在，不能覆盖。", code="version_conflict")

    def save_attachment(self, raw: str, data: bytes) -> JsonObject:
        """将原始附件写入临时文件并原子发布到 attachments/，拒绝覆盖已有文件。"""
        self.prepare_attachment(raw)
        if len(data) > self.file_max_bytes:
            raise NotebookError("文件超过附件字节上限。", code="file_too_large")
        target = self.attachment_target(raw)
        target.parent.mkdir(parents=True, exist_ok=True)
        target = self.attachment_target(raw)
        fd, temporary = tempfile.mkstemp(prefix=".purrcept-", suffix=".tmp", dir=target.parent)
        staged = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as output:
                if not staged.resolve(strict=True).is_relative_to(self.root / "attachments"):
                    raise NotebookError("实际附件暂存位置越界。", code="path_escape")
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            target = self.attachment_target(raw)
            try:
                create_exclusive(staged, target)
            except FileExistsError as error:
                raise NotebookError(
                    "保存目标已经存在，不能覆盖。", code="version_conflict"
                ) from error
        finally:
            if staged.exists():
                staged.unlink()
        return {**self._file_metadata(target, data), "created": True, "changed": True}

    def _file_metadata(self, target: Path, data: bytes) -> JsonObject:
        return {
            "path": self.relative(target),
            "absolute_path": str(target),
            "name": target.name,
            "bytes": len(data),
            "version": _version(data),
        }

    def file_info(self, raw: str) -> JsonObject:
        """读取任意根目录内文件的大小与 SHA-256 版本，不解码二进制正文。"""
        target = self.target(raw)
        if not target.is_file():
            raise NotebookError("指定文件不存在。", code="file_missing")
        try:
            data, _ = self._read_bytes(target, max_bytes=self.file_max_bytes)
        except OSError as error:
            raise NotebookError("指定文件不能读取。", code="file_unreadable") from error
        return self._file_metadata(target, data)

    def read_target(self, target: Path) -> ParsedNote:
        """读取并解析目标 Markdown 笔记，返回正文、哈希与修改时间。"""
        try:
            data, modified_at = self._read_bytes(target)
            content = data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise NotebookError("笔记不是有效 UTF-8。", code="invalid_encoding") from error
        except OSError as error:
            raise NotebookError(
                f"笔记文件不能读取：{self.relative(target)}。", code="file_unreadable"
            ) from error
        return parse_note(
            self.relative(target),
            content,
            version=_version(data),
            byte_count=len(data),
            occurred_at=modified_at,
        )

    def read(self, raw: str) -> ParsedNote:
        """按精确路径或唯一 name/stem 别名读取 Markdown 笔记。"""
        target = self.target(raw)
        if len(_parts(raw)) == 1 and (
            not target.is_file() or target.suffix.lower() not in _SUFFIXES
        ):
            scan = self.scan("", enforce_entry_limit=False)
            if scan.issues:
                raise NotebookError(
                    "目录不完整，不能确认别名的唯一目标。", code="catalog_incomplete"
                )
            matches = [
                entry["path"]
                for entry in self._flat(scan.entries)
                if entry.get("type") == "file"
                and (
                    entry.get("name") == raw.strip() or Path(str(entry["path"])).stem == raw.strip()
                )
            ]
            if len(matches) == 1 and isinstance(matches[0], str):
                target = self.target(matches[0], note=True)
        if target.suffix.lower() not in _SUFFIXES or not target.is_file():
            raise NotebookError("指定笔记不存在或不是 Markdown 文件。", code="file_missing")
        return self.read_target(target)

    def _flat(self, entries: tuple[JsonValue, ...] | list[JsonValue]) -> Iterator[JsonObject]:
        for entry in entries:
            if isinstance(entry, dict):
                yield entry
                children = entry.get("entries")
                if isinstance(children, list):
                    yield from self._flat(children)

    def scan(
        self,
        raw: str,
        *,
        optional_directory: bool = False,
        enforce_entry_limit: bool = True,
    ) -> _Scan:
        """在条目数和深度上限内扫描目录树、技能与普通笔记；未变文件直接命中 stat 缓存。"""
        target = self.target(raw)
        try:
            mode = target.stat().st_mode
        except NotADirectoryError as error:
            # Linux 在父路径为普通文件时直接报告 ENOTDIR，不能当作缺失的可选目录。
            raise NotebookError("上级路径不是目录。", code="invalid_path") from error
        except FileNotFoundError as error:
            if optional_directory:
                for relative_parent in target.relative_to(self.root).parents:
                    try:
                        parent_mode = (self.root / relative_parent).stat().st_mode
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISDIR(parent_mode):
                        raise NotebookError(
                            "技能目录的上级路径不是目录。", code="invalid_path"
                        ) from error
                    return _Scan("dir", (), (), ())
            raise NotebookError("目录目标不存在。", code="file_missing") from error
        if optional_directory and not stat.S_ISDIR(mode):
            raise NotebookError("技能目录目标不是目录。", code="invalid_path")
        issues: list[JsonObject] = []
        skills: list[JsonObject] = []
        notes: list[ParsedNote] = []
        seen_paths: set[str] = set()
        count = 0
        # 内部索引同步不应在 500 篇处静默截断；仅面向模型的 tree() 严格执行 max_entries。
        entry_limit = self.max_entries if enforce_entry_limit else max(self.max_entries, 50_000)

        def file_entry(path: Path, stat_result: os.stat_result | None = None) -> JsonObject:
            rel = self.relative(path)
            resolved = self.target(rel)
            if path.suffix.lower() not in _SUFFIXES or resolved.is_relative_to(
                self.root / "attachments"
            ):
                size = stat_result.st_size if stat_result is not None else resolved.stat().st_size
                return {
                    "path": rel,
                    "type": "file",
                    "name": path.name,
                    "bytes": size,
                    "skill": False,
                }
            seen_paths.add(rel)
            try:
                st = stat_result if stat_result is not None else resolved.stat()
            except OSError as error:
                issues.append({"path": rel, "code": "file_unreadable", "error": str(error)})
                return {"path": rel, "type": "file", "unavailable": True}
            signature = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
            cached = self._stat_cache.get(rel)
            if cached is not None and cached.signature == signature and not _is_link(path):
                if cached.issue is not None:
                    issues.append(cached.issue)
                    return {"path": rel, "type": "file", "unavailable": True}
                note = cached.note
                assert note is not None
            else:
                try:
                    note = self.read_target(self.target(rel, note=True))
                except NotebookError as error:
                    issue: JsonObject = {"path": rel, "code": error.code, "error": str(error)}
                    self._stat_cache[rel] = _StatEntry(signature, None, issue)
                    issues.append(issue)
                    return {"path": rel, "type": "file", "unavailable": True}
                self._stat_cache[rel] = _StatEntry(signature, note, None)
            notes.append(note)
            if note.skill:
                skills.append(note.catalog_entry("me.notebook.read"))
            return {
                "path": rel,
                "type": "file",
                "name": note.name,
                "skill": note.skill,
                "description": note.description,
                "version": note.version,
                "bytes": note.byte_count,
            }

        def walk(directory: Path, depth: int) -> list[JsonValue]:
            nonlocal count
            rel = self.relative(directory)
            if depth >= self.max_depth:
                issues.append(
                    {"path": rel, "code": "scan_depth", "error": "目录扫描达到深度上限。"}
                )
                return []
            entries: list[JsonValue] = []
            try:
                with os.scandir(directory) as iterator:
                    scanned: list[tuple[str, os.DirEntry[str]]] = []
                    for item in iterator:
                        if count >= entry_limit:
                            issues.append(
                                {
                                    "path": rel,
                                    "code": "scan_entries",
                                    "error": "目录扫描达到总条数上限。",
                                }
                            )
                            break
                        count += 1
                        scanned.append((item.name, item))
                for name, item in sorted(scanned, key=lambda pair: pair[0].casefold()):
                    child = directory / name
                    child_rel = self.relative(child)
                    try:
                        actual = self.target(child_rel)
                        if item.is_dir(follow_symlinks=True):
                            if _is_link(child):
                                issues.append(
                                    {
                                        "path": child_rel,
                                        "code": "linked_directory",
                                        "error": "目录链接不递归扫描。",
                                    }
                                )
                            else:
                                entries.append(
                                    {
                                        "path": child_rel,
                                        "type": "dir",
                                        "entries": walk(actual, depth + 1),
                                    }
                                )
                        elif item.is_file(follow_symlinks=True):
                            try:
                                st = None if _is_link(child) else item.stat(follow_symlinks=False)
                            except OSError:
                                st = None
                            entries.append(file_entry(child, st))
                    except NotebookError as error:
                        issues.append({"path": child_rel, "code": error.code, "error": str(error)})
            except OSError as error:
                issues.append({"path": rel, "code": "directory_unreadable", "error": str(error)})
            return entries

        if stat.S_ISREG(mode):
            entries: list[JsonValue] = [file_entry(target)]
            kind: Literal["dir", "file"] = "file"
        elif stat.S_ISDIR(mode):
            entries = walk(target, 0)
            kind = "dir"
            if target == self.root and not issues:
                stale = [key for key in self._stat_cache if key not in seen_paths]
                for key in stale:
                    del self._stat_cache[key]
        else:
            raise NotebookError("目录目标不存在。", code="file_missing")
        return _Scan(
            kind,
            tuple(entries),
            tuple(sorted(skills, key=lambda item: str(item["path"]))),
            tuple(issues),
            tuple(notes),
        )

    def _observed(self, path: Path) -> JsonObject:
        """发布异常后读取文件的当前状态，用于故障恢复回执。"""
        observed: JsonObject = {"path": str(path)}
        try:
            path.stat()
        except FileNotFoundError:
            return {**observed, "state": "missing"}
        except OSError as error:
            return {**observed, "state": "unavailable", "error": str(error)}
        try:
            note = self.read_target(path)
        except NotebookError as error:
            return {**observed, "state": "unavailable", "code": error.code, "error": str(error)}
        return {**observed, "state": "stable", "version": note.version, "bytes": note.byte_count}

    def append(self, raw: str, content: str, *, timestamp: bool, now: datetime) -> JsonObject:
        """向随笔文件原子追加段落，省略 path 时按本地日期写入 journal/YYYY-MM-DD.md。"""
        if not content.strip():
            raise NotebookError("追加内容必须含非空白正文。", code="append_empty")
        path = raw or f"journal/{now:%Y-%m-%d}.md"
        target = self.target(path, note=True)
        if target.is_relative_to(self.root / "attachments"):
            raise NotebookError("附件不能作为随笔写入。", code="attachment_boundary")
        self.parents(path)
        current = self.read_target(target) if target.exists() else None
        title = f"# {now:%Y-%m-%d} 随笔\n" if current is None else current.content
        block = (
            f"\n\n### {now:%H:%M:%S} [#{new_segment_id()}]\n{content}"
            if timestamp
            else "\n\n" + content
        )
        try:
            return self.write(path, title + block, None if current is None else current.version)
        except NotebookError as error:
            if error.code == "file_too_large":
                raise NotebookError(
                    "追加超过单文件字节上限，请指定新的分片路径。", code=error.code
                ) from error
            raise

    def parents(self, raw: str) -> None:
        """逐级校验并创建父目录，拒绝符号链接或目录联接。"""
        parts = _parts(raw)
        for index in range(1, len(parts)):
            target = self.target("/".join(parts[:index]))
            if _is_link(target):
                raise NotebookError("父目录不能是链接。", code="linked_directory")
            target.mkdir(exist_ok=True)

    def edit(
        self, raw: str, old_text: str, new_text: str, expected: str, *, replace_all: bool
    ) -> JsonObject:
        """校验版本后对 Markdown 笔记执行局部精确替换并原子落盘。"""
        if not old_text:
            raise NotebookError(
                "旧片段不能为空；插入文字请替换一段包含插入位置的原文。", code="edit_empty"
            )
        target = self.target(raw, note=True)
        if not target.is_file():
            raise NotebookError("要编辑的 Markdown 文件不存在。", code="file_missing")
        note = self.read_target(target)
        if note.version != expected:
            raise NotebookError("文件版本已变化，须重新读取后编辑。", code="version_conflict")

        first = note.content.find(old_text)
        if first < 0:
            raise NotebookError("旧片段与文件原文不匹配，请核对空白和换行。", code="edit_missing")
        if not replace_all and note.content.find(old_text, first + 1) >= 0:
            raise NotebookError(
                "旧片段有多个匹配位置，请补充上下文或显式设置 replace_all。", code="edit_ambiguous"
            )
        replacements = note.content.count(old_text) if replace_all else 1

        try:
            size_delta = len(new_text.encode("utf-8")) - len(old_text.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise NotebookError("替换片段包含无效 UTF-8 字符。", code="invalid_encoding") from error
        if note.byte_count + replacements * size_delta > self.max_bytes:
            raise NotebookError("编辑后的正文超过配置字节上限。", code="file_too_large")
        if old_text == new_text:
            return {
                "path": note.path,
                "name": note.name,
                "skill": note.skill,
                "description": note.description,
                "version": note.version,
                "bytes": note.byte_count,
                "created": False,
                "changed": False,
                "replacements": 0,
            }

        content = note.content.replace(old_text, new_text, -1 if replace_all else 1)
        written = self.write(raw, content, expected)
        return {**written, "replacements": replacements}

    def validate_content(self, path: str, content: str) -> bytes:
        """统一校验普通写入、批量发布与移动到主页的正文。"""
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise NotebookError("笔记正文包含无效 UTF-8 字符。", code="invalid_encoding") from error
        if len(data) > self.max_bytes:
            raise NotebookError("笔记正文超过配置字节上限。", code="file_too_large")
        if self.home_path and path.casefold() == self.home_path.casefold():
            tokens = estimate_text_tokens(content)
            if tokens > self.home_max_tokens:
                raise NotebookError(
                    f"{self.home_path} 估算为 {tokens} token，超出上限 {self.home_max_tokens}；"
                    "请精简或合并旧条目后再保存（只保留长期偏好、整体认知与主题入口）。",
                    code="home_budget_exceeded",
                )
        return data

    def write(self, raw: str, content: str, expected: str | None) -> JsonObject:
        """将完整 Markdown 写入同目录临时文件后原子发布；新建拒覆盖，更新验哈希。"""
        target = self.target(raw, note=True)
        if target.is_dir():
            raise NotebookError("笔记路径已被目录占用。", code="file_type")
        if target == self.root or not target.parent.is_dir():
            raise NotebookError("笔记父目录不存在。", code="parent_missing")
        data = self.validate_content(self.relative(target), content)
        fd, temporary = tempfile.mkstemp(prefix=".purrcept-", suffix=".tmp", dir=target.parent)
        staged = Path(temporary)
        preserve_recovery = False
        try:
            with os.fdopen(fd, "wb") as output:
                if not staged.resolve(strict=True).is_relative_to(self.root):
                    raise NotebookError("实际暂存文件不在笔记根内。", code="path_escape")
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            if expected is None:
                try:
                    create_exclusive(staged, target)
                except FileExistsError as error:
                    raise NotebookError(
                        "新建目标已经存在，不能覆盖。", code="version_conflict"
                    ) from error
            else:
                self._verify_expected(target, expected)
                try:
                    os.replace(staged, target)
                except OSError as error:
                    preserve_recovery = True
                    native_code = getattr(error, "winerror", None)
                    if native_code is None:
                        native_code = error.errno
                    recovery: JsonObject = {
                        "code": "publication_unknown",
                        "native_code": native_code,
                        "target": self._observed(target),
                        "staged": self._observed(staged),
                    }
                    raise NotebookPublicationError(error, recovery) from error
        finally:
            if not preserve_recovery and staged.exists():
                staged.unlink()
        parsed = parse_note(
            self.relative(target),
            content,
            version=_version(data),
            byte_count=len(data),
            occurred_at=time.time(),
        )
        try:
            st = target.stat()
            self._stat_cache[parsed.path] = _StatEntry(
                (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino), parsed, None
            )
        except OSError:
            self._stat_cache.pop(parsed.path, None)
        return {
            "path": parsed.path,
            "name": parsed.name,
            "skill": parsed.skill,
            "description": parsed.description,
            "version": parsed.version,
            "bytes": len(data),
            "created": expected is None,
            "changed": True,
        }

    def prepare_publications(
        self, changes: tuple[tuple[Publication, str | None], ...]
    ) -> tuple[Publication, ...]:
        """在首次写盘前校验整个批次，并取回同一版本的撤销内容。"""
        intents: list[Publication] = []
        targets: set[Path] = set()
        for pub, content in changes:
            target = self.target(pub.path, note=True)
            if (
                target in targets
                or not target.is_relative_to(self.root / "memory")
                or self.relative(target).casefold() == self.home_path.casefold()
            ):
                raise NotebookError("记忆页目标重复或越界。", code="invalid_path")
            targets.add(target)
            if content is not None:
                data = self.validate_content(pub.path, content)
                if _version(data) != pub.result_version:
                    raise ValueError("发布正文与意图哈希不一致。")
            if pub.expected_version is None:
                if target.exists():
                    raise NotebookError(f"记忆页 {pub.path} 已存在。", code="version_conflict")
                intents.append(pub)
            else:
                previous = self.read_target(target)
                if previous.version != pub.expected_version:
                    raise NotebookError(f"记忆页 {pub.path} 已变化。", code="version_conflict")
                intents.append(pub.model_copy(update={"rollback_content": previous.content}))
        return tuple(intents)

    def undo_publication(self, pub: Publication) -> str:
        """仅撤销与本次发布结果完全相符的文件；外部后续编辑必须保留。"""
        target = self.target(pub.path, note=True)
        if not target.is_relative_to(self.root / "memory"):
            raise NotebookError("待恢复文件越出记忆目录。", code="invalid_path")
        actual = self.read_target(target).version if target.is_file() else None
        if actual == pub.expected_version:
            return "conflict"
        if actual != pub.result_version:
            return "unknown"
        if pub.expected_version is None:
            self.delete(pub.path, actual)
        else:
            previous = pub.rollback_content
            if previous is None or _version(previous.encode("utf-8")) != pub.expected_version:
                raise ValueError("发布撤销记录缺少正确的原文。")
            self.write(pub.path, previous, actual)
        return "conflict"

    def mkdir(self, raw: str) -> JsonObject:
        """递归创建笔记分类目录，已有目录无副作用。"""
        target = self.target(raw)
        if target == self.root:
            raise NotebookError("不能创建笔记根目录。", code="root_operation")
        created = not target.exists()
        target.mkdir(parents=True, exist_ok=True)
        self.target(raw)
        return {"path": self.relative(target), "created": created, "changed": created}

    def move(self, src: str, dest: str, expected: str | None) -> JsonObject:
        """重命名或移动文件/目录，拒绝覆盖已有目标。"""
        source, target = self.target(src), self.target(dest)
        if source == self.root or target == self.root:
            raise NotebookError("不能移动或覆盖笔记根目录。", code="root_operation")
        if not target.parent.is_dir():
            raise NotebookError("移动目标的父目录不存在。", code="parent_missing")
        # 目录整体移动也可能让原本的普通笔记成为常驻主页。
        if self.home_path:
            home = self.target(self.home_path, note=True)
            if self.relative(target).casefold() == self.home_path.casefold() and source.is_file():
                self.validate_content(self.home_path, self.read_target(source).content)
            elif home.is_relative_to(target):
                incoming = source / home.relative_to(target)
                if incoming.is_file():
                    self.validate_content(self.home_path, self.read_target(incoming).content)
        if source.is_dir():
            if expected is not None:
                raise NotebookError(
                    "目录没有正文版本，不能填写 expected_version。", code="invalid_version"
                )
            if target.exists():
                raise FileExistsError(f"目标路径已存在：{dest}")
            os.rename(source, target)
            kind, version = "dir", None
        elif source.is_file():
            self._verify_expected(source, expected)
            if target.exists():
                raise FileExistsError(f"目标路径已存在：{dest}")
            os.rename(source, target)
            kind, version = "file", expected
        else:
            raise NotebookError("移动源不存在或不是笔记/目录。", code="file_missing")
        src_rel = self.relative(source)
        dest_rel = self.relative(target)
        for key in list(self._stat_cache):
            if key == src_rel or key.startswith(src_rel + "/") or key == dest_rel:
                self._stat_cache.pop(key, None)
        return {
            "src": src_rel,
            "dest": dest_rel,
            "type": kind,
            "version": version,
            "changed": True,
        }

    def delete(self, raw: str, expected: str | None) -> JsonObject:
        """删除版本匹配的单个文件或空目录，不递归删除非空目录。"""
        target = self.target(raw)
        if target == self.root:
            raise NotebookError("不能删除笔记根目录。", code="root_operation")
        if target.is_dir():
            if expected is not None:
                raise NotebookError(
                    "目录没有正文版本，不能填写 expected_version。", code="invalid_version"
                )
            target.rmdir()
            kind = "dir"
        elif target.is_file():
            self._verify_expected(target, expected)
            target.unlink()
            kind = "file"
        else:
            raise NotebookError("删除目标不存在或不是笔记/目录。", code="file_missing")
        rel = self.relative(target)
        self._stat_cache.pop(rel, None)
        return {"path": rel, "type": kind, "version": expected, "changed": True}


class Notebook:
    """Notebook 插件运行时，串行化磁盘读写并驱动索引同步与后台记忆整理。"""

    def __init__(
        self,
        root: Path,
        evidence: EvidencePort,
        *,
        instance_id: str,
        max_bytes: int = 64 * 1024,
        max_entries: int = 500,
        max_depth: int = 8,
        skills_dir: str = "",
        seed_examples: bool = True,
        file_max_bytes: int = 20 * 1024 * 1024,
        file_timeout_seconds: float = 30.0,
        store: NotebookStore | None = None,
        model: BackgroundModel | None = None,
        consolidation: ConsolidationSettings | None = None,
        notes_index_limit: int = 32,
        notes_summary_chars: int = 140,
        home_path: str = "HOME.md",
        home_max_tokens: int = 1200,
    ) -> None:
        home_path = "/".join(_parts(home_path))
        self._files = _Files(
            root,
            max_bytes=max_bytes,
            max_entries=max_entries,
            max_depth=max_depth,
            file_max_bytes=file_max_bytes,
            home_path=home_path,
            home_max_tokens=home_max_tokens,
        )
        self.evidence = evidence
        self._instance_id = instance_id
        self.instance_id = instance_id
        self._skills_dir = skills_dir
        self._seed_examples = seed_examples
        self._home_path = home_path
        self._home_max_tokens = home_max_tokens
        self._lock = asyncio.Lock()
        self._closing = False
        self._file_timeout_seconds = file_timeout_seconds
        self._download_client: httpx.AsyncClient | None = None
        self._store = store
        self._notes_index_limit = notes_index_limit
        self._notes_summary_chars = notes_summary_chars
        self.memory = NotebookMemory(self, store, model, consolidation or ConsolidationSettings())
        self._close_task: asyncio.Task[None] | None = None

    async def _file_work[Result](self, operation: Callable[[], Result]) -> Result:
        """在工作线程中执行磁盘操作；若外层取消，等待线程结束后再传播取消。"""
        owner = asyncio.create_task(asyncio.to_thread(operation))
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                result = await asyncio.shield(owner)
                break
            except asyncio.CancelledError as error:
                if owner.cancelled():
                    raise
                cancelled = error
        if cancelled is not None:
            raise cancelled
        return result

    async def _io[Result](self, operation: Callable[[], Result]) -> Result:
        """在插件串行锁内执行单次文件操作。"""
        async with self._lock:
            if self._closing:
                raise HostStateError("Notebook 已开始关闭。")
            return await self._file_work(operation)

    async def start(self) -> None:
        """初始化笔记根目录与默认示例。"""
        await self._io(lambda: self._files.start(self._seed_examples))
        if self._store is not None:
            # 先恢复未提交的磁盘批次，再允许首次目录同步删除旧页上的引用。
            await self._rollback_publications(await self._store.publications())
            if self._home_path:
                await self._store.exclude_home(self._home_path)

    @property
    def max_bytes(self) -> int:
        """返回单篇 Markdown 笔记允许的最大 UTF-8 字节数。"""
        return self._files.max_bytes

    async def start_background(self) -> None:
        """完成首次磁盘同步并启动后台记忆整理工作器。"""
        await self.synchronize()
        await self.memory.start()

    def snapshot(self) -> JsonObject:
        """返回后台记忆整理的运行状态快照。"""
        return self.memory.snapshot()

    async def close(self) -> None:
        """停止后台整理并等待在途磁盘操作和下载客户端释放。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="notebook-close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        await self.memory.close()
        self._closing = True
        async with self._lock:
            if self._download_client is not None:
                await self._download_client.aclose()

    async def _register(self, note: ParsedNote) -> EvidenceSnapshot:
        """将已读取的笔记写入证据快照并更新派生索引。"""
        source = encode_json(
            {
                "plugin": self._instance_id,
                "path": note.path,
                "file_version": note.version,
                "name": note.name,
                "description": note.description,
                "body_start": note.body_start,
                "bytes": note.byte_count,
                "scope": "complete-file",
                "method": "stable-utf8-read-v1",
            }
        ).decode("utf-8")
        snapshot = await self.evidence.record_document(
            EvidenceSnapshot(
                evidence_id=f"notebook:{self._instance_id}:{note.path}",
                version=1,
                kind="notebook",
                text=note.content,
                source_json=source,
                occurred_at=note.occurred_at,
                summary=note_preview(note),
                overview=note_overview(note),
            )
        )
        if self._store is not None and note.path.split("/", 1)[0].casefold() != "attachments":
            generated = note.path.split("/", 1)[0].casefold() == "memory"
            is_home = bool(self._home_path) and note.path.casefold() == self._home_path.casefold()
            existing_segments = await self._store.segments_for_path(note.path, include_deleted=True)
            segments = parse_segments(
                note.path,
                note.content,
                body_start=note.body_start,
                occurred_at=note.occurred_at,
                existing=existing_segments,
            )
            mtime_ns = self._files.cached_mtime_ns(note.path)
            await self._store.register(
                Document(
                    path=note.path,
                    file_version=note.version,
                    evidence_id=snapshot.evidence_id,
                    version=snapshot.version,
                    summary=snapshot.summary,
                    updated_at=note.occurred_at,
                    generated=generated,
                    skill=note.skill,
                    mtime_ns=mtime_ns,
                    byte_size=note.byte_count,
                ),
                segments,
                needs_work=not generated and not note.skill and not is_home,
            )
        return snapshot

    async def synchronize(self) -> _Scan:
        """基于 stat 缓存增量扫描磁盘笔记并与数据库索引对账，移除已删除文件的索引项。"""
        async with self._lock:
            scan = await self._file_work(lambda: self._files.scan("", enforce_entry_limit=False))
            if self._store is not None:
                known = {doc.path: doc for doc in await self._store.documents()}
                for note in scan.notes:
                    prior = known.get(note.path)
                    if prior is None or prior.file_version != note.version:
                        await self._register(note)
                if not scan.issues:
                    present = {note.path for note in scan.notes}
                    await self._store.remove(tuple(path for path in known if path not in present))
            return scan

    async def _mutate(
        self, operation: Callable[[], JsonObject], *, rescan: bool = False
    ) -> JsonObject:
        """串行执行磁盘变更并同步更新快照与索引。"""

        async def publish() -> JsonObject:
            async with self._lock:
                if self._closing:
                    raise HostStateError("Notebook 已开始关闭。")
                result = await self._file_work(operation)
                src, dest = result.get("src"), result.get("dest")
                if (
                    self._store is not None
                    and isinstance(src, str)
                    and isinstance(dest, str)
                    and src.casefold().startswith("memory/")
                    and dest.casefold().startswith("memory/")
                ):
                    await self._store.move_memory_paths(src, dest)
                path = result.get("path")
                if not rescan and isinstance(path, str):
                    try:
                        await self._register(await self._file_work(lambda: self._files.read(path)))
                    except (StorageError, NotebookError) as error:
                        raise NotebookRegistrationError(error, result) from error
            if rescan:
                try:
                    await self.synchronize()
                except (StorageError, NotebookError) as error:
                    raise NotebookRegistrationError(error, result) from error
            return result

        return await self._finish_publication(publish)

    async def _finish_publication[Result](
        self, publish: Callable[[], Coroutine[object, object, Result]]
    ) -> Result:
        """进入提交阶段后，取消必须等待文件与账本完成提交或回滚。"""
        task = asyncio.create_task(publish(), name="notebook-file-commit")
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError as error:
                if task.cancelled():
                    raise
                cancelled = error
        if cancelled is not None:
            raise cancelled
        return result

    async def source_matches(self, source: Document) -> bool:
        """检查磁盘上的源笔记是否仍与给定待办版本一致。"""

        def check() -> bool:
            try:
                return self._files.read(source.path).version == source.file_version
            except NotebookError:
                return False

        return await self._io(check)

    async def list_memory_notes(self, prefix: str = "memory") -> tuple[ParsedNote, ...]:
        """扫描并返回 memory/ 指定前缀下的全部可读 Markdown 记忆页。"""
        scan = await self._io(
            lambda: self._files.scan(prefix, optional_directory=True, enforce_entry_limit=False)
        )
        return scan.notes

    async def read_memory_note(self, path: str) -> ParsedNote | None:
        """读取指定路径的当前笔记；文件不存在时返回 None。"""

        def read_opt() -> ParsedNote | None:
            target = self._files.target(path, note=True)
            if not target.is_file():
                return None
            return self._files.read_target(target)

        return await self._io(read_opt)

    def _assert_sources_unchanged(self, sources: tuple[Document, ...]) -> None:
        for source in sources:
            try:
                current = self._files.read(source.path)
            except NotebookError as error:
                raise NotebookError("整理来源已删除或不可读。", code="source_changed") from error
            if current.version != source.file_version:
                raise NotebookError("整理来源已变化，保留新版本待办。", code="source_changed")

    async def _rollback_publications(self, publications: tuple[Publication, ...]) -> None:
        """逆序恢复未确认的批次。旧版单页意图仍由后台启动时只读核对。"""
        assert self._store is not None
        for pub in reversed(publications):
            if pub.batch_id is None:
                continue
            state = await self._file_work(lambda item=pub: self._files.undo_publication(item))
            await self._store.settle(pub.identity, state)

    async def publish_memory_batch(
        self,
        work: SegmentWork,
        changes: tuple[tuple[Publication, str | None], ...],
        *,
        citations: tuple[tuple[str, str, int], ...],
        memory_moves: tuple[tuple[str, str], ...],
    ) -> None:
        """结案前复核磁盘来源，使用持久化撤销记录保护跨文件发布。"""
        store = self._store
        if store is None:
            raise HostStateError("后台整理缺少笔记存储。")

        async def publish() -> None:
            async with self._lock:
                if self._closing:
                    raise HostStateError("Notebook 已开始关闭。")
                existing = await store.segments_for_path(work.path, include_deleted=True)
                source = next((s for s in existing if s.seg_id == work.seg_id), None)
                if source is None or source.seg_rev != work.target_rev:
                    raise NotebookError("整理来源段已更新。", code="source_changed")

                def check_source() -> None:
                    # 同文件追加其他段不影响当前段；直接改盘则不能依赖上次扫描的修订号。
                    target = self._files.target(work.path, note=True)
                    current: tuple[NoteSegment, ...] = ()
                    if target.is_file():
                        note = self._files.read_target(target)
                        current = parse_segments(
                            work.path,
                            note.content,
                            body_start=note.body_start,
                            occurred_at=note.occurred_at,
                            existing=existing,
                        )
                    segment = next((s for s in current if s.seg_id == work.seg_id), None)
                    if source.status == "deleted" and segment is None:
                        return
                    if segment is None or segment.seg_rev != work.target_rev:
                        raise NotebookError("磁盘上的整理来源段已变化。", code="source_changed")

                intents = await self._file_work(lambda: self._files.prepare_publications(changes))
                pending: list[Publication] = []
                try:
                    for intent in intents:
                        await store.intend(intent)
                        pending.append(intent)
                    await self._file_work(check_source)
                    for pub, content in changes:
                        if content is None:
                            await self._file_work(
                                lambda p=pub: self._files.delete(p.path, p.expected_version)
                            )
                        else:
                            await self._file_work(lambda p=pub: self._files.parents(p.path))
                            await self._file_work(
                                lambda p=pub, text=content: self._files.write(
                                    p.path, text, p.expected_version
                                )
                            )
                    # 写入多页时外部编辑器不受插件锁约束，结案前再核对一次来源。
                    if changes:
                        await self._file_work(check_source)
                    deleted = tuple(pub.path for pub, content in changes if content is None)
                    await store.complete_work(
                        work,
                        citations=citations,
                        deleted_memory_paths=deleted,
                        memory_moves=memory_moves,
                        publications=intents,
                    )
                except BaseException:
                    await self._rollback_publications(tuple(pending))
                    raise

                # 此时文件和引用已提交；派生索引即使重启也可由首次同步重建。
                for pub, content in changes:
                    if content is not None:
                        note = await self._file_work(lambda p=pub: self._files.read(p.path))
                        await self._register(note)
                if deleted:
                    await store.remove(deleted)

        await self._finish_publication(publish)

    async def read_home_note(self) -> ParsedNote | None:
        """单文件读取常驻 HOME.md（文件不存在时返回 None，不扫全盘）。"""
        if not self._home_path:
            return None
        return await self.read_memory_note(self._home_path)

    async def load_home_snapshot(self) -> HomeSnapshot | None:
        """构造当前磁盘 HOME.md 的冻结快照；文件缺失时返回 None。"""
        try:
            note = await self.read_home_note()
        except NotebookError:
            # 目录材料会暴露磁盘错误，单篇坏文件不能让前台永久超窗或无法回复。
            return None
        if note is None or estimate_text_tokens(note.content) > self._home_max_tokens:
            return None
        return HomeSnapshot(path=note.path, version=note.version, content=note.content)

    async def read_segment_record(self, seg_id: str) -> NoteSegment | None:
        """按段 ID 查询已登记事件段，供压缩恢复补齐使用。"""
        if self._store is None:
            return None
        return await self._store.get_segment(seg_id)

    async def read_document_text(self, path: str) -> tuple[str, str] | None:
        """按精确路径读取当前文档版本号与全文，供压缩恢复版本核验使用。"""
        note = await self.read_memory_note(path)
        if note is None:
            return None
        return note.version, note.content

    async def recall_segments(self, query: str, limit: int = 8) -> tuple[SegmentHit, ...]:
        """执行日常聊天自动预检所需的段级混合检索（仅主体隔离，零全盘扫盘）。"""
        return (await self.recall_batches((query,), limit))[0]

    async def recall_batches(
        self, queries: tuple[str, ...], limit: int
    ) -> tuple[tuple[SegmentHit, ...], ...]:
        """按语境独立召回，各候选列表共用本轮文件版本复验结果。"""
        if self._store is None:
            return tuple(() for _ in queries)
        batches = await self._store.search_segment_batches(queries, limit=limit)
        # 自动回想可能早于本轮目录同步，向量计算期间也允许外部编辑。只复验候选文件，
        # 旧版本、删除或读取失败的片段均不进入模型请求。
        versions: dict[str, str | None] = {}
        result: list[tuple[SegmentHit, ...]] = []
        for candidates in batches:
            valid: list[SegmentHit] = []
            for hit in candidates:
                if hit.path not in versions:
                    try:
                        current = await self.read_memory_note(hit.path)
                    except NotebookError:
                        current = None
                    versions[hit.path] = current.version if current is not None else None
                if versions[hit.path] == hit.file_version:
                    valid.append(hit)
            result.append(tuple(valid))
        return tuple(result)

    async def publish_memory_write(
        self,
        path: str,
        content: str,
        *,
        expected_version: str | None,
        sources: tuple[Document, ...],
    ) -> JsonObject:
        """供后台记忆整理使用的受控写入：锁内核验来源未变更、按需建父目录并原子落盘。"""

        def write() -> JsonObject:
            self._assert_sources_unchanged(sources)
            self._files.parents(path)
            return self._files.write(path, content, expected_version)

        return await self._mutate(write)

    async def publish_memory_move(
        self,
        src: str,
        dest: str,
        *,
        expected_version: str,
        sources: tuple[Document, ...],
    ) -> JsonObject:
        """供后台记忆整理使用的受控移动：锁内核验来源、按需建目标父目录并同步索引。"""

        def move() -> JsonObject:
            self._assert_sources_unchanged(sources)
            self._files.parents(dest)
            return self._files.move(src, dest, expected_version)

        return await self._mutate(move, rescan=True)

    async def publish_memory_delete(
        self,
        path: str,
        *,
        expected_version: str,
        sources: tuple[Document, ...],
    ) -> JsonObject:
        """供后台记忆整理使用的受控删除：锁内核验来源与文件版本后删除并同步索引。"""

        def delete() -> JsonObject:
            self._assert_sources_unchanged(sources)
            return self._files.delete(path, expected_version)

        return await self._mutate(delete, rescan=True)

    async def append(self, content: str, path: str = "", *, timestamp: bool = True) -> JsonObject:
        """无需预读地追加随笔；省略 path 时按本地日期写入 journal/YYYY-MM-DD.md。"""
        now = datetime.now().astimezone()
        return await self._mutate(
            lambda: self._files.append(path, content, timestamp=timestamp, now=now)
        )

    async def search(self, query: str, path: str = "", *, limit: int = 12) -> JsonObject:
        """检索当前笔记，返回摘要与最多 240 字的连续原文片段。"""
        if not 1 <= limit <= 100:
            raise NotebookError("检索条数必须在 1 至 100 之间。", code="invalid_limit")
        if not query.strip() or len(query) > 512:
            raise NotebookError("检索文字必须非空且不超过 512 字。", code="invalid_query")
        prefix = "/".join(_parts(path))
        scan = await self.synchronize()
        notes = {note.path: note for note in scan.notes}
        items: list[JsonValue] = []
        versions: dict[str, str] = {}
        if self._store is not None:
            candidates = await self._store.search(query, path=prefix, limit=100)
            for item in candidates:
                src = decode_object(item.source_json.encode())
                candidate_path = src.get("path")
                version = src.get("file_version")
                if isinstance(candidate_path, str) and isinstance(version, str):
                    versions[candidate_path] = version

        # 段索引不包含文件头。显式搜索单独匹配缓存中的标题和元数据，
        # 避免把它们当成事件段交给后台模型，同时保留原有段命中的相对顺序。
        terms = query_terms(query)
        matches: list[tuple[int, str]] = []
        for note in scan.notes:
            if prefix and note.path != prefix and not note.path.startswith(prefix + "/"):
                continue
            if self._store is None:
                searchable = note.content
            else:
                title = _DOCUMENT_TITLE.match(note.content, note.body_start)
                end = title.end() if title else note.body_start
                if end == 0:
                    continue
                searchable = note.content[:end]
            folded = searchable.casefold()
            coverage = sum(term in folded for term in terms)
            if coverage:
                matches.append((coverage, note.path))

        # 标题或摘要完整命中时不能被纯语义候选挤出结果上限。
        paths = [name for _, name in sorted(matches, key=lambda item: (-item[0], item[1]))]
        for candidate in dict.fromkeys((*paths, *versions)):
            if candidate not in notes:
                continue
            note = notes[candidate]
            if self._store is not None:
                # 向量等待期间外部文件可能变化，按候选逐个复验，达到上限即停止。
                current = await self.read_memory_note(candidate)
                if current is None:
                    await self._store.remove((candidate,))
                    continue
                if current.version != versions.get(candidate, note.version):
                    await self._register(current)
                    continue
                note = current
            snippet = search_snippet(note.content, query, body_start=note.body_start)
            items.append(
                {
                    "path": note.path,
                    "name": note.name,
                    "summary": note_preview(note),
                    "version": note.version,
                    "bytes": note.byte_count,
                    "snippet": snippet.text,
                    "snippet_range": {
                        "unit": "character",
                        "start": snippet.start,
                        "end": snippet.end,
                    },
                    "snippet_matched": snippet.matched,
                }
            )
            if len(items) == limit:
                break
        coverage = {} if self._store is None else await self._store.status()
        return {
            "items": items,
            "semantic_enabled": coverage.get("semantic_enabled", False),
            "semantic_pending": coverage.get("semantic_pending", 0),
            "incomplete": bool(scan.issues),
            "issues": list(scan.issues),
        }

    async def save_file(self, url: str, path: str) -> JsonObject:
        """从 HTTP(S) 下载原文件并原子保存到 attachments/，拒绝覆盖已有文件。"""
        async with self._lock:
            if self._closing:
                raise HostStateError("Notebook 已开始关闭。")
            await self._file_work(lambda: self._files.prepare_attachment(path))
            if self._download_client is None:
                self._download_client = httpx.AsyncClient(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self._file_timeout_seconds,
                )
            try:
                data = await download_file(
                    self._download_client,
                    url,
                    max_bytes=self._files.file_max_bytes,
                    timeout_seconds=self._file_timeout_seconds,
                )
            except DownloadError as error:
                raise NotebookError(str(error), code="download_failed") from error
            return await self._file_work(lambda: self._files.save_attachment(path, data))

    async def file_info(self, path: str) -> JsonObject:
        """查看指定文件的大小、路径与 SHA-256 版本。"""
        return await self._io(lambda: self._files.file_info(path))

    async def prepare_request(self) -> JsonObject:
        """每次前台请求前生成技能目录与分层笔记摘要目录。"""
        scan = await self.synchronize()
        now = datetime.now().astimezone()
        recent = {f"journal/{now:%Y-%m-%d}.md", f"journal/{now - timedelta(days=1):%Y-%m-%d}.md"}

        def priority(note: ParsedNote) -> tuple[int, float, str]:
            if note.path.split("/", 1)[0].casefold() == "memory" and not _is_legacy_date_memory(
                note.path
            ):
                group = 0
            elif note.path in recent:
                group = 1
            elif Path(note.path).name == ".overview.md":
                group = 2
            else:
                group = 3
            return group, -note.occurred_at, note.path

        home_note = next(
            (note for note in scan.notes if note.path.casefold() == self._home_path.casefold()),
            None,
        )
        home_issue: JsonObject | None = None
        if (
            home_note is not None
            and estimate_text_tokens(home_note.content) > self._home_max_tokens
        ):
            home_issue = {
                "path": home_note.path,
                "code": "home_budget_exceeded",
                "error": f"主页超过 {self._home_max_tokens} token，已暂停常驻，请精简正文。",
            }
            home_note = None
        # 存在常驻 HOME.md 时不再向每轮动态尾部塞入目录列表，保证常驻上下文不随笔记增长。
        if home_note is not None:
            skill_scan = (
                await self._io(lambda: self._files.scan(self._skills_dir, optional_directory=True))
                if self._skills_dir
                else scan
            )
            issues = list[JsonValue](scan.issues)
            if self._skills_dir:
                issues.extend(issue for issue in skill_scan.issues if issue not in scan.issues)
            return {
                "skills": list[JsonValue](skill_scan.skills),
                "skills_directory": self._skills_dir,
                "incomplete": bool(issues),
                "issues": issues,
                "home_note": {
                    "path": home_note.path,
                    "version": home_note.version,
                },
                "notes_index": [],
                "notes_truncated": False,
            }

        notes = sorted(
            (
                note
                for note in scan.notes
                if not note.skill and not _is_legacy_date_memory(note.path)
            ),
            key=priority,
        )
        index: list[JsonValue] = []
        shown_per_collection: dict[str, int] = {}
        for note in notes:
            if len(index) == self._notes_index_limit:
                break
            collection, nested, _ = note.path.partition("/")
            if nested and priority(note)[0] == 3:
                count = shown_per_collection.get(collection, 0)
                if count >= _NOTES_PER_COLLECTION:
                    continue
                shown_per_collection[collection] = count + 1
            index.append(
                {
                    "path": note.path,
                    "name": note.name,
                    "summary": note_preview(note, max_chars=self._notes_summary_chars),
                    "bytes": note.byte_count,
                    "updated_at": note.occurred_at,
                }
            )
        skill_scan = (
            await self._io(lambda: self._files.scan(self._skills_dir, optional_directory=True))
            if self._skills_dir
            else scan
        )
        issues = list[JsonValue](scan.issues)
        if home_issue is not None:
            issues.append(home_issue)
        if self._skills_dir:
            issues.extend(issue for issue in skill_scan.issues if issue not in scan.issues)
        return {
            "skills": list[JsonValue](skill_scan.skills),
            "skills_directory": self._skills_dir,
            "incomplete": bool(issues),
            "issues": issues,
            "notes_index": index,
            "notes_truncated": len(index) < len(notes),
        }

    async def tree(self, path: str = "") -> JsonObject:
        """查看指定相对路径下的笔记目录层级（不含正文）。"""
        scan = await self._io(lambda: self._files.scan(path))
        return {
            "path": "/".join(_parts(path)),
            "type": scan.kind,
            "entries": list(scan.entries),
            "truncated": bool(scan.issues),
            "issues": list(scan.issues),
        }

    async def read(
        self,
        path: str,
        *,
        cursor: str | None = None,
        max_chars: int | None = None,
        level: Literal["summary", "overview", "content"] = "content",
    ) -> JsonObject:
        """读取笔记摘要、概览或分页原文；使用游标时直接续读原快照版本。"""
        if cursor is not None and level != "content":
            raise NotebookError("概览和摘要不接受正文游标。", code="invalid_cursor")
        requested = "/".join(_parts(path))
        page_chars = self.evidence.page_chars if max_chars is None else max_chars
        if cursor is None:
            note = await self._io(lambda: self._files.read(path))
            snapshot = await self._register(note)
            if level != "content":
                text = snapshot.summary if level == "summary" else snapshot.overview
                return {
                    "path": note.path,
                    "version": note.version,
                    "level": level,
                    "text": text,
                    "next_cursor": None,
                    "derived": True,
                }
            page = await self.evidence.read_evidence(
                snapshot.evidence_id, version=snapshot.version, max_chars=page_chars
            )
        else:
            page = await self.evidence.read_evidence_cursor(cursor, max_chars=page_chars)
        rendered = self._page(page, requested)
        # 若本次读取坐标与唯一活跃事件段对齐，附带 seg_id 与 content_hash 供压缩书签锚定。
        if self._store is not None and page.slice is not None:
            canonical_path = rendered.get("path")
            if isinstance(canonical_path, str):
                segments = await self._store.segments_for_path(canonical_path)
                matched = [
                    seg
                    for seg in segments
                    if seg.start_char >= page.slice.start and seg.end_char <= page.slice.end
                ]
                if len(matched) == 1:
                    rendered["seg_id"] = matched[0].seg_id
                    rendered["content_hash"] = matched[0].content_hash
        return rendered

    def _page(self, page: EvidencePage, requested: str) -> JsonObject:
        """校验游标归属并构造分页返回结构。"""
        snapshot = page.snapshot
        source = decode_object(snapshot.source_json.encode("utf-8"))
        if (
            snapshot.kind != "notebook"
            or source.get("plugin") != self._instance_id
            or requested
            not in (source.get("path"), source.get("name"), Path(str(source.get("path"))).stem)
        ):
            raise NotebookError("续读游标不属于同一笔记路径。", code="cursor_binding")
        fragment = page.slice
        body_start = source.get("body_start")
        if fragment is None or isinstance(body_start, bool) or not isinstance(body_start, int):
            raise RuntimeError("Notebook 原文页缺少合法范围或正文起点。")
        result: JsonObject = {
            "path": source["path"],
            "name": source["name"],
            "skill": source["description"] is not None,
            "version": source["file_version"],
            "bytes": source["bytes"],
            "content": page.text,
            "evidence_ref": snapshot.evidence_id,
            "evidence_version": snapshot.version,
            "slice_ref": fragment.slice_ref,
            "range": {"unit": fragment.unit, "start": fragment.start, "end": fragment.end},
            "complete": page.next_cursor is None,
        }
        if source["description"] is not None:
            result["description"] = source["description"]
        if body_start > fragment.start:
            result["body_offset"] = min(body_start, fragment.end) - fragment.start
        if page.next_cursor is not None:
            result["next_cursor"] = page.next_cursor
        return result

    async def write(
        self, path: str, content: str, *, expected_version: str | None = None
    ) -> JsonObject:
        """新建或按预期版本完整更新 Markdown 笔记。"""
        return await self._mutate(lambda: self._files.write(path, content, expected_version))

    async def edit(
        self,
        path: str,
        old_text: str,
        new_text: str,
        *,
        expected_version: str,
        replace_all: bool = False,
    ) -> JsonObject:
        """按预期版本精确替换 Markdown 笔记中的局部文本。"""
        return await self._mutate(
            lambda: self._files.edit(
                path, old_text, new_text, expected_version, replace_all=replace_all
            )
        )

    async def mkdir(self, path: str) -> JsonObject:
        """创建笔记分类目录。"""
        return await self._io(lambda: self._files.mkdir(path))

    async def move(self, src: str, dest: str, *, expected_version: str | None = None) -> JsonObject:
        """移动或重命名笔记、附件或目录。"""
        return await self._mutate(
            lambda: self._files.move(src, dest, expected_version), rescan=True
        )

    async def delete(self, path: str, *, expected_version: str | None = None) -> JsonObject:
        """删除版本匹配的笔记、附件或空目录。"""
        return await self._mutate(lambda: self._files.delete(path, expected_version), rescan=True)


class NotebookSettings(BaseModel):
    """Notebook 插件配置项。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    notebook_dir: str = Field(min_length=1)
    skills_dir: str = ""
    max_bytes: int = Field(default=64 * 1024, gt=0)
    file_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    file_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    max_entries: int = Field(default=500, gt=0)
    max_depth: int = Field(default=8, gt=0)
    seed_examples: bool = True
    notes_index_limit: int = Field(default=32, ge=0)
    notes_summary_chars: int = Field(default=140, gt=0)
    home_path: str = Field(default="HOME.md")
    home_max_tokens: int = Field(default=1200, gt=0)
    consolidation: ConsolidationSettings = Field(default_factory=ConsolidationSettings)
    embedding: EmbeddingSettings | None = None


class _Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _DraftParameters(_Parameters):
    draft_only: bool = False


class _Tree(_Parameters):
    path: str = ""


class _Read(_Parameters):
    level: Literal["summary", "overview", "content"] = "content"
    path: str
    cursor: str | None = None
    max_chars: int | None = Field(default=None, gt=0)


class _Append(_DraftParameters):
    content: str = Field(min_length=1, pattern=r"\S")
    path: str = ""
    timestamp: bool = True


class _Search(_Parameters):
    query: str = Field(min_length=1, max_length=512)
    path: str = ""
    limit: int = Field(default=12, ge=1, le=100)


class _Write(_DraftParameters):
    path: str
    content: str
    expected_version: str | None = None


class _Edit(_DraftParameters):
    path: str
    old_text: str = Field(min_length=1)
    new_text: str
    expected_version: str = Field(min_length=1)
    replace_all: bool = False


class _FileInfo(_Parameters):
    path: str


class _Mkdir(_DraftParameters):
    path: str


class _SaveFile(_Parameters):
    url: str = Field(min_length=1)
    path: str = Field(min_length=1)


class _Move(_DraftParameters):
    src: str
    dest: str
    expected_version: str | None = None


class _Delete(_DraftParameters):
    path: str
    expected_version: str | None = None


def _declare(instance_id: str, settings: NotebookSettings, base_dir: Path) -> PluginBlueprint:
    """声明 Notebook 能力目录与资源依赖，不触碰文件系统。"""
    root = Path(settings.notebook_dir)
    root = Path(os.path.abspath(root if root.is_absolute() else base_dir / root))
    _parts(settings.skills_dir)
    if settings.seed_examples and settings.max_bytes < max(
        len(_HOW_TO_REST.encode("utf-8")),
        len(_JOURNAL.encode("utf-8")),
    ):
        raise ValueError("启用原示例时 max_bytes 必须足以保留其完整正文。")
    object_id = instance_id + ":notebook"

    def declaration[Parameters: BaseModel](
        name: str,
        parameters: type[Parameters],
        description: str,
        example: str,
        usage: str = "",
        *,
        timeout_seconds: float = 5.0,
    ) -> CapabilityDeclaration[Parameters]:
        return CapabilityDeclaration(
            instance_id + ":notebook." + name,
            object_id,
            name,
            description,
            parameters,
            timeout_seconds,
            example,
            usage,
            concurrency="target_serial",
        )

    append = declaration(
        "append",
        _Append,
        "无需预读地追加随笔，省略 path 按天写入 journal/YYYY-MM-DD.md。",
        'await me.notebook.append(content="今天想记下的事情")',
        "日常随手记录优先 append；结果未知先核对文件，不自动重放。",
    )
    search = declaration(
        "search",
        _Search,
        "检索本笔记本当前笔记及整理页，返回摘要和最多240字的原文片段。",
        'await me.notebook.search(query="共同约定")',
        "snippet_range 是文件字符位置；snippet_matched=false 表示语义候选没有词面命中，"
        "此时只展示正文开头。先看片段，再按需 read(level=overview) 或正文；片段不授予阅读凭据。",
    )
    tree = declaration(
        "tree", _Tree, "查看笔记目录层级、名称和技能说明，不含正文。", "await me.notebook.tree()"
    )
    save_file = declaration(
        "save_file",
        _SaveFile,
        "从 HTTP(S) 下载原文件到笔记本 attachments/，不覆盖已有文件。",
        'await me.notebook.save_file(url="QQ 返回的下载链接", path="attachments/qq/report.pdf")',
        "QQ 附件先用 me.phone.qq.file_url 取得链接；保留原字节，不解析 PDF/Word/ZIP。"
        "返回 absolute_path 可用于 QQ send(files=[...])，仍须满足 QQ 允许目录配置；"
        "下载的 Markdown 不自动成为技能。",
        timeout_seconds=settings.file_timeout_seconds + 5.0,
    )
    file_info = declaration(
        "file_info",
        _FileInfo,
        "查看已保存文件的实际路径、大小和 SHA256 版本，不读取正文。",
        'await me.notebook.file_info(path="attachments/qq/report.pdf")',
        "返回 version 用于 move/delete 的 expected_version；普通笔记正文仍用 read。",
    )
    read = declaration(
        "read",
        _Read,
        "读取指定笔记的稳定版本与原文片段。",
        'await me.notebook.read(path="how-to-rest.md")',
        "path 保留唯一 name/stem 别名；cursor 续读同一已存快照，不重新取文件。"
        "content 是本页原文；body_offset 是正文在本页的字符起点，省略表示 0。"
        "修改局部内容使用 edit，仅提交所需片段和本次返回的 version。",
    )
    write = declaration(
        "write",
        _Write,
        "新建或按已读取版本更新完整 Markdown 笔记。",
        'await me.notebook.write(path="ideas.md", content="# 想法\\n")',
        "已有文件须 expected_version，冲突重新读取；局部修改优先用 edit，避免重输全文。"
        "不要同时与外部编辑器写同一路径。",
    )
    edit = declaration(
        "edit",
        _Edit,
        "按已读取版本精确替换 Markdown 的局部片段，无需重输全文。",
        'await me.notebook.edit(path="ideas.md", old_text="旧片段", new_text="新片段", '
        'expected_version="读取的版本")',
        "先 read 获取 version 和待改原文；path 使用精确路径。old_text 非空且逐字匹配，"
        "默认多个位置即拒绝，可补充上下文或显式 replace_all=True 替换全部非重叠匹配。"
        "new_text 为空表示删除；保留原片段并追加文字可插入内容。"
        "空白和换行不自动归一化；冲突重新读取。返回新 version、replacements 和元信息，不返回全文。",
    )
    mkdir = declaration(
        "mkdir",
        _Mkdir,
        "建立笔记分类目录，已有目录无副作用。",
        'await me.notebook.mkdir(path="habits")',
    )
    move = declaration(
        "move",
        _Move,
        "重命名或移动笔记、附件或目录，不能覆盖目标。",
        'await me.notebook.move(src="draft.md", dest="journal/draft.md", '
        'expected_version="读取的版本")',
    )
    delete = declaration(
        "delete",
        _Delete,
        "删除已核版本笔记、附件或空目录，不能删除根和非空目录。",
        'await me.notebook.delete(path="obsolete.md", expected_version="读取的版本")',
    )

    async def build(ports: PluginPorts) -> PluginRuntime:
        """装配 Notebook 运行时及各项 me.notebook.* 能力。"""
        evidence = ports.evidence
        if evidence is None:
            raise RuntimeError("Notebook 必须装配宿主原文端口。")
        consolidation_model = (
            ports.background_models.get("consolidation")
            or ports.background_models.get("default")
            or ports.background_models.get("foreground")
            or next(iter(ports.background_models.values()), None)
        )
        notebook = Notebook(
            root,
            evidence,
            instance_id=instance_id,
            max_bytes=settings.max_bytes,
            max_entries=settings.max_entries,
            max_depth=settings.max_depth,
            skills_dir=settings.skills_dir,
            seed_examples=settings.seed_examples,
            file_max_bytes=settings.file_max_bytes,
            file_timeout_seconds=settings.file_timeout_seconds,
            store=ports.notebook,
            model=consolidation_model,
            consolidation=settings.consolidation,
            notes_index_limit=settings.notes_index_limit,
            notes_summary_chars=settings.notes_summary_chars,
            home_path=settings.home_path,
            home_max_tokens=settings.home_max_tokens,
        )
        await notebook.start()

        async def outcome(
            operation: Awaitable[JsonObject], *, draft_only: bool = False
        ) -> CallOutcome:
            token = _DRAFT_ONLY.set(draft_only)
            try:
                return CallOutcome("confirmed", await operation)
            except NotebookRegistrationError as error:
                return CallOutcome(
                    "unknown",
                    {"file_published": True, "file": error.result, "registration": "failed"},
                    type(error.error).__name__,
                    str(error),
                )
            except NotebookPublicationError as error:
                return CallOutcome(
                    "unknown", error.recovery, type(error.native_error).__name__, str(error)
                )
            except NotebookError as error:
                return CallOutcome("failed", {"code": error.code}, type(error).__name__, str(error))
            finally:
                _DRAFT_ONLY.reset(token)

        async def run_append(parameters: _Append, context: CallContext) -> CallOutcome:
            del context
            return await outcome(
                notebook.append(
                    parameters.content, parameters.path, timestamp=parameters.timestamp
                ),
                draft_only=parameters.draft_only,
            )

        async def run_search(parameters: _Search, context: CallContext) -> CallOutcome:
            del context
            return await outcome(
                notebook.search(parameters.query, parameters.path, limit=parameters.limit)
            )

        async def run_tree(parameters: _Tree, context: CallContext) -> CallOutcome:
            del context
            return await outcome(notebook.tree(parameters.path))

        async def run_save_file(parameters: _SaveFile, context: CallContext) -> CallOutcome:
            del context
            return await outcome(notebook.save_file(parameters.url, parameters.path))

        async def run_file_info(parameters: _FileInfo, context: CallContext) -> CallOutcome:
            del context
            return await outcome(notebook.file_info(parameters.path))

        async def run_read(parameters: _Read, context: CallContext) -> CallOutcome:
            del context
            return await outcome(
                notebook.read(
                    parameters.path,
                    cursor=parameters.cursor,
                    max_chars=parameters.max_chars,
                    level=parameters.level,
                )
            )

        async def run_write(parameters: _Write, context: CallContext) -> CallOutcome:
            del context
            return await outcome(
                notebook.write(
                    parameters.path,
                    parameters.content,
                    expected_version=parameters.expected_version,
                ),
                draft_only=parameters.draft_only,
            )

        async def run_mkdir(parameters: _Mkdir, context: CallContext) -> CallOutcome:
            del context
            return await outcome(notebook.mkdir(parameters.path), draft_only=parameters.draft_only)

        async def run_edit(parameters: _Edit, context: CallContext) -> CallOutcome:
            del context
            return await outcome(
                notebook.edit(
                    parameters.path,
                    parameters.old_text,
                    parameters.new_text,
                    expected_version=parameters.expected_version,
                    replace_all=parameters.replace_all,
                ),
                draft_only=parameters.draft_only,
            )

        async def run_move(parameters: _Move, context: CallContext) -> CallOutcome:
            del context
            return await outcome(
                notebook.move(
                    parameters.src, parameters.dest, expected_version=parameters.expected_version
                ),
                draft_only=parameters.draft_only,
            )

        async def run_delete(parameters: _Delete, context: CallContext) -> CallOutcome:
            del context
            return await outcome(
                notebook.delete(parameters.path, expected_version=parameters.expected_version),
                draft_only=parameters.draft_only,
            )

        return PluginRuntime(
            (
                FunctionCapability(append, run_append),
                FunctionCapability(search, run_search),
                FunctionCapability(tree, run_tree),
                FunctionCapability(save_file, run_save_file),
                FunctionCapability(file_info, run_file_info),
                FunctionCapability(read, run_read),
                FunctionCapability(write, run_write),
                FunctionCapability(edit, run_edit),
                FunctionCapability(mkdir, run_mkdir),
                FunctionCapability(move, run_move),
                FunctionCapability(delete, run_delete),
            ),
            start_background=notebook.start_background,
            close=notebook.close,
            snapshot=notebook.snapshot,
            health=notebook.memory.health,
            prepare_request=notebook.prepare_request,
            load_home=notebook.load_home_snapshot,
            read_segment=notebook.read_segment_record,
            read_document=notebook.read_document_text,
            search_segments=notebook.recall_segments,
            search_segment_batches=notebook.recall_batches,
        )

    return PluginBlueprint(
        (ObjectDeclaration(object_id, "notebook", "笔记本", "subject"),),
        (tree, read, write, edit, mkdir, move, delete, save_file, file_info, append, search),
        build,
        model_requirements=()
        if settings.consolidation.model is None
        else (
            ModelRequirement(
                alias="consolidation",
                model=settings.consolidation.model,
                retry=settings.consolidation.retry,
            ),
        ),
        notebook=NotebookRequirement(embedding=settings.embedding),
    )


factory: PluginFactory = typed_factory(NotebookSettings, _declare)
