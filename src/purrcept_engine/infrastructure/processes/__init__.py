"""按宿主选择进程监督实现，行动与命令共用退出、终止和回收语义。

子端仅接收显式传入的 IPC 端点。Windows 传原生句柄，Linux 由 pass_fds
在子进程中设置继承，避免宿主的其他并发启动意外持有管道。
"""

import sys

if sys.platform == "win32":
    import msvcrt
    import os

    from .windows import WindowsProcess as ManagedProcess

    def child_handle(fd: int) -> int:
        """仅对即将交给 Job 子进程的一端开放继承。"""
        os.set_inheritable(fd, True)
        return msvcrt.get_osfhandle(fd)

elif sys.platform == "linux":
    from .linux import LinuxProcess as ManagedProcess

    def child_handle(fd: int) -> int:
        """POSIX 文件描述符直接进入子进程的显式继承列表。"""
        return fd

else:
    raise RuntimeError("Engine 仅支持 Windows 和 Linux。")

__all__ = ["ManagedProcess", "child_handle"]
