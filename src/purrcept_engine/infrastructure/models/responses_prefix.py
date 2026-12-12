"""为明确启用的生成模型把固定指令放进 Responses 输入前缀。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from importlib import import_module
from typing import Any, cast

from purrcept_core.models import ModelError, ModelRequestError

from purrcept_engine.values import JsonValue


def responses_audio_part(part: JsonValue, model: str) -> JsonValue:
    """把 LiteLLM 留下的 Chat 音频块改为 Responses 的内联音频地址。"""
    if not isinstance(part, dict) or part.get("type") != "input_audio" or "input_audio" not in part:
        return part
    audio = part["input_audio"]
    if isinstance(audio, dict):
        data = audio.get("data")
        fmt = audio.get("format")
        mime = {"wav": "audio/wav", "mp3": "audio/mpeg"}.get(fmt) if isinstance(fmt, str) else None
        if mime and isinstance(data, str) and data:
            return {"type": "input_audio", "audio_url": f"data:{mime};base64,{data}"}
    raise ModelRequestError(
        "Responses 音频缺少数据或格式不是 wav/mp3", provider="engine", model=model
    )


async def complete_with_prefix(client: object, **options: object) -> AsyncIterator[object]:
    """跳过 acompletion 对 developer 的二次提升，沿用 LiteLLM 的工具和流转换。"""
    model = cast(str, options.pop("model"))
    messages = cast(list[dict[str, object]], options.pop("messages"))
    if not model.startswith("openai/") or options.get("stream") is not True:
        raise ModelRequestError(
            "前缀模式要求 openai/ 流式 Responses 请求", provider="engine", model=model
        )
    # 连接参数直接传给 aresponses，不交给内容转换器。禁止静默丢弃未适配的选项。
    transport = {
        k: options.pop(k)
        for k in (
            "api_key",
            "api_base",
            "api_version",
            "timeout",
            "max_retries",
            "num_retries",
            "drop_params",
            "extra_headers",
        )
        if k in options
    }
    unsupported = options.keys() - {
        "stream",
        "stream_options",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "reasoning_effort",
        "max_tokens",
        "temperature",
        "response_format",
        "instructions",
    }
    if unsupported:
        raise ModelRequestError(
            f"前缀模式不支持参数：{sorted(unsupported)}", provider="engine", model=model
        )
    temporary = options.pop("instructions", None)
    # 只有 Core 的 SystemInstruction 编译成开头的 system；提醒、用户和工具结果不提升。
    prefix: list[str] = []
    for message in messages:
        text = message.get("content")
        if message.get("role") != "system" or not isinstance(text, str):
            break
        prefix.append(text)
    history = messages[len(prefix) :]
    if prefix:
        history.insert(0, {"role": "developer", "content": " ".join(prefix)})

    bridge_module = import_module(
        "litellm.completion_extras.litellm_responses_transformation.transformation"
    )
    bridge = bridge_module.LiteLLMResponsesTransformationHandler()
    payload = cast(
        dict[str, object],
        bridge.transform_request(
            model=model.removeprefix("openai/"),
            messages=history,
            optional_params=options,
            litellm_params={"custom_llm_provider": "openai"},
            headers={},
            litellm_logging_obj=None,
        ),
    )
    for key in ("model", "litellm_logging_obj", "client"):
        payload.pop(key, None)
    # 只替换传输层的用户内容，不改写历史，也不递归处理工具参数或结果。
    items = cast(JsonValue, payload.get("input"))
    if isinstance(items, list):
        for i, item in enumerate(items):
            if not isinstance(item, dict) or item.get("role") != "user":
                continue
            content = item.get("content")
            if isinstance(content, list):
                items[i] = {
                    **item,
                    "content": [responses_audio_part(part, model) for part in content],
                }
    if temporary is not None:
        payload["instructions"] = temporary
    send = cast(Callable[..., Awaitable[Any]], import_module("litellm").aresponses)
    upstream = await send(model=model, client=client, **transport, **payload)
    return _read_chunks(bridge, upstream)


async def _read_chunks(bridge: Any, upstream: Any) -> AsyncIterator[object]:
    """复用 SDK 的流式返回转换，断流时不把半个工具调用交给执行器。"""
    try:
        chunks = bridge.get_model_response_iterator(
            streaming_response=upstream, sync_stream=False, replays_openai_history=True
        )
        finished = False
        async for chunk in chunks:
            if chunk.choices and chunk.choices[0].finish_reason is not None:
                finished = True
            yield chunk
        if not finished:
            raise ModelError("Responses 流缺少结束事件", provider="engine")
    finally:
        await upstream.aclose()
