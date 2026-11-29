"""跨宿主边界的稳定错误类型。"""


class EngineError(RuntimeError):
    """调用方需要显式区分的 Engine 业务或资源边界错误。"""


class ConfigError(ValueError):
    """配置解析或校验错误，包含字段位置与人类可读原因（敏感凭据须先掩码）。"""


class StorageError(EngineError):
    """本地存储操作拒绝或故障，通过 code 区分容量、冲突、格式与资源状态。"""

    def __init__(self, message: str, *, code: str = "storage_failure") -> None:
        super().__init__(message)
        self.code = code


class SessionVersionChanged(StorageError):
    """空闲会话在读取与轮次提交之间发生了版本更新，调用方应重新准备本次请求。"""

    def __init__(self) -> None:
        super().__init__("会话历史已更新，需要重新准备。", code="session_version_changed")


class HostStateError(EngineError):
    """当前宿主生命周期状态不允许执行该操作。"""


class InstanceLocked(EngineError):
    """同一数据目录已被其他 Engine 实例锁定占用。"""
