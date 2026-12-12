"""验证核心分层依赖方向、顶层公开入口与历史数据库版本边界。

只守护真正防止架构腐化的单向依赖边界和核心门面能力存在性，不再用 ast.dump 锁死
EngineHost 的具体形参结构，允许向门面自然增加可选参数或管理接口。
"""

import ast
import hashlib
import sqlite3
import tomllib
from pathlib import Path

import pytest

import purrcept_engine
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.values import JsonObject, decode_object

_ROOT = Path(__file__).parents[1]
_SOURCE = _ROOT / "src/purrcept_engine"
_BASELINE = Path(__file__).with_name("fixtures") / "architecture_baseline.json"

_REQUIRED_HOST_METHODS: dict[str, bool] = {
    "__init__": False,
    "start": True,
    "close": True,
    "submit": True,
    "execute": True,
    "invoke": True,
    "query": False,
    "query_health": False,
    "query_panel": True,
    "submit_control": True,
    "query_control": True,
    "query_reviews": True,
    "query_review": True,
}


def baseline() -> JsonObject:
    """读取历史数据库 DDL 基线用于测试旧版本升级拒绝边界。"""
    return decode_object(_BASELINE.read_bytes())


def imports(tree: ast.AST, package: str) -> tuple[str, ...]:
    """提取模块内的全部导入目标（含相对导入与类型注解导入）。"""
    result: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.extend(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                prefix = parts[: len(parts) - node.level + 1]
                module = ".".join(prefix + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            result.append(module)
            result.extend(module + "." + item.name for item in node.names)
    return tuple(result)


@pytest.mark.parametrize("area", ["domain", "infrastructure", "plugin_system", "plugins"])
def test_dependency_direction_has_no_reverse_resource_import(area: str) -> None:
    """守护核心单向依赖：领域层不反向依赖应用/基础设施，插件之间不私自跨包耦合。"""
    forbidden = {
        "domain": (
            "purrcept_engine.app",
            "purrcept_engine.infrastructure",
            "purrcept_engine.plugins",
            "purrcept_engine.plugin_system",
            "purrcept_litellm",
            "litellm",
            "openai",
            "sqlite3",
            "subprocess",
            "multiprocessing",
            "ctypes",
            "importlib",
        ),
        "infrastructure": ("purrcept_engine.app", "purrcept_engine.plugins"),
        "plugin_system": (
            "purrcept_engine.app",
            "purrcept_engine.infrastructure",
            "purrcept_engine.plugins",
        ),
        "plugins": ("purrcept_engine.app", "purrcept_engine.infrastructure.sqlite"),
    }[area]
    violations: list[str] = []
    for path in (_SOURCE / area).rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        package = ".".join(("purrcept_engine", *path.relative_to(_SOURCE).parent.parts))
        for dependency in imports(tree, package):
            if any(dependency == item or dependency.startswith(item + ".") for item in forbidden):
                violations.append(f"{path.relative_to(_SOURCE)} -> {dependency}")
        if area == "domain":
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "httpx"
                    and node.func.attr in {"AsyncClient", "Client"}
                ):
                    violations.append(f"{path.relative_to(_SOURCE)} constructs HTTP resource")
        if area == "plugins":
            own = path.relative_to(_SOURCE / "plugins").parts[0].removesuffix(".py")
            all_plugins = tuple(
                sorted(
                    entry.name
                    for entry in (_SOURCE / "plugins").iterdir()
                    if entry.is_dir() and not entry.name.startswith("_")
                )
            )
            for dependency in imports(tree, package):
                for other in all_plugins:
                    prefix = "purrcept_engine.plugins." + other
                    if other != own and (
                        dependency == prefix or dependency.startswith(prefix + ".")
                    ):
                        violations.append(f"{path.relative_to(_SOURCE)} -> {dependency}")
    assert violations == []


def test_host_core_entrypoints_and_root_exports_exist() -> None:
    """验证 EngineHost 核心公开方法与顶层包导出可用，不锁死可选参数扩展。"""
    tree = ast.parse((_SOURCE / "app/host.py").read_text(encoding="utf-8"))
    host = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "EngineHost"
    )
    methods: dict[str, bool] = {}
    properties: set[str] = set()
    for node in host.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_prop = any(
                isinstance(dec, ast.Name) and dec.id == "property" for dec in node.decorator_list
            )
            if is_prop:
                properties.add(node.name)
            else:
                methods[node.name] = isinstance(node, ast.AsyncFunctionDef)

    assert {"config", "catalog"} <= properties
    for name, expected_async in _REQUIRED_HOST_METHODS.items():
        assert name in methods, f"EngineHost 缺少公开方法 {name}"
        assert methods[name] is expected_async, f"EngineHost.{name} 异步契约不匹配"

    original = baseline()
    expected_exports = original["root_exports"]
    assert isinstance(expected_exports, list)
    assert set(expected_exports) <= set(purrcept_engine.__all__)


