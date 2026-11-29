"""行动执行领域模块导出（延迟加载以保持独立 Worker 进程不提前导入 Core）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from purrcept_engine.domain.execution.catalog import (
        Binding,
        CapabilityDeclaration,
        Catalog,
        ObjectDeclaration,
    )
    from purrcept_engine.domain.execution.models import (
        ActionOutcome,
        ActionRecord,
        ActionState,
        CallOutcome,
        CallRecord,
        CallResultRecord,
        CallState,
        ExecutionBusy,
        ExecutionClosed,
        ExecutionLimitError,
    )
    from purrcept_engine.domain.execution.ports import ActionExecutor, ExecutionJournal
    from purrcept_engine.domain.execution.providers import (
        CallContext,
        CapabilityImplementation,
        CapabilityInputError,
        FunctionCapability,
        bind_implementations,
    )
    from purrcept_engine.domain.execution.settings import ExecutionSettings
    from purrcept_engine.domain.execution.validation import ActionSourceError, validate_source

__all__ = [
    "ActionExecutor",
    "ActionOutcome",
    "ActionRecord",
    "ActionSourceError",
    "ActionState",
    "Binding",
    "CallContext",
    "CallOutcome",
    "CallRecord",
    "CallResultRecord",
    "CallState",
    "CapabilityDeclaration",
    "CapabilityImplementation",
    "CapabilityInputError",
    "Catalog",
    "ExecutionBusy",
    "ExecutionClosed",
    "ExecutionJournal",
    "ExecutionLimitError",
    "ExecutionSettings",
    "FunctionCapability",
    "ObjectDeclaration",
    "bind_implementations",
    "validate_source",
]


def __getattr__(name: str) -> object:
    if name in ("Binding", "CapabilityDeclaration", "Catalog", "ObjectDeclaration"):
        from purrcept_engine.domain.execution import catalog

        value: object = getattr(catalog, name)
    elif name in (
        "ActionOutcome",
        "ActionRecord",
        "ActionState",
        "CallOutcome",
        "CallRecord",
        "CallResultRecord",
        "CallState",
        "ExecutionBusy",
        "ExecutionClosed",
        "ExecutionLimitError",
    ):
        from purrcept_engine.domain.execution import models

        value = getattr(models, name)
    elif name in ("ActionExecutor", "ExecutionJournal"):
        from purrcept_engine.domain.execution import ports

        value = getattr(ports, name)
    elif name in (
        "CallContext",
        "CapabilityImplementation",
        "CapabilityInputError",
        "FunctionCapability",
        "bind_implementations",
    ):
        from purrcept_engine.domain.execution import providers

        value = getattr(providers, name)
    elif name == "ExecutionSettings":
        from purrcept_engine.domain.execution import settings

        value = settings.ExecutionSettings
    elif name in ("ActionSourceError", "validate_source"):
        from purrcept_engine.domain.execution import validation

        value = getattr(validation, name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
