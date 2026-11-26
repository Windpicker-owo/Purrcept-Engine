"""为本机手机向导准备与提交 Phone 配置（复用共享原子 TOML 写入与滚动备份）。"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import tomlkit
from tomlkit.exceptions import ParseError
from tomlkit.items import AoT, Array, Table

from purrcept_engine.app.config import EngineConfig, WebSettings
from purrcept_engine.app.config_migration import save_toml_atomic
from purrcept_engine.app.phone_cli import initialize
from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.locking import InstanceLock
from purrcept_engine.plugins.phone.plugin import PhoneSettings


@dataclass(frozen=True, slots=True)
class PhoneSetupPlan:
    """只读预览的配置修改计划，原配置正文与待写入 TOML 隐藏在私有字段中。"""

    path: Path
    public_url: str
    invitation: Path
    certificate: Path
    private_key: Path
    data_dir: Path
    create_identity: bool
    original: bytes = field(repr=False)
    proposed: str = field(repr=False)


def candidate_addresses() -> tuple[str, ...]:
    """读取本机非回环 IPv4 候选地址列表。"""
    addresses: set[str] = set()
    for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        address = ipaddress.IPv4Address(item[4][0])
        if not (address.is_loopback or address.is_link_local or address.is_unspecified):
            addresses.add(str(address))
    return tuple(
        sorted(addresses, key=lambda value: (not ipaddress.ip_address(value).is_private, value))
    )


def prepare(
    path: Path, address: str, port: int, *, web: WebSettings | None = None
) -> PhoneSetupPlan:
    """读取有效 Engine 配置并生成预览计划，不修改磁盘文件或创建证书。"""
    path = path.resolve()
    original = path.read_bytes()
    try:
        text = original.decode("utf-8-sig")
        raw = tomllib.loads(text)
        config = EngineConfig.validate(raw, base_dir=path.parent, interpolate_env=True)
        document = tomlkit.parse(text)
    except (UnicodeError, tomllib.TOMLDecodeError, ParseError) as error:
        raise ConfigError(f"无法解析配置：{error}") from None

    address = address.strip()
    try:
        parsed_ip = ipaddress.ip_address(address)
    except ValueError:
        parsed_ip = None
    host = f"[{address}]" if parsed_ip is not None and parsed_ip.version == 6 else address
    try:
        url = urlsplit(f"https://{host}:{port}")
        valid_address = (
            address.lower() not in {"localhost", "localhost.localdomain"}
            and bool(address)
            and not any(c.isspace() for c in address)
            and not any(c in address for c in "/@?#\\")
            and url.hostname == address.lower()
            and url.port == port
            and 1 <= port <= 65535
            and not (
                parsed_ip is not None
                and (parsed_ip.is_loopback or parsed_ip.is_unspecified or parsed_ip.is_multicast)
            )
        )
    except ValueError:
        valid_address = False
    if not valid_address:
        raise ConfigError("请填写手机可访问的电脑地址；不要填写 localhost、协议、端口或路径。")
    listener = web or config.web
    if listener.enabled and port == listener.port:
        raise ConfigError("此端口已由 Engine WebUI 使用，请为手机选择其他端口，例如 8767。")

    matches = [index for index, plugin in enumerate(config.plugins) if plugin.entry == "phone"]
    if len(matches) > 1:
        raise ConfigError("存在多个 Phone 声明，请先保留一个明确的手机实例。")
    if not matches and any(plugin.instance_id == "phone" for plugin in config.plugins):
        raise ConfigError("phone 实例名已被其他插件占用，请先调整该实例名。")

    if matches:
        index = matches[0]
        settings = PhoneSettings.model_validate(config.plugins[index].configuration())
    else:
        index = None
        settings = PhoneSettings(
            public_url=f"https://{host}:{port}",
            certificate=Path(".purrcept/phone/phone-cert.pem"),
            private_key=Path(".purrcept/phone/phone-key.pem"),
        )
    certificate = _absolute(path.parent, settings.certificate)
    private_key = _absolute(path.parent, settings.private_key)
    if certificate.exists() != private_key.exists():
        raise ConfigError("已有 TLS 身份缺少证书或私钥；不会自动覆盖，请先恢复完整身份。")
    create_identity = not certificate.exists()
    if create_identity and (
        certificate.name != "phone-cert.pem"
        or private_key != certificate.with_name("phone-key.pem")
    ):
        raise ConfigError("自定义证书文件尚未准备好；请先提供完整身份，或使用默认 Phone 证书路径。")
    if not create_identity:
        _validate_identity(certificate, private_key)

    entries = document.item("plugins") if "plugins" in document else None
    if isinstance(entries, Array) and len(entries) == 0:
        del document["plugins"]
        entries = None
    if entries is None:
        entries = tomlkit.aot()
        document["plugins"] = entries
    if not isinstance(entries, AoT):
        raise ConfigError("插件数组不是可编辑的数组表；原文件未改动。")
    if index is None:
        selected = tomlkit.table()
        selected["instance_id"] = "phone"
        selected["entry"] = "phone"
        entries.insert(len(entries), selected)
    else:
        selected = entries[index]
    selected["enabled"] = True
    values = selected.item("config") if "config" in selected else None
    if values is None:
        values = tomlkit.table()
        selected["config"] = values
    if not isinstance(values, Table):
        raise ConfigError("Phone 配置不是标准配置表；原文件未改动。")
    for key, value in {
        "listen_host": "::" if parsed_ip is not None and parsed_ip.version == 6 else "0.0.0.0",
        "port": port,
        "public_url": f"https://{host}:{port}",
        "certificate": str(settings.certificate).replace("\\", "/"),
        "private_key": str(settings.private_key).replace("\\", "/"),
        "pairing_enabled": True,
        "invitation_file": str(settings.invitation_file).replace("\\", "/"),
    }.items():
        if key in ("certificate", "private_key", "invitation_file") and key in values:
            continue
        values[key] = value
    proposed = tomlkit.dumps(document)
    EngineConfig.validate(tomllib.loads(proposed), base_dir=path.parent, interpolate_env=True)
    return PhoneSetupPlan(
        path,
        f"https://{host}:{port}",
        _absolute(path.parent, settings.invitation_file),
        certificate,
        private_key,
        config.host.data_dir,
        create_identity,
        original,
        proposed,
    )


def apply(plan: PhoneSetupPlan, *, owner_data_dir: Path | None = None) -> Path:
    """校验版本后按需生成 TLS 证书，并通过共享原子写入/滚动备份更新配置文件。"""
    if owner_data_dir is not None and owner_data_dir.resolve() != plan.data_dir.resolve():
        raise ConfigError("配置的数据目录与当前宿主不一致，拒绝保存。")
    lock = InstanceLock(plan.data_dir) if owner_data_dir is None else None
    if lock is not None:
        lock.acquire()
    try:
        if plan.path.read_bytes() != plan.original:
            raise ConfigError("预览后配置已被修改；请重新读取后再保存。")
        if plan.create_identity:
            initialize(plan.certificate.parent, urlsplit(plan.public_url).hostname or "")
        else:
            _validate_identity(plan.certificate, plan.private_key)
        backup = save_toml_atomic(
            plan.path,
            plan.proposed,
            backup_dir=plan.data_dir / "config-backups",
            keep_backups=5,
            backup_tag=f"phone-{uuid4().hex[:8]}",
        )
        assert backup is not None
        return backup
    finally:
        if lock is not None:
            lock.release()


def _absolute(base: Path, path: Path) -> Path:
    return path if path.is_absolute() else base / path


def _validate_identity(certificate: Path, private_key: Path) -> None:
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, private_key, password=lambda: b"")
    except (OSError, ssl.SSLError) as error:
        raise ConfigError(f"已有证书和私钥无法配套使用：{error}") from None
