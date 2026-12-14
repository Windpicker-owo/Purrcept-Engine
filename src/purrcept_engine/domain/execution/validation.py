"""行动源码的 AST 安全预检与异步函数包装，供宿主预检和隔离 Worker 复检共用。"""

import ast
import textwrap

from purrcept_engine.domain.execution.imports import ALLOWED_MODULES, MODULE_LIST, MODULE_MEMBERS
from purrcept_engine.errors import EngineError

_BANNED_CALLS = frozenset(
    {
        "breakpoint",
        "compile",
        "delattr",
        "dir",
        "eval",
        "exec",
        "getattr",
        "globals",
        "help",
        "input",
        "locals",
        "memoryview",
        "open",
        "setattr",
        "type",
        "vars",
        "__import__",
    }
)
_BANNED_ATTRIBUTES = frozenset(
    {
        "format",
        "format_map",
        "get_loop",
        "cr_frame",
        "cr_code",
        "cr_await",
        "cr_origin",
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "ag_frame",
        "ag_code",
        "ag_await",
        "f_back",
        "f_builtins",
        "f_code",
        "f_globals",
        "f_locals",
        "tb_frame",
        "tb_next",
    }
)
_BANNED_NODES = (
    ast.AsyncFunctionDef,
    ast.AsyncWith,
    ast.ClassDef,
    ast.Delete,
    ast.Global,
    ast.Match,
    ast.Nonlocal,
    ast.With,
    ast.Yield,
    ast.YieldFrom,
)


class ActionSourceError(EngineError):
    """行动源码违反语法、大小或 AST 安全限制时的可纠正错误。"""


def validate_source(code: str, *, max_bytes: int = 256 * 1024) -> str:
    """校验行动源码的 UTF-8 字节数与受限 Python AST，并包装为异步函数源码。"""
    if not isinstance(code, str):
        raise ActionSourceError("行动源码必须是字符串。")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("源码字节上限必须是正整数。")
    try:
        source_size = len(code.encode("utf-8"))
    except UnicodeEncodeError:
        raise ActionSourceError("行动源码包含无效 UTF-8 字符。") from None
    if source_size > max_bytes:
        raise ActionSourceError(f"行动源码超过 {max_bytes} 字节。")

    body = code if code.strip() else "return None"
    try:
        tree = ast.parse(body, filename="<purrcept-action>", mode="exec")
    except SyntaxError as error:
        raise ActionSourceError(f"行动语法第 {error.lineno} 行：{error.msg}。") from None

    for node in ast.walk(tree):
        reason = _rejection(node)
        if reason is not None:
            location = getattr(node, "lineno", None)
            raise ActionSourceError(f"行动第 {location} 行：{reason}。")

    return "async def purrcept_action():\n" + textwrap.indent(body, "    ") + "\n"


def _rejection(node: ast.AST) -> str | None:
    if isinstance(node, _BANNED_NODES):
        return f"不支持 {type(node).__name__}"
    if isinstance(node, ast.Name) and node.id.startswith("_"):
        return "不允许私有名字"
    if isinstance(node, ast.FunctionDef) and node.name.startswith("_"):
        return "不允许私有函数名"
    if isinstance(node, ast.arg) and node.arg.startswith("_"):
        return "不允许私有形参名"
    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_") or node.attr in _BANNED_ATTRIBUTES:
            return f"不允许访问属性 {node.attr}"
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in _BANNED_CALLS:
            return f"不允许调用 {node.func.id}"
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        if isinstance(node, ast.ImportFrom):
            if node.level or node.module not in ALLOWED_MODULES:
                return (
                    f"不允许导入 {'.' * node.level}{node.module or ''}，允许的模块为 {MODULE_LIST}"
                )
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_"):
                    return "不允许星号或私有成员导入"
                members = MODULE_MEMBERS.get(node.module)
                if members is not None and alias.name not in members.split():
                    return f"{node.module} 不提供 {alias.name}，可用成员为 {members}"
        else:
            for alias in node.names:
                if alias.name not in ALLOWED_MODULES:
                    return f"不允许导入 {alias.name}，允许的模块为 {MODULE_LIST}"
        if any(alias.asname is not None and alias.asname.startswith("_") for alias in node.names):
            return "不允许私有导入别名"
    return None
