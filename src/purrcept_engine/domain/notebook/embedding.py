"""定义 Notebook 的语义向量计算与候选重排接口。"""

from __future__ import annotations

import math
from typing import Protocol

from purrcept_engine.domain.evidence.models import EvidenceCandidate, EvidenceReference


class EmbeddingProtocolError(ValueError):
    """向量服务返回不完整或非法响应时抛出。"""


class EmbeddingProvider(Protocol):
    """为 Notebook 提供语义向量计算的异步接口。"""

    @property
    def model_id(self) -> str:
        """返回向量空间版本标识。"""
        ...

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """按输入顺序计算批量文本的向量表示。"""
        ...


def validate_vectors(
    vectors: tuple[tuple[float, ...], ...], expected: int
) -> tuple[tuple[float, ...], ...]:
    """校验向量批次的数量、维度一致性和有限非零约束。"""
    if len(vectors) != expected:
        raise ValueError("Embedding 返回数量与请求不一致。")
    dimension: int | None = None
    for vector in vectors:
        if not vector or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in vector
        ):
            raise ValueError("Embedding 向量必须非空且只含有限数值。")
        if dimension is None:
            dimension = len(vector)
        elif len(vector) != dimension:
            raise ValueError("Embedding 同一响应的向量维度不一致。")
        norm = math.hypot(*vector)
        if norm == 0 or not math.isfinite(norm):
            raise ValueError("Embedding 向量必须具有有限非零方向。")
    return vectors


class Reranker(Protocol):
    """对检索候选列表按相关性重排的可选接口。"""

    async def rank(
        self, query: str, candidates: tuple[EvidenceCandidate, ...]
    ) -> tuple[EvidenceReference, ...]:
        """返回按相关性排序的候选引用序列。"""
        ...
