"""专用快速判断模型（DecisionBackend）的注意与身体表达请求组装。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Literal

from purrcept_core.models import (
    ChoiceOption,
    ChoiceQuestion,
    ContentBlock,
    DecisionBackend,
    DecisionRequest,
    ImageBlock,
    TextBlock,
)

from purrcept_engine.domain.context.delivery import CapacityCheck
from purrcept_engine.domain.context.materials import UnsupportedMaterial, input_blocks
from purrcept_engine.domain.context.presentation import render_attention_context
from purrcept_engine.domain.inputs.models import InputRecord, MediaReference
from purrcept_engine.domain.model_requests.models import validate_supported_contents
from purrcept_engine.domain.model_requests.ports import MaterialCompiler, RetryPolicy, UsageObserver
from purrcept_engine.domain.model_requests.service import prepare_off_loop
from purrcept_engine.domain.subject.prompts import (
    ATTENTION_IDENTITY_PROMPT,
    ATTENTION_RULES_PROMPT,
    EXPRESSION_IDENTITY_PROMPT,
    EXPRESSION_RULES_PROMPT,
)
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, decode_object

type DecisionContentKind = Literal["text", "image"]
type NativeMedia = Callable[[tuple[MediaReference, ...]], Awaitable[tuple[ContentBlock, ...]]]

ATTENTION_QUESTION = ChoiceQuestion(
    "attention",
    ATTENTION_RULES_PROMPT.render(),
    (
        ChoiceOption("observe", "提交到主脑待处理输入，等待后续唤醒，本批不请求立即思考。"),
        ChoiceOption(
            "wake",
            "连同全部待处理刺激整批交给主脑；主脑正在思考时于其下一次请求前并入，不打断当前生成。",
        ),
        ChoiceOption(
            "urgent",
            "有明确紧急依据，请求抢占主脑尚未看到本批的生成；不取消已经开始的行动。",
        ),
    ),
)

_EMOTION_OPTIONS = tuple(
    ChoiceOption(value, label)
    for value, label in (
        ("unchanged", "保持，没有新的情绪依据"),
        ("neutral", "平静、中性"),
        ("warm", "友好、温暖"),
        ("concerned", "担心、关切"),
        ("curious", "好奇、思索"),
        ("excited", "兴奋、欣喜"),
        ("displeased", "不悦、不满"),
    )
)

_FOCUS_OPTIONS = tuple(
    ChoiceOption(value, label)
    for value, label in (
        ("unchanged", "保持，没有切换依据"),
        ("audience", "面向观众"),
        ("chat", "阅读聊天"),
        ("game", "关注游戏"),
        ("work", "处理工作"),
        ("speaker", "倾听发言"),
        ("away", "短暂移开"),
    )
)


@dataclass(frozen=True, slots=True)
class AttentionModel:
    """专用快速判断模型配置（仅支持 DecisionBackend，不再允许生成模型回退）。"""

    backend: DecisionBackend
    model: str
    capacity: CapacityCheck
    retry: RetryPolicy
    compiler: MaterialCompiler = field(kw_only=True)
    profile: str = field(kw_only=True)
    observe_usage: UsageObserver | None = field(default=None, kw_only=True)
    supports_contents: tuple[DecisionContentKind, ...] = field(default=("text",), kw_only=True)
    expression: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        validate_supported_contents(self.supports_contents)
        if any(kind not in ("text", "image") for kind in self.supports_contents):
            raise ValueError("专用注意判断模型仅支持 text 与 image 输入内容。")
        if not isinstance(self.profile, str) or not self.profile.strip():
            raise ValueError("注意模型必须提供非空固定角色卡。")


async def attention_request(
    records: tuple[InputRecord, ...],
    *,
    background: JsonObject,
    media: NativeMedia,
    model: AttentionModel,
) -> DecisionRequest:
    """组装完整的专用判断请求（含注意三选一及可选的 Live2D 情绪/注视问题）并预检容量。"""
    if not records:
        raise ValueError("注意批次不能为空。")
    question = replace(
        ATTENTION_QUESTION,
        instructions=ATTENTION_IDENTITY_PROMPT.render(
            {"profile": model.profile, "rules": ATTENTION_QUESTION.instructions}
        ),
    )
    for record in records:
        if record.context.missing_materials:
            raise UnsupportedMaterial(
                "attention.missing_materials:" + encode(record.context.missing_materials)
            )

    decision_blocks: list[TextBlock | ImageBlock] = [
        TextBlock(render_attention_context(background))
    ]
    for block in await input_blocks(
        records, media=media, supports_contents=model.supports_contents
    ):
        if not isinstance(block, (TextBlock, ImageBlock)):
            raise UnsupportedMaterial("attention.unsupported_native_content")
        decision_blocks.append(block)

    questions: tuple[ChoiceQuestion, ...] = (question,)
    if model.expression:
        expression_rules = EXPRESSION_IDENTITY_PROMPT.render(
            {"profile": model.profile, "rules": EXPRESSION_RULES_PROMPT.render()}
        )
        questions += (
            ChoiceQuestion("emotion", expression_rules, _EMOTION_OPTIONS),
            ChoiceQuestion("focus", expression_rules, _FOCUS_OPTIONS),
        )
    return await measure_decision(DecisionRequest(tuple(decision_blocks), questions), model)


async def measure_decision(request: DecisionRequest, model: AttentionModel) -> DecisionRequest:
    """按实际编译载荷检查注意或回想请求容量，将同一份容量事实交给证据层。"""

    def measure() -> DecisionRequest:
        materials, _ = model.compiler(request, model=model.model)
        payload = decode_object(materials.encode("utf-8"))["payload"]
        if not isinstance(payload, dict):
            raise TypeError("专用判断编译材料缺少 payload 对象。")
        assessment = model.capacity(payload)
        return replace(request, metadata={"engine.capacity": encode(assessment)})

    return await prepare_off_loop(measure)
