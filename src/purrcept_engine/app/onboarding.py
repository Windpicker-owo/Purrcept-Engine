"""提供交互式 ``purrcept-engine init`` 配置向导、占位符检测与内置插件速查手册。

交互式向导基于 ``default.toml`` 模板通过 ``tomlkit`` 原位写入用户选项，保留全部中文注释；
同时提供覆盖全部 13 个内置插件的 ``PLUGIN_GUIDES`` 目录与 ``find_config_placeholders`` 检测工具。
"""

from __future__ import annotations

import difflib
import importlib.util
import sys
import tomllib
from collections.abc import Callable, MutableMapping, MutableSequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import TextIO, cast

import tomlkit
from tomlkit.items import Table

from purrcept_engine.app.config import (
    BUILTIN_PLUGIN_ENTRIES,
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_DECISION_INPUT,
    DEFAULT_OUTPUT_TOKENS,
    DecisionModelSettings,
    EngineConfig,
    GenerationModelSettings,
    SubjectSettings,
    default_output_tokens,
    is_local_or_private_endpoint,
)
from purrcept_engine.app.config_migration import build_validation_environ
from purrcept_engine.errors import ConfigError

__all__ = [
    "PLACEHOLDER_PREFIX",
    "PLUGIN_GUIDES",
    "PROVIDER_PRESETS",
    "PluginGuideEntry",
    "ProviderPreset",
    "find_config_placeholders",
    "qq_filter_warnings",
    "render_plugin_guide",
    "run_interactive_init",
]

PLACEHOLDER_PREFIX = "replace-with-"


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    """初始化向导内置的模型服务商预设。"""

    choice: str
    label: str
    api_base: str
    model: str
    api_key_default: str
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: int = DEFAULT_OUTPUT_TOKENS
    is_local: bool = False


PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        choice="1",
        label="DeepSeek 官方接口（推荐中文日常使用）",
        api_base="https://api.deepseek.com/v1",
        model="openai/deepseek-flash",
        api_key_default="${DEEPSEEK_API_KEY}",
        context_window=1_000_000,
    ),
    ProviderPreset(
        choice="2",
        label="OpenAI 官方接口",
        api_base="https://api.openai.com/v1",
        model="openai/gpt-5.4-mini",
        api_key_default="${OPENAI_API_KEY}",
        context_window=400_000,
    ),
    ProviderPreset(
        choice="3",
        label="OpenRouter 聚合平台（多模型切换方便）",
        api_base="https://openrouter.ai/api/v1",
        model="openai/anthropic/claude-sonnet-4",
        api_key_default="${OPENROUTER_API_KEY}",
        context_window=200_000,
    ),
    ProviderPreset(
        choice="4",
        label="本地免密模型服务（Ollama / LM Studio / vLLM，无需 API Key）",
        api_base="http://127.0.0.1:11434/v1",
        model="openai/qwen2.5:14b",
        api_key_default="",
        context_window=32_768,
        max_output_tokens=8192,
        is_local=True,
    ),
    ProviderPreset(
        choice="5",
        label="自定义 OpenAI 兼容中转 / 私有网关",
        api_base="https://api.openai.com/v1",
        model="openai/gpt-5.4-mini",
        api_key_default="${OPENAI_API_KEY}",
    ),
)


@dataclass(frozen=True, slots=True)
class PluginGuideEntry:
    """单个内置插件的人类可读说明、依赖包与标准配置片段。"""

    entry: str
    title: str
    capability_prefix: str
    extra: str | None
    summary: str
    toml_snippet: str
    key_fields: tuple[tuple[str, str], ...]


