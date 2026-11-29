"""使用 purrcept_litellm 编译器生成脱敏后的模型请求材料与编译器版本标识。"""

from __future__ import annotations

from purrcept_core.models import (
    DecisionRequest,
    JsonValue,
    ModelRequest,
    ModelRequestError,
)
from purrcept_litellm.compilation import compile_decision, compile_request, compiler_identity
from purrcept_litellm.config import LiteLLMConfig
from purrcept_litellm.decision import LiteLLMDecisionConfig

from purrcept_engine.serialization import encode

_TRANSPORT_FIELDS = frozenset(
    {
        "api_key",
        "api_base",
        "api_version",
        "timeout",
        "client",
        "http_client",
        "headers",
        "extra_headers",
        "authorization",
        "organization",
        "project",
        "success_callback",
        "failure_callback",
        "callbacks",
        "callback",
        "metadata",
        "access_token",
        "refresh_token",
        "password",
        "credentials",
    }
)


def generation_default_options(reasoning_effort: str | None) -> dict[str, JsonValue]:
    """返回生成模型的默认传输选项（关闭 SDK 自动重试，按需附加 reasoning_effort）。"""
    options: dict[str, JsonValue] = {"num_retries": 0, "max_retries": 0, "drop_params": False}
    if reasoning_effort is not None:
        options["reasoning_effort"] = reasoning_effort
    return options


def compile_materials(
    request: ModelRequest | DecisionRequest, *, model: str, reasoning_effort: str | None = None
) -> tuple[str, str]:
    """将生成或判断请求编译为可落盘的公开 JSON 载荷与编译器标识，排除传输敏感字段。"""
    if isinstance(request, ModelRequest):
        config = LiteLLMConfig(default_options=generation_default_options(reasoning_effort))
        payload = compile_request(request, model=model, config=config)
    else:
        config = LiteLLMDecisionConfig(default_options={"num_retries": 0, "max_retries": 0})
        payload = compile_decision(request, model=model, config=config)

    for field in ("num_retries", "max_retries"):
        if payload.get(field, 0) != 0:
            raise ModelRequestError("SDK 自动重试必须显式关闭", provider="engine", model=model)
    public = {key: value for key, value in payload.items() if key not in _TRANSPORT_FIELDS}
    excluded = sorted(key for key in payload if key in _TRANSPORT_FIELDS)
    identity = compiler_identity("generation" if isinstance(request, ModelRequest) else "decision")
    return encode({"payload": public, "excluded_transport_fields": excluded}), identity
