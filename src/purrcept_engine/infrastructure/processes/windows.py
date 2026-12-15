"""基于 Windows Job Object 的隔离子进程启动与资源监督。

启动时通过 ``PROC_THREAD_ATTRIBUTE_JOB_LIST`` 将子进程原子归入独立 Job，并通过
``HANDLE_LIST`` 仅移交调用方显式提供的可继承 IPC 句柄。Job 开启 ``KILL_ON_CLOSE``，
确保宿主异常退出或关闭句柄时自动回收整个子进程树。
"""

from __future__ import annotations

import asyncio
import ctypes
import math
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from subprocess import list2cmdline
from typing import Protocol, Self, cast

if sys.platform != "win32":
    raise ImportError("Windows Job 仅支持 Windows。")

__all__ = ["WindowsLimits", "WindowsProcess"]

_PROCESS_TIME = 0x00000002
_JOB_TIME = 0x00000004
_PROCESS_MEMORY = 0x00000100
_JOB_MEMORY = 0x00000200
_KILL_ON_CLOSE = 0x00002000
_EXTENDED_LIMITS = 9
_BASIC_ACCOUNTING = 1
_HANDLE_LIST = 0x00020002
_JOB_LIST = 0x0002000D
_EXTENDED_STARTUP = 0x00080000
_UNICODE_ENVIRONMENT = 0x00000400
_NO_WINDOW = 0x08000000
_HANDLE_INHERIT = 0x00000001
_WAIT_TIMEOUT = 258
_WAIT_FAILED = 0xFFFFFFFF
_ABORT_WAIT_MS = 5000


class _BasicLimits(ctypes.Structure):
    PerProcessUserTimeLimit: int
    PerJobUserTimeLimit: int
    LimitFlags: int
    MinimumWorkingSetSize: int
    MaximumWorkingSetSize: int
    ActiveProcessLimit: int
    Affinity: int
    PriorityClass: int
    SchedulingClass: int
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _ExtendedLimits(ctypes.Structure):
    BasicLimitInformation: _BasicLimits
    ProcessMemoryLimit: int
    JobMemoryLimit: int
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _StartupInfo(ctypes.Structure):
    cb: int
    dwFlags: int
    hStdInput: int
    hStdOutput: int
    hStdError: int
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_uint32),
        ("dwY", ctypes.c_uint32),
        ("dwXSize", ctypes.c_uint32),
        ("dwYSize", ctypes.c_uint32),
        ("dwXCountChars", ctypes.c_uint32),
        ("dwYCountChars", ctypes.c_uint32),
        ("dwFillAttribute", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("wShowWindow", ctypes.c_uint16),
        ("cbReserved2", ctypes.c_uint16),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class _StartupInfoEx(ctypes.Structure):
    StartupInfo: _StartupInfo
    lpAttributeList: int | None
    _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", ctypes.c_void_p)]


class _ProcessInfo(ctypes.Structure):
    hProcess: int | None
    hThread: int | None
    dwProcessId: int
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_uint32),
        ("dwThreadId", ctypes.c_uint32),
    ]


class _FileTime(ctypes.Structure):
    low: int
    high: int
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


class _Accounting(ctypes.Structure):
    TotalUserTime: int
    TotalKernelTime: int
    ActiveProcesses: int
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


class _CtypesFunc(Protocol):
    argtypes: tuple[object, ...]
    restype: object


class _Kernel32(ctypes.WinDLL):
    """绑定所需的 kernel32 函数并显式配置 64 位句柄签名，避免默认 c_int 截断。"""

    CreateJobObjectW: Callable[[None, None], int | None]
    SetInformationJobObject: Callable[[int, int, object, int], int]
    QueryInformationJobObject: Callable[[int, int, object, int, None], int]
    CloseHandle: Callable[[int], int]
    InitializeProcThreadAttributeList: Callable[[object, int, int, object], int]
    UpdateProcThreadAttribute: Callable[[object, int, int, object, int, None, None], int]
    DeleteProcThreadAttributeList: Callable[[object], None]
    CreateProcessW: Callable[
        [str, object, None, None, bool, int, object, str | None, object, object], int
    ]
    GetHandleInformation: Callable[[int, object], int]
    IsProcessInJob: Callable[[int, int, object], int]
    WaitForSingleObject: Callable[[int, int], int]
    GetExitCodeProcess: Callable[[int, object], int]
    TerminateJobObject: Callable[[int, int], int]
    GetProcessTimes: Callable[[int, object, object, object, object], int]
    GetWindowsDirectoryW: Callable[[object, int], int]