PLUGIN_GUIDES: tuple[PluginGuideEntry, ...] = (
    PluginGuideEntry(
        entry="notebook",
        title="随身笔记与长期记忆 (Notebook)",
        capability_prefix="me.notebook.*",
        extra=None,
        summary=(
            "提供 Markdown 日记手账、局部编辑、技能发现与附件保存；"
            "可选开启后台增量记忆整理（9 个 CRUD 工具维护 memory/ 专题页）与向量混合检索。"
        ),
        toml_snippet="""[[plugins]]
instance_id = "notebook"
entry = "notebook"
[plugins.config]
notebook_dir = "notes"
skills_dir = "skills"
seed_examples = true""",
        key_fields=(
            ("notebook_dir", "必填，笔记根目录（相对配置文件目录），如 'notes'"),
            ("skills_dir", "可选，技能子目录（相对 notebook_dir），默认 ''，常用 'skills'"),
            ("seed_examples", "首次启动是否生成示例日记与技能文件，默认 true"),
            (
                "consolidation.enabled / model",
                "是否启用后台增量记忆整理（通过 9 个 CRUD 工具维护 memory/ 专题页），默认 false；"
                "启用时需填写已声明的生成模型名（如 'main'）",
            ),
            (
                "consolidation.max_rounds",
                "单次后台整理最多允许的工具迭代轮数，默认 10"
                "（另有 batch_seconds=300、batch_changes=8）",
            ),
            (
                "embedding.model",
                "可选，向量模型名（如 'openai/text-embedding-3-small'），"
                "不配则用内置 FTS5 关键词检索",
            ),
        ),
    ),
    PluginGuideEntry(
        entry="clock",
        title="世界时钟与闹钟提醒 (Clock)",
        capability_prefix="me.clock.*",
        extra=None,
        summary="供主体读取当前本地时间，并设置单次或每日定时唤醒闹钟（Windows 时区数据已内置）。",
        toml_snippet="""[[plugins]]
instance_id = "clock"
entry = "clock"
[plugins.config]
timezone = "Asia/Shanghai"
label = "世界时钟\"""",
        key_fields=(
            ("timezone", "IANA 时区名，默认 'Asia/Shanghai'"),
            ("clock_id", "挂载在 me 下的属性名，默认 'clock'"),
            ("label", "设备展示名称，默认 '世界时钟'"),
        ),
    ),
    PluginGuideEntry(
        entry="bed",
        title="自主睡眠与起床 (Bed)",
        capability_prefix="me.bed.*",
        extra=None,
        summary="让主体自主躺下休息或起床；睡眠期间普通刺激仅记入历史，不唤醒主脑。",
        toml_snippet="""[[plugins]]
instance_id = "bed"
entry = "bed\"""",
        key_fields=(
            ("bed_id", "挂载在 me 下的属性名，默认 'bed'"),
            ("label", "展示名称，默认 '床'"),
        ),
    ),
    PluginGuideEntry(
        entry="subagent",
        title="后台子代理 (Subagent)",
        capability_prefix="me.activity",
        extra=None,
        summary="将调研、草稿或专业委托作为后台活动运行，完成后交回结论与证据。",
        toml_snippet="""[[plugins]]
instance_id = "subagent"
entry = "subagent"
[plugins.config]
model = "main\"""",
        key_fields=(
            ("model", "引用已声明的生成模型名，建议显式填写 'main' 或专用轻量生成模型"),
            (
                "profiles.<名称>",
                "可选 model、extra_instructions、capabilities；新名称默认继承 research",
            ),
            ("max_steps / step_timeout_seconds", "每项活动累计模型轮数与单步秒数，默认 12 / 45"),
            ("extra_instructions", "所有工种共用的补充规则"),
            ("denied_capabilities", "在固定禁区外追加禁用路径，可使用通配符"),
            ("allowed_high_risk_capabilities", "管理员逐项放行的高风险能力完整路径"),
        ),
    ),
    PluginGuideEntry(
        entry="qq",
        title="QQ 消息与空间接入 (OneBot v11)",
        capability_prefix="me.phone.qq.*",
        extra="qq",
        summary="通过 OneBot v11 正向/反向 WebSocket 收发私聊、群聊、图片、表情包与 QQ 空间动态。",
        toml_snippet="""[[plugins]]
instance_id = "qq"
entry = "qq"
[plugins.config]
mode = "reverse"
host = "127.0.0.1"
port = 8095
access_token = "${ONEBOT_ACCESS_TOKEN:-}"
private_list_type = "whitelist"
private_list = []
group_list_type = "whitelist"
group_list = []""",
        key_fields=(
            (
                "mode",
                "连接方式：'reverse'（Engine 监听等待 OneBot 连入）或 'direct'（主动连 OneBot）",
            ),
            ("host / port", "WebSocket 地址与端口，默认 '127.0.0.1' 与 8095"),
            ("access_token", "OneBot 鉴权 Token，支持 '${ONEBOT_ACCESS_TOKEN:-}'，免密可留空"),
            (
                "private_list_type / private_list",
                "空白名单不接收私聊，请填允许的 QQ 号。省略过滤设置时使用空黑名单",
            ),
            (
                "group_list_type / group_list",
                "空白名单不接收群消息，请填允许的群号。省略过滤设置时使用空黑名单",
            ),
        ),
    ),
    PluginGuideEntry(
        entry="phone",
        title="安卓手机协同客户端 (Purrcept Go)",
        capability_prefix="me.phone.*",
        extra="phone",
        summary="通过双向确认的局域网/公网 HTTPS/WSS 连接安卓手机，支持聊天与显式屏幕辅助操作。",
        toml_snippet="""[[plugins]]
instance_id = "phone"
entry = "phone"
[plugins.config]
listen_host = "0.0.0.0"
port = 8766
public_url = "https://192.168.1.100:8766"
certificate = ".purrcept/phone/phone-cert.pem"
private_key = ".purrcept/phone/phone-key.pem\"""",
        key_fields=(
            (
                "public_url",
                "必填，手机可访问到的电脑 HTTPS 根地址"
                "（推荐使用 `purrcept-phone` 向导自动生成证书与配置）",
            ),
            ("port", "HTTPS 监听端口，默认 8766（不可与 WebUI 端口冲突）"),
            ("certificate / private_key", "TLS 证书与私钥 PEM 文件路径"),
            ("pairing_enabled", "启动时是否自动开启 2 分钟扫码配对窗口，默认 false"),
        ),
    ),
    PluginGuideEntry(
        entry="computer",
        title="宿主电脑感知、文件与命令行 (Computer)",
        capability_prefix="me.computer.*",
        extra=None,
        summary=(
            "显式连接宿主，以当前账户权限读写和搜索本机文本文件。Windows 可读取前台和截图。"
            "Windows 使用 PowerShell 或 WSL，Linux 使用 Bash 或 sh。"
            "安装 cua extra 并显式配置 cua_mode 后可操作应用窗口。"
        ),
        toml_snippet="""[[plugins]]
instance_id = "computer"
entry = "computer\"""",
        key_fields=(
            ("computer_id", "设备节点标识，默认 'computer'（供 browser / meme / gpt_image 挂载）"),
            ("desktop", "是否启用桌面采集，默认 Windows 开启、Linux 关闭"),
            ("cua_mode", "可选窗口权限，默认 off，另有 observe、background、foreground"),
            ("screenshot_dir", "截图保存目录，默认 '.purrcept/computer-screenshots'"),
            ("preferences", "命令与观察偏好文件路径，默认 '.purrcept/computer.json'"),
        ),
    ),
    PluginGuideEntry(
        entry="browser",
        title="网页搜索与自动化浏览 (Browser)",
        capability_prefix="me.computer.browser.*",
        extra="browser（另需启用 Computer 插件）",
        summary="基于 Patchright 驱动本地 Chrome/Edge 搜索网页、提取正文与交互浏览。",
        toml_snippet="""[[plugins]]
instance_id = "browser"
entry = "browser"
[plugins.config]
computer_id = "computer"
channel = "chrome"
headless = true
search_engine = "bing\"""",
        key_fields=(
            ("computer_id", "所属电脑节点 ID，默认 'computer'"),
            ("channel", "浏览器渠道（如 'chrome'、'msedge'），默认 'chrome'"),
            ("headless", "是否无头后台运行，默认 true"),
            ("user_data_dir", "持久化浏览器 Cookie/会话目录，默认 '.purrcept/browser-profile'"),
            ("search_engine", "内置搜索解析引擎：'bing' 或 'duckduckgo'"),
        ),
    ),
    PluginGuideEntry(
        entry="meme",
        title="中文梗百科检索与日报 (Meme)",
        capability_prefix="me.computer.meme.*",
        extra=None,
        summary=(
            "检索中文热梗词条详情、管理本地收藏，并支持每日定时向主体推送新梗摘要"
            "（依赖 Computer 插件）。"
        ),
        toml_snippet="""[[plugins]]
instance_id = "meme"
entry = "meme"
[plugins.config]
computer_id = "computer"
daily_enabled = true
daily_at = "09:00"
timezone = "Asia/Shanghai\"""",
        key_fields=(
            ("computer_id", "所属电脑节点 ID，默认 'computer'"),
            ("daily_enabled", "是否开启每日新梗提醒，默认 true"),
            ("daily_at", "每日推送时刻（HH:MM），默认 '09:00'"),
            ("timezone", "IANA 时区名，默认 'Asia/Shanghai'"),
            ("state_max_mib", "收藏和提醒状态文件上限，默认 64 MiB，可设为 8–256"),
        ),
    ),
    PluginGuideEntry(
        entry="gpt_image",
        title="OpenAI 生图与编辑 (GPT Image)",
        capability_prefix="me.computer.gpt_image.*",
        extra="需启用 Computer 插件",
        summary="挂载到已启用的 Computer 插件，生成和编辑图像，返回媒体 ID 与本机文件。",
        toml_snippet="""[[plugins]]
instance_id = "gpt_image"
entry = "gpt_image"
[plugins.config]
computer_id = "computer"
api_key = "${OPENAI_API_KEY}"
model = "gpt-image-2.6-flare\"""",
        key_fields=(
            ("computer_id", "所属 Computer 插件的 instance_id，默认 'computer'"),
            ("api_key", "有 GPT Image 使用权限的 OpenAI API 密钥"),
            ("model", "默认 GPT Image 模型 ID，generate 和 edit 可按次覆盖"),
            ("api_base", "图片 API 基址，默认 'https://api.openai.com/v1'"),
            ("output_dir", "出图目录，默认 '.purrcept/image-generation'，相对主配置目录"),
            ("timeout_seconds", "OpenAI 请求总期限，默认 150 秒，行动期限仍由执行器限制"),
            ("moderation", "OpenAI 内容审核级别，默认 'auto'"),
            ("safety_identifier", "可选，单用户部署可填写非明文身份的稳定标识"),
        ),
    ),
    PluginGuideEntry(
        entry="microphone",
        title="语音合成与实时播放 (Microphone / TTS)",
        capability_prefix="me.microphone.*",
        extra="需系统 PATH 已安装 ffmpeg 与 ffplay",
        summary=(
            "调用 TTS 接口将文字合成为语音并播放，支持流式播放、声线预设后处理与联动 Live2D 口型。"
        ),
        toml_snippet="""[[plugins]]
instance_id = "microphone"
entry = "microphone"
[plugins.config]
api_base = "https://fishaudio.org/api/open/v3"
api_key = "${FISHAUDIO_API_KEY:-}"
model = "fishaudio-s21pro-flash"
voice_id = "replace-with-voice-id\"""",
        key_fields=(
            ("api_base / api_key", "TTS 服务端地址与凭据"),
            ("model / voice_id", "合成模型名称与目标音色 ID"),
            ("postprocess_profile", "可选，由 `purrcept-voice-studio` 导出的调音预设 JSON 路径"),
            ("proxy", "可选 HTTP(S) 代理地址，如 'http://127.0.0.1:7890'"),
        ),
    ),
    PluginGuideEntry(
        entry="voice_input",
        title="本地麦克风 VAD 收音与语音识别 (Voice Input)",
        capability_prefix="me.voice_input（状态与面板控制）",
        extra="voice-input（另需准备 silero_vad.onnx 模型文件）",
        summary=(
            "通过本地麦克风检测人声起止（支持说话自动打断 TTS 播报），"
            "经实时 ASR 转写或原声直传主脑。"
        ),
        toml_snippet="""[[plugins]]
instance_id = "voice_input"
entry = "voice_input"
[plugins.config]
vad_model_path = ".purrcept/voice-input/silero_vad.onnx"
asr_url = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
asr_api_key = "${DASHSCOPE_API_KEY:-}"
asr_model = "fun-asr-realtime"
vad_interrupt_enabled = true""",
        key_fields=(
            (
                "vad_model_path",
                "Silero VAD ONNX 模型路径，默认 '.purrcept/voice-input/silero_vad.onnx'",
            ),
            ("asr_url / asr_api_key / asr_model", "实时语音识别 WebSocket 地址、API Key 与模型名"),
            ("vad_interrupt_enabled", "检测到持续说话时是否自动打断正在播放的语音，默认 true"),
        ),
    ),
    PluginGuideEntry(
        entry="live2d",
        title="VTube Studio 身体与表情驱动 (Live2D)",
        capability_prefix="me.live2d.*",
        extra="live2d",
        summary=(
            "连接本机 VTube Studio WebSocket 接口，根据情绪、注视、动作意图与语音韵律实时驱动皮套。"
        ),
        toml_snippet="""[[plugins]]
instance_id = "live2d"
entry = "live2d"
[plugins.config]
vts_url = "ws://127.0.0.1:8001"
profile_path = ".purrcept/live2d/profile.json\"""",
        key_fields=(
            ("vts_url", "本机 VTube Studio API 地址，默认 'ws://127.0.0.1:8001'"),
            ("profile_path", "必填，模型参数绑定与校准 JSON 路径"),
            (
                "preferences_path",
                "可选，由 `python -m purrcept_engine.app.live2d_studio` 调节的姿态偏好路径",
            ),
        ),
    ),
)


