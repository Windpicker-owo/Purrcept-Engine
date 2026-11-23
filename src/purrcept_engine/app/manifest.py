"""加载进程根清单并检查宿主之间的文件所有权和监听地址。"""

from __future__ import annotations

import keyword
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from purrcept_engine.app.cohabitation import PeerRoom
from purrcept_engine.app.config import (
    EngineConfig,
    WebSettings,
    expand_env_vars,
    load_config,
    read_config_toml,
)
from purrcept_engine.domain.execution.validation import ActionSourceError, validate_source
from purrcept_engine.errors import ConfigError


class _SubjectFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: str = Field(min_length=1)
    accounts: dict[str, str] = Field(default_factory=dict)


class _AntiLoop(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    max_steps: int = Field(default=4, ge=0)
    cooldown_seconds: float = Field(default=300, gt=0, allow_inf_nan=False)


class _Root(BaseModel):
    model_config = ConfigDict(extra="forbid")
    anti_loop: _AntiLoop = Field(default_factory=_AntiLoop)
    subjects: dict[str, _SubjectFile] = Field(min_length=1)
    web: WebSettings = Field(default_factory=WebSettings)
    shared_media_dirs: list[str] = Field(default_factory=list)


def notebook_roots(config: EngineConfig) -> dict[str, Path]:
    """按启动时展开的子配置绑定后台可管理的手账。"""
    base = config.plugin_base_dir
    roots: dict[str, Path] = {}
    for plugin in config.plugins:
        if plugin.factory_entry == "purrcept_engine.plugins.notebook:factory":
            value = plugin.configuration().get("notebook_dir", "notes")
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"{plugin.instance_id}.notebook_dir 必须是非空路径。")
            roots[plugin.instance_id] = (base / value).resolve()
    return roots or {"notes": (base / "notes").resolve()}


# 已知内置插件可以把这些私有文件或目录放到子配置目录之外。
_PRIVATE_FIELDS = {
    "browser.plugin": ("user_data_dir", "screenshot_dir"),
    "computer": ("screenshot_dir",),
    "gpt_image": ("output_dir",),
    "audio.plugin": ("output_dir", "postprocess_profile"),
    "meme": ("state_dir",),
    "phone.plugin": ("invitation_file", "certificate", "private_key"),
    "qq": ("media_dir",),
    "live2d.plugin": ("token_path", "preferences_path"),
}


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


@dataclass
class ProcessConfig:
    """进程启动时登记的子配置路径、宿主配置与公共监听设置。"""

    paths: dict[str, Path]
    subjects: dict[str, EngineConfig]
    web: WebSettings
    shared_media_dirs: tuple[Path, ...] = ()

    def validate_save(self, subject_id: str, proposed: EngineConfig) -> None:
        """同时保护正在使用和下次启动将使用的私有资源。"""
        self.check_resources({**self.subjects, subject_id: proposed})
        pending = {
            key: proposed if key == subject_id else load_config(path)
            for key, path in self.paths.items()
        }
        self.check_resources(pending)

    def check_resources(self, configs: dict[str, EngineConfig]) -> None:
        owned: list[tuple[str, Path]] = []
        listeners: list[tuple[str, str, int]] = []
        if self.web.enabled and self.web.port:
            listeners.append(("web", "127.0.0.1", self.web.port))

        for key, config in configs.items():
            base = self.paths[key].parent
            private = [
                base,
                self.paths[key],
                config.host.data_dir,
                *notebook_roots(config).values(),
            ]
            for plugin in config.plugins:
                values = plugin.configuration()
                module, _, factory = plugin.factory_entry.partition(":")
                if not module.startswith("purrcept_engine.plugins.") or factory != "factory":
                    continue
                entry = module.removeprefix("purrcept_engine.plugins.")
                if entry == "qq.plugin":
                    entry = "qq"
                for field in _PRIVATE_FIELDS.get(entry, ()):
                    value = values.get(field)
                    if isinstance(value, str) and value.strip():
                        target = Path(value).expanduser() if entry == "qq" else Path(value)
                        private.append((base / target).resolve())
                profile = values.get("profile_path")
                if (
                    entry == "live2d.plugin"
                    and not values.get("preferences_path")
                    and isinstance(profile, str)
                    and profile
                ):
                    private.append(
                        (base / profile).resolve().with_suffix(".preferences.json").resolve()
                    )
                if not plugin.enabled:
                    continue
                if entry == "phone.plugin":
                    port, host = values.get("port", 8766), values.get("listen_host", "127.0.0.1")
                elif entry == "qq" and values.get("mode", "reverse") == "reverse":
                    port, host = values.get("port", 8095), values.get("host", "127.0.0.1")
                else:
                    continue
                if type(port) is not int or not isinstance(host, str):
                    raise ConfigError(f"{key}.{plugin.instance_id} 监听地址或端口无效。")
                address = "127.0.0.1" if host.lower() == "localhost" else host.lower()
                label = f"{key}.{plugin.instance_id}"
                for other, bound, used in listeners:
                    if used == port and (
                        address == bound or {address, bound} & {"0.0.0.0", "::", ""}
                    ):
                        raise ConfigError(f"{label} 与 {other} 监听端口冲突：{port}")
                listeners.append((label, address, port))
            for path in set(private):
                for other, previous in owned:
                    if key != other and _overlap(path, previous):
                        raise ConfigError(
                            f"主体 {key} 与 {other} 私有路径冲突：{path} 和 {previous}"
                        )
                for shared in self.shared_media_dirs:
                    if _overlap(path, shared):
                        raise ConfigError(
                            f"公共媒体目录 {shared} 与主体 {key} 私有路径 {path} 重叠。"
                        )
                owned.append((key, path))