_KERNEL32_SIGNATURES: tuple[tuple[str, tuple[object, ...], object], ...] = (
    ("CreateJobObjectW", (ctypes.c_void_p, ctypes.c_wchar_p), ctypes.c_void_p),
    (
        "SetInformationJobObject",
        (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32),
        ctypes.c_int,
    ),
    (
        "QueryInformationJobObject",
        (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p),
        ctypes.c_int,
    ),
    ("CloseHandle", (ctypes.c_void_p,), ctypes.c_int),
    (
        "InitializeProcThreadAttributeList",
        (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p),
        ctypes.c_int,
    ),
    (
        "UpdateProcThreadAttribute",
        (
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ),
        ctypes.c_int,
    ),
    ("DeleteProcThreadAttributeList", (ctypes.c_void_p,), None),
    (
        "CreateProcessW",
        (
            ctypes.c_wchar_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ),
        ctypes.c_int,
    ),
    ("GetHandleInformation", (ctypes.c_void_p, ctypes.c_void_p), ctypes.c_int),
    ("IsProcessInJob", (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p), ctypes.c_int),
    ("WaitForSingleObject", (ctypes.c_void_p, ctypes.c_uint32), ctypes.c_uint32),
    ("GetExitCodeProcess", (ctypes.c_void_p, ctypes.c_void_p), ctypes.c_int),
    ("TerminateJobObject", (ctypes.c_void_p, ctypes.c_uint32), ctypes.c_int),
    (
        "GetProcessTimes",
        (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p),
        ctypes.c_int,
    ),
    ("GetWindowsDirectoryW", (ctypes.c_void_p, ctypes.c_uint32), ctypes.c_uint32),
)


def _kernel32() -> _Kernel32:
    api = _Kernel32("kernel32", use_last_error=True)
    for name, argtypes, restype in _KERNEL32_SIGNATURES:
        fn = cast(_CtypesFunc, getattr(api, name))
        fn.argtypes = argtypes
        fn.restype = restype
    return api


def _check(result: int) -> None:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def _close(api: _Kernel32, handle: int) -> None:
    _check(api.CloseHandle(handle))


def _configure_job(
    api: _Kernel32, job: int, cpu_ticks: int | None, memory_bytes: int | None
) -> None:
    """配置 Job 的 KILL_ON_CLOSE 及可选的用户态 CPU 与提交内存硬限制。"""
    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = _KILL_ON_CLOSE
    if cpu_ticks is not None:
        assert memory_bytes is not None
        info.BasicLimitInformation.PerProcessUserTimeLimit = cpu_ticks
        info.BasicLimitInformation.PerJobUserTimeLimit = cpu_ticks
        info.BasicLimitInformation.LimitFlags |= (
            _PROCESS_TIME | _JOB_TIME | _PROCESS_MEMORY | _JOB_MEMORY
        )
        info.ProcessMemoryLimit = memory_bytes
        info.JobMemoryLimit = memory_bytes
    _check(
        api.SetInformationJobObject(job, _EXTENDED_LIMITS, ctypes.byref(info), ctypes.sizeof(info))
    )


def _verify_owned_job(api: _Kernel32, job: int) -> None:
    info = _ExtendedLimits()
    _check(
        api.QueryInformationJobObject(
            job, _EXTENDED_LIMITS, ctypes.byref(info), ctypes.sizeof(info), None
        )
    )
    if info.BasicLimitInformation.LimitFlags != _KILL_ON_CLOSE:
        raise OSError("辅助进程 Job 的退出清理设置与请求不一致。")


def _environment(api: _Kernel32) -> ctypes.Array[ctypes.c_wchar]:
    """构造仅含 SystemRoot 的最小环境块，避免将宿主凭据传入隔离 Worker。"""
    buffer = ctypes.create_unicode_buffer(32768)
    length = api.GetWindowsDirectoryW(buffer, len(buffer))
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= len(buffer):
        raise OSError("Windows 系统目录超出原生环境缓冲区。")
    return ctypes.create_unicode_buffer(f"SystemRoot={buffer.value}\0\0")


@dataclass(frozen=True, slots=True)
class WindowsLimits:
    """Job Object 当前已生效的用户态 CPU、提交内存与关闭即终止设置。"""

    user_cpu_seconds: float
    memory_bytes: int
    kill_on_close: bool


