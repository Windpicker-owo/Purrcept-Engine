"""命令行入口：提供初始化向导、配置迁移与诊断、插件速查、数据库维护与宿主运行管理。"""

from __future__ import annotations

import os

# 在导入任何可能触及 LiteLLM 的子模块前启用本地价格表，避免干净环境启动时拉取 GitHub 卡顿。
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import argparse
import asyncio
import importlib.util
import json
import logging
import shutil
import signal
import sqlite3
import sys
import time
import traceback
from functools import partial
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from purrcept_engine.app.config import EngineConfig, LogLevel
from purrcept_engine.app.config_migration import (
    MigrationResult,
    migrate_config_file,
)
from purrcept_engine.app.host import EngineHost, HostSnapshot
from purrcept_engine.app.lifecycle import storage_retention_policy
from purrcept_engine.app.manifest import ProcessConfig, load_process_config
from purrcept_engine.app.onboarding import (
    find_config_placeholders,
    qq_filter_warnings,
    render_plugin_guide,
    run_interactive_init,
)
from purrcept_engine.app.stdin import ConsoleIngress, ConsoleLineReader
from purrcept_engine.domain.health import ComponentHealth
from purrcept_engine.errors import ConfigError, EngineError, StorageError
from purrcept_engine.infrastructure.logging import (
    CliLogging,
    console_logging,
    redact_secrets,
    subject_logging,
)

if TYPE_CHECKING:
    from purrcept_engine.app.web import WebServer

_PLUGIN_EXTRA_MODULES: dict[str, tuple[str, ...]] = {
    "qq": ("websockets",),
    "phone": ("starlette", "uvicorn", "cryptography", "qrcode", "websockets"),
    "browser": ("patchright",),
    "voice_input": ("sounddevice", "onnxruntime", "numpy", "websockets"),
    "live2d": ("websockets",),
}


def _is_interactive_tty() -> bool:
    isatty = getattr(sys.stdin, "isatty", None)
    return bool(callable(isatty) and isatty())


def _has_readable_stdin() -> bool:
    stream = sys.stdin
    if stream is None or getattr(stream, "closed", True):
        return False
    try:
        _ = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    return True


def _build_parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="TOML 配置文件路径（默认：purrcept.toml）",
    )
    shared.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="开启 DEBUG 级别详细日志与完整异常堆栈输出",
    )
    shared.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default=argparse.SUPPRESS,
        help="显式指定运行日志级别（覆盖配置文件中的 logging.level）",
    )

    parser = argparse.ArgumentParser(
        prog="purrcept-engine",
        description="Purrcept Engine 连续主体宿主命令行工具",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("purrcept.toml"),
        help="TOML 配置文件路径（默认：purrcept.toml）",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="开启 DEBUG 级别详细日志与完整异常堆栈输出",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default=None,
        help="显式指定运行日志级别（覆盖配置文件中的 logging.level）",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser(
        "init",
        parents=[shared],
        help="通过交互式向导或完整模板生成 purrcept.toml",
    )
    init_parser.add_argument(
        "--template",
        action="store_true",
        help="跳过交互式问答，直接写出带完整中文注释的模板文件",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="目标文件已存在时，先备份原文件再覆盖生成",
    )

    check_parser = subparsers.add_parser(
        "check",
        parents=[shared],
        help="检查配置迁移状态、校验配置与插件依赖（不连接外部模型）",
    )
    check_parser.add_argument(
        "--migrate",
        action="store_true",
        help="如检测到旧版 v1 配置，先自动备份并迁移至 v2 再校验",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        parents=[shared],
        help="全面诊断运行环境、插件依赖、外部工具、配置占位符与 SQLite 数据库健康",
    )
    doctor_parser.add_argument(
        "--probe",
        action="store_true",
        help="向已配置的模型接口发送轻量 HTTP 连通性探测（5 秒超时）",
    )

    migrate_parser = subparsers.add_parser(
        "migrate",
        parents=[shared],
        help="将旧版 v1 配置文件平滑升级至 schema_version = 2（保留注释并自动备份）",
    )
    migrate_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅预览迁移改动与提示，不修改磁盘文件",
    )

    plugins_parser = subparsers.add_parser(
        "plugins",
        parents=[shared],
        help="查看内置插件清单或指定插件的配置片段",
    )
    plugins_parser.add_argument(
        "name",
        nargs="?",
        default=None,
        help="指定插件入口名（例如 qq、notebook、live2d）",
    )

    subparsers.add_parser(
        "catalog",
        parents=[shared],
        help="打印当前配置冻结后的世界能力目录",
    )

    subparsers.add_parser(
        "run",
        parents=[shared],
        help="启动连续主体宿主（自动备份并迁移旧配置，必要时自动升级旧版数据库）",
    )

    db_parser = subparsers.add_parser(
        "db",
        parents=[shared],
        help="离线维护 SQLite 数据库（check / stats / clean / vacuum / migrate）",
    )
    db_parser.add_argument(
        "action",
        choices=("check", "stats", "clean", "vacuum", "migrate"),
        help="数据库维护操作",
    )
    db_parser.add_argument(
        "subject",
        nargs="?",
        default=None,
        help="多主体清单下指定目标主体 ID",
    )
    db_parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="直接指定已有数据目录，无需读取配置文件",
    )

    return parser


