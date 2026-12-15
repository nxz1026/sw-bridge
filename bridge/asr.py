"""本地语音识别（faster-whisper CPU int8）。

直接从内存字节流解码飞书 opus/ogg/wav 等音频格式，无需外部 ffmpeg 进程，
避免触发飞书开放平台 speech_to_text 限流与 60 秒时长限制。
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import threading
from typing import Any

log = logging.getLogger("sw.bridge.asr")

DEFAULT_INITIAL_PROMPT = (
    "以下是社工外勤现场语音记录，常用词包括：社区、居民、活动、简报、"
    "缺件、台账、督导审阅、惠民、花都、长者、签到表、物资。"
)


DEFAULT_GATEWAY_URL = "http://127.0.0.1:4001/v1/audio/transcriptions"
DEFAULT_GATEWAY_MODEL = "whisper-small"


def _resolve_api_key(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    for env_name in ("SW_ASR_API_KEY", "LITELLM_API_KEY", "LITELLM_MASTER_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    env_file = os.environ.get("LITELLM_ENV_FILE", "/home/ubuntu/.env")
    try:
        with open(env_file, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("LITELLM_MASTER_KEY="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


class LocalWhisperAsr:
    """懒加载、线程安全的本地 faster-whisper 转写器。"""

    def __init__(
        self,
        *,
        model_size: str | None = None,
        cpu_threads: int = 4,
        compute_type: str = "int8",
        language: str = "zh",
        gateway_url: str | None = None,
        gateway_model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.model_size = model_size or os.environ.get("SW_ASR_MODEL", "small")
        self.cpu_threads = int(cpu_threads)
        self.compute_type = compute_type
        self.language = language
        self.gateway_url = (
            gateway_url
            if gateway_url is not None
            else os.environ.get("SW_ASR_URL", DEFAULT_GATEWAY_URL)
        ).strip()
        self.gateway_model = (
            gateway_model
            if gateway_model is not None
            else os.environ.get("SW_ASR_GATEWAY_MODEL", DEFAULT_GATEWAY_MODEL)
        ).strip()
        self.api_key = _resolve_api_key(api_key)
        self._model: Any = None
        self._lock = threading.Lock()

    def _get_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                log.info(
                    "正在加载本地语音模型 faster-whisper(%s, %s, threads=%d)…",
                    self.model_size,
                    self.compute_type,
                    self.cpu_threads,
                )
                self._model = WhisperModel(
                    self.model_size,
                    device="cpu",
                    compute_type=self.compute_type,
                    cpu_threads=self.cpu_threads,
                )
        return self._model

    @staticmethod
    def _decode_16k_mono(audio_bytes: bytes):
        import av
        import numpy as np

        resampler = av.AudioResampler(format="fltp", layout="mono", rate=16000)
        chunks: list[np.ndarray] = []
        with av.open(io.BytesIO(audio_bytes), mode="r") as container:
            for frame in container.decode(audio=0):
                for resampled in resampler.resample(frame):
                    arr = resampled.to_ndarray()
                    if arr.ndim > 1:
                        arr = arr.reshape(-1)
                    chunks.append(arr.astype(np.float32, copy=False))
            for resampled in resampler.resample(None):
                arr = resampled.to_ndarray()
                if arr.ndim > 1:
                    arr = arr.reshape(-1)
                chunks.append(arr.astype(np.float32, copy=False))
        if not chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(chunks)

    def transcribe_sync(self, audio_bytes: bytes) -> str:
        if not audio_bytes:
            return ""
        audio = self._decode_16k_mono(audio_bytes)
        if audio.size == 0:
            return ""
        model = self._get_model()
        segments, _info = model.transcribe(
            audio,
            language=self.language,
            vad_filter=True,
            initial_prompt=DEFAULT_INITIAL_PROMPT,
        )
        parts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
        return " ".join(parts).strip()

    async def transcribe(self, audio_bytes: bytes) -> str:
        if not audio_bytes:
            return ""
        if self.gateway_url:
            try:
                import httpx

                headers = (
                    {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
                )
                async with httpx.AsyncClient(timeout=60.0) as client:
                    resp = await client.post(
                        self.gateway_url,
                        headers=headers,
                        files={"file": ("voice.opus", audio_bytes, "application/octet-stream")},
                        data={
                            "model": self.gateway_model,
                            "language": self.language,
                            "prompt": DEFAULT_INITIAL_PROMPT,
                            "response_format": "json",
                        },
                    )
                if resp.status_code == 200:
                    return str((resp.json() or {}).get("text") or "").strip()
                log.warning("voice-gateway 返回 %s，回退进程内识别", resp.status_code)
            except Exception:
                log.debug("voice-gateway 不可达，回退进程内识别", exc_info=True)
        return await asyncio.to_thread(self.transcribe_sync, audio_bytes)
