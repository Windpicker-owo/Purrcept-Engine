"""电脑纯配置与连接、感知、文本文件及命令能力，真实驱动只由显式connect创建。

电脑是主体下的设备父节点，浏览器作为独立子应用由自己的工厂装配。react
及旧宿主租约/内部配置入口不进入目录。测试通过make_factory注入离线驱动，
Windows 默认使用独立采集进程，Linux 和显式关闭桌面的实例仅装配文件与命令。
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from purrcept_engine.errors import ConfigError
from purrcept_engine.plugin_system import (
    CallContext,
    CallOutcome,
    CapabilityDeclaration,
    CapabilityInputError,
    DevicePanel,
    FunctionCapability,
    ObjectDeclaration,
    PanelControl,
    PluginBlueprint,
    PluginFactory,
    PluginPorts,
    PluginRuntime,
    PreviewFrame,
    typed_factory,
)
from purrcept_engine.plugins.computer.command import (
    CommandParameters,
    CommandTaskParameters,
)
from purrcept_engine.plugins.computer.desktop import catalog as desktop_catalog
from purrcept_engine.plugins.computer.desktop.driver import CuaWorker, DesktopDriver
from purrcept_engine.plugins.computer.desktop.parameters import Mode, Parameters
from purrcept_engine.plugins.computer.desktop.session import DesktopSession
from purrcept_engine.plugins.computer.driver import ComputerDriver
from purrcept_engine.plugins.computer.files import (
    EditFile,
    FileParameters,
    ListDir,
    ReadFile,
    SearchFiles,
    WriteFile,
)
from purrcept_engine.plugins.computer.models import ComputerError, ObservationPolicy, Target
from purrcept_engine.plugins.computer.runtime import ComputerRuntime, load_policy


class ComputerSettings(BaseModel):
    """本机设备路径与业务偏好位置，不建立人员身份或隐式连接。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    computer_id: str = Field(default="computer", pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    label: str = Field(default="宿主实体机", min_length=1, pattern=r"\S")
    cua_mode: Mode = Field(default="off", description="CUA 权限上限，与原生连续采集分别配置。")
    desktop: bool | None = Field(default=None, description="启用桌面采集，默认按驱动可用性装配。")
    preferences: Path = Field(default=Path(".purrcept/computer.json"), strict=False)
    screenshot_dir: Path = Field(default=Path(".purrcept/computer-screenshots"), strict=False)


class _Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Empty(_Parameters):
    pass


class _Screenshot(_Parameters):
    target: Target | None = Field(default=None, description="foreground_monitor、monitor或window。")
    monitor_id: str | None = Field(default=None, description="monitor目标的Windows显示器设备名。")


class _Observe(_Parameters):
    operation: Literal["start", "pause", "status"] = "status"


def make_factory(
    driver_factory: Callable[[], ComputerDriver] | None,
    *,
    cua_factory: Callable[[], DesktopDriver] = CuaWorker,
) -> PluginFactory:
    """按同一生产契约注入实际驱动，调用方不取得主体或任意数据库。

    Args:
        driver_factory: 可选的原生采集驱动工厂。
        cua_factory: 每次显式连接独占的窗口驱动工厂，测试可注入离线实现。

    Returns:
        接收实例身份、原始配置及基准目录的纯配置工厂。
    """

    def declare(instance_id: str, settings: ComputerSettings, base_dir: Path) -> PluginBlueprint:
        """解析已校验配置，生成对象、能力和资源构造声明。"""
        # 声明和运行时共用同一选择，不能让目录或设备面板发布无法执行的桌面能力。
        if settings.desktop and driver_factory is None:
            raise ConfigError("当前平台没有桌面采集驱动，请关闭 computer.desktop。")
        capture = driver_factory if settings.desktop is not False else None
        preferences = settings.preferences
        if not preferences.is_absolute():
            preferences = base_dir / preferences
        screenshot_dir = settings.screenshot_dir
        if not screenshot_dir.is_absolute():
            screenshot_dir = base_dir / screenshot_dir
        object_id, path = instance_id + ":computer", "me." + settings.computer_id
        cua_enabled = settings.cua_mode != "off"
        desktop_id = instance_id + ":desktop"
        desktop_objects = (
            (ObjectDeclaration(desktop_id, "desktop", "窗口观察与操作", object_id),)
            if cua_enabled
            else ()
        )
        cua_tools = (
            desktop_catalog.declarations(desktop_id, settings.cua_mode) if cua_enabled else ()
        )
        status = CapabilityDeclaration(
            instance_id + ":computer.status",
            object_id,
            "status",
            "查询电脑连接及观察状态。",
            _Empty,
            20.0,
            f"await {path}.status()",
            concurrency="parallel",
        )
        connect = CapabilityDeclaration(
            instance_id + ":computer.connect",
            object_id,
            "connect",
            "连接运行 Engine 的真实宿主电脑，以当前账号权限访问。",
            _Empty,
            25.0,
            f"await {path}.connect()",
            "操作前须显式连接，重复连接复用当前会话。",
        )
        disconnect = CapabilityDeclaration(
            instance_id + ":computer.disconnect",
            object_id,
            "disconnect",
            "断开宿主实体机并撤销连续观察。",
            _Empty,
            20.0,
            f"await {path}.disconnect()",
            "停止感知，撤销未发布的文件写入并终止在途及后台托管命令的进程树。",
            control=True,
        )
        foreground = CapabilityDeclaration(
            instance_id + ":computer.foreground",
            object_id,
            "foreground",
            "读取已连接宿主实体机的前台窗口、进程与显示器。",
            _Empty,
            20.0,
            f"await {path}.foreground()",
            "不隐式连接，不自动取图。",
        )
        screenshot = CapabilityDeclaration(
            instance_id + ":computer.screenshot",
            object_id,
            "screenshot",
            "取得已连接宿主实体机的当前截图，保存 JPEG 文件并交付原生图像。",
            _Screenshot,
            20.0,
            f'await {path}.screenshot(target="foreground_monitor")',
            "target=monitor时必须提供monitor_id；单次截图保留原始分辨率。"
            "回执 path 可交给 QQ send 的 images 或 files；自定义保存目录须在 QQ 媒体允许目录内。"
            "保存失败仍保留已取得图像和 evidence_ref，但不能声称文件已保存。",
        )
        observe = CapabilityDeclaration(
            instance_id + ":computer.observe",
            object_id,
            "observe",
            "开始、暂停或查询已连接宿主实体机的连续观察。",
            _Observe,
            20.0,
            f'await {path}.observe(operation="start")',
            "start创建新观察代次；pause暂停；status不采集。失败后须明确start继续。",
            control=True,
        )
        file_usage = "需先连接，按当前账号权限访问本机绝对路径或相对主配置目录的路径。"
        read_file = CapabilityDeclaration(
            instance_id + ":computer.read_file",
            object_id,
            "read_file",
            "分段读取文本，返回原文 content、整文件 SHA-256 版本 version 和 bytes。",
            ReadFile,
            30.0,
            f'file = await {path}.read_file(path="config.toml")',
            file_usage + "单文件最多 8 MiB，默认 UTF-8，自动识别 BOM。limit 按行计，单页至多 "
            "131072 字符。truncated 时用 next_offset 和 next_column 续读。"
            "行动内可用 file.content 做判断，显式 return 查看正文。",
        )
        write_file = CapabilityDeclaration(
            instance_id + ":computer.write_file",
            object_id,
            "write_file",
            "新建或按版本完整覆盖文本文件，返回 created、changed、bytes 和新 version。",
            WriteFile,
            30.0,
            f'await {path}.write_file(path="result.txt", content="完成")',
            file_usage + "父目录须存在。省略 expected_version 仅新建，覆盖需先读取并传入版本。"
            "完整写入采用指定编码和正文中的换行，局部修改优先 edit_file。",
            concurrency="target_serial",
        )
        edit_file = CapabilityDeclaration(
            instance_id + ":computer.edit_file",
            object_id,
            "edit_file",
            "按读取版本精确替换文本，保留原编码和换行，返回 changed、replacements 和新 version。",
            EditFile,
            30.0,
            f'file = await {path}.read_file(path="config.toml")\n'
            'if "debug = true" in file.content:\n'
            f'    return await {path}.edit_file(path=file.path, old_text="debug = true", '
            'new_text="debug = false", expected_version=file.version)',
            file_usage + "old_text 必须非空、含原始空白和换行，多个匹配须明确 replace_all=True。"
            "非默认编码传读取时的 encoding，版本冲突后重新读取。",
            concurrency="target_serial",
        )
        list_dir = CapabilityDeclaration(
            instance_id + ":computer.list_dir",
            object_id,
            "list_dir",
            "列出目录直接子项 entries，含 path、name、type、bytes。",
            ListDir,
            30.0,
            f'return await {path}.list_dir(path=".")',
            file_usage + "offset 从 0 开始，按 next_offset 翻页。skipped 表示跳过数，"
            "scan_limit_reached 表示扫描不完整。",
        )
        search_files = CapabilityDeclaration(
            instance_id + ":computer.search_files",
            object_id,
            "search_files",
            "递归按文件名通配符和可选字面量查找，返回 matches，内容命中含行号 line 和 snippet。",
            SearchFiles,
            30.0,
            f'return await {path}.search_files(path="src", pattern="*.py", query="def ")',
            file_usage + "pattern 匹配文件名，默认忽略大小写。line 从 1 开始。"
            "按 next_offset 续查。跳过链接和不可读项，skipped 为跳过数。"
            "扫描上限 2 万项或 64 MiB，scan_limit_reached 时缩小路径。复杂匹配可读后用 re。",
        )
        if sys.platform == "win32":
            shell_description = "默认 PowerShell，可选 WSL2 Bash"
            shell_example = (
                f'await {path}.command(command="pwd", shell="wsl", distro="Ubuntu", cwd="~")'
            )
            shell_usage = (
                '默认 PowerShell，例如 command="Get-ChildItem"。shell="wsl" 使用 Bash，'
                "可用 distro 指定已安装的发行版，省略时使用 WSL 默认发行版。"
                "cwd 默认主配置目录，Windows 相对路径沿该目录解析；WSL 也接受 /、~ 和 ~/ 子目录。"
            )
        else:
            shell_description = "默认 Bash，可选 sh"
            shell_example = f'await {path}.command(command="pwd")'
            shell_usage = "cwd 默认主配置目录，相对路径沿该目录解析，支持 ~ 和 ~/ 子目录。"
        command = CapabilityDeclaration(
            instance_id + ":computer.command",
            object_id,
            "command",
            f"在已连接电脑上运行非交互脚本，{shell_description}，支持前台或后台托管。",
            CommandParameters,
            310.0,
            shell_example,
            "文件读写、修改和查找优先用内置文件能力，构建和运行程序可用命令。"
            "具备当前账号的真实文件、程序和网络权限，继承宿主环境。"
            f"{shell_usage}"
            "每次调用使用独立 shell。"
            "同步模式返回 exit_code、stdout、stderr 和截断标记；非零退出为失败，"
            "超时或断开终止托管的进程树并返回 unknown。"
            "传入 background=True 可托管运行下载、构建等长时任务并立即返回 task_id，配合 label、"
            "max_runtime_seconds（1–86400 秒）与 notify_on_exit（结束后自动唤醒主脑），再由 "
            f"{path}.command_task 列出、读取输出或终止任务。",
            concurrency="target_serial",
        )
        command_task = CapabilityDeclaration(
            instance_id + ":computer.command_task",
            object_id,
            "command_task",
            "列出、查看输出进度或终止宿主后台托管命令任务。",
            CommandTaskParameters,
            70.0,
            f'await {path}.command_task(operation="read", task_id="...", tail_bytes=8192)',
            'operation="list" 返回全部运行中与近期已结束后台任务摘要；'
            'operation="read" 必填 task_id，默认返回末尾 tail_bytes（并附 next_stdout_offset/'
            "next_stderr_offset），传 stdout_offset/stderr_offset 可增量续读，传 wait_seconds"
            "（0–60）可短暂等待完成再返回；"
            'operation="stop" 必填 task_id，立即终止整棵后台进程树并回收资源。',
            concurrency="parallel",
        )

        async def build(ports: PluginPorts) -> PluginRuntime:
            """借用本实例的有限端口，创建能力实现与插件资源所有者。"""
            evidence = ports.evidence
            if evidence is None:
                raise ConfigError("computer插件需要宿主原文/媒体端口。")
            policy = (
                await asyncio.to_thread(load_policy, preferences)
                if capture is not None
                else ObservationPolicy()
            )
            desktop = (
                DesktopSession(
                    instance_id,
                    settings.cua_mode,
                    cua_factory,
                    evidence,
                    actor=(ports.subject_name or "Purrcept")
                    if sys.platform == "win32" and cua_factory is CuaWorker
                    else None,
                )
                if cua_enabled
                else None
            )
            computer = ComputerRuntime(
                instance_id,
                capture,
                ports.inputs,
                evidence,
                policy,
                preferences,
                screenshot_dir=screenshot_dir,
                command_base_dir=base_dir,
                desktop=desktop,
            )

            async def run_status(parameters: _Empty, context: CallContext) -> CallOutcome:
                """只读当前插件已取得的业务状态。"""
                del parameters, context
                return CallOutcome("confirmed", computer.receipt())

            async def run_connect(parameters: _Empty, context: CallContext) -> CallOutcome:
                """明确取得电脑驱动连接，不自动开始持续观察。"""
                del parameters, context
                await computer.connect()
                return CallOutcome("confirmed", computer.receipt())

            async def run_disconnect(parameters: _Empty, context: CallContext) -> CallOutcome:
                """明确停止当前电脑连接及相关观察借用。"""
                del parameters, context
                await computer.disconnect()
                return CallOutcome("confirmed", computer.receipt())

            async def run_foreground(parameters: _Empty, context: CallContext) -> CallOutcome:
                """查询当前连接实际取得的前台窗口信息。"""
                del parameters, context
                try:
                    result = await computer.foreground()
                except ComputerError as error:
                    raise CapabilityInputError(str(error)) from error
                return CallOutcome("confirmed", result)

            async def run_screenshot(parameters: _Screenshot, context: CallContext) -> CallOutcome:
                """取得同库截图及已完成保存的本地文件路径。"""
                del context
                try:
                    return await computer.screenshot(parameters.target, parameters.monitor_id)
                except (ComputerError, ValidationError) as error:
                    raise CapabilityInputError(str(error)) from error

            async def run_observe(parameters: _Observe, context: CallContext) -> CallOutcome:
                """按明确策略开始持续观察或采用指定观察配置。"""
                del context
                try:
                    await computer.observe(parameters.operation)
                except ComputerError as error:
                    raise CapabilityInputError(str(error)) from error
                return CallOutcome("confirmed", computer.receipt())

            async def run_file(parameters: FileParameters, context: CallContext) -> CallOutcome:
                """五种操作共享连接资格与文件错误边界。"""
                try:
                    return await computer.file_operation(parameters, context.deadline)
                except ComputerError as error:
                    raise CapabilityInputError(str(error)) from error

            async def run_command(
                parameters: CommandParameters, context: CallContext
            ) -> CallOutcome:
                """连接资格由电脑实例复核，真实执行和回执沿用同一能力边界。"""
                try:
                    return await computer.command(parameters, context.deadline)
                except ComputerError as error:
                    raise CapabilityInputError(str(error)) from error

            async def run_command_task(
                parameters: CommandTaskParameters, context: CallContext
            ) -> CallOutcome:
                """管理后台托管命令的查询、增量/末尾读输出及终止操作。"""
                try:
                    return await computer.command_task(parameters, context.deadline)
                except ComputerError as error:
                    raise CapabilityInputError(str(error)) from error

            async def run_desktop(parameters: Parameters, context: CallContext) -> CallOutcome:
                """连接资格由电脑复核，窗口会话负责输入授权与效果验证。"""
                try:
                    return await computer.desktop_call(parameters, context)
                except ComputerError as error:
                    raise CapabilityInputError(str(error)) from error

            def revision() -> str:
                """返回当前已取得业务状态的版本标记，供面板观察变化。"""
                state = computer.snapshot()
                value = f"{state['connection_id']}:{state['generation']}:{state['observing']}"
                return value if desktop is None else f"{value}:{desktop.revision}"

            def preview() -> PreviewFrame | None:
                """读取已有设备画面，缺失时返回明确的不可用响应。"""
                frame = computer.preview()
                return (
                    None
                    if frame is None
                    else PreviewFrame(frame.data, "image/jpeg", frame.captured_at)
                )

            desktop_calls = ()
            desktop_controls = ()
            if capture is not None:
                desktop_calls = (
                    FunctionCapability(foreground, run_foreground),
                    FunctionCapability(screenshot, run_screenshot),
                    FunctionCapability(observe, run_observe),
                )
                desktop_controls = (
                    PanelControl(
                        "observe_start", "开始观察", observe.capability_id, '{"operation":"start"}'
                    ),
                    PanelControl(
                        "observe_pause", "暂停观察", observe.capability_id, '{"operation":"pause"}'
                    ),
                )

            return PluginRuntime(
                (
                    FunctionCapability(status, run_status),
                    FunctionCapability(connect, run_connect),
                    FunctionCapability(disconnect, run_disconnect),
                    *desktop_calls,
                    FunctionCapability(read_file, run_file),
                    FunctionCapability(write_file, run_file),
                    FunctionCapability(edit_file, run_file),
                    FunctionCapability(list_dir, run_file),
                    FunctionCapability(search_files, run_file),
                    FunctionCapability(command, run_command),
                    FunctionCapability(command_task, run_command_task),
                    *(FunctionCapability(tool, run_desktop) for tool in cua_tools),
                ),
                stop_inputs=computer.stop_inputs,
                close=computer.close,
                snapshot=computer.snapshot,
                prepare_request=computer.prepare_request,
                panel=DevicePanel(
                    "computer",
                    (
                        PanelControl("connect", "连接电脑", connect.capability_id),
                        PanelControl("disconnect", "断开电脑", disconnect.capability_id),
                        *desktop_controls,
                        *(desktop_catalog.controls(desktop) if desktop is not None else ()),
                    ),
                    revision,
                    preview if capture is not None else None,
                ),
            )

        return PluginBlueprint(
            (
                ObjectDeclaration(
                    object_id, settings.computer_id, settings.label.strip(), "subject"
                ),
                *desktop_objects,
            ),
            (
                status,
                connect,
                disconnect,
                *((foreground, screenshot, observe) if capture is not None else ()),
                read_file,
                write_file,
                edit_file,
                list_dir,
                search_files,
                command,
                command_task,
                *cua_tools,
            ),
            build,
            required_modules=(("PIL",) if capture is not None else ())
            + (("cua_driver",) if cua_enabled and cua_factory is CuaWorker else ()),
        )

    return typed_factory(ComputerSettings, declare)


if sys.platform == "win32":
    from purrcept_engine.plugins.computer.driver import ProcessDriver

    factory = make_factory(ProcessDriver)
else:
    factory = make_factory(None)
