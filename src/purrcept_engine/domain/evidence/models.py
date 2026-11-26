"""原文快照、精确片段与唤醒计划的不可变领域模型。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Annotated, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from purrcept_engine.domain.execution.record_validation import validate_json
from purrcept_engine.domain.inputs.models import MediaReference

Text = Annotated[str, Field(min_length=1, pattern=r"\S", strict=True)]
Version = Annotated[int, Field(ge=1, strict=True)]
Finite = Annotated[float, Field(allow_inf_nan=False, strict=True)]
RangeUnit = Literal["characters", "items"]


class EvidenceInputError(ValueError):
    """证据读取参数、范围或来源引用不符合契约时的可纠正错误。"""


class EvidenceConflict(EvidenceInputError):
    """目标证据快照或版本状态已发生变化，需要重读最新事实。"""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    @model_validator(mode="before")
    @classmethod
    def frozen_mapping(cls, value: object) -> object:
        if isinstance(value, Mapping):
            return dict(cast(Mapping[object, object], value))
        return value


class EvidenceSnapshot(_Record):
    """一份不可变的原文快照，保存正文、来源元数据、可选分页条目与关联媒体引用。"""

    evidence_id: Text
    version: Version
    kind: Text
    text: str
    source_json: str
    occurred_at: Finite
    summary: str = ""
    overview: str = ""
    media: tuple[MediaReference, ...] = Field(default=(), strict=False)
    items_json: str | None = None
    valid: bool = True

    @field_validator("source_json")
    @classmethod
    def source_is_json(cls, value: str) -> str:
        validate_json(value, arguments=True)
        return value

    @field_validator("items_json")
    @classmethod
    def items_are_json(cls, value: str | None) -> str | None:
        if value is not None:
            validate_json(value)
            decoded: object = json.loads(value)
            if not isinstance(decoded, list):
                raise ValueError("结构化材料必须是 JSON 数组。")
        return value


class EvidenceSlice(_Record):
    """宿主签发的不可变原文范围凭据，使用半开区间 [start, end) 定位字符或条目。"""

    slice_ref: Text
    evidence_id: Text
    version: Version
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(ge=0)]
    unit: RangeUnit = "characters"
    media_ids: tuple[Text, ...] = Field(default=(), strict=False)

    @model_validator(mode="after")
    def ordered_range(self) -> Self:
        if self.end < self.start:
            raise ValueError("来源片段范围倒置。")
        return self


class EvidencePage(_Record):
    """单次证据分页读取结果，包含快照、片段凭据、当页正文与续读游标。"""

    snapshot: EvidenceSnapshot
    slice: EvidenceSlice | None
    text: str
    level: Literal["summary", "overview", "evidence"]
    next_cursor: str | None = None


class EvidenceReference(_Record):
    """证据快照的精确版本引用。"""

    kind: Literal["evidence"]
    id: Text
    version: Version


class EvidenceCandidate(_Record):
    """检索返回的一条证据候选记录及其各路排序名次。"""

    reference: EvidenceReference
    record: EvidenceSnapshot
    ranks: tuple[tuple[str, int], ...] = Field(default=(), strict=False)


class WakeupPlan(_Record):
    """前台登记的定时唤醒计划，到期后作为待办刺激交付主脑决策。"""

    id: Text
    due: Finite
    reason: Text
    evidence: Text
    state: Literal["pending", "completed"] = "pending"
    outcome: str | None = None
    result_evidence: str | None = None
