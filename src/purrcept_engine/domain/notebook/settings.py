"""声明 Notebook 语义向量索引的模型、端点与凭据配置。"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator

Nonempty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class EmbeddingSettings(BaseModel):
    """Notebook 向量检索配置；model_id 标识向量空间版本，变更后需重建索引。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    model: Nonempty
    model_id: Nonempty
    api_base: Nonempty
    api_key: SecretStr | None = None
    timeout_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 30.0

    @field_validator("model")
    @classmethod
    def _openai_protocol(cls, value: str) -> str:
        """要求模型标识以非空 openai/ 协议前缀开头。"""
        prefix, separator, model = value.partition("/")
        if prefix != "openai" or not separator or not model.strip():
            raise ValueError("Embedding model 必须使用非空 openai/ 协议标识。")
        return value

    @field_validator("api_base")
    @classmethod
    def _explicit_endpoint(cls, value: str) -> str:
        """校验端点为不含内嵌凭据、查询串与片段的 HTTP(S) URL。"""
        try:
            url = urlsplit(value)
            valid = (
                url.scheme in ("http", "https")
                and url.hostname is not None
                and url.username is None
                and url.password is None
                and not url.query
                and not url.fragment
            )
            _ = url.port
        except ValueError:
            raise ValueError("Embedding api_base 必须是无内嵌凭据的完整 HTTP(S) URL。") from None
        if not valid:
            raise ValueError("Embedding api_base 必须是无内嵌凭据的完整 HTTP(S) URL。")
        return value

    @field_validator("api_key")
    @classmethod
    def _explicit_credential(cls, value: SecretStr | None) -> SecretStr | None:
        """省略表示免密；显式填写时不能为空白字符串。"""
        if value is not None and not value.get_secret_value().strip():
            raise ValueError("Embedding api_key 不能是空字符串。")
        return value