def render_plugin_guide(target: str | None = None) -> str:
    """渲染全部内置插件目录，或指定插件的详细配置说明与可直接复制的 TOML 片段。"""
    if target is None or not target.strip():
        lines = [
            f"Purrcept Engine 内置插件配置速查目录（共 {len(PLUGIN_GUIDES)} 个）",
            "用法：在 purrcept.toml 中添加对应的 [[plugins]] 段落即可启用。",
            "运行 `purrcept-engine plugins <插件名>`"
            "（例如 `purrcept-engine plugins qq`）查看完整配置示例。\n",
        ]
        for item in PLUGIN_GUIDES:
            dep = f"额外依赖: {item.extra}" if item.extra else "无额外依赖"
            lines.append(f"  - {item.entry:<12} {item.title} [{item.capability_prefix}]（{dep}）")
            lines.append(f"                 {item.summary}")
        return "\n".join(lines)

    key = target.strip().lower()
    matched = next((item for item in PLUGIN_GUIDES if item.entry == key), None)
    if matched is None:
        names = [item.entry for item in PLUGIN_GUIDES]
        close = difflib.get_close_matches(key, names, n=3, cutoff=0.5)
        hint = f"（你是不是想查：{'、'.join(close)}？）" if close else ""
        available = ", ".join(names)
        raise ConfigError(f"未知的内置插件名称 '{target}'{hint}；可选内置插件：{available}")

    dep_line = matched.extra if matched.extra else "无（开箱即用）"
    field_lines = "\n".join(f"  - {name}: {desc}" for name, desc in matched.key_fields)
    return (
        f'插件：{matched.title} (entry = "{matched.entry}")\n'
        f"能力路径：{matched.capability_prefix}\n"
        f"依赖要求：{dep_line}\n"
        f"功能简介：{matched.summary}\n\n"
        f"核心配置字段：\n{field_lines}\n\n"
        f"可直接复制到 purrcept.toml 末尾的示例：\n\n{matched.toml_snippet}"
    )