async def test_legacy_architecture_database_is_rejected_without_mutation(tmp_path: Path) -> None:
    """确认不受支持的远古数据库格式会被安全拒绝且不破坏原文件字节。"""
    from purrcept_engine.errors import StorageError

    original = baseline()
    statements = original["statements"]
    assert isinstance(statements, list)
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        for statement in statements:
            assert isinstance(statement, str)
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version={original['format_version']}")
        connection.execute(f"PRAGMA application_id={original['application_id']}")
    before = path.read_bytes()
    with pytest.raises(StorageError) as error:
        await Store.open(path)
    assert error.value.code == "unsupported_format"
    assert path.read_bytes() == before


def test_migrated_namespaces_have_no_compatibility_modules() -> None:
    """确认旧顶层目录已清理干净。"""
    for name in ("subject", "context", "execution", "storage"):
        assert list((_SOURCE / name).rglob("*.py")) == []
    assert not (_SOURCE / "plugins/base.py").exists()


_SILENT_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})
_CRITICAL_SWALLOW_AREAS = ("domain/subject", "infrastructure/models")
_CRITICAL_EXCEPTIONS = frozenset({"TimeoutError", "ModelError", "ModelRequestError"})
_BOILERPLATE_DISCLAIMERS = (
    "不借用外部资源",
    "等待取消不撤销已受理工作",
    "unknown 不证明效果未发生",
    "实例字段构造后不可重新赋值",
)
_REGISTERED_ANY_MODULES = frozenset(
    {
        "infrastructure/models/responses_prefix.py",
        "plugins/subagent/__init__.py",
        "plugins/voice_input/capture.py",
        "plugins/voice_input/vad.py",
    }
)
_ALLOWED_APP_PROTOCOLS = frozenset({"_Invoke", "LineReader", "_FileType", "_Peek"})
_STORE_MAX_METHODS = 85


def _exception_names(node: ast.expr | None) -> tuple[str, ...]:
    """提取 except 子句捕获的异常类型名称。"""
    if node is None:
        return ("<bare>",)
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        return (node.attr,)
    if isinstance(node, ast.Tuple):
        names: list[str] = []
        for item in node.elts:
            names.extend(_exception_names(item))
        return tuple(names)
    return ()


def _is_noop_handler(body: list[ast.stmt]) -> bool:
    """判断异常处理器是否只包含 pass 或省略号，未记录日志也未重抛。"""
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def test_no_silent_broad_or_critical_exception_swallow() -> None:
    """禁止在源码中静默吞掉宽泛异常，或在主脑/模型链路静默吞掉关键超时与模型异常。"""
    violations: list[str] = []
    for path in sorted(_SOURCE.rglob("*.py")):
        rel = path.relative_to(_SOURCE).as_posix()
        in_critical_area = rel.startswith(_CRITICAL_SWALLOW_AREAS)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler) or not _is_noop_handler(node.body):
                continue
            names = _exception_names(node.type)
            if "<bare>" in names or any(name in _SILENT_BROAD_EXCEPTIONS for name in names):
                violations.append(f"{rel}:{node.lineno} silent swallow {names}")
            elif in_critical_area and any(name in _CRITICAL_EXCEPTIONS for name in names):
                violations.append(f"{rel}:{node.lineno} critical silent swallow {names}")
    assert violations == []


def test_no_ast_dump_in_tests() -> None:
    """架构及回归测试不得使用 ast.dump 锁死方法形参或语法树细节。"""
    violations: list[str] = []
    for path in sorted((_ROOT / "tests").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "ast"
                and node.func.attr == "dump"
            ):
                violations.append(f"{path.relative_to(_ROOT).as_posix()}:{node.lineno}")
    assert violations == []


def test_no_type_ignore_or_unregistered_any_in_src() -> None:
    """源码禁止使用 # type: ignore，并将 typing.Any 严格限制在已登记的第三方非类型化边界。"""
    ignore_violations: list[str] = []
    any_modules: set[str] = set()
    for path in sorted(_SOURCE.rglob("*.py")):
        rel = path.relative_to(_SOURCE).as_posix()
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "type: ignore" in line:
                ignore_violations.append(f"{rel}:{lineno}")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "typing":
                if any(alias.name == "Any" for alias in node.names):
                    any_modules.add(rel)
    assert ignore_violations == []
    assert any_modules <= _REGISTERED_ANY_MODULES


def test_no_public_port_or_binding_proliferation_in_app() -> None:
    """禁止在 app/ 中新增无意义的 Protocol、*Port 或 *Binding 传声筒抽象。"""
    violations: list[str] = []
    for path in sorted((_SOURCE / "app").rglob("*.py")):
        rel = path.relative_to(_SOURCE).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            is_protocol = any(
                (isinstance(base, ast.Name) and base.id == "Protocol")
                or (isinstance(base, ast.Attribute) and base.attr == "Protocol")
                for base in node.bases
            )
            if (
                is_protocol or node.name.endswith(("Port", "Binding"))
            ) and node.name not in _ALLOWED_APP_PROTOCOLS:
                violations.append(f"{rel}:{node.lineno} {node.name}")
    assert violations == []


