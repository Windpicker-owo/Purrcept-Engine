"""数据目录的操作系统级独占文件锁（Windows 使用 msvcrt，POSIX 使用 flock）。"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import BinaryIO

from purrcept_engine.errors import InstanceLocked


class InstanceLock:
    """防止多个宿主进程并发打开同一数据目录的独占锁；进程异常退出时由系统自动释放。"""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._file: BinaryIO | None = None

    def acquire(self) -> None:
        """非阻塞获取目录独占锁，若已被占用则抛出 InstanceLocked。"""
        if self._file is not None:
            raise InstanceLocked("该宿主已经取得数据目录锁。")

        self._directory.mkdir(parents=True, exist_ok=True)
        lock_file = (self._directory / "instance.lock").open("a+b")
        acquired = False
        try:
            # Windows 字节锁要求文件至少有 1 字节可锁区域。
            if lock_file.seek(0, os.SEEK_END) == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)

            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise InstanceLocked("数据目录正在被另一宿主使用。") from error
                raise
            acquired = True
        finally:
            if not acquired:
                lock_file.close()

        self._file = lock_file

    def release(self) -> None:
        """幂等释放操作系统锁并关闭锁文件句柄。"""
        if self._file is None:
            return
        self._file.close()
        self._file = None