def _print_migration_result(result: MigrationResult, *, dry_run: bool) -> None:
    prefix = "[预览] " if dry_run else ""
    for item in (result, *result.child_results):
        if item.changes:
            backup_note = f"（已备份至 {item.backup_path}）" if item.backup_path else ""
            print(f"{prefix}{item.path}：v{item.from_version} -> v{item.to_version}{backup_note}")
            for change in item.changes:
                print(f"  - {change}")
        for warning in item.warnings:
            print(f"  ! 提示：{warning}")


def _cmd_init(config_path: Path, *, template: bool, force: bool) -> int:
    if config_path.exists() and not force:
        raise FileExistsError(str(config_path))
    use_wizard = _is_interactive_tty() and not template
    content = (
        run_interactive_init(config_path)
        if use_wizard
        else files("purrcept_engine.app").joinpath("default.toml").read_bytes()
    )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.exists() and force:
        backup = config_path.with_name(f"{config_path.name}.bak-{int(time.time())}")
        config_path.replace(backup)
        print(f"已将原有配置备份至 {backup}。")
    with config_path.open("xb") as output:
        output.write(content)
    if use_wizard:
        print(
            f"\n配置已生成：{config_path}\n"
            f"下一步：\n"
            f"  1. 校验配置：uv run purrcept-engine --config {config_path} check\n"
            f"  2. 启动运行：uv run purrcept-engine --config {config_path} run"
        )
    else:
        print(
            f"配置模板已写入 {config_path}。\n"
            "请编辑文件中的 [models.main]，或运行 `purrcept-engine plugins` 查看各插件配置说明。"
        )
    return 0


def _cmd_check(config_path: Path, *, migrate: bool) -> int:
    migration = migrate_config_file(config_path, dry_run=not migrate, recursive=True)
    if migration.migrated and not migrate:
        print(f"检测到旧版配置（{config_path}）需要升级至 schema_version = 2：")
        _print_migration_result(migration, dry_run=True)
        print(
            "\n当前未修改文件。请运行 `purrcept-engine migrate` "
            "或 `purrcept-engine check --migrate` 自动备份并升级。"
        )
        return 1
    if migration.migrated and migrate:
        _print_migration_result(migration, dry_run=False)
    process = load_process_config(config_path)
    warnings: list[str] = []
    for key, config in process.subjects.items():
        EngineHost(config)
        prefix = f"[{key}] " if len(process.subjects) > 1 else ""
        warnings.extend(prefix + item for item in find_config_placeholders(config))
        warnings.extend(prefix + item for item in qq_filter_warnings(config))
    print(f"配置校验通过（{config_path}）：模型引用、插件声明与本地依赖均正常。")
    if warnings:
        print("请核对以下配置：")
        for item in warnings:
            print(f"  ! {item}")
    return 0


