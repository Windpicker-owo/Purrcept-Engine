"""从宿主冻结声明中选择本次委托的工具，执行前再核对笔记目标。"""

from collections.abc import Mapping
from fnmatch import fnmatchcase
from hashlib import sha256
from pathlib import PureWindowsPath

from purrcept_core.models import ToolSpec
from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.plugin_system import Binding, Catalog, JsonObject
from purrcept_engine.values import decode_object


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    model: str | None = Field(default=None, min_length=1)
    extra_instructions: str = ""
    capabilities: list[str] | None = None


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    model: str = Field(default="oc-deepseek-flash", min_length=1)
    extra_instructions: str = ""
    profiles: dict[str, Profile] = Field(default_factory=dict)
    max_steps: int = Field(default=12, ge=1, le=128)
    step_timeout_seconds: float = Field(default=45, gt=0, allow_inf_nan=False)
    denied_capabilities: list[str] = Field(default_factory=list)
    allowed_high_risk_capabilities: list[str] = Field(default_factory=list)


_READ = {
    "me.view_image",
    "me.clock.read",
    *(
        "me.computer.browser." + name
        for name in ("open", "read", "search", "snapshot", "scroll", "status")
    ),
    *("me.phone.bilibili." + name for name in ("feed", "search", "watch", "inspect", "comments")),
    *("me.computer.meme." + name for name in ("search", "detail", "list_favorites")),
    *("me.notebook." + name for name in ("search", "read", "tree", "file_info")),
}
_WRITE = {"me.notebook." + name for name in ("write", "edit", "append", "mkdir")}
_DENIED = (
    "me.activity",
    "me.console.output",
    "me.microphone.*",
    "me.live2d.*",
    "me.bed.*",
    "me.phone.chat.send",
    "me.phone.chat.set_avatar",
    *(
        "me.phone.qq." + name
        for name in (
            "send*",
            "poke",
            "react",
            "recall",
            "mute",
            "unmute",
            "forward",
            "compose_forward",
            "qzone_*",
        )
    ),
)
_HIGH_RISK = (
    *(
        "me.computer." + name
        for name in ("read_file", "write_file", "edit_file", "list_dir", "search_files")
    ),
    "me.computer.command",
    "me.computer.command_task",
    "me.computer.codex.*",
    "me.computer.desktop.*",
    *("me.phone." + name for name in ("tap", "swipe", "input_text", "key", "open_app")),
)
_BUILTIN_PREFIX = {
    "qq": "me.phone.qq",
    "chat": "me.phone.chat",
    "browser": "me.computer.browser",
    "meme": "me.computer.meme",
    "codex": "me.computer.codex",
    "desktop": "me.computer.desktop",
    "bilibili": "me.phone.bilibili",
    **{
        name: "me." + name
        for name in ("computer", "microphone", "clock", "live2d", "bed", "notebook")
    },
}


def select_tools(
    catalog: Catalog, settings: Settings, name: str, profile: Profile, requested: list[str] | None
) -> dict[str, Binding]:
    """现场名单只在本工种上限内生效；管理员只能按实际完整路径开放高风险能力。"""
    selected: dict[str, Binding] = {}
    for path, binding in catalog.bindings.items():
        declaration = binding.declaration
        device = declaration.object_id.rpartition(":")[2]
        prefix = _BUILTIN_PREFIX.get(device)
        canonical = prefix + "." + declaration.name if prefix else path
        obj = catalog.objects[declaration.object_id]
        if obj.segment == "codex" and obj.parent_id and obj.parent_id.endswith(":computer"):
            canonical = "me.computer.codex." + declaration.name
        paths = (path, canonical)
        if any(
            fnmatchcase(p, pattern)
            for p in paths
            for pattern in (*_DENIED, *settings.denied_capabilities)
        ):
            continue
        if any(fnmatchcase(p, pattern) for p in paths for pattern in _HIGH_RISK):
            if path not in settings.allowed_high_risk_capabilities:
                continue
        safe = canonical in _READ or (name == "draft" and canonical in _WRITE)
        if name in ("research", "draft") and not safe:
            continue
        if profile.capabilities is not None:
            if path not in profile.capabilities:
                continue
        elif not safe and (name != "custom" or requested is None):
            continue
        if requested is not None and path not in requested:
            continue
        # 能力段不含连字符；超长或非 ASCII 路径另用稳定摘要作为传输名。
        alias = path.replace(".", "-")
        if not alias.isascii() or len(alias) > 64:
            alias = "cap-" + sha256(path.encode()).hexdigest()[:48]
        selected[alias] = binding
    return selected


def tool_specs(bindings: Mapping[str, Binding]) -> tuple[ToolSpec, ...]:
    """直接复用冻结目录的原始 JSON Schema，模型参数与执行器保持一致。"""
    return tuple(
        ToolSpec(
            name,
            description=f"{item.path}：{item.declaration.description} {item.declaration.usage}",
            parameters=decode_object(item.schema_json.encode()),
        )
        for name, item in bindings.items()
    )


def protect_arguments(binding: Binding, arguments: JsonObject) -> None:
    """拒绝指向整理区的修改，并要求 Notebook 在真实文件与句柄边界复核。"""
    notebook = binding.path.rpartition(".")[
        0
    ] == "me.notebook" or binding.declaration.object_id.endswith(":notebook")
    if not notebook or binding.declaration.name not in (
        "append",
        "edit",
        "write",
        "mkdir",
        "move",
        "delete",
    ):
        return
    for key in ("path", "src", "dest"):
        value = arguments.get(key)
        if isinstance(value, str):
            path = PureWindowsPath(value.strip())
            if (
                path.anchor
                or ".." in path.parts
                or (path.parts and path.parts[0].rstrip(" .").casefold() == "memory")
            ):
                raise ValueError("子代理不能修改 memory/ 或使用越界路径。")
    arguments["draft_only"] = True
