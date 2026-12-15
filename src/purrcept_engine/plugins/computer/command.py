"""电脑插件的宿主 Shell 命令、有限输出与进程树生命周期。

CommandRunner 由电脑实例持有；每次调用创建独立受管进程组，命令使用宿主
账号和环境，属于明确授予的真实机器权限，不是行动 Worker 的沙箱内执行。
支持同步前景等待与 background=True 后台托管（滚动输出缓冲、增量续读、
超期/显式停止与断开回收，以及完成时通过宿主输入端口唤醒主脑）。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from purrcept_engine.infrastructure.processes import ManagedProcess, child_handle
from purrcept_engine.plugin_system import CallOutcome, CapabilityInputError
from purrcept_engine.values import JsonObject, JsonValue

_LOG = logging.getLogger(__name__)

MAX_COMMAND_CHARS = 65_536
# CreateProcessW 命令行硬上限 32,767 字符；base64(UTF-16LE) 超此阈值改用临时 UTF-8 BOM .ps1。
_MAX_ENCODED_COMMAND_CHARS = 24_000
# 参数模型在装配时生成本机可用的 Shell 枚举，不能把 WSL 参数发布给 Linux。
if TYPE_CHECKING:
    Shell = Literal["powershell", "wsl", "bash", "sh", "pwsh"]
elif sys.platform == "win32":
    Shell = Literal["powershell", "wsl"]
elif shutil.which("pwsh"):
    Shell = Literal["bash", "sh", "pwsh"]
else:
    Shell = Literal["bash", "sh"]

DEFAULT_SHELL: Shell = "powershell" if sys.platform == "win32" else "bash"

BackgroundTaskStatus = Literal[
    "running",
    "completed",
    "failed",
    "stopped",
    "timed_out",
    "interrupted",
]


class CommandParameters(BaseModel):
    """在宿主 Shell 中前台执行脚本或启动后台任务。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    command: str = Field(
        min_length=1,
        max_length=MAX_COMMAND_CHARS,
        pattern=r"\S",
        description="所选 shell 的脚本文本，最多 65536 字符。",
    )
    shell: Shell = Field(default=DEFAULT_SHELL, description="默认使用宿主平台的 Shell。")
    if sys.platform == "win32" or TYPE_CHECKING:
        distro: str | None = Field(
            default=None,
            exclude_if=lambda value: value is None,
            min_length=1,
            max_length=128,
            description="WSL 发行版名，默认用 WSL 默认发行版。",
        )
    else:

        @property
        def distro(self) -> None:
            """Linux 回执不携带发行版，也不接受 WSL 专用参数。"""
            return None

    cwd: str | None = Field(
        default=None,
        min_length=1,
        pattern=r"^[^\x00\r\n]+$",
        description="默认主配置目录，Linux 和 WSL 支持 ~ 或 ~/ 开头的路径。",
    )
    timeout_seconds: float = Field(
        default=30.0,
        ge=0.1,
        le=300,
        allow_inf_nan=False,
        description="前台模式等待秒数；background=True 时忽略。",
    )
    max_output_bytes: int = Field(
        default=32768, ge=256, le=262144, description="每个输出流保留的字节上限。"
    )
    background: bool = Field(
        default=False,
        description="为 True 时启动托管后台任务并立即返回 task_id，不阻塞等待退出。",
    )
    label: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        pattern=r"\S",
        description="后台任务可读名称，仅 background=True 时可用。",
    )
    max_runtime_seconds: float | None = Field(
        default=None,
        ge=1.0,
        le=86400.0,
        allow_inf_nan=False,
        description="后台最长运行秒数（1–86400，None 不限时）；仅 background=True 时可用。",
    )
    notify_on_exit: bool = Field(
        default=True,
        description="后台任务自然结束或超时时是否投递输入唤醒主脑；仅 background=True 时生效。",
    )

    @model_validator(mode="after")
    def _validate_mode_fields(self) -> CommandParameters:
        if self.shell != "wsl" and "distro" in self.model_fields_set:
            raise ValueError('distro 仅在 shell="wsl" 时可用。')
        if self.distro is not None and (
            not self.distro.strip()
            or self.distro.lstrip().startswith("-")
            or any(char in self.distro for char in "\0\r\n")
        ):
            raise ValueError("发行版名称不能为空白、以 - 开头或包含空字符、换行。")
        if not self.background and (self.label is not None or self.max_runtime_seconds is not None):
            raise ValueError("label 和 max_runtime_seconds 仅在 background=True 时可用。")
        return self