def _cmd_migrate(config_path: Path, *, dry_run: bool) -> int:
    result = migrate_config_file(config_path, dry_run=dry_run, recursive=True)
    if not result.migrated:
        print(f"配置已是最新版本（schema_version = 2），无需迁移：{config_path}")
        return 0
    _print_migration_result(result, dry_run=dry_run)
    if dry_run:
        print("以上为预览结果，原文件未修改。去掉 `--dry-run` 即可执行带备份的迁移。")
    else:
        print("配置迁移已完成。")
    return 0


def _cmd_db(
    config_path: Path,
    *,
    action: str,
    subject: str | None,
    data_dir_arg: Path | None,
) -> int:
    from purrcept_engine.infrastructure.sqlite.maintenance import DEFAULT_RETENTION_POLICY
    from purrcept_engine.infrastructure.sqlite.maintenance_cli import maintain

    selected: EngineConfig | None = None
    if data_dir_arg is not None:
        data_dir = data_dir_arg.resolve()
    else:
        process = load_process_config(config_path)
        key = subject or (next(iter(process.subjects)) if len(process.subjects) == 1 else None)
        if key not in process.subjects:
            raise ConfigError(f"请在 `db {action}` 后指定主体 ID：{', '.join(process.subjects)}")
        selected = process.subjects[key]
        data_dir = selected.host.data_dir
    policy = (
        DEFAULT_RETENTION_POLICY if selected is None else storage_retention_policy(selected.storage)
    )
    result = maintain(data_dir, f"db-{action}", policy=policy)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _format_bytes(size: int) -> str:
    if size >= 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024 * 1024):.2f} GiB"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.2f} MiB"
    if size >= 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size} B"


def _probe_model_endpoints(process: ProcessConfig) -> list[tuple[str, str]]:
    """对配置中显式声明的 HTTP(S) 模型端点执行 5 秒连通性探测（不消耗模型 token）。"""
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for subject_id, config in process.subjects.items():
        prefix = f"[{subject_id}] " if len(process.subjects) > 1 else ""
        for name, model in config.models.items():
            base = model.api_base
            if not base:
                results.append(("WARN", f"{prefix}models.{name}: 未设置 api_base，跳过端点探测"))
                continue
            target = base.rstrip("/")
            if target in seen:
                continue
            seen.add(target)
            probe_url = target + "/models" if target.endswith("/v1") else target
            headers: dict[str, str] = {}
            key = model.api_key.get_secret_value().strip()
            if key and key != "local-no-auth" and not key.startswith("replace-with-"):
                headers["Authorization"] = f"Bearer {key}"
            try:
                with httpx.Client(timeout=5.0, proxy=model.proxy, follow_redirects=False) as client:
                    response = client.get(probe_url, headers=headers)
                if response.status_code < 500:
                    results.append(
                        (
                            "OK",
                            f"{prefix}models.{name} 端点可达"
                            f"（HTTP {response.status_code}：{probe_url}）",
                        )
                    )
                else:
                    results.append(
                        (
                            "WARN",
                            f"{prefix}models.{name} 端点返回服务端错误"
                            f"（HTTP {response.status_code}：{probe_url}）",
                        )
                    )
            except Exception as error:
                results.append(
                    (
                        "FAIL",
                        f"{prefix}models.{name} 端点探测失败（{probe_url}）："
                        f"{redact_secrets(str(error))}",
                    )
                )
    return results


