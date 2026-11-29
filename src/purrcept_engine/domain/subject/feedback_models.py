"""前台可靠反馈桥接（迟到回执、活动反馈与到期唤醒计划）的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass

import purrcept_engine.domain.activities.models as activities_models
import purrcept_engine.domain.evidence.models as evidence_models
import purrcept_engine.domain.execution.models as execution_models


@dataclass(frozen=True, slots=True)
class FeedbackWork:
    """一次桥接扫描发现的待交付前台事件快照。"""

    calls: tuple[execution_models.CallRecord, ...]
    activity: tuple[activities_models.ActivityFeedback, ...]
    plans: tuple[evidence_models.WakeupPlan, ...]
    deliveries: bool

    @property
    def available(self) -> bool:
        return bool(self.calls or self.activity or self.plans or self.deliveries)


@dataclass(frozen=True, slots=True)
class FeedbackBridge:
    """一次可靠反馈桥接事务的提交结果。"""

    foreground_ids: tuple[str, ...] = ()
    changed: bool = False
    blocked: bool = False
