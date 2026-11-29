"""音频阶段事实模型、工厂函数、错误类型与存储端口。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

from purrcept_engine.errors import EngineError
from purrcept_engine.values import JsonObject, decode_object, encode_json

FACTS = frozenset(
    {
        "accepted",
        "synthesis_started",
        "synthesized",
        "playback_started",
        "finished",
        "control_accepted",
        "control_result",
        "control_confirmed",
        "late_confirmed",
    }
)

MAX_FACT_BYTES = 65536


class AudioError(EngineError):
    """音频合成、解码或播放设备边界错误。"""


@dataclass(frozen=True, slots=True)
class AudioFact:
    """不可变的音频阶段事实记录，载荷为已编码的严格 JSON。"""

    plugin_id: str
    identity: str
    fact: str
    occurred_at: float
    payload_json: str

    def __post_init__(self) -> None:
        if (
            not self.plugin_id.strip()
            or not self.identity.strip()
            or len(self.plugin_id) > 256
            or len(self.identity) > 256
        ):
            raise ValueError("音频事实必须有有限非空插件与发生身份。")
        if self.fact not in FACTS:
            raise ValueError("音频事实阶段未登记。")
        if (
            isinstance(self.occurred_at, bool)
            or not math.isfinite(self.occurred_at)
            or self.occurred_at < 0
        ):
            raise ValueError("音频事实时间必须是非负有限数值。")
        encoded = self.payload_json.encode()
        if len(encoded) > MAX_FACT_BYTES:
            raise ValueError("音频事实超过64 KiB。")
        decode_object(encoded)

    def payload(self) -> JsonObject:
        """解码并返回该条阶段事实的业务 JSON 对象。"""
        return decode_object(self.payload_json.encode())


def make_fact(
    plugin_id: str, identity: str, fact: str, occurred_at: float, payload: JsonObject
) -> AudioFact:
    """将业务 JSON 载荷编码并构造一条不可变的 AudioFact。"""
    return AudioFact(plugin_id, identity, fact, occurred_at, encode_json(payload).decode())


class AudioPort(Protocol):
    """宿主向音频插件提供的阶段事实持久化与查询端口。"""

    async def append(self, fact: AudioFact) -> None:
        """追加提交一条音频阶段事实，已有相同身份与阶段的冲突事实须报错。"""
        ...

    async def facts(self, plugin_id: str, identity: str) -> tuple[AudioFact, ...]:
        """按写入顺序读取指定播放身份的全部阶段事实。"""
        ...


__all__ = ["FACTS", "MAX_FACT_BYTES", "AudioError", "AudioFact", "AudioPort", "make_fact"]
