"""专用注意判断附带的短期情绪与注视语境模型及身体接收端口。"""

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

type Emotion = Literal[
    "unchanged", "neutral", "warm", "concerned", "curious", "excited", "displeased"
]
type Focus = Literal["unchanged", "audience", "chat", "game", "work", "speaker", "away"]


class ExpressionAssessment(BaseModel):
    """单次专用判断附带的情绪倾向与注视对象及其置信度（拒答时记为 unchanged / 0.0）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)
    emotion: Emotion
    emotion_confidence: float = Field(ge=0, le=1)
    focus: Focus
    focus_confidence: float = Field(ge=0, le=1)


class ExpressionSink(Protocol):
    """由 Live2D 等身体插件提供的同步情绪/注视观察接收回调。"""

    def __call__(
        self, assessment: ExpressionAssessment, *, deadline: float, urgent: bool
    ) -> None: ...
