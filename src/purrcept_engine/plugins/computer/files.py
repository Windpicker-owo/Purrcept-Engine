"""在宿主工作线程处理已连接电脑的文本文件、目录页和字面量检索。

ComputerRuntime 提供配置基准目录和本次调用的存活检查，run_file_operation
只接收严格参数，不接触驱动或执行命令。读取按整份原始字节定版，编辑在内存
中核对旧文，写入在同目录暂存后再次校验版本和连接，最后一次性发布。
"""

from __future__ import annotations

import codecs
import hashlib
import io
import os
import re
import stat
import tempfile
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.plugins.computer.models import ComputerError
from purrcept_engine.values import JsonObject, JsonValue, encode_json

_MAX_FILE_BYTES = 8 * 1024 * 1024
_MAX_SCAN_ENTRIES = 20_000
_MAX_SEARCH_BYTES = 64 * 1024 * 1024
# 为默认 1 MiB 调用回执保留路径、元数据和 JSON 转义空间。
_MAX_PAGE_BYTES = 512 * 1024
_MAX_PAGE_CHARS = 128 * 1024

type Encoding = Literal["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "gb18030"]
type Version = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _PathParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    path: str = Field(min_length=1, pattern=r"\S", description="本机路径，相对主配置目录。")


class ReadFile(_PathParameters):
    """读取从 offset 行、column 字符开始的原文，两个位置均从零开始。"""

    offset: int = Field(default=0, ge=0, le=_MAX_FILE_BYTES)
    column: int = Field(default=0, ge=0, le=_MAX_FILE_BYTES)
    limit: int = Field(default=200, ge=1, le=5000)
    encoding: Encoding = "utf-8"


class WriteFile(_PathParameters):
    """新建文本或按完整版本覆盖已有文件。"""

    content: str
    expected_version: Version | None = None
    encoding: Encoding = "utf-8"


class EditFile(_PathParameters):
    """按读取版本定位非空旧片段，默认只接受唯一匹配。"""

    old_text: str = Field(min_length=1)
    new_text: str
    expected_version: Version
    replace_all: bool = False
    encoding: Encoding = "utf-8"


class ListDir(_PathParameters):
    """按名称顺序列出目录的直接子项。"""

    path: str = Field(default=".", pattern=r"\S")
    offset: int = Field(default=0, ge=0, le=_MAX_SCAN_ENTRIES)
    limit: int = Field(default=100, ge=1, le=500)


class SearchFiles(_PathParameters):
    """按文件名通配符过滤，再按行查找可选的字面量。"""

    path: str = Field(default=".", pattern=r"\S")
    pattern: str = Field(default="*", min_length=1, max_length=256)
    query: str | None = Field(default=None, min_length=1, max_length=4096)
    recursive: bool = True
    case_sensitive: bool = False
    offset: int = Field(default=0, ge=0, le=_MAX_SEARCH_BYTES)
    limit: int = Field(default=50, ge=1, le=500)
    encoding: Encoding = "utf-8"


type FileParameters = ReadFile | WriteFile | EditFile | ListDir | SearchFiles


def _local_path(base: Path, raw: str) -> Path:
    """拒绝设备名、流和网络路径，避免把特殊句柄当作普通文件打开。"""
    path = Path(raw)
    if "\0" in raw or (
        os.name == "nt"
        and (
            path.drive.startswith("\\")
            or (path.drive and not path.is_absolute())
            or any(
                ":" in part or Path(part).is_reserved()
                for part in path.parts
                if part != path.anchor
            )
        )
    ):
        raise ComputerError("请指定普通本机文件或目录，不能使用设备名、数据流或网络路径。")
    target = (base / path).resolve()
    if target.drive.startswith("\\"):
        raise ComputerError("目标不在本机磁盘。")
    return target


def _read_bytes(path: Path) -> bytes:
    """即使文件在检查后增长，单次读取也不能超过内存预算。"""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ComputerError("目标不是普通文件。")
    if info.st_size <= _MAX_FILE_BYTES:
        with path.open("rb") as stream:
            data = stream.read(_MAX_FILE_BYTES + 1)
        if len(data) <= _MAX_FILE_BYTES:
            return data
    raise ComputerError("单个文件超过 8 MiB 处理上限。")


@dataclass(frozen=True, slots=True)
class _Text:
    """分开保存字节序标记，局部替换不能改变原文件的字节序。"""

    content: str
    codec: str
    bom: bytes

    @property
    def encoding(self) -> str:
        """给出可供下一次读写使用的编码名。"""
        if self.bom == codecs.BOM_UTF8:
            return "utf-8-sig"
        return self.codec


def _decode(data: bytes, encoding: Encoding) -> _Text:
    """优先识别 BOM，其他输入严格按指定编码解码，拒绝二进制正文。"""
    bom = b""
    codec = "utf-8" if encoding == "utf-8-sig" else encoding
    for marker, name in (
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ):
        if data.startswith(marker):
            bom, codec = marker, name
            break
    content = data[len(bom) :].decode(codec)
    if "\0" in content:
        raise ComputerError("文件含 NUL，不能作为文本处理。")
    return _Text(content, codec, bom)


def _read_page(path: Path, params: ReadFile) -> JsonObject:
    """保留实际换行；超长单行也给出能继续前进的行内位置。"""
    data = _read_bytes(path)
    text = _decode(data, params.encoding)
    lines = io.StringIO(text.content, newline="")
    page: list[str] = []
    offset, column = params.offset, params.column
    remaining = _MAX_PAGE_CHARS
    for line in islice(lines, offset, offset + params.limit):
        if column >= len(line):
            raise ComputerError("column 超出指定行的长度。")
        chunk = line[column : column + remaining]
        page.append(chunk)
        remaining -= len(chunk)
        column += len(chunk)
        if column < len(line):
            break
        offset, column = offset + 1, 0
        if not remaining:
            break
    if params.column and not page:
        raise ComputerError("指定的行内位置不存在。")
    truncated = bool(column or lines.read(1))
    return {
        "path": str(path),
        "content": "".join(page),
        "encoding": text.encoding,
        "bytes": len(data),
        "version": hashlib.sha256(data).hexdigest(),
        "offset": params.offset,
        "column": params.column,
        "line_count": len(page),
        "truncated": truncated,
        "next_offset": offset if truncated else None,
        "next_column": column if truncated else None,
    }


def _replace_text(text: _Text, params: EditFile) -> tuple[bytes, int]:
    """旧片段按原文匹配，只为新插入的换行沿用文件风格，不重排其他行。"""
    original, old = text.content, params.old_text
    first = original.find(old)
    if first < 0:
        raise ComputerError("旧片段未匹配，请核对原文、空白与换行。")
    if not params.replace_all and original.find(old, first + 1) >= 0:
        raise ComputerError("旧片段有多个匹配，请补足上下文或显式设置 replace_all=True。")
    count = original.count(old) if params.replace_all else 1
    new = params.new_text
    if new != old and (ending := re.search(r"\r\n|\r|\n", original)):
        new = re.sub(r"\r\n|\r|\n", lambda _: ending.group(), new)
    # 先约束放大倍数，再构造替换结果，避免短片段全局替换耗尽宿主内存。
    if len(original) + count * (len(new) - len(old)) > _MAX_FILE_BYTES:
        raise ComputerError("替换后的文件超过 8 MiB 处理上限。")
    content = original.replace(old, new, count)
    return text.bom + content.encode(text.codec), count


def _write(path: Path, params: WriteFile | EditFile, check: Callable[[], None]) -> JsonObject:
    """新建独占目标，覆盖在暂存落盘后再次对比原文件，不自动重试版本冲突。"""
    expected = params.expected_version
    current = None
    if expected is not None:
        current = _read_bytes(path)
        if hashlib.sha256(current).hexdigest() != expected:
            raise ComputerError("文件版本冲突，请重新读取。")

    replacements = 0
    if isinstance(params, EditFile):
        assert current is not None
        data, replacements = _replace_text(_decode(current, params.encoding), params)
    else:
        data = params.content.encode(params.encoding)
    if "\0" in (params.new_text if isinstance(params, EditFile) else params.content):
        raise ComputerError("不能写入含 NUL 的文本。")
    if len(data) > _MAX_FILE_BYTES:
        raise ComputerError("写入后的文件超过 8 MiB 处理上限。")

    changed = data != current
    if changed:
        check()
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".purrcept-", suffix=".tmp")
        staged = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                if expected is not None and os.name == "posix":
                    # 原子替换会更换 inode，保留普通读写执行位，不继承提权位。
                    os.fchmod(output.fileno(), path.stat().st_mode & 0o777)
                os.fsync(output.fileno())
            if expected is not None and _read_bytes(path) != current:
                raise ComputerError("暂存期间文件版本冲突，请重新读取。")
            check()
            if expected is not None:
                os.replace(staged, path)
            elif os.name == "nt":
                # Windows rename 在目标已存在时失败，避免先查存在性再覆盖的竞争。
                os.rename(staged, path)
            else:
                os.link(staged, path)
        except FileExistsError as error:
            raise ComputerError("新建目标已存在，请读取版本后覆盖。") from error
        finally:
            staged.unlink(missing_ok=True)
    return {
        "path": str(path),
        "version": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "created": expected is None,
        "changed": changed,
        "replacements": replacements if changed else 0,
    }


