"""内置时钟插件：提供时间查询与闹铃定时能力，状态由宿主 TimePort 持久化。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from purrcept_engine.errors import ConfigError, HostStateError, StorageError
from purrcept_engine.plugin_system import (
    Alarm,
    CallContext,
    CallOutcome,
    CapabilityDeclaration,
    CapabilityInputError,
    FunctionCapability,
    ObjectDeclaration,
    PluginBlueprint,
    PluginFactory,
    PluginPorts,
    PluginRuntime,
    TimeError,
    TimePort,
    parse_alarm_at,
    resolve_timezone,
    typed_factory,
)
from purrcept_engine.values import JsonObject

_MAX_SLEEP_SECONDS = 60.0


class ClockSettings(BaseModel):
    """内置时钟配置。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    timezone: str = "Asia/Shanghai"
    clock_id: str = Field(default="clock", pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    label: str = Field(default="世界时钟", min_length=1, pattern=r"\S")

    @field_validator("timezone")
    @classmethod
    def timezone_known(cls, value: str) -> str:
        """校验配置时区在已安装 IANA 时区库中存在。"""
        try:
            resolve_timezone(value)
        except TimeError as error:
            raise ValueError(str(error)) from error
        return value


class _Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Empty(_Parameters):
    pass


class _SetAlarm(_Parameters):
    at: str = Field(
        min_length=1,
        pattern=r"\S",
        description="触发时间；可填HH:MM表示下次到达该墙钟时间，或填ISO日期时间。",
    )
    message: str = Field(default="", max_length=500, description="闹铃触发时随输入发送的留言。")
    repeat: Literal["once", "daily"] = Field(
        default="once", description="重复方式：once为单次，daily为每天重复。"
    )

    @field_validator("message", mode="before")
    @classmethod
    def trimmed_message(cls, value: object) -> object:
        """先去除首尾空白再做长度校验。"""
        return value.strip() if isinstance(value, str) else value


class _CancelAlarm(_Parameters):
    alarm_id: str = Field(
        min_length=1,
        pattern=r"\S",
        description="要取消的alarm_id，必须来自read或set_alarm的返回值。",
    )


class ClockRuntime:
    """时钟运行时：负责后台闹铃触发循环与状态快照，闹铃定义保存在 TimePort 中。"""

    def __init__(
        self,
        clock_id: str,
        settings: ClockSettings,
        port: TimePort,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.clock_id, self.settings, self.port = clock_id, settings, port
        self.now = now or (lambda: datetime.now(UTC))
        self._wakeup = asyncio.Event()
        self._timer: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._commits: set[asyncio.Future[object]] = set()
        self._stopping = False
        self._closed = False
        self._failure: JsonObject | None = None
        self._cached: tuple[Alarm, ...] = ()
        self._observed_at: datetime | None = None

    async def _commit[Result](self, operation: Awaitable[Result]) -> Result:
        """Note: 屏蔽调用方取消以免中途中断写库，由 close 统一收回未完成提交。"""
        task = asyncio.ensure_future(operation)
        owned = cast(asyncio.Future[object], task)
        self._commits.add(owned)
        owned.add_done_callback(self._commit_done)
        return await asyncio.shield(task)

    def _commit_done(self, task: asyncio.Future[object]) -> None:
        self._commits.discard(task)
        if not task.cancelled():
            task.exception()

    def _check(self) -> None:
        if self._closed:
            raise HostStateError("时钟资源已关闭。")

    async def start(self) -> None:
        """恢复每日闹铃安排并启动后台定时任务。"""
        self._check()
        if self._stopping:
            raise HostStateError("时钟已停止接入。")
        if self._timer is None:
            await self._commit(self.port.recover_daily(self.clock_id, self.now()))
            self._timer = asyncio.create_task(self._run(), name="clock:" + self.clock_id)
            self._timer.add_done_callback(self._timer_done)

    def _timer_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self._failure = {
                "error_type": type(error).__name__,
                "error": str(error),
                "state": "failed",
            }

    async def _refresh(self) -> tuple[Alarm, ...]:
        self._cached = await self.port.alarms(self.clock_id)
        self._observed_at = self.now()
        return self._cached

    async def read(self) -> JsonObject:
        """返回配置时区下的当前 ISO 时间与待触发闹铃列表。"""
        self._check()
        pending = await self._refresh()
        return {
            "iso": self.now().astimezone(resolve_timezone(self.settings.timezone)).isoformat(),
            "timezone": self.settings.timezone,
            "alarms": [alarm.to_json() for alarm in pending],
        }

    async def set_alarm(
        self, at: str, message: str, repeat: Literal["once", "daily"], call_id: str
    ) -> JsonObject:
        """校验并持久化新闹铃，提交成功后唤醒后台定时器。"""
        self._check()
        now = self.now()
        when = parse_alarm_at(at, timezone=self.settings.timezone, now=now)
        alarm = Alarm(
            id="alarm_" + uuid4().hex,
            clock_id=self.clock_id,
            at=when,
            timezone=self.settings.timezone,
            message=message,
            repeat=repeat,
            occurrence_id=str(uuid4()),
            call_id=call_id,
        )
        committed = await self._commit(self.port.set_alarm(alarm, now))
        self._wakeup.set()
        return committed.to_json()

    async def cancel_alarm(self, alarm_id: str) -> JsonObject:
        """取消指定待触发闹铃并唤醒定时器刷新排期。"""
        self._check()
        committed = await self._commit(self.port.cancel_alarm(self.clock_id, alarm_id.strip()))
        self._wakeup.set()
        return {**committed.to_json(), "cancelled": True}

    async def _wait(self, seconds: float | None) -> None:
        if seconds is None:
            await self._wakeup.wait()
        else:
            try:
                await asyncio.wait_for(
                    self._wakeup.wait(), timeout=min(seconds, _MAX_SLEEP_SECONDS)
                )
            except TimeoutError:
                pass

    async def _run(self) -> None:
        """轮询待响闹铃并在到期时触发，单次最多休眠 60 秒以感知墙钟变化。"""
        while not self._stopping:
            self._wakeup.clear()
            try:
                pending = await self._refresh()
                if self._stopping:
                    break
                if not pending:
                    await self._wait(None)
                    continue
                alarm = pending[0]
                now = self.now()
                remaining = (alarm.at - now).total_seconds()
                if remaining > 0:
                    await self._wait(remaining)
                    continue
                await self._commit(
                    self.port.fire_alarm(self.clock_id, alarm.id, alarm.occurrence_id, now)
                )
                self._failure = None
            except StorageError as error:
                if error.code not in ("input_capacity", "store_busy"):
                    raise
                # 拒收不会消耗闹铃；保留可读错误详情并等待容量恢复。
                self._failure = {
                    "error_type": type(error).__name__,
                    "code": error.code,
                    "error": str(error),
                    "state": "waiting_capacity",
                }
                await self._wait(_MAX_SLEEP_SECONDS)

    def snapshot(self) -> JsonObject:
        """返回带观察时刻的时钟状态快照。"""
        return {
            "timezone": self.settings.timezone,
            "state": "stopped" if self._stopping else "running",
            "observed_at": None if self._observed_at is None else self._observed_at.isoformat(),
            "alarms": [alarm.to_json() for alarm in self._cached],
            "failure": self._failure,
        }

    async def prepare_request(self) -> JsonObject:
        """为本轮前台请求刷新当前时间与闹铃状态。"""
        clock = await self.read()
        return {**clock, "state": self.snapshot()["state"], "failure": self._failure}

    async def stop_inputs(self) -> None:
        """停止后台定时触发并等待当前循环退出。"""
        self._stopping = True
        self._wakeup.set()
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop(), name="clock-stop:" + self.clock_id)
        await asyncio.shield(self._stop_task)

    async def _stop(self) -> None:
        if self._timer is not None:
            await self._timer

    async def close(self) -> None:
        """关闭时钟运行时并收回所有已发起的后台提交。"""
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close(), name="clock-close:" + self.clock_id
            )
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        failures: list[BaseException] = []
        try:
            await self.stop_inputs()
        except BaseException as error:
            failures.append(error)
        if self._commits:
            results = await asyncio.gather(*tuple(self._commits), return_exceptions=True)
            failures.extend(result for result in results if isinstance(result, BaseException))
        if failures:
            raise BaseExceptionGroup("时钟资源收尾失败。", failures)


