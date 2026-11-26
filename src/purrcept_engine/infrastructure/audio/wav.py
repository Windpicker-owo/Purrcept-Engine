"""将单声道 S16LE PCM 字节封装为内存中的标准 WAV 数据。"""

from __future__ import annotations

import io
import wave

from purrcept_engine.domain.audio.errors import AudioError


def encode_wav(pcm: bytes, sample_rate: int) -> bytes:
    """将非空单声道 S16LE PCM 字节封装为 WAV（采样率要求 8000..48000 Hz）。"""
    if not pcm or len(pcm) % 2 or not 8000 <= sample_rate <= 48000:
        raise AudioError("WAV封装需要非空完整S16样本与8000..48000Hz采样率。")
    stream = io.BytesIO()
    with wave.open(stream, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(pcm)
    return stream.getvalue()
