"""能力实现绑定、调用上下文与插件返回回执。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, Protocol

from pydantic import BaseModel, ValidationError

from purrcept_engine.domain.execution.catalog import CapabilityDeclaration
from purrcept_engine.domain.inputs.models import MediaReference
from purrcept_engine.errors import EngineError
from purrcept_engine.values import JsonObject, JsonValue


class CapabilityInputError(EngineError):
    """能力调用参数不符合 Pydantic 声明时的可纠正输入错误。"""


@dataclass(frozen=True, slots=True)
class CallContext:
    """宿主注入的单次能力调用身份与绝对单调时钟截止时间。"""

    call_id: str
    action_id: str
    deadline: float
    input_id: str | None = None
    presented_call_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class CallOutcome:
    """插件能力执行完成后返回的业务状态、JSON 结果、错误信息与媒体引用。"""

    state: Literal["confirmed", "failed", "unknown"]
    value: JsonValue
    error_type: str | None = None
    error: str | None = None
    media: tuple[MediaReference, ...] = field(default=(), kw_only=True)


class CapabilityImplementation(Protocol):
    """与 CapabilityDeclaration 一一对应的宿主能力实现。"""

    @property
    def declaration(self) -> CapabilityDeclaration[BaseModel]: ...

    async def invoke(self, arguments: JsonObject, context: CallContext) -> CallOutcome: ...


@dataclass(frozen=True, slots=True)
class FunctionCapability[Parameters: BaseModel]:
    """用 Pydantic 参数模型将能力声明与异步处理函数绑定为 CapabilityImplementation。"""

    declaration: CapabilityDeclaration[Parameters]
    function: Callable[[Parameters, CallContext], Awaitable[CallOutcome]]

    async def invoke(self, arguments: JsonObject, context: CallContext) -> CallOutcome:
        """校验参数后调用插件函数；校验失败抛出 CapabilityInputError。"""
        try:
            parameters = self.declaration.parameters.model_validate(arguments)
        except ValidationError as error:
            issues = error.errors(include_input=False, include_context=False, include_url=False)
            descriptions = [
                f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
                for issue in issues
            ]
            raise CapabilityInputError("能力参数无效：" + "; ".join(descriptions)) from None
        return await self.function(parameters, context)


def bind_implementations(
    implementations: tuple[CapabilityImplementation, ...],
) -> Mapping[str, CapabilityImplementation]:
    """按 capability_id 建立只读实现映射，存在重复绑定时抛出 ValueError。"""
    by_id: dict[str, CapabilityImplementation] = {}
    for implementation in implementations:
        capability_id = implementation.declaration.capability_id
        if capability_id in by_id:
            raise ValueError("同一能力有重复实现绑定。")
        by_id[capability_id] = implementation
    return MappingProxyType(by_id)