def find_config_placeholders(config: EngineConfig) -> list[str]:
    """扫描已加载配置中尚未替换的模板占位值（如 ``replace-with-*``），供 doctor/check 提示。"""
    findings: list[str] = []
    for name, model in config.models.items():
        if PLACEHOLDER_PREFIX in model.model:
            findings.append(
                f"models.{name}.model 仍为模板占位值 '{model.model}'，请改为实际模型 ID"
            )
        if isinstance(model, (GenerationModelSettings, DecisionModelSettings)):
            raw_key = model.api_key.get_secret_value()
            if PLACEHOLDER_PREFIX in raw_key:
                findings.append(f"models.{name}.api_key 仍为模板占位值，请填写真实密钥或环境变量")
    for plugin in config.plugins:
        if not plugin.enabled:
            continue
        for field_name, field_value in plugin.configuration().items():
            if isinstance(field_value, str) and PLACEHOLDER_PREFIX in field_value:
                findings.append(
                    f"plugins[{plugin.instance_id}].config.{field_name} 仍为模板占位值，请按需填写"
                )
    return findings


def qq_filter_warnings(config: EngineConfig) -> list[str]:
    """提示空名单的实际接入范围，不改变旧版 QQ 配置的过滤行为。"""
    warnings: list[str] = []
    for plugin in config.plugins:
        if not plugin.enabled or plugin.factory_entry != BUILTIN_PLUGIN_ENTRIES["qq"]:
            continue
        settings = plugin.configuration()
        for key, label in (("private", "私聊"), ("group", "群聊")):
            if settings.get(f"{key}_list"):
                continue
            mode = settings.get(f"{key}_list_type", "blacklist")
            scope = "空白名单，不接收消息" if mode == "whitelist" else "空黑名单，未限制来源"
            warnings.append(f"QQ 实例 {plugin.instance_id} 的{label}使用{scope}。")
    return warnings