def _read_limits(api: _Kernel32, job: int) -> WindowsLimits:
    info = _ExtendedLimits()
    _check(
        api.QueryInformationJobObject(
            job, _EXTENDED_LIMITS, ctypes.byref(info), ctypes.sizeof(info), None
        )
    )
    required = _PROCESS_TIME | _JOB_TIME | _PROCESS_MEMORY | _JOB_MEMORY | _KILL_ON_CLOSE
    if info.BasicLimitInformation.LimitFlags & required != required:
        raise OSError("Job 的必需限制标志未生效。")
    if (
        info.BasicLimitInformation.PerProcessUserTimeLimit
        != info.BasicLimitInformation.PerJobUserTimeLimit
        or info.ProcessMemoryLimit != info.JobMemoryLimit
    ):
        raise OSError("Job 和单进程额度不一致。")
    return WindowsLimits(
        info.BasicLimitInformation.PerJobUserTimeLimit / 10_000_000,
        info.JobMemoryLimit,
        True,
    )


class WindowsProcess:
    """独占子进程及关联 Windows Job 的宿主资源所有者。"""

    def __init__(self, api: _Kernel32, pid: int, process: int, job: int) -> None:
        self._api = api
        self._pid = pid
        self._process: int | None = process
        self._job: int | None = job
        self._exit_code: int | None = None
        self._final_cpu: float | None = None
        self._final_process_cpu: float | None = None

    @classmethod
    def launch(
        cls,
        command: tuple[str, ...],
        *,
        cpu_seconds: float | None = 15.0,
        memory_bytes: int | None = 512 * 1024 * 1024,
        inherited_handles: tuple[int, ...] = (),
        standard_handles: tuple[int, int, int] | None = None,
        directory: Path | None = None,
        inherit_environment: bool = False,
    ) -> Self:
        """创建归属于独立 Job 的受限子进程，任一步骤失败时自动回收进程与全部句柄。

        Note:
            ``cpu_seconds`` 与 ``memory_bytes`` 同时为 None 时，仅启用 ``KILL_ON_CLOSE``
            管理辅助进程树所有权；隔离行动 Worker 始终传入显式正数配额。
        """
        cpu_ticks = _validate_launch(command, cpu_seconds, memory_bytes, inherited_handles)
        if standard_handles is not None and (
            not isinstance(standard_handles, tuple)
            or len(standard_handles) != 3
            or any(
                type(handle) is not int or handle not in inherited_handles
                for handle in standard_handles
            )
        ):
            raise ValueError("标准流必须是继承列表中的三个原生句柄。")
        if directory is not None and (
            not isinstance(directory, Path) or not directory.is_absolute()
        ):
            raise ValueError("子进程工作目录必须是绝对路径。")
        if type(inherit_environment) is not bool:
            raise ValueError("inherit_environment 必须是布尔值。")

        api = _kernel32()
        for handle in inherited_handles:
            flags = ctypes.c_uint32()
            _check(api.GetHandleInformation(handle, ctypes.byref(flags)))
            if not flags.value & _HANDLE_INHERIT:
                raise ValueError("明确继承的 IPC 句柄必须已标记为可继承。")

        job = api.CreateJobObjectW(None, None)
        if job is None:
            raise ctypes.WinError(ctypes.get_last_error())
        process_info = _ProcessInfo()
        try:
            _configure_job(api, job, cpu_ticks, memory_bytes)
            if cpu_ticks is None:
                _verify_owned_job(api, job)
            else:
                actual_limits = _read_limits(api, job)
                if (
                    actual_limits.user_cpu_seconds != cpu_ticks / 10_000_000
                    or actual_limits.memory_bytes != memory_bytes
                ):
                    raise OSError("Job 回读额度与请求不一致。")
            environment = None if inherit_environment else _environment(api)

            attribute_size = ctypes.c_size_t()
            attribute_count = 1 + bool(inherited_handles)
            initialized = api.InitializeProcThreadAttributeList(
                None, attribute_count, 0, ctypes.byref(attribute_size)
            )
            if initialized or ctypes.get_last_error() != 122 or not attribute_size.value:
                raise ctypes.WinError(ctypes.get_last_error())
            attributes = ctypes.create_string_buffer(attribute_size.value)
            _check(
                api.InitializeProcThreadAttributeList(
                    attributes, attribute_count, 0, ctypes.byref(attribute_size)
                )
            )
            try:
                jobs = (ctypes.c_void_p * 1)(job)
                _check(
                    api.UpdateProcThreadAttribute(
                        attributes, 0, _JOB_LIST, jobs, ctypes.sizeof(jobs), None, None
                    )
                )
                # 句柄数组须存活至 CreateProcessW 返回；Job 本身不放入继承列表。
                handles = (ctypes.c_void_p * len(inherited_handles))(*inherited_handles)
                if inherited_handles:
                    _check(
                        api.UpdateProcThreadAttribute(
                            attributes, 0, _HANDLE_LIST, handles, ctypes.sizeof(handles), None, None
                        )
                    )
                startup = _StartupInfoEx()
                startup.StartupInfo.cb = ctypes.sizeof(startup)
                if standard_handles is not None:
                    startup.StartupInfo.dwFlags = 0x00000100
                    (
                        startup.StartupInfo.hStdInput,
                        startup.StartupInfo.hStdOutput,
                        startup.StartupInfo.hStdError,
                    ) = standard_handles
                startup.lpAttributeList = ctypes.addressof(attributes)
                command_line = ctypes.create_unicode_buffer(list2cmdline(command))
                _check(
                    api.CreateProcessW(
                        command[0],
                        command_line,
                        None,
                        None,
                        bool(inherited_handles),
                        _EXTENDED_STARTUP | _UNICODE_ENVIRONMENT | _NO_WINDOW,
                        environment,
                        None if directory is None else str(directory),
                        ctypes.byref(startup),
                        ctypes.byref(process_info),
                    )
                )
            finally:
                api.DeleteProcThreadAttributeList(attributes)

            process, thread = process_info.hProcess, process_info.hThread
            if process is None or thread is None:
                raise OSError("CreateProcessW 未返回完整进程所有权。")
            belongs = ctypes.c_int()
            _check(api.IsProcessInJob(process, job, ctypes.byref(belongs)))
            if not belongs.value:
                raise OSError("新进程未归入指定 Job，拒绝采用。")
            _close(api, thread)
            process_info.hThread = None
            return cls(api, process_info.dwProcessId, process, job)
        except BaseException as error:
            cleanup_errors: list[BaseException] = []
            try:
                _close(api, job)
            except OSError as cleanup_error:
                cleanup_errors.append(cleanup_error)
            if process_info.hProcess is not None:
                try:
                    status = api.WaitForSingleObject(process_info.hProcess, _ABORT_WAIT_MS)
                    if status == _WAIT_FAILED:
                        raise ctypes.WinError(ctypes.get_last_error())
                    if status != 0:
                        raise OSError("启动失败后的进程终止尚未确认。")
                except OSError as cleanup_error:
                    cleanup_errors.append(cleanup_error)
            for handle in (process_info.hThread, process_info.hProcess):
                if handle is not None:
                    try:
                        _close(api, handle)
                    except OSError as cleanup_error:
                        cleanup_errors.append(cleanup_error)
            if cleanup_errors:
                raise BaseExceptionGroup(
                    "进程启动失败且资源回收失败。", [error, *cleanup_errors]
                ) from None
            raise

    @property
    def pid(self) -> int:
        """返回子进程 PID。"""
        return self._pid

    @property
    def process_handle(self) -> int:
        """返回原始进程句柄（仅在 close 前有效）。"""
        if self._process is None:
            raise RuntimeError("进程所有者已经关闭。")
        return self._process

    def poll(self) -> int | None:
        """非阻塞检查进程与 Job 内全部活动进程是否退出；仍在运行时返回 None。"""
        if self._exit_code is not None:
            return self._exit_code
        status = self._api.WaitForSingleObject(self.process_handle, 0)
        if status == _WAIT_TIMEOUT:
            return None
        if status == _WAIT_FAILED:
            raise ctypes.WinError(ctypes.get_last_error())
        if status != 0:
            raise OSError("进程等待返回无效状态。")
        code = ctypes.c_uint32()
        _check(self._api.GetExitCodeProcess(self.process_handle, ctypes.byref(code)))
        # venv 重定向器退出后真实解释器可能仍在 Job 中运行，须确认 ActiveProcesses 归零。
        if self._accounting().ActiveProcesses:
            return None
        self._exit_code = code.value
        return self._exit_code

    async def wait(self) -> int:
        """以 20ms 间隔异步等待子进程及所属 Job 完全退出并返回退出码。"""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[int] = loop.create_future()
        scheduled: asyncio.TimerHandle | None = None

        def observe_exit() -> None:
            nonlocal scheduled
            if result.done():
                return
            try:
                exit_code = self.poll()
            except OSError as error:
                result.set_exception(error)
                return
            if exit_code is None:
                scheduled = loop.call_later(0.02, observe_exit)
            else:
                result.set_result(exit_code)

        observe_exit()
        try:
            return await result
        finally:
            if scheduled is not None:
                scheduled.cancel()

    def terminate(self, exit_code: int = 1) -> None:
        """向整个 Job 发送终止请求；调用后仍需 ``wait()`` 并 ``close()`` 释放句柄。"""
        if (
            isinstance(exit_code, bool)
            or not isinstance(exit_code, int)
            or not 0 <= exit_code < 2**32
        ):
            raise ValueError("退出码必须是无符号 32 位整数。")
        if self._job is not None:
            _check(self._api.TerminateJobObject(self._job, exit_code))

    @property
    def process_cpu_seconds(self) -> float:
        """返回主进程累计用户态与内核态 CPU 秒数。"""
        if self._final_process_cpu is not None:
            return self._final_process_cpu
        created, exited, kernel, user = (_FileTime() for _ in range(4))
        _check(
            self._api.GetProcessTimes(
                self.process_handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            )
        )
        total_ticks = (kernel.high << 32) + kernel.low + (user.high << 32) + user.low
        return total_ticks / 10_000_000

    @property
    def total_cpu_seconds(self) -> float:
        """返回整个 Job（含已退出子进程）累计用户态与内核态 CPU 秒数。"""
        if self._final_cpu is not None:
            return self._final_cpu
        accounting = self._accounting()
        return (accounting.TotalUserTime + accounting.TotalKernelTime) / 10_000_000

    def _accounting(self) -> _Accounting:
        if self._job is None:
            raise RuntimeError("Job 所有者已经关闭。")
        info = _Accounting()
        _check(
            self._api.QueryInformationJobObject(
                self._job, _BASIC_ACCOUNTING, ctypes.byref(info), ctypes.sizeof(info), None
            )
        )
        return info

    def query_limits(self) -> WindowsLimits:
        """回读并校验当前 Job 上已生效的 CPU 与内存限制。"""
        if self._job is None:
            raise RuntimeError("Job 所有者已经关闭。")
        return _read_limits(self._api, self._job)

    def close(self) -> None:
        """在确认进程已退出后幂等释放进程句柄与 Job 句柄。"""
        if self.poll() is None:
            raise RuntimeError("进程仍在运行，须先终止并等待实际退出。")
        if self._process is not None:
            self._final_cpu = self.total_cpu_seconds
            self._final_process_cpu = self.process_cpu_seconds
            _close(self._api, self._process)
            self._process = None
        if self._job is not None:
            _close(self._api, self._job)
            self._job = None