class CommandTaskParameters(BaseModel):
    """查询、读取输出或终止宿主后台命令任务。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    operation: Literal["list", "read", "stop"] = Field(
        default="list",
        description="list 列出后台任务；read 读取状态与输出；stop 终止运行中的任务树。",
    )
    task_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"\S",
        description="read 和 stop 操作必填的后台任务 ID。",
    )
    tail_bytes: int = Field(
        default=8192,
        ge=256,
        le=65536,
        description="未指定偏移时，stdout/stderr 各自从末尾读取的最大字节数。",
    )
    stdout_offset: int | None = Field(
        default=None,
        ge=0,
        description="从指定 stdout 字节偏移增量续读（传 0 从缓冲起点读取）。",
    )
    stderr_offset: int | None = Field(
        default=None,
        ge=0,
        description="从指定 stderr 字节偏移增量续读（传 0 从缓冲起点读取）。",
    )
    wait_seconds: float = Field(
        default=0.0,
        ge=0.0,
        le=60.0,
        allow_inf_nan=False,
        description="仅 read 可用：若任务仍在运行，最多等待多少秒再返回当前状态与输出。",
    )

    @model_validator(mode="after")
    def _validate_operation(self) -> CommandTaskParameters:
        if self.operation in ("read", "stop") and self.task_id is None:
            raise ValueError("read 和 stop 操作必须提供 task_id。")
        if self.operation == "list" and self.task_id is not None:
            raise ValueError("list 操作不需要 task_id。")
        if self.operation != "read" and (
            self.wait_seconds > 0
            or self.stdout_offset is not None
            or self.stderr_offset is not None
        ):
            raise ValueError("wait_seconds、stdout_offset 和 stderr_offset 仅在 read 操作时可用。")
        return self


def _trim_leading_utf8_continuations(data: bytes) -> bytes:
    """从流中间切片时剥离开头最多 3 个 UTF-8 续字节，避免首字出现替换符。"""
    limit = min(3, len(data))
    index = 0
    while index < limit and 0x80 <= data[index] <= 0xBF:
        index += 1
    return data[index:]


def _trim_incomplete_utf8_tail(data: bytes) -> bytes:
    """从增量读取切片末尾移除未完结的 UTF-8 多字节序列，使 next_offset 落在字符边界。"""
    if not data or data[-1] < 0x80:
        return data
    search_start = max(0, len(data) - 3)
    for index in range(len(data) - 1, search_start - 1, -1):
        byte = data[index]
        if byte < 0x80:
            return data
        if 0x80 <= byte <= 0xBF:
            continue
        if 0xC2 <= byte <= 0xDF:
            expected = 2
        elif 0xE0 <= byte <= 0xEF:
            expected = 3
        elif 0xF0 <= byte <= 0xF4:
            expected = 4
        else:
            return data
        actual = len(data) - index
        return data[:index] if actual < expected else data
    return data


def _command_preview(command: str, max_chars: int = 80) -> str:
    """将命令正文压缩为单行短摘要，供列表与上下文展示。"""
    collapsed = " ".join(command.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 1] + "…"


def _shell_fields(shell: Shell, distro: str | None) -> JsonObject:
    return {"shell": shell} if distro is None else {"shell": shell, "distro": distro}


def _looks_utf16le(data: bytes | bytearray) -> bool:
    """识别 wsl.exe 诊断中的 BOM 或连续的 UTF-16LE ASCII 字符。"""
    return data.startswith(b"\xff\xfe") or re.search(rb"(?:[\t\r\n -~]\x00){3}", data) is not None


def _decode_output(data: bytes | bytearray, utf16le: bool, offset: int = 0) -> str:
    if not utf16le:
        return data.decode("utf-8", errors="replace")
    data = data[offset % 2 :]
    if offset and len(data) >= 2 and 0xDC <= data[1] <= 0xDF:
        data = data[2:]
    text = data.decode("utf-16le", errors="replace")
    return text.removeprefix("\ufeff") if offset == 0 else text


class _RollingOutput:
    """后台命令流的有界滚动缓冲，持续排空管道并支持按偏移或末尾读取。"""

    def __init__(self, max_bytes: int = 262_144, *, wsl: bool = False) -> None:
        self._max_bytes = max_bytes
        self._wsl = wsl
        self._utf16le = False
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._total_bytes = 0
        self._base_offset = 0

    def _append(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            if self._wsl and not self._utf16le:
                self._utf16le = _looks_utf16le(self._buf[-6:] + chunk)
            self._total_bytes += len(chunk)
            if len(chunk) >= self._max_bytes:
                self._buf = bytearray(chunk[-self._max_bytes :])
                self._base_offset = self._total_bytes - len(self._buf)
                return
            self._buf.extend(chunk)
            overflow = len(self._buf) - self._max_bytes
            if overflow > 0:
                del self._buf[:overflow]
                self._base_offset += overflow

    def drain(self, descriptor: int) -> None:
        """由独占线程排到 EOF；进程树退出后所有写端关闭，线程才能归还。"""
        while chunk := os.read(descriptor, 8192):
            self._append(chunk)

    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def read_tail(self, tail_bytes: int) -> tuple[str, int, int, bool]:
        """读取末尾最多 tail_bytes 字节，返回 (text, next_offset, total_bytes, truncated)。"""
        with self._lock:
            total = self._total_bytes
            base = self._base_offset
            available = bytes(self._buf)
            utf16le = self._utf16le
        if len(available) > tail_bytes:
            raw = available[-tail_bytes:]
            truncated = True
        else:
            raw = available
            truncated = base > 0
        start = total - len(raw)
        if truncated and not utf16le:
            raw = _trim_leading_utf8_continuations(raw)
        return _decode_output(raw, utf16le, start), total, total, truncated

    def read_from(self, offset: int, max_bytes: int) -> tuple[str, int, int, int, bool]:
        """从 offset 增量读取最多 max_bytes 字节。

        Returns:
            (text, next_offset, total_bytes, dropped_bytes, has_more)。
        """
        with self._lock:
            total = self._total_bytes
            base = self._base_offset
            available = bytes(self._buf)
            utf16le = self._utf16le
        if offset >= total:
            return "", total, total, 0, False
        if offset < base:
            dropped_bytes = base - offset
            start_in_buf = 0
            start_offset = base
        else:
            dropped_bytes = 0
            start_in_buf = offset - base
            start_offset = offset
        raw = available[start_in_buf : start_in_buf + max_bytes]
        next_offset = start_offset + len(raw)
        has_more = next_offset < total
        if has_more and utf16le:
            # 增量游标保留原始字节偏移，下一次从完整码点开始。
            next_offset -= next_offset % 2
            raw = raw[: next_offset - start_offset]
            if len(raw) >= 2 and 0xD8 <= raw[-1] <= 0xDB:
                raw = raw[:-2]
                next_offset -= 2
        elif has_more:
            aligned = _trim_incomplete_utf8_tail(raw)
            if len(aligned) < len(raw):
                raw = aligned
                next_offset = start_offset + len(raw)
        if dropped_bytes > 0 and not utf16le:
            raw = _trim_leading_utf8_continuations(raw)
        return (
            _decode_output(raw, utf16le, start_offset),
            next_offset,
            total,
            dropped_bytes,
            has_more,
        )

    def last_line(self, max_chars: int = 160) -> str | None:
        """提取最后一个非空行（兼容 \\r 进度条覆盖输出），供轻量状态展示。"""
        with self._lock:
            tail = bytes(self._buf[-1024:])
            start = self._total_bytes - len(tail)
            utf16le = self._utf16le
            needs_trim = self._base_offset > 0 or len(self._buf) > 1024
        if not tail:
            return None
        if needs_trim and not utf16le:
            tail = _trim_leading_utf8_continuations(tail)
        text = _decode_output(tail, utf16le, start).replace("\r", "\n")
        for line in reversed(text.splitlines()):
            stripped = line.strip()
            if stripped:
                return stripped[:max_chars]
        return None


@dataclass(frozen=True, slots=True)
class BackgroundTaskNotification:
    """后台命令自然结束或超时时交付上层的只读完成事件。"""

    task_id: str
    connection_id: str | None
    label: str | None
    command_preview: str
    status: BackgroundTaskStatus
    exit_code: int | None
    cwd: str
    started_at: str
    finished_at: str
    elapsed_seconds: float
    stdout: str
    stderr: str
    stdout_bytes: int
    stderr_bytes: int
    stdout_truncated: bool
    stderr_truncated: bool
    error: str | None = None
    shell: Shell = DEFAULT_SHELL
    distro: str | None = None


@dataclass(slots=True)
class _BackgroundTask:
    """单条托管后台命令的运行时状态与输出所有者。"""

    task_id: str
    seq: int
    connection_id: str | None
    label: str | None
    command_preview: str
    shell: Shell
    distro: str | None
    cwd: str
    pid: int
    started_at: str
    started_monotonic: float
    max_runtime_seconds: float | None
    notify_on_exit: bool
    notify_output_bytes: int
    stdout: _RollingOutput
    stderr: _RollingOutput
    process: ManagedProcess | None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    watcher: asyncio.Task[None] | None = None
    status: BackgroundTaskStatus = "running"
    stop_reason: Literal["stopped", "timed_out", "interrupted"] | None = None
    exit_code: int | None = None
    finished_at: str | None = None
    finished_monotonic: float | None = None
    finish_seq: int | None = None
    error: str | None = None
    notify_error: str | None = None

    def elapsed_seconds(self, now: float) -> float:
        end = self.finished_monotonic if self.finished_monotonic is not None else now
        return round(max(0.0, end - self.started_monotonic), 2)

    def _last_output_line(self) -> str | None:
        return self.stdout.last_line() or self.stderr.last_line()

    def summary(self, now: float) -> JsonObject:
        """生成适合任务列表与面板快照的精简摘要。"""
        data: JsonObject = {
            **_shell_fields(self.shell, self.distro),
            "task_id": self.task_id,
            "status": self.status,
            "cwd": self.cwd,
            "pid": self.pid,
            "started_at": self.started_at,
            "elapsed_seconds": self.elapsed_seconds(now),
            "stdout_bytes": self.stdout.total_bytes(),
            "stderr_bytes": self.stderr.total_bytes(),
            "command_preview": self.command_preview,
        }
        if self.label is not None:
            data["label"] = self.label
        if self.exit_code is not None:
            data["exit_code"] = self.exit_code
        if self.finished_at is not None:
            data["finished_at"] = self.finished_at
        if (last_line := self._last_output_line()) is not None:
            data["last_output_line"] = last_line
        if self.error is not None:
            data["error"] = self.error
        if self.notify_error is not None:
            data["notify_error"] = self.notify_error
        return data

    def context_summary(self, now: float) -> JsonObject:
        """生成注入主脑每轮上下文的紧凑任务概况。"""
        data: JsonObject = {
            **_shell_fields(self.shell, self.distro),
            "task_id": self.task_id,
            "status": self.status,
            "elapsed_seconds": self.elapsed_seconds(now),
            "stdout_bytes": self.stdout.total_bytes(),
            "stderr_bytes": self.stderr.total_bytes(),
        }
        if self.label is not None:
            data["label"] = self.label
        if self.exit_code is not None:
            data["exit_code"] = self.exit_code
        if (last_line := self._last_output_line()) is not None:
            data["last_output_line"] = last_line
        return data

    def read_receipt(
        self,
        now: float,
        *,
        tail_bytes: int,
        stdout_offset: int | None = None,
        stderr_offset: int | None = None,
    ) -> JsonObject:
        """构造 read 或 stop 的完整回执，支持末尾截断读取和按偏移增量续读。"""
        data: JsonObject = {
            **_shell_fields(self.shell, self.distro),
            "task_id": self.task_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "cwd": self.cwd,
            "pid": self.pid,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": self.elapsed_seconds(now),
            "notify_on_exit": self.notify_on_exit,
            "command_preview": self.command_preview,
        }
        if self.label is not None:
            data["label"] = self.label
        if self.max_runtime_seconds is not None:
            data["max_runtime_seconds"] = self.max_runtime_seconds
        if stdout_offset is not None:
            text, next_off, total, dropped, has_more = self.stdout.read_from(
                stdout_offset, tail_bytes
            )
            data["stdout"] = text
            data["stdout_bytes"] = total
            data["next_stdout_offset"] = next_off
            data["stdout_dropped_bytes"] = dropped
            data["stdout_has_more"] = has_more
            data["stdout_truncated"] = dropped > 0 or has_more
        else:
            text, next_off, total, truncated = self.stdout.read_tail(tail_bytes)
            data["stdout"] = text
            data["stdout_bytes"] = total
            data["next_stdout_offset"] = next_off
            data["stdout_truncated"] = truncated

        if stderr_offset is not None:
            text, next_off, total, dropped, has_more = self.stderr.read_from(
                stderr_offset, tail_bytes
            )
            data["stderr"] = text
            data["stderr_bytes"] = total
            data["next_stderr_offset"] = next_off
            data["stderr_dropped_bytes"] = dropped
            data["stderr_has_more"] = has_more
            data["stderr_truncated"] = dropped > 0 or has_more
        else:
            text, next_off, total, truncated = self.stderr.read_tail(tail_bytes)
            data["stderr"] = text
            data["stderr_bytes"] = total
            data["next_stderr_offset"] = next_off
            data["stderr_truncated"] = truncated

        if (last_line := self._last_output_line()) is not None:
            data["last_output_line"] = last_line
        if self.error is not None:
            data["error"] = self.error
        if self.notify_error is not None:
            data["notify_error"] = self.notify_error
        return data


@dataclass(slots=True)
class _Output:
    """持续排空管道，仅保留有限前缀，避免输出洪泛耗尽内存或堵住子进程。"""

    data: bytearray = field(default_factory=bytearray)
    truncated: bool = False

    def drain(self, descriptor: int, limit: int) -> None:
        """由独占线程排到 EOF；进程树退出后所有写端关闭，线程才能归还。"""
        while chunk := os.read(descriptor, 8192):
            remaining = limit - len(self.data)
            self.data.extend(chunk[:remaining])
            self.truncated |= len(chunk) > remaining


@dataclass(slots=True)
class _Running:
    """正在运行的真实进程及显式断开事实，只由所属事件循环修改。"""

    process: ManagedProcess
    interrupted: bool = False


def _pipe(parent: ExitStack, child: ExitStack) -> tuple[int, int]:
    """立即登记两端所有权，后续管道分配或启动失败也能逆序释放。"""
    reader, writer = os.pipe()
    parent.callback(os.close, reader)
    child.callback(os.close, writer)
    return reader, writer


def _remove_temp_script(script_path: Path | None) -> None:
    """删除本次命令的临时脚本，记录清理失败的原因。"""
    if script_path is None:
        return
    try:
        script_path.unlink(missing_ok=True)
    except OSError as error:
        _LOG.warning(
            "清理临时命令脚本失败。",
            extra={"path": str(script_path), "error": str(error)},
        )


def _temp_script(parent: ExitStack, suffix: str, content: bytes) -> Path:
    with tempfile.NamedTemporaryFile(prefix="purrcept-cmd-", suffix=suffix, delete=False) as handle:
        path = Path(handle.name)
        parent.callback(_remove_temp_script, path)
        handle.write(content)
    return path


def _powershell(parent: ExitStack, command: str) -> tuple[tuple[str, ...], Path | None]:
    """构造 PowerShell 启动参数；短脚本走 -EncodedCommand，超长脚本自动写临时 UTF-8 BOM .ps1。"""
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "$OutputEncoding = [Console]::OutputEncoding\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "try {\n" + command + "\n"
        "$succeeded = $?\n"
        "if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }; if (-not $succeeded) { exit 1 }\n"
        "} catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }\n"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    # Windows PowerShell 的默认进度流可能写入 CLIXML；显式文本格式保持回执可读。
    if len(encoded) <= _MAX_ENCODED_COMMAND_CHARS:
        return (
            (
                str(executable),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-OutputFormat",
                "Text",
                "-EncodedCommand",
                encoded,
            ),
            None,
        )
    # Windows PowerShell 5.1 经 -File 执行时依赖 UTF-8 BOM 正确解析非 ASCII 字符。
    script_path = _temp_script(parent, ".ps1", script.encode("utf-8-sig"))
    return (
        (
            str(executable),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-OutputFormat",
            "Text",
            "-File",
            str(script_path),
        ),
        script_path,
    )


def _working_directory(base: Path, parameters: CommandParameters) -> tuple[Path, str]:
    """本机路径在命令入队前校验，WSL 内部路径只交给发行版解析。"""
    cwd = parameters.cwd
    if sys.platform == "linux" and cwd and (cwd == "~" or cwd.startswith("~/")):
        cwd = os.path.expanduser(cwd)
    directory = base
    if not (parameters.shell == "wsl" and cwd and (cwd.startswith(("/", "~/")) or cwd == "~")):
        directory = (base / (cwd or ".")).resolve()
        if not directory.is_dir():
            raise CapabilityInputError("命令工作目录不存在或不是目录。")
        cwd = str(directory)
    return directory, cwd


def _launch_command(
    parent: ExitStack, child: ExitStack, parameters: CommandParameters, directory: Path, cwd: str
) -> tuple[ManagedProcess, int, int, Path | None]:
    """准备脚本与标准流，在独立受管进程组中启动选定的 shell。"""
    if sys.platform == "linux":
        # 脚本文件规避单个 argv 的字节限制，尤其是大量多字节文本。
        executable = shutil.which(parameters.shell)
        if not executable:
            raise FileNotFoundError(f"找不到宿主 Shell：{parameters.shell}")
        script = parameters.command.replace("\r\n", "\n")
        if parameters.shell == "pwsh":
            script_path = _temp_script(parent, ".ps1", script.encode())
            argv = (executable, "-NoProfile", "-NonInteractive", "-File", str(script_path))
        else:
            script_path = _temp_script(parent, ".sh", script.encode())
            argv = (executable, str(script_path))
    elif parameters.shell == "wsl":
        script = parameters.command.replace("\r\n", "\n").replace("\r", "\n")
        script_path = _temp_script(parent, ".sh", script.encode("utf-8"))
        distro = ("-d", parameters.distro) if parameters.distro is not None else ()
        argv = (
            str(Path(os.environ["SystemRoot"]) / "System32/wsl.exe"),
            *distro,
            "--cd",
            cwd,
            "--exec",
            "bash",
            "--noprofile",
            "--norc",
            "-c",
            'export LANG="${LANG:-C.UTF-8}"; script=$(wslpath -u "$1") && '
            'exec bash --noprofile --norc "$script"',
            "bash",
            str(script_path),
        )
    else:
        argv, script_path = _powershell(parent, parameters.command)
    stdout_read, stdout_write = _pipe(parent, child)
    stderr_read, stderr_write = _pipe(parent, child)
    stdin = os.open(os.devnull, os.O_RDONLY)
    child.callback(os.close, stdin)
    handles = tuple(child_handle(fd) for fd in (stdin, stdout_write, stderr_write))
    try:
        process = ManagedProcess.launch(
            argv,
            cpu_seconds=None,
            memory_bytes=None,
            inherited_handles=handles,
            standard_handles=(handles[0], handles[1], handles[2]),
            directory=directory,
            inherit_environment=True,
        )
    except FileNotFoundError as error:
        if parameters.shell == "wsl" and error.filename is None:
            error.filename = argv[0]
        raise
    return process, stdout_read, stderr_read, script_path


class CommandRunner:
    """电脑实例独占的命令所有者，同一事件循环可接管多次前台及托管后台调用。

    Args:
        base_dir: 主配置目录，用于解析每次命令的工作目录。
        on_background_exit: 后台命令自然结束或超时时的异步通知回调。
        max_background_tasks: 允许同时运行的后台任务数量上限。
        max_finished_history: 内存中保留的已结束后台任务历史上限。
        stream_buffer_bytes: 后台任务 stdout/stderr 各自保留的滚动字节容量。
        monotonic: 用于计时与超时的单调时钟函数。

    Note:
        上层在每次启动新命令前检查电脑连接；stop 撤销旧代次并终止全部
        在途前台与后台命令进程树，之后允许重新连接后再次启动新任务。
    """

    def __init__(
        self,
        base_dir: Path,
        *,
        on_background_exit: Callable[[BackgroundTaskNotification], Awaitable[None]] | None = None,
        max_background_tasks: int = 8,
        max_finished_history: int = 20,
        stream_buffer_bytes: int = 262_144,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """登记目录和本实例任务所有权，构造阶段不创建进程或输出线程。"""
        self._base_dir = base_dir.resolve()
        self._on_background_exit = on_background_exit
        self._max_background_tasks = max_background_tasks
        self._max_finished_history = max_finished_history
        self._stream_buffer_bytes = stream_buffer_bytes
        self._monotonic = monotonic
        self._generation = 0
        self._in_stop = False
        self._task_seq = 0
        self._finish_seq = 0
        self._running: list[_Running] = []
        self._tasks: set[asyncio.Task[CallOutcome]] = set()
        self._background_tasks: dict[str, _BackgroundTask] = {}
        self._background_watchers: set[asyncio.Task[None]] = set()

    async def run(
        self,
        parameters: CommandParameters,
        deadline: float,
        *,
        connection_id: str | None = None,
    ) -> CallOutcome:
        """接管一次命令（前景等待返回或后台立即返回 task_id）。

        Args:
            parameters: 经能力边界校验的脚本、目录、模式与输出预算。
            deadline: 执行服务提供的绝对单调期限，不能被命令参数扩大。
            connection_id: 当前电脑连接身份，供后台结束通知归因。

        Returns:
            前台模式返回 exit_code 与有限输出；background=True 启动成功后立即返回 task_id。

        Raises:
            CapabilityInputError: 目录不存在、不是目录、参数包含空字符，或后台任务数达上限。
            OSError: 进程清理或管道读取失败，不能把资源故障伪装成命令退出。
        """
        if "\0" in parameters.command:
            raise CapabilityInputError("命令不能包含空字符。")
        directory, cwd = _working_directory(self._base_dir, parameters)
        if parameters.background:
            return self._start_background(
                parameters, directory, cwd, deadline, self._generation, connection_id
            )
        task = asyncio.create_task(
            self._run(parameters, directory, cwd, deadline, self._generation)
        )
        self._tasks.add(task)
        task.add_done_callback(self._completed)
        return await asyncio.shield(task)

    def _completed(self, task: asyncio.Task[CallOutcome]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _watcher_done(self, watcher: asyncio.Task[None]) -> None:
        self._background_watchers.discard(watcher)
        if (
            not watcher.cancelled()
            and (error := watcher.exception()) is not None
            and not self._in_stop
        ):
            _LOG.error(
                "后台命令监管任务异常结束。",
                exc_info=(type(error), error, error.__traceback__),
            )

    def _start_background(
        self,
        parameters: CommandParameters,
        directory: Path,
        cwd: str,
        deadline: float,
        generation: int,
        connection_id: str | None,
    ) -> CallOutcome:
        """同步建立可回收的后台受管进程与持续排空线程，并立即返回 task_id。"""
        loop = asyncio.get_running_loop()
        receipt: JsonObject = {
            **_shell_fields(parameters.shell, parameters.distro),
            "started": False,
            "background": True,
            "cwd": cwd,
        }
        if generation != self._generation or loop.time() >= deadline:
            return CallOutcome(
                "failed",
                receipt,
                "CommandNotStarted",
                "连接已撤销或行动期限已到。",
            )
        if self.running_count() >= self._max_background_tasks:
            raise CapabilityInputError(
                f"运行中的后台命令已达上限（{self._max_background_tasks} 个），"
                "请先停止旧任务或等待完成。"
            )
        with ExitStack() as parent, ExitStack() as child:
            try:
                process, stdout_read, stderr_read, script_path = _launch_command(
                    parent, child, parameters, directory, cwd
                )
            except OSError as error:
                return CallOutcome(
                    "failed",
                    receipt,
                    "CommandStartFailed",
                    str(error),
                )
            # 父端立即关掉子进程写端与 devnull，避免 EOF 被宿主持有端阻塞。
            child.close()
            stdout_buf = _RollingOutput(self._stream_buffer_bytes, wsl=parameters.shell == "wsl")
            stderr_buf = _RollingOutput(self._stream_buffer_bytes, wsl=parameters.shell == "wsl")
            readers = (
                asyncio.create_task(
                    asyncio.to_thread(stdout_buf.drain, stdout_read),
                    name="command-bg-stdout",
                ),
                asyncio.create_task(
                    asyncio.to_thread(stderr_buf.drain, stderr_read),
                    name="command-bg-stderr",
                ),
            )
            self._task_seq += 1
            task_id = uuid4().hex[:12]
            task = _BackgroundTask(
                task_id=task_id,
                seq=self._task_seq,
                connection_id=connection_id,
                label=parameters.label,
                command_preview=_command_preview(parameters.command),
                cwd=cwd,
                shell=parameters.shell,
                distro=parameters.distro,
                pid=process.pid,
                started_at=datetime.now(UTC).isoformat(),
                started_monotonic=self._monotonic(),
                max_runtime_seconds=parameters.max_runtime_seconds,
                notify_on_exit=parameters.notify_on_exit,
                notify_output_bytes=min(parameters.max_output_bytes, 4096),
                stdout=stdout_buf,
                stderr=stderr_buf,
                process=process,
            )
            watcher = asyncio.create_task(
                self._watch_background(
                    task, process, stdout_read, stderr_read, readers, script_path=script_path
                ),
                name=f"command-bg:{task_id}",
            )
            task.watcher = watcher
            self._background_watchers.add(watcher)
            watcher.add_done_callback(self._watcher_done)
            self._background_tasks[task_id] = task
            # 读端句柄所有权完整移交给 _watch_background，不再由 Launch ExitStack 关闭。
            parent.pop_all()

        receipt.update(
            {
                "started": True,
                "task_id": task.task_id,
                "pid": task.pid,
                "status": "running",
                "started_at": task.started_at,
                "notify_on_exit": task.notify_on_exit,
            }
        )
        if task.label is not None:
            receipt["label"] = task.label
        if task.max_runtime_seconds is not None:
            receipt["max_runtime_seconds"] = task.max_runtime_seconds
        return CallOutcome("confirmed", receipt)

    def _prune_finished_tasks(self) -> None:
        """超出保留上限时只淘汰最早结束的历史任务，绝不淘汰仍在运行的任务。"""
        finished = sorted(
            (t for t in self._background_tasks.values() if t.done_event.is_set()),
            key=lambda t: t.finish_seq or 0,
        )
        while len(finished) > self._max_finished_history:
            victim = finished.pop(0)
            self._background_tasks.pop(victim.task_id, None)

    def _build_notification(self, task: _BackgroundTask) -> BackgroundTaskNotification:
        limit = min(task.notify_output_bytes, 4096)
        stdout_text, _, stdout_bytes, stdout_truncated = task.stdout.read_tail(limit)
        stderr_text, _, stderr_bytes, stderr_truncated = task.stderr.read_tail(limit)
        return BackgroundTaskNotification(
            shell=task.shell,
            distro=task.distro,
            task_id=task.task_id,
            connection_id=task.connection_id,
            label=task.label,
            command_preview=task.command_preview,
            status=task.status,
            exit_code=task.exit_code,
            cwd=task.cwd,
            started_at=task.started_at,
            finished_at=task.finished_at or datetime.now(UTC).isoformat(),
            elapsed_seconds=task.elapsed_seconds(self._monotonic()),
            stdout=stdout_text,
            stderr=stderr_text,
            stdout_bytes=stdout_bytes,
            stderr_bytes=stderr_bytes,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            error=task.error,
        )

    async def _watch_background(
        self,
        task: _BackgroundTask,
        process: ManagedProcess,
        stdout_read: int,
        stderr_read: int,
        readers: tuple[asyncio.Task[None], asyncio.Task[None]],
        *,
        script_path: Path | None = None,
    ) -> None:
        """监控单个后台进程树直到退出、排空管道与关闭句柄，再按策略通知上层。"""
        cleanup_errors: list[BaseException] = []
        final_code: int | None = None
        try:
            try:
                if task.max_runtime_seconds is None:
                    final_code = await process.wait()
                else:
                    final_code = await asyncio.wait_for(process.wait(), task.max_runtime_seconds)
            except TimeoutError:
                if task.stop_reason is None:
                    task.stop_reason = "timed_out"
                if process.poll() is None:
                    process.terminate()
            except asyncio.CancelledError:
                if task.stop_reason is None:
                    task.stop_reason = "interrupted"
                raise
            except BaseException as error:
                task.error = f"{type(error).__name__}: {error}"
                if task.stop_reason is None:
                    task.stop_reason = "interrupted"
                cleanup_errors.append(error)
                raise
        finally:
            try:
                if process.poll() is None:
                    process.terminate()
                final_code = await process.wait()
            except BaseException as error:
                task.error = task.error or f"{type(error).__name__}: {error}"
                cleanup_errors.append(error)
            finally:
                reader_results = await asyncio.gather(*readers, return_exceptions=True)
                for result in reader_results:
                    if isinstance(result, BaseException):
                        task.error = task.error or f"{type(result).__name__}: {result}"
                        cleanup_errors.append(result)
                for descriptor in (stdout_read, stderr_read):
                    try:
                        os.close(descriptor)
                    except OSError as error:
                        task.error = task.error or f"{type(error).__name__}: {error}"
                        cleanup_errors.append(error)
                try:
                    process.close()
                except BaseException as error:
                    task.error = task.error or f"{type(error).__name__}: {error}"
                    cleanup_errors.append(error)
                _remove_temp_script(script_path)
                task.process = None

                if task.stop_reason == "stopped":
                    task.status = "stopped"
                    task.exit_code = None
                elif task.stop_reason == "timed_out":
                    task.status = "timed_out"
                    task.exit_code = None
                elif task.stop_reason == "interrupted":
                    task.status = "interrupted"
                    task.exit_code = None
                else:
                    task.exit_code = final_code
                    task.status = "completed" if final_code == 0 else "failed"
                task.finished_at = datetime.now(UTC).isoformat()
                task.finished_monotonic = self._monotonic()
                self._finish_seq += 1
                task.finish_seq = self._finish_seq
                task.done_event.set()
                self._prune_finished_tasks()

        if (
            not cleanup_errors
            and task.notify_on_exit
            and task.status in ("completed", "failed", "timed_out")
            and self._on_background_exit is not None
        ):
            notification = self._build_notification(task)
            try:
                await self._on_background_exit(notification)
            except Exception as error:
                task.notify_error = f"{type(error).__name__}: {error}"
                _LOG.error(
                    "后台命令结束通知回调失败。",
                    exc_info=(type(error), error, error.__traceback__),
                    extra={"task_id": task.task_id, "status": task.status},
                )

        if cleanup_errors:
            if len(cleanup_errors) == 1:
                raise cleanup_errors[0]
            raise BaseExceptionGroup("后台命令资源清理失败。", cleanup_errors)

    def _ordered_tasks(self) -> list[_BackgroundTask]:
        running = sorted(
            (t for t in self._background_tasks.values() if not t.done_event.is_set()),
            key=lambda t: t.seq,
        )
        finished = sorted(
            (t for t in self._background_tasks.values() if t.done_event.is_set()),
            key=lambda t: -(t.finish_seq or 0),
        )
        return [*running, *finished]

    async def manage_task(self, parameters: CommandTaskParameters, deadline: float) -> CallOutcome:
        """列出后台任务、非阻塞或限时等待读取输出，或立即终止指定任务进程树。"""
        now = self._monotonic()
        if parameters.operation == "list":
            tasks: list[JsonValue] = [t.summary(now) for t in self._ordered_tasks()]
            return CallOutcome(
                "confirmed",
                {
                    "running_count": self.running_count(),
                    "total_count": len(tasks),
                    "tasks": tasks,
                },
            )

        assert parameters.task_id is not None
        task = self._background_tasks.get(parameters.task_id)
        if task is None:
            raise CapabilityInputError(f"未找到后台任务：{parameters.task_id}")

        if parameters.operation == "read":
            if not task.done_event.is_set() and parameters.wait_seconds > 0:
                loop = asyncio.get_running_loop()
                wait_limit = min(parameters.wait_seconds, max(0.0, deadline - loop.time()))
                if wait_limit > 0:
                    try:
                        await asyncio.wait_for(task.done_event.wait(), wait_limit)
                    except TimeoutError:
                        pass
            return CallOutcome(
                "confirmed",
                task.read_receipt(
                    self._monotonic(),
                    tail_bytes=parameters.tail_bytes,
                    stdout_offset=parameters.stdout_offset,
                    stderr_offset=parameters.stderr_offset,
                ),
            )

        # operation == "stop"
        stopped_now = False
        if (
            not task.done_event.is_set()
            and task.process is not None
            and task.process.poll() is None
        ):
            if task.stop_reason is None:
                task.stop_reason = "stopped"
            task.process.terminate()
            stopped_now = True
        if task.watcher is not None and not task.watcher.done():
            await asyncio.shield(task.watcher)
        receipt = task.read_receipt(self._monotonic(), tail_bytes=parameters.tail_bytes)
        receipt["already_finished"] = not stopped_now
        return CallOutcome("confirmed", receipt)

    def record_notify_error(self, task_id: str, message: str) -> None:
        """记录后台任务完成通知投递失败的实际原因，供状态核查排障。"""
        if (task := self._background_tasks.get(task_id)) is not None:
            task.notify_error = message

    def running_count(self) -> int:
        """返回当前尚未结束的后台任务数量。"""
        return sum(1 for task in self._background_tasks.values() if not task.done_event.is_set())

    def snapshot_tasks(self) -> list[JsonObject]:
        """返回面向宿主快照与面板诊断的后台任务列表。"""
        now = self._monotonic()
        return [task.summary(now) for task in self._ordered_tasks()]

    def context_tasks(self) -> list[JsonObject]:
        """返回全部运行中任务及最多 5 个最近已结束任务，用于注入主脑动态上下文。"""
        now = self._monotonic()
        running = [
            task.context_summary(now)
            for task in sorted(
                (t for t in self._background_tasks.values() if not t.done_event.is_set()),
                key=lambda t: t.seq,
            )
        ]
        finished = [
            task.context_summary(now)
            for task in sorted(
                (t for t in self._background_tasks.values() if t.done_event.is_set()),
                key=lambda t: -(t.finish_seq or 0),
            )[:5]
        ]
        return [*running, *finished]

    async def _run(
        self,
        parameters: CommandParameters,
        directory: Path,
        cwd: str,
        deadline: float,
        generation: int,
    ) -> CallOutcome:
        """先建立可回收的进程树，再并行排空输出；收回线程后才交付回执。"""
        loop = asyncio.get_running_loop()
        output, errors = _Output(), _Output()
        value: JsonObject = {
            **_shell_fields(parameters.shell, parameters.distro),
            "started": False,
            "exit_code": None,
            "cwd": cwd,
            "stdout": "",
        }
        if generation != self._generation or loop.time() >= deadline:
            return CallOutcome("failed", value, "CommandNotStarted", "连接已撤销或行动期限已到。")

        with ExitStack() as parent, ExitStack() as child:
            try:
                process, stdout_read, stderr_read, _script_path = _launch_command(
                    parent, child, parameters, directory, cwd
                )
            except OSError as error:
                return CallOutcome("failed", value, "CommandStartFailed", str(error))
            running = _Running(process)
            self._running.append(running)
            value["started"] = True
            readers: list[asyncio.Task[None]] = []
            try:
                # 父端立即关掉子进程专属句柄，否则 EOF 会被宿主自己持有的写端阻止。
                child.close()
                readers.extend(
                    (
                        asyncio.create_task(
                            asyncio.to_thread(
                                output.drain, stdout_read, parameters.max_output_bytes
                            )
                        ),
                        asyncio.create_task(
                            asyncio.to_thread(
                                errors.drain, stderr_read, parameters.max_output_bytes
                            )
                        ),
                    )
                )
                timeout = min(parameters.timeout_seconds, max(0.0, deadline - loop.time()))
                try:
                    value["exit_code"] = await asyncio.wait_for(process.wait(), timeout)
                except TimeoutError:
                    value["timed_out"] = True
            finally:
                # 超时、断开和异常都必须确认整棵树退出后再关闭管道。
                try:
                    if process.poll() is None:
                        process.terminate()
                    await process.wait()
                    await asyncio.gather(*readers)
                finally:
                    process.close()
                    self._running.remove(running)

        wsl = parameters.shell == "wsl"
        stderr_text = _decode_output(errors.data, wsl and _looks_utf16le(errors.data))
        value["stdout"] = _decode_output(output.data, wsl and _looks_utf16le(output.data))
        if stderr_text:
            value["stderr"] = stderr_text
        if output.truncated:
            value["stdout_truncated"] = True
        if errors.truncated:
            value["stderr_truncated"] = True
        if running.interrupted:
            value["interrupted"] = True
        if value.get("timed_out") or running.interrupted:
            reason = "CommandTimeout" if value.get("timed_out") else "CommandInterrupted"
            return CallOutcome("unknown", value, reason, "命令已终止；此前产生的外部效果不会回滚。")
        if value["exit_code"] != 0:
            return CallOutcome("failed", value, "CommandExitError", "命令返回非零退出码。")
        return CallOutcome("confirmed", value)

    async def stop(self) -> None:
        """撤销旧代次，终止并等候全部在途前台及后台命令，之后允许新连接重新调用。

        Raises:
            BaseExceptionGroup: 终止或归还失败；保留所有故障，不能声称资源已释放。
        """
        self._generation += 1
        self._in_stop = True
        try:
            failures: list[BaseException] = []
            for running in tuple(self._running):
                if running.process.poll() is None:
                    running.interrupted = True
                    try:
                        running.process.terminate()
                    except OSError as error:
                        failures.append(error)
            for task in tuple(self._background_tasks.values()):
                if not task.done_event.is_set() and task.process is not None:
                    if task.process.poll() is None:
                        if task.stop_reason is None:
                            task.stop_reason = "interrupted"
                        try:
                            task.process.terminate()
                        except OSError as error:
                            failures.append(error)
            fg_results = await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
            bg_results = await asyncio.gather(
                *tuple(self._background_watchers), return_exceptions=True
            )
            failures.extend(item for item in fg_results if isinstance(item, BaseException))
            failures.extend(item for item in bg_results if isinstance(item, BaseException))
            if failures:
                raise BaseExceptionGroup("宿主命令资源收尾失败。", failures)
        finally:
            self._in_stop = False