def _cmd_doctor(config_path: Path, *, probe: bool) -> int:
    from purrcept_engine.infrastructure.sqlite.maintenance import check_database
    from purrcept_engine.infrastructure.sqlite.schema import APPLICATION_ID, FORMAT_VERSION

    checks: list[tuple[str, str]] = []

    py_ver = sys.version_info
    py_label = f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}"
    if py_ver >= (3, 12):
        checks.append(("OK", f"Python 版本：{py_label}"))
    else:
        checks.append(("FAIL", f"Python 版本过低：{py_label}（需要 >= 3.12）"))

    if sys.platform == "win32":
        if importlib.util.find_spec("tzdata") is not None:
            checks.append(("OK", "Windows 时区数据 tzdata 已安装"))
        else:
            checks.append(("WARN", "未检测到 tzdata，Clock/Meme 等时区功能可能不可用"))
    else:
        checks.append(("OK", f"运行平台：{sys.platform}"))
        if not Path("/proc/self/stat").is_file():
            checks.append(("FAIL", "行动 Worker 监督需要可读的 /proc/self/stat"))

    for binary in ("ffmpeg", "ffplay"):
        found = shutil.which(binary)
        if found:
            checks.append(("OK", f"外部工具 {binary}: {found}"))
        else:
            checks.append(("WARN", f"未在 PATH 中找到 {binary}（语音合成播放与调音室依赖该工具）"))

    if not config_path.is_file():
        checks.append(
            ("FAIL", f"配置文件不存在：{config_path}（可运行 `purrcept-engine init` 生成）")
        )
        _print_doctor_report(checks)
        return 1

    try:
        migration = migrate_config_file(config_path, dry_run=True, recursive=True)
        if migration.migrated:
            checks.append(
                (
                    "WARN",
                    f"配置文件 {config_path} 为旧版 v{migration.from_version}，"
                    "建议运行 `purrcept-engine migrate` 升级至 v2",
                )
            )
    except ConfigError as error:
        checks.append(("FAIL", f"配置预检失败：{error}"))
        _print_doctor_report(checks)
        return 1

    try:
        process = load_process_config(config_path)
    except ConfigError as error:
        checks.append(("FAIL", f"配置校验失败：{error}"))
        _print_doctor_report(checks)
        return 1

    checks.append(("OK", f"配置校验通过：{config_path}（共 {len(process.subjects)} 个主体）"))

    if process.web.enabled:
        missing_web = [m for m in ("starlette", "uvicorn") if importlib.util.find_spec(m) is None]
        if missing_web:
            checks.append(
                (
                    "FAIL",
                    f"已启用 WebUI 但缺少依赖：{', '.join(missing_web)}（请安装 web extra）",
                )
            )
        else:
            checks.append(("OK", f"WebUI 依赖齐全（端口 {process.web.port}）"))

    for key, config in process.subjects.items():
        prefix = f"[{key}] " if len(process.subjects) > 1 else ""
        for plugin in config.plugins:
            if not plugin.enabled:
                continue
            if sys.platform == "linux" and plugin.entry == "computer":
                if not shutil.which("bash"):
                    checks.append(("FAIL", f"{prefix}computer 默认 Shell 需要安装 bash"))
                if not Path(f"/proc/self/task/{os.getpid()}/children").is_file():
                    checks.append(("FAIL", f"{prefix}computer 命令监督需要 /proc 进程子项列表"))
            required = _PLUGIN_EXTRA_MODULES.get(plugin.entry, ())
            missing = [mod for mod in required if importlib.util.find_spec(mod) is None]
            if missing:
                checks.append(
                    (
                        "FAIL",
                        f"{prefix}插件 {plugin.instance_id} ({plugin.entry}) 缺少依赖："
                        f"{', '.join(missing)}",
                    )
                )
        try:
            EngineHost(config)
            checks.append(("OK", f"{prefix}插件声明与能力目录校验通过"))
        except ConfigError as error:
            checks.append(("FAIL", f"{prefix}插件声明校验失败：{error}"))

        checks.extend(("WARN", prefix + item) for item in qq_filter_warnings(config))
        placeholders = find_config_placeholders(config)
        if placeholders:
            for item in placeholders:
                checks.append(("WARN", f"{prefix}{item}"))
        else:
            checks.append(("OK", f"{prefix}未发现未替换的模板占位值"))

        db_path = config.host.data_dir / "engine.sqlite3"
        if not db_path.is_file():
            checks.append(
                ("OK", f"{prefix}数据库尚未创建（首次启动时将自动创建 v{FORMAT_VERSION}）")
            )
        else:
            db_size = db_path.stat().st_size
            wal_path = db_path.with_name(db_path.name + "-wal")
            wal_size = wal_path.stat().st_size if wal_path.is_file() else 0
            try:
                conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
                try:
                    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
                    user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    if app_id != APPLICATION_ID:
                        checks.append(
                            ("FAIL", f"{prefix}数据库文件不是有效的 Engine 格式：{db_path}")
                        )
                    else:
                        check_database(conn)
                        if user_ver == FORMAT_VERSION:
                            checks.append(
                                (
                                    "OK",
                                    f"{prefix}SQLite 数据库健康（v{user_ver}，"
                                    f"主文件 {_format_bytes(db_size)}，"
                                    f"WAL {_format_bytes(wal_size)}）",
                                )
                            )
                        else:
                            checks.append(
                                (
                                    "WARN",
                                    f"{prefix}SQLite 数据库为旧格式 v{user_ver}"
                                    f"（当前 v{FORMAT_VERSION}，大小 {_format_bytes(db_size)}；"
                                    "可运行 `purrcept-engine db migrate` 或直接启动自动备份迁移）",
                                )
                            )
                finally:
                    conn.close()
            except (sqlite3.Error, StorageError, OSError) as error:
                checks.append(("FAIL", f"{prefix}SQLite 完整性检查失败：{error}"))

    if probe:
        checks.extend(_probe_model_endpoints(process))

    _print_doctor_report(checks)
    return 1 if any(level == "FAIL" for level, _ in checks) else 0


