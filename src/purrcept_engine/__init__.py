"""Purrcept Engine 的嵌入入口与输入值类型。

EngineHost 拥有显式生命周期；接管输入不等于已经产生对外输出。插件声明
和执行器扩展在其职责模块公开，内部数据库连接不向宿主调用者开放。
"""

from __future__ import annotations

import os

# 在导入任何可能触及 LiteLLM 的子模块前启用本地价格表，避免干净环境启动时拉取 GitHub 卡顿。
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from purrcept_engine.app.config import EngineConfig, load_config
from purrcept_engine.app.host import EngineHost, HostSnapshot
from purrcept_engine.domain.execution.models import ActionRecord, CallRecord
from purrcept_engine.domain.inputs.models import (
    Admission,
    InputContext,
    InputRecord,
    InputSource,
    InputSubmission,
    MediaAsset,
)
from purrcept_engine.errors import (
    ConfigError,
    EngineError,
    HostStateError,
    InstanceLocked,
    StorageError,
)

__all__ = [
    "ActionRecord",
    "Admission",
    "CallRecord",
    "ConfigError",
    "EngineConfig",
    "EngineError",
    "EngineHost",
    "HostSnapshot",
    "HostStateError",
    "InputContext",
    "InputRecord",
    "InputSource",
    "InputSubmission",
    "InstanceLocked",
    "MediaAsset",
    "StorageError",
    "load_config",
]
