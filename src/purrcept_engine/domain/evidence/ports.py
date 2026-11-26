"""共享证据快照、游标分页与唤醒计划的存储端口协议。"""

from __future__ import annotations

from typing import Protocol

from purrcept_engine.domain.evidence.models import (
    EvidencePage,
    EvidenceSlice,
    EvidenceSnapshot,
    WakeupPlan,
)


class EvidenceStore(Protocol):
    """由 Store 实现的证据快照读写与唤醒计划持久化接口。"""

    async def put_evidence(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
        """保存不可变原文快照，重复写入相同内容时幂等返回。"""
        ...

    async def get_evidence(
        self, evidence_id: str, *, version: int | None = None, include_inactive: bool = False
    ) -> EvidenceSnapshot | None:
        """按身份与可选版本号查询原文快照。"""
        ...

    async def get_slice(self, slice_ref: str) -> EvidenceSlice | None:
        """按不可变片段引用读取对应的精确原文范围。"""
        ...

    async def read_evidence(
        self,
        evidence_id: str,
        *,
        level: str = "evidence",
        cursor: str | None = None,
        max_chars: int = 8000,
        version: int | None = None,
    ) -> EvidencePage:
        """读取或续读指定快照的一页内容，并返回下一页游标。"""
        ...

    async def revoke_evidence(self, evidence_id: str, version: int) -> None:
        """撤销指定快照版本的有效引用资格，同时保留历史记录。"""
        ...

    async def read_evidence_cursor(self, cursor: str, *, max_chars: int = 8000) -> EvidencePage:
        """通过宿主签发的不透明游标续读同一快照版本的下一页内容。"""
        ...

    async def plan_wakeup(self, plan: WakeupPlan) -> WakeupPlan:
        """保存一条带触发时刻与依据的定时唤醒计划。"""
        ...

    async def resolve_plan(self, identity: str, outcome: str, evidence: str) -> WakeupPlan:
        """使用明确结论与证据标记唤醒计划已完成。"""
        ...

    async def pending_plans(
        self, *, due_before: float | None = None, limit: int = 32
    ) -> tuple[WakeupPlan, ...]:
        """按到期时间筛选尚未完成的唤醒计划。"""
        ...
