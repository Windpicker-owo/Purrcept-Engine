"""执行器与 Worker 沙箱的资源配额配置模型。"""

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

PositiveInt = Annotated[int, Field(gt=0)]
PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class ExecutionSettings(BaseModel):
    """控制行动超时、Worker CPU/内存、IPC 帧上限及输入积压配额的配置。"""

    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    action_seconds: PositiveSeconds = 300.0
    worker_cpu_seconds: PositiveSeconds = 15.0
    worker_memory_bytes: PositiveInt = 512 * 1024 * 1024
    max_calls: PositiveInt = 64
    source_bytes: PositiveInt = 256 * 1024
    output_bytes: PositiveInt = 256 * 1024
    result_bytes: PositiveInt = 1024 * 1024
    call_arguments_bytes: PositiveInt = 1024 * 1024
    call_result_bytes: PositiveInt = 1024 * 1024
    frame_bytes: PositiveInt = 2 * 1024 * 1024
    max_workers: PositiveInt = 4
    max_provider_calls: PositiveInt = 16
    max_pending_inputs: PositiveInt = 1024
    pending_input_bytes: PositiveInt = 256 * 1024 * 1024

    @model_validator(mode="after")
    def _frame_carries_payload(self) -> Self:
        """校验协议帧上限大于单条最大 JSON 负载，为信封预留空间。"""
        largest_payload = max(
            self.source_bytes,
            self.result_bytes,
            self.call_arguments_bytes,
            self.call_result_bytes,
        )
        if self.frame_bytes <= largest_payload:
            raise ValueError("协议帧必须大于最大单条 JSON 负载并为信封留出空间")
        return self