def _ask(
    prompt: str,
    default: str,
    *,
    input_fn: Callable[[str], str],
    output: TextIO,
) -> str:
    output.write(f"{prompt} [{default}]: ")
    output.flush()
    try:
        answer = input_fn("")
    except EOFError:
        output.write("\n")
        return default
    cleaned = answer.strip()
    return cleaned if cleaned else default


def _ask_yes_no(
    prompt: str,
    *,
    default: bool,
    input_fn: Callable[[str], str],
    output: TextIO,
) -> bool:
    hint = "Y/n" if default else "y/N"
    output.write(f"{prompt} [{hint}]: ")
    output.flush()
    try:
        answer = input_fn("").strip().lower()
    except EOFError:
        output.write("\n")
        return default
    if not answer:
        return default
    return answer in {"y", "yes", "1", "true", "是"}


def _ask_capacity(
    window: int, output_cap: int, *, input_fn: Callable[[str], str], output: TextIO
) -> tuple[int, int]:
    """服务商、网关和本地部署可能使用不同限额，让用户在写入前确认建议值。"""
    while True:
        answer = _ask(
            "按端点实际额度填写上下文窗口和最大输出 Token（空格分隔）",
            f"{window} {output_cap}",
            input_fn=input_fn,
            output=output,
        )
        try:
            context, tokens = map(int, answer.split())
        except ValueError:
            output.write("请填写两个整数，例如 64000 16384。\n")
            continue
        if 0 < tokens < context:
            return context, tokens
        output.write("最大输出必须大于 0 且小于上下文窗口。\n")


