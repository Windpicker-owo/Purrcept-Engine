"""世界节点对象声明、能力契约与启动期冻结目录 Catalog。"""

from __future__ import annotations

import hashlib
import json
import keyword
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from typing import Literal

from purrcept_core.models import PromptTemplate, RenderPolicy
from pydantic import BaseModel

from purrcept_engine.errors import ConfigError

_CAPABILITY_ENTRY_PROMPT = PromptTemplate(
    "execution.capability_entry",
    "{path}\n{description}\nusage: {usage}\nparameters: {schema}\nexample: {example}",
    policies={
        key: RenderPolicy(str) for key in ("path", "description", "usage", "schema", "example")
    },
)


@dataclass(frozen=True, slots=True)
class ObjectDeclaration:
    """世界节点树中的对象声明；根节点的 segment 必须为 me 或 world。"""

    object_id: str
    segment: str
    description: str
    parent_id: str | None = None


@dataclass(frozen=True, slots=True)
class CapabilityDeclaration[Parameters: BaseModel]:
    """挂载在指定对象下的能力契约，包含 Pydantic 参数模型、超时与调用示例。"""

    capability_id: str
    object_id: str
    name: str
    description: str
    parameters: type[Parameters]
    timeout_seconds: float
    example: str
    usage: str = ""
    concurrency: Literal["parallel", "target_serial"] = "parallel"
    control: bool = False


@dataclass(frozen=True, slots=True)
class Binding:
    """冻结目录中按完整调用路径索引的能力绑定与规范 JSON Schema。"""

    path: str
    declaration: CapabilityDeclaration[BaseModel]
    schema_json: str


@dataclass(frozen=True, slots=True, init=False)
class Catalog:
    """启动时校验并冻结的世界节点目录，同时产出给主脑的稳定指令文本与内容摘要版本。"""

    objects: Mapping[str, ObjectDeclaration]
    object_paths: Mapping[str, str]
    bindings: Mapping[str, Binding]
    instructions: str
    version: str

    def __init__(
        self,
        objects: tuple[ObjectDeclaration, ...],
        capabilities: tuple[CapabilityDeclaration[BaseModel], ...],
    ) -> None:
        by_id: dict[str, ObjectDeclaration] = {}
        for item in objects:
            if not item.object_id or item.object_id in by_id:
                raise ConfigError("对象身份为空或重复。")
            _segment(item.segment)
            by_id[item.object_id] = item

        paths: dict[str, str] = {}
        for object_id in by_id:
            _object_path(object_id, by_id, paths, set())
        if len(set(paths.values())) != len(paths):
            raise ConfigError("不同对象占用了同一个模型路径。")

        bindings: dict[str, Binding] = {}
        capability_ids: set[str] = set()
        for declaration in capabilities:
            _segment(declaration.name)
            if not declaration.capability_id or declaration.capability_id in capability_ids:
                raise ConfigError("能力身份为空或重复。")
            capability_ids.add(declaration.capability_id)
            parent_path = paths.get(declaration.object_id)
            if parent_path is None:
                raise ConfigError("能力目标没有对应的对象声明。")
            path = f"{parent_path}.{declaration.name}"
            if path in bindings or path in paths.values():
                raise ConfigError("能力与对象路径冲突。")
            if (
                isinstance(declaration.timeout_seconds, bool)
                or not isfinite(declaration.timeout_seconds)
                or declaration.timeout_seconds <= 0
            ):
                raise ConfigError("能力必须声明正的有限超时。")
            if not declaration.description or not declaration.example:
                raise ConfigError("能力必须声明使用语义及调用示例。")
            if not issubclass(declaration.parameters, BaseModel):
                raise ConfigError("能力参数必须声明 Pydantic 模型。")

            schema_json = json.dumps(
                declaration.parameters.model_json_schema(),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            bindings[path] = Binding(path, declaration, schema_json)

        object.__setattr__(self, "objects", MappingProxyType(by_id))
        object.__setattr__(self, "object_paths", MappingProxyType(paths))
        object.__setattr__(self, "bindings", MappingProxyType(dict(sorted(bindings.items()))))
        instructions = self._instructions()
        object.__setattr__(self, "instructions", instructions)
        object.__setattr__(
            self, "version", hashlib.sha256(instructions.encode("utf-8")).hexdigest()
        )

    def resolve(self, path: str) -> Binding:
        """按精确调用路径解析能力绑定，路径不存在时抛出 LookupError。"""
        try:
            return self.bindings[path]
        except KeyError:
            raise LookupError(f"不存在已装配能力路径：{path}") from None

    def _instructions(self) -> str:
        entries: list[str] = []
        for path, binding in self.bindings.items():
            declaration = binding.declaration
            example_text = declaration.example.replace("{", "{{").replace("}", "}}")
            example_template = PromptTemplate(
                "execution.capability_example", example_text.replace("{{path}}", "{path}")
            )
            example = example_template.render(
                {"path": path} if "path" in example_template.fields else {}
            )
            entries.append(
                _CAPABILITY_ENTRY_PROMPT.render(
                    {
                        "path": path,
                        "description": declaration.description,
                        "usage": declaration.usage,
                        "schema": binding.schema_json,
                        "example": example,
                    }
                )
            )
        return "\n\n".join(entries)


def _segment(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value.isidentifier()
        or keyword.iskeyword(value)
        or value.startswith("_")
    ):
        raise ConfigError("模型路径片段必须是公开 Python 标识符。")


def _object_path(
    object_id: str,
    objects: dict[str, ObjectDeclaration],
    paths: dict[str, str],
    visiting: set[str],
) -> str:
    known_path = paths.get(object_id)
    if known_path is not None:
        return known_path
    if object_id in visiting:
        raise ConfigError("对象父链形成循环。")
    visiting.add(object_id)
    item = objects[object_id]
    if item.parent_id is None:
        if item.segment not in {"me", "world"}:
            raise ConfigError("根对象路径必须为 me 或 world。")
        path = item.segment
    else:
        if item.parent_id not in objects:
            raise ConfigError("对象父节点不存在。")
        parent_path = _object_path(item.parent_id, objects, paths, visiting)
        path = f"{parent_path}.{item.segment}"
    visiting.remove(object_id)
    paths[object_id] = path
    return path
