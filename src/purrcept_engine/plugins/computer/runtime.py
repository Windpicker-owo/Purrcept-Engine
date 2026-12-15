"""电脑插件运行时：管理桌面采集驱动、屏幕变化观察、截图持久化、宿主文件与命令执行。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

from purrcept_engine.errors import HostStateError
from purrcept_engine.plugin_system import (
    CallContext,
    CallOutcome,
    EvidencePort,
    EvidenceSnapshot,
    InputContext,
    InputPort,
    InputSource,
    InputSubmission,
    MediaAsset,
    MediaReference,
)
from purrcept_engine.plugins.computer.command import (
    DEFAULT_SHELL,
    BackgroundTaskNotification,
    CommandParameters,
    CommandRunner,
    CommandTaskParameters,
)
from purrcept_engine.plugins.computer.desktop.parameters import Parameters as DesktopParameters
from purrcept_engine.plugins.computer.desktop.session import DesktopSession
from purrcept_engine.plugins.computer.driver import ComputerDriver
from purrcept_engine.plugins.computer.files import (
    EditFile,
    FileParameters,
    WriteFile,
    run_file_operation,
)
from purrcept_engine.plugins.computer.models import (
    ChangeDetector,
    ComputerError,
    ComputerFrame,
    ObservationPolicy,
)
from purrcept_engine.values import JsonObject, JsonValue, encode_json

_LOG = logging.getLogger(__name__)


def _write_screenshot(directory: Path, data: bytes) -> Path:
    """以独占随机文件名保存完整 JPEG；失败删除本次残件，不覆盖现有文件。

    目录只来自宿主配置，模型不能指定任意写入路径。线程归运行时持有，只有
    完成写入、同步和关闭后才返回路径，避免后续发送读取半张图。
    """
    directory.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix="screenshot-", suffix=".jpg", dir=directory)
    path = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path


def load_policy(path: Path) -> ObservationPolicy:
    """读取观察策略 JSON 文件；文件不存在时返回默认策略。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ObservationPolicy()
    return ObservationPolicy.model_validate_json(text)