def load_process_config(path: Path) -> ProcessConfig:
    """读取根清单；原格式配置登记为唯一的 default 宿主。"""
    raw = read_config_toml(path)
    if "subjects" not in raw:
        config = EngineConfig.validate(raw, base_dir=path.absolute().parent, interpolate_env=True)
        return ProcessConfig({"default": path.absolute()}, {"default": config}, config.web)
    if "subject" in raw:
        raise ConfigError("根清单不能混写 [subject] 与 [subjects.*]。")
    try:
        root = _Root.model_validate(expand_env_vars(raw))
    except ValidationError as error:
        fields = ", ".join(".".join(map(str, e["loc"])) + ": " + e["msg"] for e in error.errors())
        raise ConfigError(f"根清单配置无效：{fields}") from None
    base = path.resolve().parent
    configs: dict[str, EngineConfig] = {}
    paths: dict[str, Path] = {}
    shared = tuple((base / item).resolve() for item in root.shared_media_dirs)
    accounts: dict[tuple[str, str], str] = {}
    for key, entry in root.subjects.items():
        if (
            not key.isascii()
            or not key.isidentifier()
            or key.startswith("_")
            or keyword.iskeyword(key)
            or key in {"world", "me", "capability", "RemoteCapabilityError"}
        ):
            raise ConfigError(f"主体 ID 必须是公开的 Python 标识符且不能使用保留名：{key}")
        try:
            validate_source(f"from world import {key}\nawait world.{key}.status()")
        except ActionSourceError as error:
            raise ConfigError(f"主体 ID 与行动沙箱保留名冲突：{key}") from error
        for channel, account in entry.accounts.items():
            if not channel.isidentifier() or not account.strip() or account != account.strip():
                raise ConfigError(f"主体 {key} 的通道或账号身份无效：{channel}")
            other = accounts.get((channel, account))
            if other is not None:
                raise ConfigError(f"主体 {key} 与 {other} 的 {channel} 账号重复：{account}")
            accounts[channel, account] = key
        child = paths[key] = (base / entry.config).resolve()
        try:
            config = load_config(child).model_copy(update={"web": root.web})
        except ConfigError as error:
            raise ConfigError(f"主体 {key}（{child}）：{error}") from error
        configs[key] = config
    room = PeerRoom(
        {key: cfg.subject.character.name or key for key, cfg in configs.items()},
        accounts,
        root.anti_loop.max_steps,
        root.anti_loop.cooldown_seconds,
    )
    for key, config in configs.items():
        config.bind_manifest(
            base,
            (paths[key].parent, config.host.data_dir, *notebook_roots(config).values(), *shared),
            (key, room) if len(configs) > 1 else None,
        )
    result = ProcessConfig(paths, configs, root.web, shared)
    result.check_resources(configs)
    return result
