"""复用 LiteLLM Decisions 编译器，通过宿主独占 HTTPX 客户端完成单次判断请求。

Note:
    LiteLLM 1.109.1 的公开 ``adecisions`` 不接受请求级 HTTP 客户端且默认 handler 会隐式重发；
    本模块固定调用其内部编译、请求体转换、响应格式化与错误映射接缝，仅替换网络发送端。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib import import_module
from typing import Protocol, cast

import httpx
from purrcept_core.models import ModelRequestError


class _PreparedDecision(Protocol):
    model: object
    custom_llm_provider: object
    logging_obj: object
    provider_config: object
    ir_request: object
    api_base: object
    api_key: object
    headers: object
    timeout: object
    litellm_params: object


class _DecisionHandler(Protocol):
    async def adecisions(self, **kwargs: object) -> object: ...


class DecisionHttp:
    """为 LiteLLM ``adecisions`` 提供的单次 POST 适配器，借用宿主 HTTPX 连接池且不自动重试。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def post(
        self,
        url: str,
        *,
        content: bytes | str | None,
        json: object,
        headers: Mapping[str, str],
        timeout: httpx.Timeout | float | None,  # noqa: ASYNC109
        logging_obj: object,
    ) -> httpx.Response:
        """发送单次判断 HTTP POST 请求，状态码错误交回 LiteLLM 错误映射处理。"""
        del logging_obj
        response = await self.client.post(
            url, content=content, json=json, headers=headers, timeout=timeout
        )
        response.raise_for_status()
        return response


def _load_hook(module_name: str, attr: str) -> object:
    try:
        module = import_module(module_name)
    except ImportError as error:
        raise ModelRequestError(
            f"无法导入 LiteLLM 判断传输模块 '{module_name}'，请检查 litellm 版本兼容性：{error}",
            provider="litellm",
        ) from error
    if attr not in module.__dict__:
        raise ModelRequestError(
            f"LiteLLM 判断模块 '{module_name}' 缺少内部接口 '{attr}'，"
            "当前 litellm 版本可能已变更。",
            provider="litellm",
        )
    return module.__dict__[attr]


async def send_decision(http: DecisionHttp, payload: Mapping[str, object]) -> object:
    """编译并通过实例 ``DecisionHttp`` 发送一次判断请求，保留 LiteLLM 协议解析与错误映射。"""
    prepare = cast(
        Callable[..., _PreparedDecision],
        _load_hook("litellm.decisions.main", "_prepare_decisions_call"),
    )
    handler = cast(_DecisionHandler, _load_hook("litellm.decisions.call", "_HANDLER"))
    format_response = cast(
        Callable[..., object], _load_hook("litellm.decisions.call", "_format_response")
    )
    map_error = cast(
        Callable[..., Exception], _load_hook("litellm.decisions.call", "_map_upstream_exception")
    )
    request_body = cast(
        Callable[[_PreparedDecision], object], _load_hook("litellm.decisions.call", "_request_body")
    )

    options = dict(payload)
    parameters = {
        name: options.pop(name, None)
        for name in (
            "model",
            "questions",
            "safety_identifier",
            "audio",
            "videos",
            "api_key",
            "api_base",
            "timeout",
            "custom_llm_provider",
            "extra_headers",
        )
    }
    parameters["decision_input"] = options.pop("input", None)
    call = prepare(**parameters, kwargs=options)
    body = request_body(call)

    try:
        response = await handler.adecisions(
            model=call.model,
            custom_llm_provider=call.custom_llm_provider,
            logging_obj=call.logging_obj,
            provider_config=call.provider_config,
            request=call.ir_request,
            body=body,
            logged_body=body,
            api_base=call.api_base,
            api_key=call.api_key,
            headers=call.headers,
            timeout=call.timeout,
            litellm_params=call.litellm_params,
            client=http,
        )
    except Exception as error:
        raise map_error(error, call) from error
    return format_response(response, call)