def _validate_launch(
    command: tuple[str, ...],
    cpu_seconds: float | None,
    memory_bytes: int | None,
    handles: tuple[int, ...],
) -> int | None:
    if not isinstance(command, tuple) or not command:
        raise ValueError("command 必须是包含绝对 executable 的非空元组。")
    if any(not isinstance(part, str) or "\0" in part for part in command):
        raise ValueError("command 只接受无空字符的字符串参数。")
    if not Path(command[0]).is_absolute():
        raise ValueError("executable 必须是绝对路径。")
    if (cpu_seconds is None) != (memory_bytes is None):
        raise ValueError("CPU 与内存硬限制须同时声明，或同时仅选择进程树所有权。")
    cpu_ticks: int | None = None
    if cpu_seconds is not None:
        if (
            isinstance(cpu_seconds, bool)
            or not isinstance(cpu_seconds, (int, float))
            or not math.isfinite(cpu_seconds)
            or cpu_seconds <= 0
        ):
            raise ValueError("cpu_seconds 必须是正有限时长。")
        cpu_ticks = math.ceil(cpu_seconds * 10_000_000)
        if cpu_ticks >= 2**63:
            raise ValueError("CPU 额度超出原生时间字段范围。")
    if memory_bytes is not None and (
        isinstance(memory_bytes, bool)
        or not isinstance(memory_bytes, int)
        or not 0 < memory_bytes < 2 ** (ctypes.sizeof(ctypes.c_size_t) * 8)
    ):
        raise ValueError("memory_bytes 必须是原生 SIZE_T 范围内的正整数。")
    if (
        not isinstance(handles, tuple)
        or any(
            isinstance(handle, bool)
            or not isinstance(handle, int)
            or not 0 < handle < 2 ** (ctypes.sizeof(ctypes.c_void_p) * 8)
            for handle in handles
        )
        or len(set(handles)) != len(handles)
    ):
        raise ValueError("inherited_handles 必须包含互不重复的真实句柄。")
    return cpu_ticks