def save_policy(path: Path, policy: ObservationPolicy) -> None:
    """将观察策略原子写入磁盘。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="computer-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(policy.model_dump_json(indent=2))
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class _Candidate:
    """待投递的屏幕变化候选帧。"""

    frame: ComputerFrame
    blocks: tuple[float, ...]
    native_id: str


class ComputerRuntime:
    """电脑插件运行时：管理显式连接、持续屏幕采样、单次截图、文件与宿主命令。"""

    def __init__(
        self,
        instance_id: str,
        driver_factory: Callable[[], ComputerDriver] | None,
        inputs: InputPort,
        evidence: EvidencePort,
        policy: ObservationPolicy,
        preferences: Path,
        *,
        screenshot_dir: Path,
        command_base_dir: Path,
        desktop: DesktopSession | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.instance_id, self._factory = instance_id, driver_factory
        self._inputs, self._evidence = inputs, evidence
        self.policy, self._preferences = policy, preferences
        self._screenshot_dir = screenshot_dir.absolute()
        self._file_base = command_base_dir.absolute()
        self._file_jobs: dict[asyncio.Task[JsonObject], threading.Event] = {}
        self._commands = CommandRunner(
            command_base_dir,
            on_background_exit=self._notify_background_command_exit,
            monotonic=monotonic,
        )
        self._clock = monotonic
        self._desktop = desktop
        self._driver: ComputerDriver | None = None
        self._connection: str | None = None
        self._generation = 0
        self._connect_lock, self._capture_lock = asyncio.Lock(), asyncio.Lock()
        self._policy_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._sampler: asyncio.Task[None] | None = None
        self._disconnect_task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._owned: set[asyncio.Future[object]] = set()
        self._stopping = False
        self._observing = False
        self._latest: ComputerFrame | None = None
        self._candidate: _Candidate | None = None
        self._inflight: str | None = None
        self._last_analysis = -float("inf")
        self._detector = ChangeDetector()
        self._error: JsonObject | None = None

    async def _own[Result](self, operation: Awaitable[Result]) -> Result:
        """实际接管/文件写入不随等待取消消失，关闭仍持有受理任务。"""
        task = asyncio.ensure_future(operation)
        owned = cast(asyncio.Future[object], task)
        self._owned.add(owned)
        owned.add_done_callback(self._completed)
        return await asyncio.shield(task)

    def _completed(self, task: asyncio.Future[object]) -> None:
        self._owned.discard(task)
        if not task.cancelled():
            task.exception()

    def _require_connection(self) -> None:
        """无桌面时连接本身授予访问资格；已绑定的采集进程掉线仍撤销旧连接。"""
        if self._close_task is not None or not self._connection:
            raise ComputerError("宿主实体机未连接；请先显式调用me.computer.connect()。")
        if self._driver is not None and not self._driver.alive:
            raise ComputerError("宿主电脑采集进程已断开。")

    def _require_driver(self) -> ComputerDriver:
        self._require_connection()
        if self._driver is None:
            raise ComputerError("此电脑未启用桌面采集。")
        return self._driver

    async def desktop_call(self, params: DesktopParameters, context: CallContext) -> CallOutcome:
        """窗口权限与原生连续观察独立，二者都不能隐式建立电脑连接。"""
        self._require_connection()
        if self._stopping or self._desktop is None:
            raise ComputerError("电脑未启用桌面操作或正在停止。")
        return await self._desktop.execute(params, context)

    async def file_operation(self, parameters: FileParameters, deadline: float) -> CallOutcome:
        """只接管当前连接的文件工作，等待取消时撤销尚未发布的写入。"""
        self._require_connection()
        if self._stopping:
            raise HostStateError("电脑已停止接管文件操作。")
        revoked = threading.Event()
        loop = asyncio.get_running_loop()

        async def verify_writer() -> None:
            """驱动还可能自行离线，只有所属事件循环可以查询实际连接。"""
            self._require_connection()

        def check() -> None:
            """目录扫描只查撤销信号，写入还须在发布前交回事件循环复核连接。"""
            if not revoked.is_set() and isinstance(parameters, (WriteFile, EditFile)):
                asyncio.run_coroutine_threadsafe(verify_writer(), loop).result()
            if revoked.is_set() or loop.time() >= deadline:
                raise ComputerError("文件操作已撤销或超时。")

        task = asyncio.create_task(
            asyncio.to_thread(run_file_operation, self._file_base, parameters, check)
        )
        self._file_jobs[task] = revoked
        task.add_done_callback(self._file_jobs.pop)
        try:
            result = await self._own(task)
        except asyncio.CancelledError:
            revoked.set()
            raise
        except UnicodeError as error:
            raise ComputerError("文本编码不匹配，请检查 encoding 和文件格式。") from error
        except OSError as error:
            raise ComputerError(f"文件操作失败：{error}") from error
        return CallOutcome("confirmed", result)

    async def command(self, parameters: CommandParameters, deadline: float) -> CallOutcome:
        """在已连接电脑上运行脚本，由平台决定默认 Shell。

        Args:
            parameters: 脚本、工作目录、超时/后台参数和输出预算。
            deadline: 执行服务提供的绝对单调截止时间。

        Returns:
            前景模式返回退出码与输出；后台模式立即返回 task_id，实际执行中可随时读取与停止。

        Raises:
            ComputerError: 电脑尚未连接或已经断开。
            HostStateError: 插件已停止接管新命令。
        """
        self._require_connection()
        if self._stopping:
            raise HostStateError("电脑已停止接管新命令。")
        return await self._commands.run(parameters, deadline, connection_id=self._connection)

    async def command_task(self, parameters: CommandTaskParameters, deadline: float) -> CallOutcome:
        """列出后台命令任务、按末尾或偏移读取输出，或终止运行中的后台进程树。

        Note:
            允许在电脑断开后继续查询历史或中断记录，仅在插件正式关闭后拒绝。
        """
        if self._close_task is not None:
            raise HostStateError("电脑插件正在关闭。")
        return await self._commands.manage_task(parameters, deadline)

    async def _notify_background_command_exit(self, event: BackgroundTaskNotification) -> None:
        """后台命令自然结束或超时时投递正式输入唤醒主脑查看结果。"""
        if self._stopping or self._close_task is not None:
            return
        task_name = event.label or event.command_preview
        if event.status == "completed":
            headline = f"后台命令已完成（task_id={event.task_id}，任务：{task_name}，退出码：0）。"
        elif event.status == "timed_out":
            headline = (
                f"后台命令因达到最长运行时限已终止（task_id={event.task_id}，任务：{task_name}）。"
            )
        else:
            headline = (
                f"后台命令执行失败（task_id={event.task_id}，任务：{task_name}，"
                f"退出码：{event.exit_code}）。"
            )
        details: JsonObject = {
            "task_id": event.task_id,
            "status": event.status,
            "exit_code": event.exit_code,
            "shell": event.shell,
        }
        if event.distro is not None:
            details["distro"] = event.distro
        if event.label is not None:
            details["label"] = event.label
        payload: JsonObject = {
            **details,
            "cwd": event.cwd,
            "elapsed_seconds": round(event.elapsed_seconds, 2),
            "stdout_bytes": event.stdout_bytes,
            "stderr_bytes": event.stderr_bytes,
            "stdout_truncated": event.stdout_truncated,
            "stderr_truncated": event.stderr_truncated,
        }
        if event.stdout:
            payload["stdout_tail"] = event.stdout
        if event.stderr:
            payload["stderr_tail"] = event.stderr
        if event.error is not None:
            payload["error"] = event.error

        body = (
            f"宿主后台命令状态通知；不是用户发言。\n{headline}\n"
            f'如需查看更多输出，可调用 me.computer.command_task(operation="read", '
            f'task_id="{event.task_id}")。\n' + encode_json(payload).decode("utf-8")
        )
        now = datetime.now(UTC)
        submission = InputSubmission(
            InputSource(
                self.instance_id,
                "host",
                event.connection_id or "host",
                "computer.command_task",
                f"{event.task_id}:{event.status}",
            ),
            body,
            now,
            now,
            context=InputContext(
                details_json=encode_json(details).decode("utf-8"),
                minimum_wake=True,
            ),
        )
        try:
            await self._own(self._inputs.submit(submission))
        except HostStateError as error:
            if self._stopping or self._close_task is not None:
                _LOG.info("宿主正在关闭，忽略后台命令结束通知：%s", event.task_id)
                return
            message = f"{type(error).__name__}: {error}"
            self._commands.record_notify_error(event.task_id, message)
            _LOG.error(
                "提交后台命令结束通知失败。",
                exc_info=(type(error), error, error.__traceback__),
                extra={"plugin_id": self.instance_id, "task_id": event.task_id},
            )
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            self._commands.record_notify_error(event.task_id, message)
            _LOG.error(
                "提交后台命令结束通知失败。",
                exc_info=(type(error), error, error.__traceback__),
                extra={"plugin_id": self.instance_id, "task_id": event.task_id},
            )

    async def connect(self) -> JsonObject:
        """并发连接只创建一个驱动，未完成断开不构造第二份资源。

        Raises:
            HostStateError: 电脑已停止新的连接；上次电脑资源尚未确认释放，不能创建另一驱动。
            ComputerError: 连接在启动期间已撤销。
            BaseExceptionGroup: 电脑启动及资源清理失败。
        """
        async with self._connect_lock:
            if self._stopping or self._close_task is not None:
                raise HostStateError("电脑已停止新的连接。")
            if self._disconnect_task is not None:
                await asyncio.shield(self._disconnect_task)
                self._disconnect_task = None
            if self._connection is not None:
                self._require_connection()
                return self.snapshot()
            if self._driver is not None:
                raise HostStateError("上次电脑资源尚未确认释放，不能创建另一驱动。")
            self._generation += 1
            generation = self._generation
            # 无桌面连接不创建采集进程或采样任务，历史观察偏好不能隐式启用桌面。
            if self._factory is None:
                self._connection = uuid4().hex
                self._error = None
                return self.snapshot()
            driver = self._factory()
            self._driver = driver
            try:
                await driver.start()
                if generation != self._generation or self._stopping:
                    raise ComputerError("连接在启动期间已撤销。")
            except BaseException as failure:
                try:
                    await driver.close()
                except BaseException as cleanup:
                    raise BaseExceptionGroup(
                        "电脑启动及资源清理失败。", [failure, cleanup]
                    ) from None
                if self._driver is driver:
                    self._driver = None
                raise
            self._connection = uuid4().hex
            self._observing = self.policy.enabled
            self._error = None
            self._sampler = asyncio.create_task(self._run(), name="computer:" + self.instance_id)
            self._sampler.add_done_callback(self._sampler_done)
            return self.snapshot()

    def _sampler_done(self, task: asyncio.Task[None]) -> None:
        """后台失败已暂停交付；保留实际异常供关闭边界报告。"""
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOG.error(
                "电脑持续观察失败。",
                exc_info=(type(error), error, error.__traceback__),
                extra={
                    "plugin_id": self.instance_id,
                    "input_id": self._inflight,
                    "generation": self._generation,
                },
            )

    async def configure(self, policy: ObservationPolicy) -> JsonObject:
        """宿主保存完整偏好，不建立连接。

        Args:
            policy: 明确的观察间隔、变化门槛与帧节流规则。

        Note:
            写入成功后才采用。
        """
        async with self._policy_lock:
            return await self._configure(policy)

    async def _configure(self, policy: ObservationPolicy) -> JsonObject:
        """锁覆盖保存和采用，多个控制请求不能按线程完成顺序覆盖新偏好。"""
        await self._own(asyncio.to_thread(save_policy, self._preferences, policy))
        self.policy = policy
        self._generation += 1
        self._observing = (
            bool(self._connection)
            and self._driver is not None
            and policy.enabled
            and not self._stopping
        )
        self._candidate = None
        self._inflight = None
        self._latest = None
        self._detector = ChangeDetector()
        self._last_analysis = -float("inf")
        self._error = None
        self._wake.set()
        if self._observing and (self._sampler is None or self._sampler.done()):
            self._sampler = asyncio.create_task(self._run(), name="computer:" + self.instance_id)
            self._sampler.add_done_callback(self._sampler_done)
        return self.snapshot()

    async def observe(self, operation: str) -> JsonObject:
        """开始、暂停或查询当前电脑持续观察。

        Args:
            operation: start、pause 或 status；开始建立新观察代次，查询不读取屏幕。

        Raises:
            ComputerError: operation必须为start、pause或status。
            HostStateError: 电脑已停止新的观察。

        Note:
            明确start建立新观察代次，pause撤采样，status不读屏幕。
        """
        if operation == "status":
            return self.snapshot()
        if operation not in ("start", "pause"):
            raise ComputerError("operation必须为start、pause或status。")
        if operation == "start":
            if self._stopping:
                raise HostStateError("电脑已停止新的观察。")
            self._require_driver()
        policy = self.policy.model_copy(update={"enabled": operation == "start"})
        return await self.configure(policy)

    async def foreground(self) -> JsonObject:
        """返回当次窗口，撤销连接后的迟到身份不能采用。

        Raises:
            ComputerError: 前台读取属于已撤销连接。
        """
        driver, generation = self._require_driver(), self._generation
        foreground = await driver.foreground()
        if generation != self._generation:
            raise ComputerError("前台读取属于已撤销连接。")
        return cast(JsonObject, foreground.model_dump(mode="json"))

    async def capture(
        self, policy: ObservationPolicy | None = None, *, native: bool = False
    ) -> ComputerFrame:
        """采集一帧屏幕画面并更新最新缓存，断开或换代时拒绝迟到帧。"""
        driver, generation = self._require_driver(), self._generation
        async with self._capture_lock:
            if generation != self._generation:
                raise ComputerError("排队截图资格已撤销。")
            frame = await driver.capture(policy or self.policy, native=native)
        if generation != self._generation:
            raise ComputerError("截图属于已撤销连接或观察代次。")
        self._latest = frame
        return frame

    def _source(self, frame: ComputerFrame, kind: str) -> JsonObject:
        return {
            "plugin": self.instance_id,
            "kind": kind,
            "source": "capture://host/" + (self._connection or "") + "/" + frame.target,
            "connection_id": self._connection,
            "generation": self._generation,
            "captured_at": datetime.fromtimestamp(frame.captured_at, UTC).isoformat(),
            "foreground": cast(JsonObject, frame.foreground.model_dump(mode="json")),
            "original_size": list(frame.original_size),
            "delivered_size": list(frame.delivered_size),
        }

    async def screenshot(self, target: str | None, monitor_id: str | None) -> CallOutcome:
        """采集原分辨率截图，先存入 EvidencePort 再落盘独立 JPEG 文件。"""
        policy = ObservationPolicy.model_validate(
            {
                **self.policy.model_dump(),
                "target": self.policy.target if target is None else target,
                "monitor_id": self.policy.monitor_id if monitor_id is None else monitor_id,
            }
        )
        frame = await self.capture(policy, native=True)
        # 采集已经复查连接资格；开始异步保存前固定归因，后续断开不能改写此帧来源。
        source = self._source(frame, "computer.screenshot")
        return await self._own(self._persist_screenshot(frame, source))

    async def _persist_screenshot(self, frame: ComputerFrame, source: JsonObject) -> CallOutcome:
        """同一所有者先固定证据再写文件，取消观察不能留下无人持有的写入。"""
        snapshot = EvidenceSnapshot(
            evidence_id="computer-" + uuid4().hex,
            version=1,
            kind="computer.screenshot",
            text="宿主实体机截图；不是用户发言。",
            source_json=encode_json(source).decode(),
            occurred_at=frame.captured_at,
            media=(
                MediaReference(
                    hashlib.sha256(frame.data).hexdigest(), "image/jpeg", len(frame.data)
                ),
            ),
        )
        committed = await self._evidence.capture(snapshot, (MediaAsset(frame.data, "image/jpeg"),))
        value: JsonObject = {
            "captured_at": source["captured_at"],
            "foreground": source["foreground"],
            "evidence_ref": committed.evidence_id,
            "sha256": committed.media[0].media_id,
        }
        # 权威媒体先完成接管；磁盘失败不能抹掉已取得的图像或伪造可发送路径。
        try:
            path = await asyncio.to_thread(_write_screenshot, self._screenshot_dir, frame.data)
        except OSError as error:
            value["mirror_state"] = "failed"
            return CallOutcome(
                "failed", value, type(error).__name__, str(error), media=committed.media
            )
        value.update({"path": str(path), "mirror_state": "saved"})
        return CallOutcome("confirmed", value, media=committed.media)

    def _pause_failure(self, error: BaseException, *, input_id: str | None = None) -> None:
        """故障是暂停资格，不伪造成功确认或丢弃已入账原文。"""
        self._observing = False
        self._generation += 1
        self._error = {
            "error_type": type(error).__name__,
            "message": str(error),
            "input_id": input_id,
        }

    async def step(self) -> bool:
        """采样任务的一次有限步骤。

        Raises:
            RuntimeError: 已接管电脑输入缺少实际处理状态。

        Note:
            先核实际处理状态，再替换唯一候选。
        """
        if not self._observing or self._stopping:
            return False
        if self._inflight is not None:
            inflight, generation = self._inflight, self._generation
            processing = await self._inputs.query_processing(inflight)
            if generation != self._generation or inflight != self._inflight:
                return False
            if processing is None:
                raise RuntimeError("已接管电脑输入缺少实际处理状态。")
            if processing.stage == "failed":
                self._pause_failure(ComputerError(processing.reason), input_id=self._inflight)
                return False
            if processing.stage == "processed":
                self._inflight = None
                self._last_analysis = self._clock()

        generation = self._generation
        frame = await self.capture()
        changed, blocks = await asyncio.to_thread(self._detector.sample, frame, self.policy)
        if generation != self._generation or not self._observing or self._stopping:
            return False
        if changed:
            self._candidate = _Candidate(frame, blocks, str(uuid4()))
        candidate = self._candidate
        if (
            candidate is None
            or self._inflight is not None
            or self._clock() - self._last_analysis < self.policy.analysis_interval
        ):
            return changed
        source = self._source(candidate.frame, "computer.observation")
        # 只在目标窗口、时间和用户输入时刻都吻合时合并唤醒，保留原始观察证据。
        if self._desktop is not None:
            fg = candidate.frame.foreground
            source.update(
                self._desktop.observation_origin(
                    fg.process_id, fg.window_id, candidate.frame.captured_at
                )
            )
        submission = InputSubmission(
            InputSource(
                self.instance_id,
                "host",
                self._connection or "",
                "computer.observation",
                candidate.native_id,
            ),
            "宿主实体机屏幕观察；不是用户发言。结合正常历史记录变化，无需回应时保持安静。\n"
            + encode_json(source).decode(),
            datetime.fromtimestamp(candidate.frame.captured_at, UTC),
            datetime.now(UTC),
            media=(MediaAsset(candidate.frame.data, "image/jpeg"),),
            # 实时观察只让通用缓冲到期；不取消生成，也不撤销已返回的行动。
            context=InputContext(minimum_wake="recent_desktop_call" not in source),
        )
        admitted = await self._own(self._inputs.submit(submission))
        if generation != self._generation or not self._observing or self._stopping:
            return changed
        self._inflight = admitted.input_id
        self._last_analysis = self._clock()
        self._detector.committed(candidate.blocks)
        if self._candidate is candidate:
            self._candidate = None
        return changed

    async def _run(self) -> None:
        """取得/接管失败暂停且原样保留，不周期制造新的失败输入。"""
        interval = self.policy.min_interval
        while self._connection is not None and not self._stopping:
            self._wake.clear()
            generation = self._generation
            try:
                if self._observing:
                    changed = await self.step()
                    interval = (
                        self.policy.min_interval
                        if changed
                        else min(self.policy.max_interval, interval * 1.4)
                    )
                else:
                    interval = self.policy.max_interval
            except BaseException as error:
                if isinstance(error, ComputerError) and generation != self._generation:
                    # 明确控制撤销的迟到采集不能覆盖新代次，也不是新采集故障。
                    continue
                self._pause_failure(error, input_id=self._inflight)
                raise
            try:
                await asyncio.wait_for(self._wake.wait(), interval)
            except TimeoutError:
                pass

    def preview(self) -> ComputerFrame | None:
        """只读当前连接真实缓存。

        Returns:
            当前连接真实取得的完整画面、采集时刻与比较特征。

        Note:
            UI读取此值不触发采样或保存候选。
        """
        return self._latest

    def _connection_state(self) -> JsonObject:
        """按安装能力描述宿主，连接状态单独表达当前操作资格。"""
        return {
            "connected": bool(self._connection) and (self._driver is None or self._driver.alive),
            "platform": sys.platform,
            "shell": DEFAULT_SHELL,
            "desktop_capture": self._factory is not None,
            **(self._desktop.status() if self._desktop is not None else {}),
        }

    def snapshot(self) -> JsonObject:
        """展示真实预览身份、接管/处理等待、后台命令与错误，不带编码像素或解释字段。

        Returns:
            业务对象，按实际结果提供 connected、connection_id、observing、generation、policy、
            foreground、captured_at、original_size、delivered_size、input_id、
            background_commands 等字段。
        """
        frame = self._latest
        background_commands: list[JsonValue] = list(self._commands.snapshot_tasks())
        return {
            **self._connection_state(),
            "connection_id": self._connection,
            "observing": self._observing,
            "generation": self._generation,
            "policy": cast(JsonObject, self.policy.model_dump(mode="json")),
            "foreground": None
            if frame is None
            else cast(JsonObject, frame.foreground.model_dump(mode="json")),
            "captured_at": None if frame is None else frame.captured_at,
            "original_size": None if frame is None else list(frame.original_size),
            "delivered_size": None if frame is None else list(frame.delivered_size),
            "input_id": self._inflight,
            "candidate": self._candidate is not None,
            "error": self._error,
            "background_commands": background_commands,
        }

    def receipt(self) -> JsonObject:
        """返回面向主体的精简电脑状态回执，策略配置与代次留在 snapshot。"""
        frame = self._latest
        result: JsonObject = {
            **self._connection_state(),
            "observing": self._observing,
        }
        if frame is not None:
            result["last_window_title"] = frame.foreground.title
            result["captured_at"] = frame.captured_at
        if self._error is not None:
            result["error"] = self._error
        if (running := self._commands.running_count()) > 0:
            result["running_background_commands"] = running
        return result

    async def prepare_request(self) -> JsonObject:
        """给主体连接、观察、最新窗口与运行中后台命令语境。

        Returns:
            业务对象，按实际结果提供 connected、observing、last_window_title、captured_at、
            pending_input_id、error 及（存在后台命令时的）background_commands 字段。

        Note:
            截图仍由正式输入交付；标题和采集时间只说明最后观察到什么窗口，不
            冒充当前画面或重新采集。完整尺寸、策略和连接代次留在 snapshot。
        """
        frame = self._latest
        result: JsonObject = {
            **self._connection_state(),
            "observing": self._observing,
            "last_window_title": None if frame is None else frame.foreground.title,
            "captured_at": None if frame is None else frame.captured_at,
            "pending_input_id": self._inflight,
            "error": self._error,
        }
        if context_tasks := self._commands.context_tasks():
            result["background_commands"] = list(context_tasks)
        return result

    async def stop_inputs(self) -> None:
        """撤销新采样及未发布文件，不撤回已接管的观察输入。"""
        self._stopping, self._observing = True, False
        if self._desktop is not None:
            self._desktop.revoke()
        for revoked in self._file_jobs.values():
            revoked.set()
        self._generation += 1
        self._wake.set()
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop(), name="computer-stop")
        await asyncio.shield(self._stop_task)

    async def _stop(self) -> None:
        if self._sampler is not None:
            await self._sampler

    async def disconnect(self) -> JsonObject:
        """先撤连接代次，再让驱动结束阻塞采集。

        Note:
            撤销未发布的文件写入并终止在途命令的进程树，不关闭其他电脑应用。
        """
        self._connection, self._observing = None, False
        if self._desktop is not None:
            self._desktop.revoke()
        for revoked in self._file_jobs.values():
            revoked.set()
        self._generation += 1
        self._latest, self._candidate = None, None
        self._wake.set()
        if self._disconnect_task is None:
            self._disconnect_task = asyncio.create_task(
                self._disconnect(), name="computer-disconnect"
            )
        await asyncio.shield(self._disconnect_task)
        return self.snapshot()

    async def _disconnect(self) -> None:
        """命令和采集都必须收回；一方失败仍释放另一方，失败不清空占用引用。"""
        failures: list[BaseException] = []
        try:
            await self._commands.stop()
        except BaseException as error:
            failures.append(error)
        if self._desktop is not None:
            try:
                await self._desktop.close()
            except BaseException as error:
                failures.append(error)
        # 可能已有线程进入原子发布，断开完成与再次连接必须排在它之后。
        if self._file_jobs:
            await asyncio.gather(*tuple(self._file_jobs), return_exceptions=True)
        driver = self._driver
        try:
            if driver is not None:
                await driver.close()
        except BaseException as error:
            failures.append(error)
        else:
            if self._driver is driver:
                self._driver = None
        if self._sampler is not None:
            await asyncio.gather(self._sampler, return_exceptions=True)
        if failures:
            raise BaseExceptionGroup("电脑命令或采集资源收尾失败。", failures)

    async def close(self) -> None:
        """实际借用结束后的总资源清理，不关闭共享宿主Store。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="computer-close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        """清理边界聚合原失败，仍继续释放驱动及所有已受理提交。"""
        failures: list[BaseException] = []
        try:
            await self.stop_inputs()
        except BaseException as error:
            failures.append(error)
        try:
            await self.disconnect()
        except BaseException as error:
            failures.append(error)
        if self._owned:
            results = await asyncio.gather(*tuple(self._owned), return_exceptions=True)
            failures.extend(result for result in results if isinstance(result, BaseException))
        if failures:
            raise BaseExceptionGroup("电脑资源收尾失败。", failures)