def test_store_facade_method_budget() -> None:
    """限制单一 Store 门面方法数继续膨胀，促使新增持久化逻辑按业务域独立子仓库。"""
    tree = ast.parse((_SOURCE / "infrastructure/sqlite/store.py").read_text(encoding="utf-8"))
    store_cls = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Store"
    )
    methods = [
        node.name
        for node in store_cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    assert len(methods) <= _STORE_MAX_METHODS


def test_no_boilerplate_contract_disclaimers_in_docstrings() -> None:
    """禁止在源码 Docstring 中重复堆砌固定免责合同体套话。"""
    violations: list[str] = []
    for path in sorted(_SOURCE.rglob("*.py")):
        rel = path.relative_to(_SOURCE).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                continue
            doc = ast.get_docstring(node)
            if not doc:
                continue
            for phrase in _BOILERPLATE_DISCLAIMERS:
                if phrase in doc:
                    name = getattr(node, "name", "<module>")
                    violations.append(f"{rel}:{name} contains '{phrase}'")
    assert violations == []


def test_default_template_keeps_internal_execution_limits_hidden() -> None:
    """默认配置模板面向新手渐进披露，不得取消注释平铺底层沙箱或上下文内部配额表。"""
    raw = tomllib.loads((_SOURCE / "app/default.toml").read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    assert "execution" not in raw
    assert "context" not in raw
    assert "storage" not in raw


def test_webui_views_hide_internal_telemetry_identifiers() -> None:
    """WebUI 界面视图不得直接向最终用户暴露纯内部实现指标名。"""
    frontend_src = _ROOT / "frontend/src"
    if not frontend_src.is_dir():
        pytest.skip("当前环境不含 frontend/src 源码目录")
    tsx_files = sorted(frontend_src.rglob("*.tsx"))
    assert tsx_files
    violations: list[str] = []
    for path in tsx_files:
        text = path.read_text(encoding="utf-8")
        for marker in ("run_generation", "logical_bytes"):
            if marker in text:
                violations.append(f"{path.relative_to(_ROOT).as_posix()} mentions {marker}")
    assert violations == []


def test_vendor_artifacts_match_documented_sha256() -> None:
    """存在仓内冻结发行产物时，其 SHA-256 必须与对应清单记录一致。"""
    checks = (
        (_ROOT / "vendor/purrcept_litellm-0.2.3-py3-none-any.whl", _ROOT / "vendor/README.md"),
        (_ROOT / "frontend/vendor/purrcept-cel.tgz", _ROOT / "frontend/vendor/README.md"),
    )
    for artifact, manifest in checks:
        if not artifact.is_file():
            continue
        assert manifest.is_file(), f"缺少校验清单：{manifest}"
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        assert digest in manifest.read_text(encoding="utf-8"), f"{artifact.name} SHA-256 与清单不符"


def test_all_builtin_plugins_prepare_purely_and_render_strict_catalog(tmp_path: Path) -> None:
    """所有内置插件在 prepare 阶段不得产生磁盘副作用，且能力契约须严格校验并无套话渲染。"""
    from purrcept_engine.app.assembly import prepare_plugins
    from purrcept_engine.app.config import PluginSettings
    from purrcept_engine.app.onboarding import PLUGIN_GUIDES

    guides_by_entry = {
        guide.entry: tomllib.loads(guide.toml_snippet)["plugins"][0] for guide in PLUGIN_GUIDES
    }
    computer_raw = guides_by_entry["computer"]
    for entry, raw in guides_by_entry.items():
        case_dir = tmp_path / entry
        case_dir.mkdir()
        selected = (
            [PluginSettings.model_validate(computer_raw), PluginSettings.model_validate(raw)]
            if entry in ("browser", "meme", "gpt_image")
            else [PluginSettings.model_validate(raw)]
        )
        prepared = prepare_plugins(tuple(selected), base_dir=case_dir, factories={})
        assert list(case_dir.iterdir()) == [], f"插件 {entry} 在 prepare 阶段产生了磁盘副作用"
        assert "{path}" not in prepared.catalog.instructions, f"插件 {entry} 存在未渲染 {{path}}"
        for binding in prepared.catalog.bindings.values():
            assert binding.declaration.parameters.model_config.get("extra") == "forbid", (
                f"{binding.path} 参数模型缺少 extra='forbid'"
            )
            for phrase in _BOILERPLATE_DISCLAIMERS:
                assert phrase not in binding.declaration.description
                assert phrase not in binding.declaration.usage
                assert phrase not in binding.schema_json