def _print_doctor_report(checks: list[tuple[str, str]]) -> None:
    print("Purrcept Engine 环境与配置诊断报告：")
    for level, message in checks:
        print(f"  [{level:<4}] {message}")
    fails = sum(1 for level, _ in checks if level == "FAIL")
    warns = sum(1 for level, _ in checks if level == "WARN")
    print(f"诊断完成：{len(checks)} 项检查，{fails} 项失败，{warns} 项提醒。")


def main() -> int:
    """解析命令行参数并执行对应子命令，返回进程退出码。"""
    parser = _build_parser()
    args = parser.parse_args()
    config_path: Path = args.config
    debug: bool = bool(args.debug)
    cli_level: LogLevel | None = "DEBUG" if debug else args.log_level

    try:
        if args.command == "plugins":
            print(render_plugin_guide(args.name))
            return 0
        if args.command == "init":
            return _cmd_init(config_path, template=bool(args.template), force=bool(args.force))
        if args.command == "check":
            return _cmd_check(config_path, migrate=bool(args.migrate))
        if args.command == "migrate":
            return _cmd_migrate(config_path, dry_run=bool(args.dry_run))
        if args.command == "doctor":
            return _cmd_doctor(config_path, probe=bool(args.probe))
        if args.command == "db":
            return _cmd_db(
                config_path,
                action=args.action,
                subject=args.subject,
                data_dir_arg=args.data_dir,
            )
        if args.command == "catalog":
            process = load_process_config(config_path)
            for key, config in process.subjects.items():
                host = EngineHost(config)
                if len(process.subjects) > 1:
                    print(f"[{key}]")
                print(f"目录版本：{host.catalog.version}\n{host.catalog.instructions}")
            return 0
        if args.command == "run":
            initial_level: LogLevel = cli_level or "INFO"
            with console_logging(level=initial_level):
                asyncio.run(_run(config_path, level_override=cli_level))
            return 0
    except (ConfigError, EngineError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except FileExistsError:
        print(
            f"目标配置文件 {config_path} 已存在（如需备份并重新生成，请加 `--force`；"
            "或另选 `--config` 路径）。",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("\n操作已取消。", file=sys.stderr)
        return 130
    except (Exception, BaseExceptionGroup) as error:
        detail = redact_secrets(str(error)).strip()
        summary = f"{type(error).__name__}: {detail}" if detail else type(error).__name__
        print(f"Engine 运行异常退出（{summary}）。", file=sys.stderr)
        if debug:
            print(redact_secrets(traceback.format_exc()), file=sys.stderr)
        return 1
    return 0


async def _run(config_path: Path, *, level_override: LogLevel | None = None) -> None:
    """加载配置（旧版自动备份迁移）并常驻运行宿主，处理 Ctrl+C 优雅关闭与二次信号强退。"""
    started = time.perf_counter()
    process = load_process_config(config_path, auto_migrate=True)
    multiple = len(process.subjects) > 1
    effective_level = min(
        logging.getLevelNamesMapping()[level_override or c.logging.level]
        for c in process.subjects.values()
    )
    package = logging.getLogger("purrcept_engine")
    package.setLevel(effective_level)
    for handler in package.handlers:
        handler.setLevel(effective_level)

    timings = {"configuration": (time.perf_counter() - started) * 1000}
    logging.getLogger(__name__).info(
        "配置已加载。", extra={"stage": "configuration", "duration_ms": timings["configuration"]}
    )
    declaration_times: dict[str, float] = {}
    logs: dict[str, CliLogging] = {}
    hosts: dict[str, EngineHost] = {}
    logger = logging.getLogger(__name__)

    def acquired(key: str, data_dir: Path) -> None:
        settings = process.subjects[key].logging
        try:
            log = logs[key] = CliLogging.open(
                data_dir,
                retention_days=settings.retention_days,
                max_bytes=settings.max_bytes,
                max_files=settings.max_files,
                level=level_override or settings.level,
                include_console=False,
                subject_id=key,
            )
            for stage, duration in {
                **timings,
                "plugin_declarations": declaration_times[key],
            }.items():
                log.record_startup_phase(stage, duration)
        except (OSError, UnicodeError):
            logger.exception("日志文件初始化失败，本次仅输出终端日志。")

    for key, config in process.subjects.items():
        declared = time.perf_counter()
        with subject_logging(key):
            if multiple:
                hosts[key] = EngineHost(
                    config,
                    on_data_dir_acquired=partial(acquired, key),
                    console_output=lambda text, key=key: print(f"[{key}] {text}", flush=True),
                )
            else:
                hosts[key] = EngineHost(config, on_data_dir_acquired=partial(acquired, key))
            declaration_times[key] = (time.perf_counter() - declared) * 1000
            logger.info(
                "已校验插件声明。",
                extra={"stage": "plugin_declarations", "duration_ms": declaration_times[key]},
            )
    loop = asyncio.get_running_loop()
    requested = asyncio.Event()
    signalled = False

    def request_close(signum: int, frame: object) -> None:
        nonlocal signalled
        del signum, frame
        if signalled:
            os._exit(130)
        signalled = True
        print("正在关闭 Engine（再次按 Ctrl+C 将立即强制退出）…", flush=True)
        loop.call_soon_threadsafe(requested.set)

    previous = signal.signal(signal.SIGINT, request_close)
    previous_term = signal.signal(signal.SIGTERM, request_close)
    ingress: ConsoleIngress | None = None
    web: WebServer | None = None
    maintenance: list[asyncio.Task[None]] = []
    observers: set[asyncio.Task[bool | None]] = set()

    async def start_subject(key: str, host: EngineHost) -> None:
        with subject_logging(key):
            await host.start()
            if key in logs:
                maintenance.append(asyncio.create_task(_maintain_logs(logs[key], requested)))
            identity = host.query().instance_id
            print(
                f"Engine 已就绪（实例 {identity}）。"
                if not multiple
                else f"[{key}] Engine 已就绪（实例 {identity}）。",
                flush=True,
            )

    async def close_subject(key: str, host: EngineHost) -> HostSnapshot:
        with subject_logging(key):
            return await host.close()

    starting: dict[asyncio.Task[None], str] = {}
    try:
        if process.web.enabled:
            from purrcept_engine.app.web import WebServer

            web = WebServer(hosts, port=process.web.port, process=process)
            web_started = time.perf_counter()
            await web.start()
            timings["web"] = (time.perf_counter() - web_started) * 1000
            print(f"本机面板：{web.url}", flush=True)

        enabled = {key: host for key, host in hosts.items() if process.subjects[key].console}

        observers.add(asyncio.create_task(requested.wait()))
        starting = {
            asyncio.create_task(start_subject(key, host)): key for key, host in hosts.items()
        }
        failures: list[BaseException] = []
        while starting:
            done, _ = await asyncio.wait(
                [*starting, *observers], return_when=asyncio.FIRST_COMPLETED
            )
            for observer in observers.intersection(done):
                await observer
                return
            for task in list(starting):
                if task not in done:
                    continue
                key = starting.pop(task)
                try:
                    await task
                except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
                    with subject_logging(key):
                        logger.exception("主体启动失败。")
                    if not multiple:
                        raise
                    failures.append(error)
        if len(failures) == len(hosts):
            raise BaseExceptionGroup("宿主启动失败。", failures)
        if enabled and _has_readable_stdin():
            limit = max(
                process.subjects[key].execution.pending_input_bytes
                + (len(key) + 2 if multiple else 0)
                for key in enabled
            )
            if multiple:
                print(f"输入 @主体ID 消息（{', '.join(enabled)}），按 Ctrl+C 退出。", flush=True)
            else:
                print("直接输入文字回车即可发送刺激；按 Ctrl+C 退出。", flush=True)
            with subject_logging(None if multiple else next(iter(enabled))):
                ingress = ConsoleIngress(
                    enabled if multiple else next(iter(enabled.values())),
                    ConsoleLineReader(sys.stdin, max_bytes=limit),
                )
                ingress.start()
            observers.add(asyncio.create_task(ingress.wait_failed()))

        done, _ = await asyncio.wait(observers, return_when=asyncio.FIRST_COMPLETED)
        for observer in done:
            await observer
    except BaseException as error:
        if not isinstance(error, asyncio.CancelledError):
            ComponentHealth("cli").fail(error)
        raise
    finally:
        try:
            for observer in observers:
                observer.cancel()
            if observers:
                await asyncio.gather(*observers, return_exceptions=True)
            if ingress is not None:
                await ingress.close()
            try:
                closes = [close_subject(key, host) for key, host in hosts.items()]
                if web is not None:
                    results = await asyncio.gather(*closes, web.close(), return_exceptions=True)
                else:
                    results = await asyncio.gather(*closes, return_exceptions=True)
                errors = [result for result in results if isinstance(result, BaseException)]
                for (key, host), snapshot in zip(hosts.items(), results, strict=False):
                    if isinstance(snapshot, BaseException):
                        continue
                    if not isinstance(snapshot, HostSnapshot):
                        raise TypeError("宿主关闭没有返回生命周期快照。")
                    if snapshot.phase != "closed":
                        print(
                            f"[{key}] 关闭未完成：{', '.join(snapshot.pending_resources)}。",
                            flush=True,
                        )
                        with subject_logging(key):
                            try:
                                await host.wait_closed()
                            except (Exception, BaseExceptionGroup) as error:
                                if not multiple and not errors:
                                    raise
                                errors.append(error)
                if errors:
                    raise BaseExceptionGroup("应用接入与宿主收尾失败。", errors)
            except (Exception, BaseExceptionGroup) as failure:
                ComponentHealth("shutdown").fail(failure)
                pending = [
                    f"{key}/{item}"
                    for key, host in hosts.items()
                    for item in host.query().pending_resources
                ]
                if pending:
                    print(
                        f"关闭失败，仍占用：{', '.join(pending)}。"
                        "再次 Ctrl+C 将强制退出本 Engine 进程。",
                        flush=True,
                    )
                    await asyncio.Future[None]()
                raise
        finally:
            try:
                requested.set()
                for task, key in starting.items():
                    try:
                        await task
                    except (Exception, BaseExceptionGroup, asyncio.CancelledError):
                        with subject_logging(key):
                            logger.exception("收尾期间主体启动失败。")
                await asyncio.gather(*maintenance)
            finally:
                try:
                    for log in logs.values():
                        log.close()
                finally:
                    signal.signal(signal.SIGINT, previous)
                    signal.signal(signal.SIGTERM, previous_term)


async def _maintain_logs(logs: CliLogging, stopped: asyncio.Event) -> None:
    """后台定期清理过期日志文件。"""
    while not stopped.is_set():
        try:
            result = logs.cleanup()
            delay = 1.0 if result.has_more else 3600.0
        except (OSError, UnicodeError) as error:
            print(f"日志文件定期清理失败：{error}", file=sys.stderr)
            delay = 3600.0
        try:
            async with asyncio.timeout(delay):
                await stopped.wait()
        except TimeoutError:
            continue
