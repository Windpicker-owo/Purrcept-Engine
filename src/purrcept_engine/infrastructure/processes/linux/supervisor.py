"""在独立 Linux 子进程中监督一条宿主命令，避免后代持有输出管道阻塞关机。

只使用标准库。作为 subreaper 接管脱离原进程组的孙进程，直到全部回收
才返回 shell 的退出码。宿主失联或要求停止时逐层终止直接子进程。
"""

import ctypes
import os
import signal
import sys
import time
from pathlib import Path
from types import FrameType

if sys.platform != "linux":
    raise ImportError("Linux 命令监督仅支持 Linux。")

_stopping = False


def _stop(signum: int, frame: FrameType | None) -> None:
    """信号回调只登记意图，避免打断派生和回收之间的所有权交接。"""
    global _stopping
    _stopping = True


def main() -> int:
    """启动一个脚本并等待全部后代，停止时只向自己尚未回收的子进程发信号。"""
    parent = int(sys.argv[1])
    argv = sys.argv[2:]
    signal.signal(signal.SIGTERM, _stop)
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_CHILD_SUBREAPER 仅作用于本监督进程，不接管 Engine 的其他孩子。
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    if not children.is_file():
        raise RuntimeError("命令监督需要可访问的 /proc 子进程列表。")
    if _stopping or os.getppid() != parent:
        return 1

    shell = os.posix_spawn(argv[0], argv, os.environ)
    result = 1
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return result
        if pid == shell:
            code = os.waitstatus_to_exitcode(status)
            result = code if code >= 0 else 128 - code
        if pid:
            continue
        if _stopping or os.getppid() != parent:
            # 尚未 wait 的子进程 PID 不会被复用。父进程退出后，下一轮会看到
            # 新托管的后代，即使它们已经 setsid 或关闭标准流。
            for child in children.read_text().split():
                try:
                    os.kill(int(child), signal.SIGKILL)
                except ProcessLookupError:
                    continue
        time.sleep(0.02)


if __name__ == "__main__":
    raise SystemExit(main())