def _web_extra_installed() -> bool:
    return all(importlib.util.find_spec(mod) is not None for mod in ("starlette", "uvicorn"))


def _tzdata_available() -> bool:
    if sys.platform != "win32":
        return True
    return importlib.util.find_spec("tzdata") is not None


def _load_template_bytes() -> bytes:
    return files("purrcept_engine.app").joinpath("default.toml").read_bytes()


def _as_table(value: object) -> MutableMapping[str, object]:
    return cast(MutableMapping[str, object], value)


def _append_starter_plugins(doc: tomlkit.TOMLDocument, *, include_clock: bool) -> None:
    """将推荐的基础随身插件以可读 TOML 段落追加到模板末尾。"""
    divider = "=" * 76
    doc.add(tomlkit.nl())
    doc.add(tomlkit.comment(divider))
    doc.add(tomlkit.comment("已由 `purrcept-engine init` 向导启用的基础插件"))
    doc.add(tomlkit.comment(divider))

    plugins = tomlkit.aot()
    entries = cast(MutableSequence[Table], plugins)

    notebook = tomlkit.table()
    notebook["instance_id"] = "notebook"
    notebook["entry"] = "notebook"
    nb_cfg = tomlkit.table()
    nb_cfg["notebook_dir"] = "notes"
    nb_cfg["skills_dir"] = "skills"
    nb_cfg["seed_examples"] = True
    notebook["config"] = nb_cfg
    entries.append(notebook)

    bed = tomlkit.table()
    bed["instance_id"] = "bed"
    bed["entry"] = "bed"
    entries.append(bed)

    if include_clock:
        clock = tomlkit.table()
        clock["instance_id"] = "clock"
        clock["entry"] = "clock"
        clock_cfg = tomlkit.table()
        clock_cfg["timezone"] = "Asia/Shanghai"
        clock["config"] = clock_cfg
        entries.append(clock)

    doc["plugins"] = plugins