@dataclass(slots=True)
class _Scan:
    """整个目录树共享扫描预算；跳过与预算耗尽分别报告，不能误称搜索完整。"""

    scanned: int = 0
    skipped: int = 0
    bytes_read: int = 0
    exhausted: bool = False

    def entries(
        self, root: Path, params: ListDir | SearchFiles, check: Callable[[], None]
    ) -> Iterator[tuple[Path, str, int]]:
        """按目录广度和名称顺序遍历，不跟随链接或 Windows 联接点。"""
        pending = deque([root])
        while pending:
            directory = pending.popleft()
            check()
            try:
                with os.scandir(directory) as stream:
                    remaining = _MAX_SCAN_ENTRIES - self.scanned
                    batch = list(islice(stream, remaining + 1))
            except OSError:
                if directory == root:
                    raise
                self.skipped += 1
                continue
            if len(batch) > remaining:
                self.exhausted = True
                batch.pop()
            self.scanned += len(batch)
            for entry in sorted(batch, key=lambda item: (item.name.casefold(), item.name)):
                check()
                path = Path(entry.path)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    self.skipped += 1
                    continue
                if stat.S_ISLNK(info.st_mode) or (
                    os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    kind = "link"
                elif stat.S_ISDIR(info.st_mode):
                    kind = "directory"
                    if isinstance(params, SearchFiles) and params.recursive:
                        pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    kind = "file"
                else:
                    kind = "other"
                yield path, kind, info.st_size
            if self.exhausted:
                return

    def results(
        self, root: Path, params: ListDir | SearchFiles, check: Callable[[], None]
    ) -> Iterator[JsonObject]:
        """文件名查询无需解码；内容查询每个匹配行仅保留首个命中附近的片段。"""
        for path, kind, size in self.entries(root, params, check):
            item: JsonObject = {"path": str(path), "name": path.name, "type": kind, "bytes": size}
            if isinstance(params, ListDir):
                yield item
                continue
            if kind != "file":
                if kind != "directory":
                    self.skipped += 1
                continue
            name, pattern = path.name, params.pattern
            if not params.case_sensitive:
                name, pattern = name.casefold(), pattern.casefold()
            if not fnmatchcase(name, pattern):
                continue
            if params.query is None:
                yield item
                continue

            if size > _MAX_FILE_BYTES:
                self.skipped += 1
                continue
            if self.bytes_read + size > _MAX_SEARCH_BYTES:
                self.exhausted = True
                return
            try:
                data = _read_bytes(path)
                self.bytes_read += len(data)
                text = _decode(data, params.encoding)
            except (OSError, UnicodeError, ComputerError):
                self.skipped += 1
                continue
            needle = params.query if params.case_sensitive else params.query.lower()
            for number, line in enumerate(io.StringIO(text.content, newline=""), 1):
                if number % 1024 == 0:
                    check()
                index = (line if params.case_sensitive else line.lower()).find(needle)
                if index >= 0:
                    start = max(0, index - 100)
                    yield {
                        **item,
                        "line": number,
                        "snippet": line[start : start + 400].rstrip("\r\n"),
                    }


def _scan_page(root: Path, params: ListDir | SearchFiles, check: Callable[[], None]) -> JsonObject:
    """offset 是稳定遍历顺序中的结果序号，只有确实存在下一项才签发续读位置。"""
    scan = _Scan()
    results: list[JsonValue] = []
    used = 0
    more = False
    for index, item in enumerate(scan.results(root, params, check)):
        if index < params.offset:
            continue
        used += len(encode_json(item))
        if len(results) == params.limit or used > _MAX_PAGE_BYTES:
            more = True
            break
        results.append(item)
    key = "entries" if isinstance(params, ListDir) else "matches"
    return {
        "path": str(root),
        key: results,
        "count": len(results),
        "offset": params.offset,
        "next_offset": params.offset + len(results) if more else None,
        "truncated": more or scan.exhausted,
        "scan_limit_reached": scan.exhausted,
        "scanned": scan.scanned,
        "skipped": scan.skipped,
    }


def run_file_operation(base: Path, params: FileParameters, check: Callable[[], None]) -> JsonObject:
    """在受理线程上执行一次文件操作，长扫描和发布前复核调用是否仍有效。"""
    check()
    path = _local_path(base, params.path)
    if isinstance(params, ReadFile):
        return _read_page(path, params)
    if isinstance(params, (WriteFile, EditFile)):
        return _write(path, params, check)
    return _scan_page(path, params, check)
