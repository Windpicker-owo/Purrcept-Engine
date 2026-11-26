"""按模型持久化 Live2D 表演偏好（姿态偏移、口型曲线与待机参数），支持乐观锁与自动备份。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class Preferences(BaseModel):
    """单个模型的持久表演偏好（控制通道偏移、口型响应与待机节奏）。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    model_id: str = Field(min_length=1)
    idle_enabled: bool = True
    idle_interval_seconds: float = Field(default=3.2, ge=1, le=12)
    idle_gaze_scale: float = Field(default=1.0, ge=0, le=2)
    idle_posture_scale: float = Field(default=1.0, ge=0, le=2)
    head_x: float = Field(default=0.0, ge=-0.6, le=0.6)
    head_y: float = Field(default=0.0, ge=-0.6, le=0.6)
    head_z: float = Field(default=0.0, ge=-0.6, le=0.6)
    body_x: float = Field(default=0.0, ge=-0.5, le=0.5)
    body_y: float = Field(default=0.0, ge=-0.5, le=0.5)
    body_z: float = Field(default=0.0, ge=-0.5, le=0.5)
    gaze_x: float = Field(default=0.0, ge=-0.5, le=0.5)
    gaze_y: float = Field(default=0.0, ge=-0.5, le=0.5)
    eye_open: float = Field(default=1.0, ge=0.2, le=1)
    mouth_gain: float = Field(default=1.0, ge=0, le=4)
    mouth_gamma: float = Field(default=1.0, ge=0.4, le=2)
    mouth_form: float = Field(default=0.0, ge=-1, le=1)
    mouth_form_gain: float = Field(default=1.0, ge=0, le=3)
    mouth_viseme_form_scale: float = Field(default=0.65, ge=0, le=2)
    mouth_attack_seconds: float = Field(default=0.07, ge=0.02, le=0.3)
    mouth_release_seconds: float = Field(default=0.14, ge=0.03, le=0.4)
    mouth_gap_hold_seconds: float = Field(default=0.08, ge=0, le=0.2)


class PreferenceConflict(ValueError):
    """页面版本落后于磁盘，必须重新读取后再保存。"""


def load_preferences(path: Path, model_id: str) -> tuple[Preferences, str]:
    """读取并校验模型偏好文件；文件不存在时返回默认值与 revision='missing'。"""
    try:
        with path.open("rb") as stream:
            raw = stream.read(32769)
    except FileNotFoundError:
        return Preferences(model_id=model_id), "missing"
    if len(raw) > 32768:
        raise ValueError("Live2D 偏好超过 32 KiB。")
    value = Preferences.model_validate_json(raw)
    if value.model_id != model_id:
        raise ValueError("Live2D 偏好与当前校准模型不符。")
    return value, hashlib.sha256(raw).hexdigest()


def save_preferences(path: Path, value: Preferences, previous: str) -> str:
    """校验版本摘要、备份旧文件并原子写入新偏好，返回新文件的 SHA-256 摘要。"""
    _, revision = load_preferences(path, value.model_id)
    if previous != revision:
        raise PreferenceConflict("偏好已被修改，请重新载入后保存。")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (value.model_dump_json(indent=2) + "\n").encode("utf-8")
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _, current = load_preferences(path, value.model_id)
        if current != revision:
            raise PreferenceConflict("保存前偏好已变化，请重新载入。")
        if revision != "missing":
            backup = path.parent / "backups" / (path.name + "." + revision + ".bak")
            backup.parent.mkdir(parents=True, exist_ok=True)
            if not backup.exists():
                backup.write_bytes(path.read_bytes())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return hashlib.sha256(raw).hexdigest()
