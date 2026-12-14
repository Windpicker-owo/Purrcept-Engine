"""多模态 token 启发式估算、服务端输入用量锚点与完整请求容量核验。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from PIL import Image, UnidentifiedImageError
from purrcept_core.models import DecisionRequest, DecisionResponse, ModelRequest, ModelResponse

from purrcept_engine.domain.model_requests.models import RequestEvidence
from purrcept_engine.domain.model_requests.service import prepare_off_loop
from purrcept_engine.errors import EngineError
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, decode_object

ENGINE_STATE_REMINDER_KEY = "engine.committed_state"

_IMAGE_TILE_SIZE = 512
_IMAGE_BASE_TOKENS = 256
_IMAGE_TILE_TOKENS = 256
_REMOTE_IMAGE_TOKENS = 2048
_AUDIO_TOKENS_PER_SECOND = 32
_VIDEO_TOKENS_PER_SECOND = 290


# ---------------------------------------------------------------------------
# 多模态 token 启发式估算
# ---------------------------------------------------------------------------


def estimate_text_tokens(text: str) -> int:
    """使用与整包容量评估一致的字符启发式估算纯文本 token 数。"""
    ascii_characters = sum(character.isascii() for character in text)
    other_characters = len(text) - ascii_characters
    return math.ceil(ascii_characters / 4) + other_characters


def estimate_tokens(payload: Mapping[str, object]) -> int:
    """使用统一的文本/图片分块/音频时长启发式估算已编译 SDK 请求的输入 token 数。"""
    request = dict(payload)
    media_tokens = 0
    for field in ("messages", "input"):
        if field in request:
            request[field], tokens = _project_messages(request[field])
            media_tokens += tokens

    text = encode(request)
    return estimate_text_tokens(text) + media_tokens


def _project_messages(value: object) -> tuple[object, int]:
    if isinstance(value, str):
        return value, 0
    if not isinstance(value, list):
        raise ValueError("SDK 请求的消息或输入结构无效。")
    messages: list[object] = []
    tokens = 0
    for raw in cast(list[object], value):
        message = dict(_as_object(raw))
        content = message.get("content")
        if isinstance(content, list):
            parts: list[object] = []
            for raw_part in cast(list[object], content):
                part, measured = _project_part(_as_object(raw_part))
                parts.append(part)
                tokens += measured
            message["content"] = parts
        elif content is not None and not isinstance(content, str):
            raise ValueError("SDK 消息内容结构无效。")
        messages.append(message)
    return messages, tokens


def _project_part(part: Mapping[str, object]) -> tuple[dict[str, object], int]:
    projected = dict(part)
    kind = part.get("type")
    if kind in ("text", "input_text") and isinstance(part.get("text"), str):
        return projected, 0
    if kind == "image_url":
        image = dict(_as_object(part.get("image_url")))
        tokens = _image_tokens(image.get("url"))
        image["url"] = ""
        projected["image_url"] = image
        return projected, tokens
    if kind == "input_image":
        tokens = _image_tokens(part.get("image_url"))
        projected["image_url"] = ""
        return projected, tokens
    if kind == "input_audio":
        audio = dict(_as_object(part.get("input_audio")))
        tokens = _audio_tokens(_decode_base64(audio.get("data")))
        projected["input_audio"] = {"data": ""}
        return projected, tokens
    raise ValueError("SDK 内容没有可估算的文字、图片或音频表示。")


def _as_object(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("SDK 消息或媒体结构无效。")
    return cast(Mapping[str, object], value)


def _decode_base64(value: object) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError("内联媒体缺少内容。")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("内联媒体的 base64 编码无效。") from error
    if not data:
        raise ValueError("内联媒体不能为空。")
    return data


def _image_tokens(url: object) -> int:
    if not isinstance(url, str):
        raise ValueError("图片缺少 URL 表示。")
    if url.startswith(("https://", "http://")):
        return _REMOTE_IMAGE_TOKENS
    if url.startswith("data:video/") and ";base64," in url:
        return _video_tokens(_decode_base64(url.split(";base64,", 1)[1]))
    if not url.startswith("data:image/") or ";base64," not in url:
        raise ValueError("图片必须是内联数据或 HTTP(S) 引用。")
    data = _decode_base64(url.split(";base64,", 1)[1])
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            frames = getattr(image, "n_frames", 1)
            image.verify()
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
        Image.DecompressionBombError,
    ) as error:
        raise ValueError("内联图片损坏或无法读取尺寸。") from error
    tiles = math.ceil(width / _IMAGE_TILE_SIZE) * math.ceil(height / _IMAGE_TILE_SIZE)
    return (_IMAGE_BASE_TOKENS + tiles * _IMAGE_TILE_TOKENS) * frames


def _audio_tokens(data: bytes) -> int:
    import av
    from av.error import FFmpegError

    try:
        with av.open(io.BytesIO(data), mode="r", options={"protocol_whitelist": ""}) as container:
            if not container.streams.audio:
                raise ValueError("媒体不包含可解码音频。")
            duration = sum(frame.samples / frame.sample_rate for frame in container.decode(audio=0))
    except (FFmpegError, OSError, ZeroDivisionError) as error:
        raise ValueError("音频无法解码为有效时长。") from error
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("音频时长必须是有限正数。")
    return math.ceil(duration * _AUDIO_TOKENS_PER_SECOND)


def _video_tokens(data: bytes) -> int:
    import av
    from av.error import FFmpegError

    try:
        with av.open(io.BytesIO(data), mode="r", options={"protocol_whitelist": ""}) as container:
            if not container.streams.video:
                raise ValueError("媒体不包含可解码视频。")
            stream = container.streams.video[0]
            duration: float | None = None
            if container.duration is not None and container.duration > 0:
                duration = float(container.duration) / float(av.time_base)
            elif stream.duration is not None and stream.time_base is not None:
                duration = float(stream.duration * stream.time_base)
            else:
                last_pts = 0.0
                frames = 0
                for frame in container.decode(video=0):
                    frames += 1
                    if frame.time > last_pts:
                        last_pts = float(frame.time)
                if frames > 0:
                    fps = float(stream.average_rate) if stream.average_rate else 25.0
                    duration = last_pts + (1.0 / max(fps, 1.0))
    except (FFmpegError, OSError, ValueError, ZeroDivisionError) as error:
        raise ValueError("视频无法解码为有效时长。") from error
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise ValueError("视频时长必须是有限正数。")
    return math.ceil(duration * _VIDEO_TOKENS_PER_SECOND)


# ---------------------------------------------------------------------------
# 服务端输入用量锚点（UsageMeter）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UsageAnchor:
    """最近一次成功请求的真实输入 token 用量及其静态前缀指纹。"""

    request_id: str
    compiler: str
    static_digest: str
    field: str
    prefix: tuple[str, ...]
    input_tokens: int
    history_digest: str | None = None
    tail_tokens: int = 0

    def __post_init__(self) -> None:
        if not self.request_id or not self.compiler or self.field not in ("messages", "input"):
            raise ValueError("用量锚点身份或协议无效。")
        if isinstance(self.input_tokens, bool) or self.input_tokens <= 0:
            raise ValueError("用量锚点必须来自正的实际输入用量。")
        if (
            isinstance(self.tail_tokens, bool)
            or not isinstance(self.tail_tokens, int)
            or self.tail_tokens < 0
        ):
            raise ValueError("动态尾部估算必须为非负整数。")
        digests = (self.static_digest, *self.prefix)
        if self.history_digest is not None:
            digests = (*digests, self.history_digest)
        if any(
            len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)
            for digest in digests
        ):
            raise ValueError("用量锚点摘要损坏。")


class UsageStore(Protocol):
    """用量锚点持久化端口，由 Store 实现。"""

    async def get_usage_anchor(self, binding: str) -> UsageAnchor | None: ...

    async def put_usage_anchor(self, binding: str, anchor: UsageAnchor) -> None: ...


@dataclass(frozen=True, slots=True)
class UsageEstimate:
    """结合已知输入锚点与增量估算得到的容量规划结果。"""

    input_tokens: int
    observed_tokens: int = 0
    new_tokens: int = 0
    request_id: str | None = None


def _digest(value: object) -> str:
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def history_fingerprint(checkpoint_json: str | None) -> str | None:
    """计算已提交检查点 JSON 的 SHA-256 指纹，供历史摘要触发匹配使用。"""
    return (
        hashlib.sha256(checkpoint_json.encode("utf-8")).hexdigest()
        if checkpoint_json is not None
        else None
    )


def _layout(payload: JsonObject) -> tuple[str, str, tuple[str, ...]]:
    field = "messages" if "messages" in payload else "input"
    raw = payload.get(field)
    messages = raw if isinstance(raw, list) else [raw]
    prefix: list[str] = []
    for message in messages:
        if isinstance(message, dict):
            cleaned = {key: value for key, value in message.items() if key != "cache_control"}
            content = cleaned.get("content")
            if isinstance(content, list):
                cleaned["content"] = [
                    {key: value for key, value in part.items() if key != "cache_control"}
                    if isinstance(part, dict)
                    else part
                    for part in content
                ]
            prefix.append(_digest(cleaned))
        else:
            prefix.append(_digest(message))
    static = {
        key: value
        for key, value in payload.items()
        if key not in (field, "max_tokens", "max_completion_tokens", "stream", "stream_options")
    }
    tools = static.get("tools")
    if isinstance(tools, list):
        static["tools"] = [
            {key: value for key, value in tool.items() if key != "cache_control"}
            if isinstance(tool, dict)
            else tool
            for tool in tools
        ]
    return field, _digest(static), tuple(prefix)


class UsageMeter:
    """按用途和模型端点隔离的输入用量锚点管理器。"""

    def __init__(
        self, store: UsageStore, binding: str, compiler: str, anchor: UsageAnchor | None
    ) -> None:
        self.store, self.binding, self.compiler = store, binding, compiler
        self.anchor = anchor if anchor is None or anchor.compiler == compiler else None

    def estimate(self, payload: JsonObject) -> UsageEstimate:
        """前缀匹配时沿用真实输入用量并累加净增量，否则重新全量启发式估算。"""
        anchor = self.anchor
        field, static, prefix = _layout(payload)
        if (
            anchor is not None
            and anchor.prefix
            and field == anchor.field
            and static == anchor.static_digest
            and prefix[: len(anchor.prefix)] == anchor.prefix
        ):
            raw = payload[field]
            if isinstance(raw, list):
                added = raw[len(anchor.prefix) :]
                new_tokens = (estimate_tokens({field: added}) if added else 0) - anchor.tail_tokens
                return UsageEstimate(
                    max(1, anchor.input_tokens + new_tokens),
                    anchor.input_tokens,
                    new_tokens,
                    anchor.request_id,
                )
            return UsageEstimate(anchor.input_tokens, anchor.input_tokens, 0, anchor.request_id)
        estimated = estimate_tokens(payload)
        return UsageEstimate(estimated, new_tokens=estimated)

    def history_input_tokens(self, payload: JsonObject, checkpoint_json: str | None) -> int | None:
        """查询同一静态布局与历史检查点的最近真实输入 token 数。"""
        anchor = self.anchor
        if anchor is None or anchor.history_digest is None:
            return None
        field, static, _ = _layout(payload)
        if (
            field != anchor.field
            or static != anchor.static_digest
            or history_fingerprint(checkpoint_json) != anchor.history_digest
        ):
            return None
        return anchor.input_tokens

    async def observe(
        self,
        evidence: RequestEvidence,
        request: ModelRequest | DecisionRequest,
        response: ModelResponse | DecisionResponse,
    ) -> None:
        """在请求成功落盘后保存新的服务端输入 token 锚点。"""
        if response.usage is None or response.usage.input_tokens == 0:
            return

        def freeze() -> UsageAnchor:
            if evidence.materials_json is None:
                raise ValueError("用量观察只能使用当前成功请求的完整材料。")
            payload = decode_object(evidence.materials_json.encode("utf-8"))["payload"]
            if not isinstance(payload, dict):
                raise TypeError("用量锚点缺少完整 SDK payload。")
            field, static, prefix = _layout(payload)
            has_tail = isinstance(request, ModelRequest) and any(
                reminder.key == ENGINE_STATE_REMINDER_KEY for reminder in request.reminders
            )
            stable = prefix[:-1] if has_tail else prefix
            raw_messages = payload[field]
            if has_tail and not isinstance(raw_messages, list):
                raise TypeError("动态尾部只能出现在 SDK 消息列表中。")
            tail_tokens = (
                estimate_tokens({field: raw_messages[-1:]})
                if has_tail and isinstance(raw_messages, list)
                else 0
            )
            assert response.usage is not None
            history_digest = request.metadata.get("engine.history_digest")
            return UsageAnchor(
                evidence.request_id,
                evidence.compiler,
                static,
                field,
                stable,
                response.usage.input_tokens,
                history_digest if isinstance(history_digest, str) else None,
                tail_tokens,
            )

        anchor = await prepare_off_loop(freeze)
        await self.store.put_usage_anchor(self.binding, anchor)
        self.anchor = anchor


# ---------------------------------------------------------------------------
# 请求容量声明与预算校验
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GenerationCapacity:
    """生成模型的上下文窗口、最大输出与可选独立输入上限声明。"""

    context_window: int
    max_output_tokens: int
    input_limit: int | None = None


@dataclass(frozen=True, slots=True)
class DecisionCapacity:
    """专用判断模型的输入容量上限声明。"""

    input_limit: int


CapacityDeclaration = GenerationCapacity | DecisionCapacity


@dataclass(frozen=True, slots=True)
class CapacityEstimate:
    """完整请求的输入估算值、计量方法及可选的服务端锚点详情。"""

    input_units: int
    method: str
    scope: str
    unit: str
    usage_request_id: str | None = None
    observed_input_tokens: int | None = None
    new_input_units: int | None = None

    @property
    def policy(self) -> str:
        if self.method in ("multimodal-heuristic-v1", "provider-usage-plus-delta-v1"):
            return "builtin-multimodal-v1"
        return self.method


@dataclass(frozen=True, slots=True)
class CapacityAssessment:
    """完整请求的容量评估结论，包含预算分母、摘要触发标记与材料 SHA-256。"""

    estimate: CapacityEstimate
    input_budget: int
    maintenance_due: bool
    target_met: bool
    payload_sha256: str

    @property
    def ratio(self) -> float:
        return self.estimate.input_units / self.input_budget

    @property
    def within_budget(self) -> bool:
        return self.estimate.input_units <= self.input_budget


class CapacityError(EngineError):
    """请求材料无法估算、输出参数越界或超出输入预算错误。"""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        assessment: CapacityAssessment | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.assessment = assessment


def assess_capacity(
    payload: Mapping[str, object],
    declaration: CapacityDeclaration,
    *,
    reserve_fraction: float = 0.1,
    trigger: float = 0.8,
    target: float = 0.5,
    usage: UsageMeter | None = None,
) -> CapacityAssessment:
    """评估完整 SDK 请求的输入容量与摘要维护阈值（允许返回超额结论）。"""
    if not 0 <= reserve_fraction < 1 or not 0 < target < trigger < 1:
        raise ValueError("容量余量及摘要阈值关系无效。")
    _positive(
        declaration.input_limit
        if isinstance(declaration, DecisionCapacity)
        else declaration.context_window
    )
    if isinstance(declaration, GenerationCapacity):
        _positive(declaration.max_output_tokens)
        actual_output = payload.get("max_tokens")
        if (
            isinstance(actual_output, bool)
            or not isinstance(actual_output, int)
            or not 0 < actual_output <= declaration.max_output_tokens
        ):
            raise CapacityError("实际生成请求没有符合声明的显式输出上限。", code="output_limit")
        completion_output = payload.get("max_completion_tokens")
        if completion_output is not None and (
            isinstance(completion_output, bool)
            or not isinstance(completion_output, int)
            or not 0 < completion_output <= declaration.max_output_tokens
        ):
            raise CapacityError("请求级输出参数超过模型声明。", code="output_limit")
        output_reserve = max(actual_output, completion_output or actual_output)
        available = declaration.context_window - output_reserve
        if available <= 0:
            raise ValueError("共享窗口必须为输入留下正额度。")
        budget = math.floor(available * (1 - reserve_fraction))
        if declaration.input_limit is not None:
            _positive(declaration.input_limit)
            budget = min(budget, declaration.input_limit)
    else:
        budget = math.floor(declaration.input_limit * (1 - reserve_fraction))
    if budget <= 0:
        raise ValueError("预留后的输入额度必须为正。")

    try:
        encoded = encode(payload).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeEncodeError) as error:
        raise CapacityError(
            "实际 SDK 请求不能表示为完整有限 JSON。", code="invalid_payload"
        ) from error
    try:
        measured = usage.estimate(decode_object(encoded)) if usage is not None else None
        input_tokens = measured.input_tokens if measured is not None else estimate_tokens(payload)
    except ValueError as error:
        raise CapacityError(str(error), code="invalid_material") from error
    anchored = measured is not None and measured.request_id is not None
    estimate = CapacityEstimate(
        input_tokens,
        "provider-usage-plus-delta-v1" if anchored else "multimodal-heuristic-v1",
        "complete_sdk_request",
        "token_estimate",
        usage_request_id=measured.request_id if measured is not None else None,
        observed_input_tokens=measured.observed_tokens
        if measured is not None and anchored
        else None,
        new_input_units=measured.new_tokens if measured is not None and anchored else None,
    )
    ratio = estimate.input_units / budget
    return CapacityAssessment(
        estimate, budget, ratio >= trigger, ratio <= target, hashlib.sha256(encoded).hexdigest()
    )


def check_capacity(
    payload: Mapping[str, object],
    declaration: CapacityDeclaration,
    *,
    reserve_fraction: float = 0.1,
    trigger: float = 0.8,
    target: float = 0.5,
    usage: UsageMeter | None = None,
) -> CapacityAssessment:
    """派发前硬性校验请求容量，超出输入预算时抛出 CapacityError(code='over_capacity')。"""
    result = assess_capacity(
        payload,
        declaration,
        reserve_fraction=reserve_fraction,
        trigger=trigger,
        target=target,
        usage=usage,
    )
    if not result.within_budget:
        raise CapacityError("完整请求超过可用输入额度。", code="over_capacity", assessment=result)
    return result


def _positive(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("模型容量声明必须是正整数。")