def _declare(instance_id: str, settings: ClockSettings, base_dir: Path) -> PluginBlueprint:
    """声明时钟对象及其三项能力蓝图。"""
    del base_dir
    object_id = instance_id + ":clock"
    path = "me." + settings.clock_id
    read = CapabilityDeclaration(
        instance_id + ":clock.read",
        object_id,
        "read",
        "获取当前时区的时间及待触发的闹铃列表。",
        _Empty,
        5.0,
        f"await {path}.read()",
        "用于查询当前具体时间、日期或确认已设置的闹铃安排。",
        concurrency="target_serial",
    )
    set_alarm = CapabilityDeclaration(
        instance_id + ":clock.set_alarm",
        object_id,
        "set_alarm",
        "设置一个定时闹铃，到达指定时间时提醒并附带留言。",
        _SetAlarm,
        5.0,
        f'await {path}.set_alarm(at="22:00", message="该睡觉了")',
        "需要在特定时间接收提醒时使用。HH:MM(:SS)取下一次；"
        "ISO完整时刻须未来；单次用once，每日用daily。",
        concurrency="target_serial",
    )
    cancel = CapabilityDeclaration(
        instance_id + ":clock.cancel_alarm",
        object_id,
        "cancel_alarm",
        "取消尚未触发的指定闹铃。",
        _CancelAlarm,
        5.0,
        f'await {path}.cancel_alarm(alarm_id="alarm_ab12")',
        "当不再需要特定提醒或设置有误时使用。已响完的单次闹铃无需重复取消。",
        concurrency="target_serial",
    )

    async def build(ports: PluginPorts) -> PluginRuntime:
        port = ports.time
        if port is None:
            raise ConfigError("clock插件需要宿主时间业务端口。")
        clock = ClockRuntime(instance_id, settings, port)

        async def run_read(parameters: _Empty, context: CallContext) -> CallOutcome:
            """返回当前时间及待触发闹铃。"""
            del parameters, context
            return CallOutcome("confirmed", await clock.read())

        async def run_set(parameters: _SetAlarm, context: CallContext) -> CallOutcome:
            """校验目标时刻并创建闹铃。"""
            try:
                result = await clock.set_alarm(
                    parameters.at, parameters.message, parameters.repeat, context.call_id
                )
            except TimeError as error:
                raise CapabilityInputError(str(error)) from error
            return CallOutcome("confirmed", result)

        async def run_cancel(parameters: _CancelAlarm, context: CallContext) -> CallOutcome:
            """取消指定待触发闹铃。"""
            del context
            try:
                result = await clock.cancel_alarm(parameters.alarm_id)
            except TimeError as error:
                raise CapabilityInputError(str(error)) from error
            return CallOutcome("confirmed", result)

        return PluginRuntime(
            (
                FunctionCapability(read, run_read),
                FunctionCapability(set_alarm, run_set),
                FunctionCapability(cancel, run_cancel),
            ),
            start=clock.start,
            stop_inputs=clock.stop_inputs,
            close=clock.close,
            snapshot=clock.snapshot,
            prepare_request=clock.prepare_request,
        )

    return PluginBlueprint(
        (ObjectDeclaration(object_id, settings.clock_id, settings.label.strip(), "subject"),),
        (read, set_alarm, cancel),
        build,
        required_modules=() if settings.timezone in ("UTC", "GMT") else ("tzdata",),
    )


factory: PluginFactory = typed_factory(ClockSettings, _declare)