def run_interactive_init(
    config_path: Path,
    *,
    input_fn: Callable[[str], str] = input,
    output: TextIO = sys.stdout,
) -> bytes:
    """运行交互式命令行初始化向导，基于 ``default.toml`` 原位填写并返回带完整注释的 UTF-8 TOML。"""
    output.write("\n=== Purrcept Engine 初始化配置向导 (schema_version = 2) ===\n")
    output.write("按回车可直接采用方括号内的默认值；随时可按 Ctrl+C 取消。\n\n")
    output.write("请选择主模型服务商：\n")
    for preset in PROVIDER_PRESETS:
        output.write(f"  {preset.choice}) {preset.label}\n")
    skip_choice = str(len(PROVIDER_PRESETS) + 1)
    output.write(f"  {skip_choice}) 跳过问答，直接生成带完整中文注释的标准模板文件\n")

    preset_map = {preset.choice: preset for preset in PROVIDER_PRESETS}
    valid_choices = "/".join([*preset_map.keys(), skip_choice])
    choice = _ask(f"输入选项编号 ({valid_choices})", "1", input_fn=input_fn, output=output)
    if choice == skip_choice:
        return _load_template_bytes()

    preset = preset_map.get(choice, PROVIDER_PRESETS[0])
    api_base = _ask("模型接口地址 (api_base)", preset.api_base, input_fn=input_fn, output=output)
    raw_model = _ask("主对话模型名称 (model)", preset.model, input_fn=input_fn, output=output)
    model_name = raw_model if "/" in raw_model else f"openai/{raw_model}"
    if model_name != raw_model:
        output.write(f"  -> 已自动补全协议前缀：{model_name}\n")

    is_local = preset.is_local or is_local_or_private_endpoint(api_base)
    if is_local:
        api_key = _ask(
            "接口密钥（本机/局域网服务可直接回车留空免密）",
            "",
            input_fn=input_fn,
            output=output,
        )
    else:
        api_key = _ask(
            f"接口密钥（推荐填环境变量如 {preset.api_key_default}，或直接填密钥）",
            preset.api_key_default,
            input_fn=input_fn,
            output=output,
        )

    enable_attention = _ask_yes_no(
        "是否配置专用快速注意判断模型（如 JEV；可直接回车跳过，普通消息合批后唤醒主脑）？",
        default=False,
        input_fn=input_fn,
        output=output,
    )
    attention_model: str | None = None
    attention_base: str | None = None
    attention_key: str = ""
    if enable_attention:
        attention_model = _ask(
            "专用决策模型名（例如 openrouter/typesafe/jev-1.13 或 eu_jev/...）",
            "openrouter/typesafe/jev-1.13",
            input_fn=input_fn,
            output=output,
        )
        raw_att_base = _ask(
            "决策模型接口地址（使用服务商默认端点可直接输入 none 留空）",
            "https://openrouter.ai/api",
            input_fn=input_fn,
            output=output,
        )
        attention_base = None if raw_att_base.lower() in {"none", "-"} else raw_att_base
        att_local = attention_base is not None and is_local_or_private_endpoint(attention_base)
        attention_key = _ask(
            "决策模型密钥（本地免密可回车留空）"
            if att_local
            else "决策模型密钥（推荐环境变量如 ${OPENROUTER_API_KEY}）",
            "" if att_local else "${OPENROUTER_API_KEY}",
            input_fn=input_fn,
            output=output,
        )

    char_name = _ask("给你的 AI 伙伴起个名字", "小咕", input_fn=input_fn, output=output)
    char_line = _ask(
        "用一句话描述她的身份",
        "住在你电脑里的连续在线 AI 伙伴。",
        input_fn=input_fn,
        output=output,
    )

    include_clock = _tzdata_available()
    enable_starter_plugins = _ask_yes_no(
        "是否默认开启基础随身插件（Notebook 笔记记忆 + Bed 自主休息"
        + (" + Clock 时钟" if include_clock else "")
        + "）？",
        default=True,
        input_fn=input_fn,
        output=output,
    )

    web_ready = _web_extra_installed()
    enable_web = False
    if web_ready:
        enable_web = _ask_yes_no(
            "检测到已安装 Web 面板依赖，是否默认开启本机 WebUI (端口 8765)？",
            default=True,
            input_fn=input_fn,
            output=output,
        )

    # 场景只负责初始化，运行时仍读取普通 TOML 字段，后续手动调参不会被预设覆盖。
    output.write(
        "\n1) 日常陪伴：普通消息等 3 秒，每轮最多 16 次请求。\n"
        "2) 高频社交：普通消息等 10 秒或满 20 条，私聊和直接 @ 优先。\n"
        "3) 复杂任务：每轮最多 24 次请求，优先为长输出预留空间。\n"
    )
    scenario = _ask("使用场景 (1/2/3)", "2", input_fn=input_fn, output=output)
    while scenario not in {"1", "2", "3"}:
        scenario = _ask("请输入 1、2 或 3", "2", input_fn=input_fn, output=output)
    if scenario == "2" and attention_model is None:
        output.write("没有专用判断模型，普通消息会在合批后唤醒主脑。\n")

    # 用户换了模型或网关时，不沿用原服务商的大窗口声明。
    use_preset = model_name == preset.model and api_base.rstrip("/") == preset.api_base.rstrip("/")
    window = preset.context_window if use_preset else DEFAULT_CONTEXT_WINDOW
    output_cap = preset.max_output_tokens if use_preset else default_output_tokens(window)
    if scenario == "3" and window >= 100_000:
        output_cap = 32_768
    window, output_cap = _ask_capacity(window, output_cap, input_fn=input_fn, output=output)

    # 基于带完整中文注释的 default.toml 原位填充，保留全部字段说明与插件模板。
    doc = tomlkit.parse(_load_template_bytes().decode("utf-8"))
    models_tbl = _as_table(doc["models"])
    main_tbl = _as_table(models_tbl["main"])
    main_tbl["model"] = model_name
    main_tbl["api_base"] = api_base
    main_tbl["api_key"] = api_key
    main_tbl["context_window"] = window
    main_tbl["max_output_tokens"] = output_cap

    subject_tbl = _as_table(doc["subject"])
    defaults = SubjectSettings(foreground="main")
    subject_tbl["attention_batch_seconds"] = {
        "1": 3.0,
        "2": defaults.attention_batch_seconds,
        "3": 5.0,
    }[scenario]
    subject_tbl["attention_batch_size"] = 12 if scenario == "1" else defaults.attention_batch_size
    if scenario == "1":
        turn = _as_table(subject_tbl["foreground_turn"])
        turn["max_requests"] = 16
        turn["total_seconds"] = 900.0
        retry = _as_table(subject_tbl["foreground_retry"])
        retry["attempt_seconds"] = 180.0
        retry["total_seconds"] = 300.0
    if attention_model is not None:
        att_tbl = tomlkit.table()
        att_tbl["kind"] = "decision"
        att_tbl["model"] = attention_model
        if attention_base is not None:
            att_tbl["api_base"] = attention_base
        att_tbl["api_key"] = attention_key
        att_tbl["input_limit"] = DEFAULT_DECISION_INPUT
        att_tbl["supports_contents"] = ["text", "image"]
        models_tbl["attention"] = att_tbl
        subject_tbl["attention"] = "attention"

    character_tbl = _as_table(subject_tbl["character"])
    character_tbl["name"] = char_name
    character_tbl["one_line"] = char_line

    web_tbl = _as_table(doc["web"])
    web_tbl["enabled"] = enable_web

    if enable_starter_plugins:
        _append_starter_plugins(doc, include_clock=include_clock)

    rendered = tomlkit.dumps(doc)
    raw_parsed = tomllib.loads(rendered)
    val_env = build_validation_environ(rendered, None)
    EngineConfig.validate(
        raw_parsed,
        base_dir=config_path.resolve().parent,
        interpolate_env=True,
        environ=val_env,
    )
    return rendered.encode("utf-8")
