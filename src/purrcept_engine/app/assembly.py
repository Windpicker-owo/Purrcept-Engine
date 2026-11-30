"""解析显式插件入口、汇总纯声明与宿主内置能力适配（控制台、活动、原文证据与迟到回执）。"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType

from pydantic import BaseModel, ConfigDict, ValidationError

from purrcept_engine.app.config import PluginSettings
from purrcept_engine.domain.activities.contracts import ActivityError, ActivityRecovery
from purrcept_engine.domain.activities.models import CommandKind
from purrcept_engine.domain.activities.service import ActivityService
from purrcept_engine.domain.evidence.models import EvidencePage, EvidenceSnapshot
from purrcept_engine.domain.execution.catalog import (
    CapabilityDeclaration,
    Catalog,
    ObjectDeclaration,
)
from purrcept_engine.domain.execution.models import CallRecord
from purrcept_engine.domain.execution.providers import (
    CallContext,
    CallOutcome,
    CapabilityImplementation,
    CapabilityInputError,
    FunctionCapability,
)
from purrcept_engine.domain.inputs.models import MediaAsset
from purrcept_engine.errors import ConfigError, StorageError
from purrcept_engine.infrastructure.sqlite.evidence import EvidenceLedger
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugin_system.contracts import (
    PluginBlueprint,
    PluginFactory,
    PluginPorts,
    PluginRuntime,
)
from purrcept_engine.plugins.audio_files import audio_files_blueprint
from purrcept_engine.plugins.images import images_blueprint
from purrcept_engine.plugins.stickers import stickers_blueprint
from purrcept_engine.plugins.video_files import video_files_blueprint
from purrcept_engine.serialization import public_value
from purrcept_engine.values import decode_object, encode_json


class _ConsoleOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    text: str


def console_blueprint(output: Callable[[str], None]) -> PluginBlueprint:
    """声明本地控制台 ``me.console.output`` 能力。"""
    declaration = CapabilityDeclaration(
        "console.output",
        "console",
        "output",
        "向当前控制台的用户显示一段文字。",
        _ConsoleOutput,
        10.0,
        'await me.console.output(text="你好。")',
        usage="已经决定对当前用户说话时调用；内部联想和推理不会自动显示给用户。",
        concurrency="target_serial",
    )

    async def build(ports: PluginPorts) -> PluginRuntime:
        del ports

        async def deliver(parameters: _ConsoleOutput, context: CallContext) -> CallOutcome:
            del context
            output(parameters.text)
            return CallOutcome("confirmed", {"channel": "console", "text": parameters.text})

        return PluginRuntime((FunctionCapability(declaration, deliver),))

    return PluginBlueprint(
        (ObjectDeclaration("console", "console", "本地控制台", "subject"),),
        (declaration,),
        build,
    )


class _ActivityParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    command: CommandKind
    activity_id: str | None = None
    definition: str | None = None
    goal: str | None = None
    additional_seconds: float | None = None
    reason: str | None = None
    instructions: str | None = None
    capabilities: list[str] | None = None


ACTIVITY_DECLARATION = CapabilityDeclaration(
    "activity.control",
    "subject",
    "activity",
    "创建、暂停、恢复、结束或调整局部活动；额度追加不会自动恢复。",
    _ActivityParameters,
    10.0,
    'await me.activity(command="start", definition="已登记定义", goal="局部目标")',
    usage=(
        "start 使用 definition/goal，start 和 adjust 可传 instructions 与 capabilities；"
        "其余控制引用 activity_id，受理与真实确认分别查询。"
        "重启待核对活动首次 resume/end 只返回 reconciliation、decision_required=true、"
        "command=null；收到完整核对材料后，用新的行动明确 resume 或 end。"
        "未知停止状态不能 resume，明确 end 仍需驱动实际确认。"
    ),
    control=True,
)


def activity_declaration(names: tuple[str, ...]) -> CapabilityDeclaration[_ActivityParameters]:
    """在冻结目录中列出实际可启动的活动定义。"""
    return replace(
        ACTIVITY_DECLARATION,
        usage=ACTIVITY_DECLARATION.usage + " 已登记定义：" + ("、".join(names) or "无"),
    )


def activity_capability(
    service: ActivityService, names: tuple[str, ...] = ()
) -> CapabilityImplementation:
    """将活动服务绑定到 ``me.activity`` 目录能力。"""

    async def invoke(parameters: _ActivityParameters, context: CallContext) -> CallOutcome:
        try:
            control = await service.subject_command(
                context.call_id,
                parameters.command,
                action_id=context.action_id,
                presented_call_ids=context.presented_call_ids,
                activity_id=parameters.activity_id,
                definition=parameters.definition,
                goal=parameters.goal,
                additional_seconds=parameters.additional_seconds,
                reason=parameters.reason,
                instructions=parameters.instructions,
                capabilities=parameters.capabilities,
            )
        except ActivityError as error:
            if error.__cause__ is not None:
                raise
            raise CapabilityInputError(str(error)) from error
        record = await service.activity(control.activity_id)
        if isinstance(control, ActivityRecovery):
            result = decode_object(
                encode_json(
                    {
                        "command": None,
                        "activity": public_value(record),
                        "remaining_seconds": record.remaining_seconds,
                        "reconciliation": {
                            "stopped": control.observation.stopped,
                            "evidence_json": control.observation.evidence_json,
                        },
                        "decision_required": True,
                    }
                )
            )
            return CallOutcome("confirmed", result)
        result = decode_object(
            encode_json(
                {
                    "command": public_value(control),
                    "activity": public_value(record),
                    "remaining_seconds": record.remaining_seconds,
                }
            )
        )
        return CallOutcome("confirmed", result)

    return FunctionCapability(activity_declaration(names), invoke)


class EvidenceAccess:
    """向插件暴露的受限原文快照、分页与媒体端口适配器。"""

    def __init__(self, ledger: EvidenceLedger, page_chars: int) -> None:
        self._ledger = ledger
        self._page_chars = page_chars

    @property
    def page_chars(self) -> int:
        return self._page_chars

    async def record_document(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
        return await self._ledger.record_document(snapshot)

    async def read_slice(self, reference: str) -> EvidencePage:
        return await self._ledger.read_slice(reference)

    async def capture(
        self, snapshot: EvidenceSnapshot, assets: tuple[MediaAsset, ...]
    ) -> EvidenceSnapshot:
        return await self._ledger.capture(snapshot, assets)

    async def get_media(self, media_id: str) -> bytes | None:
        return await self._ledger.get_media(media_id)

    async def put_evidence(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
        return await self._ledger.put_evidence(snapshot)

    async def read_evidence(
        self,
        evidence_id: str,
        *,
        level: str = "evidence",
        cursor: str | None = None,
        max_chars: int = 8000,
        version: int | None = None,
    ) -> EvidencePage:
        return await self._ledger.read_evidence(
            evidence_id, level=level, cursor=cursor, max_chars=max_chars, version=version
        )

    async def read_evidence_cursor(self, cursor: str, *, max_chars: int = 8000) -> EvidencePage:
        return await self._ledger.read_evidence_cursor(cursor, max_chars=max_chars)


class LateCallResults:
    """将插件迟到协议回执追加到已开始的原始能力调用记录。"""

    def __init__(self, store: Store, paths: frozenset[str]) -> None:
        self.store = store
        self.paths = paths

    async def record(self, context: CallContext, outcome: CallOutcome) -> CallRecord:
        """核验调用归属并等待首版结果落盘后，追加迟到的真实回执版本。"""
        while True:
            revision = self.store.change_revision
            action = await self.store.get_action(context.action_id)
            call = (
                None
                if action is None
                else next((item for item in action.calls if item.call_id == context.call_id), None)
            )
            if (
                action is None
                or call is None
                or call.path not in self.paths
                or action.input_id != context.input_id
                or call.started_at is None
            ):
                raise CapabilityInputError("迟到回执没有对应本插件的实际已开始调用。")
            if not self.store.authority_available:
                raise StorageError("权威存储不能保存迟到回执。")
            if call.receipt_revision > 0:
                break
            await self.store.wait_for_change(revision)
        return await self.store.record_call_result(
            context.call_id,
            state=outcome.state,
            result_json=encode_json(outcome.value).decode("utf-8"),
            error_type=outcome.error_type,
            error=outcome.error,
            media=outcome.media,
        )


@dataclass(frozen=True, slots=True)
class PreparedPlugins:
    """校验完成的冻结能力目录与按配置顺序排列的插件声明列表。"""

    catalog: Catalog
    blueprints: tuple[tuple[str, PluginBlueprint], ...]


def prepare_plugins(
    settings: tuple[PluginSettings, ...],
    *,
    base_dir: Path,
    manifest_dir: Path | None = None,
    media_roots: tuple[Path, ...] | None = None,
    peers: tuple[tuple[str, PluginBlueprint], ...] = (),
    factories: Mapping[str, PluginFactory],
    console_output: Callable[[str], None] | None = None,
) -> PreparedPlugins:
    """校验所有启用插件的配置、依赖与目录声明，构造冻结能力目录（不启动外部资源）。"""
    if not base_dir.is_absolute():
        raise ConfigError("插件路径解析必须提供绝对基准目录。")
    peer_ids = {identity for identity, _ in peers}
    if any(item.enabled and item.instance_id in peer_ids for item in settings):
        raise ConfigError("插件实例身份与已登记同伴冲突。")
    if any(item.enabled and item.instance_id == "image" for item in settings):
        raise ConfigError("plugins: image实例身份已由主体默认看图能力占用。")
    if any(item.enabled and item.instance_id == "audio_file" for item in settings):
        raise ConfigError("plugins: audio_file实例身份已由主体默认音频读取能力占用。")
    if any(item.enabled and item.instance_id == "video_file" for item in settings):
        raise ConfigError("plugins: video_file实例名已被主体默认视频读取能力占用。")
    if any(item.enabled and item.instance_id == "stickers" for item in settings):
        raise ConfigError("plugins: stickers 实例身份已由共享贴纸库占用。")
    if console_output is not None and any(
        item.enabled and item.instance_id == "console" for item in settings
    ):
        raise ConfigError("plugins: console 实例身份已由控制台接入占用。")
    objects = [
        ObjectDeclaration("subject", "me", "持续主体"),
        ObjectDeclaration("world", "world", "已装配环境"),
    ]
    blueprints: list[tuple[str, PluginBlueprint]] = [
        ("image", images_blueprint(base_dir, media_roots=media_roots)),
        ("audio_file", audio_files_blueprint(base_dir, media_roots=media_roots)),
        ("video_file", video_files_blueprint(base_dir, media_roots=media_roots)),
        ("stickers", stickers_blueprint()),
        *peers,
    ]
    for _, blueprint in blueprints:
        objects.extend(blueprint.objects)
    if console_output is not None:
        console = console_blueprint(console_output)
        objects.extend(console.objects)
        blueprints.append(("console", console))
    for item in settings:
        if not item.enabled:
            continue
        factory = factories.get(item.entry)
        if factory is None:
            factory = _external_factory(item.factory_entry, base_dir, manifest_dir)
        try:
            blueprint = factory.prepare(item.instance_id, item.configuration(), base_dir)
        except ValidationError as error:
            issues = error.errors(include_input=False, include_context=False, include_url=False)
            fields = [".".join(str(part) for part in issue["loc"]) for issue in issues]
            raise ConfigError(
                f"plugins.{item.instance_id}: 配置字段无效：{', '.join(fields)}"
            ) from None
        for module_name in blueprint.required_modules:
            try:
                available = importlib.util.find_spec(module_name) is not None
            except (ImportError, ModuleNotFoundError, ValueError):
                available = False
            if not available:
                raise ConfigError(f"plugins.{item.instance_id}: 缺少依赖 {module_name}")
        objects.extend(blueprint.objects)
        blueprints.append((item.instance_id, blueprint))
    if any(obj.parent_id == "phone" for obj in objects) and not any(
        obj.object_id == "phone" for obj in objects
    ):
        objects.append(ObjectDeclaration("phone", "phone", "手机应用", "subject"))
    names = tuple(item.definition for _, blueprint in blueprints for item in blueprint.activities)
    capabilities = (
        activity_declaration(names),
        *tuple(capability for _, blueprint in blueprints for capability in blueprint.capabilities),
    )
    catalog = Catalog(tuple(objects), capabilities)
    return PreparedPlugins(catalog, tuple(blueprints))


def _external_factory(entry: str, base_dir: Path, manifest_dir: Path | None) -> PluginFactory:
    """解析显式 ``module:attribute`` 或 ``local/<name>:attribute`` 插件工厂入口。"""
    module_name, separator, attribute = entry.partition(":")
    if (
        not separator
        or not module_name
        or not attribute.isidentifier()
        or attribute.startswith("_")
    ):
        raise ConfigError(f"插件入口未登记且不是 module:attribute：{entry}")
    try:
        module = (
            _local_module(module_name.removeprefix("local/"), base_dir, manifest_dir)
            if module_name.startswith("local/")
            else importlib.import_module(module_name)
        )
        value: object = getattr(module, attribute)
    except (ImportError, AttributeError) as error:
        raise ConfigError(f"无法加载插件纯声明入口：{entry}（{error}）") from error
    if not isinstance(value, PluginFactory):
        raise ConfigError(f"插件入口必须导出 PluginFactory：{entry}")
    return value


def _local_module(name: str, base_dir: Path, manifest_dir: Path | None) -> ModuleType:
    """按显式 ``local/包名`` 加载配置目录下 ``plugins/<name>/__init__.py``。"""
    if not name.isidentifier() or name.startswith("_"):
        raise ConfigError("本地插件入口必须为 local/包名:factory。")
    root = (base_dir / "plugins").resolve()
    if manifest_dir is not None and not (root / name).exists():
        root = (manifest_dir / "plugins").resolve()
    package = (root / name).resolve()
    if package.parent != root:
        raise ConfigError("本地插件必须位于配置目录的 plugins 子目录。")
    source = package / "__init__.py"
    if not source.is_file():
        raise ConfigError(f"本地插件不存在：plugins/{name}/__init__.py")
    identity = "_purrcept_local_" + hashlib.sha256(str(package).encode()).hexdigest()[:20]
    existing = sys.modules.get(identity)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        identity, source, submodule_search_locations=[str(package)]
    )
    if spec is None or spec.loader is None:
        raise ConfigError(f"无法加载本地插件：{name}")
    module: ModuleType = importlib.util.module_from_spec(spec)
    sys.modules[identity] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        for key in tuple(sys.modules):
            if key == identity or key.startswith(identity + "."):
                del sys.modules[key]
        raise
    return module
