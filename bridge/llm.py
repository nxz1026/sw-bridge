"""极简 OpenAI 兼容对话客户端（非流式）。

只做一件事：把 messages 发出去，拿回 text。不重试、不猜模型能力，
失败就抛 ``LlmError``，由调用方决定怎么告诉用户。
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

log = logging.getLogger("sw.bridge.llm")


class LlmError(RuntimeError):
    """调用 LLM 失败（网络、鉴权、返回格式）。"""


class LlmClient:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        temperature: float = 0.2,
        max_tokens: int = 1200,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self._client = httpx.AsyncClient(timeout=self.timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def ready(self) -> bool:
        return bool(self.base_url and self.model and self.api_key)

    async def chat(self, messages: list[dict[str, Any]]) -> str:
        if not self.ready:
            raise LlmError("LLM 未配置（llm.base_url / model / api_key）")

        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = await self._client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise LlmError(f"请求 LLM 失败：{exc}") from exc

        if response.status_code >= 400:
            body = response.text[:300]
            raise LlmError(f"LLM 返回 {response.status_code}：{body}")

        try:
            data = response.json()
        except ValueError as exc:
            raise LlmError("LLM 返回的不是 JSON") from exc
        try:
            choice = data["choices"][0]
            message = choice.get("message") or {}
        except (KeyError, IndexError, TypeError) as exc:
            raise LlmError("LLM 响应缺少 choices") from exc

        # 推理型模型（如 LongCat）先花 token 想，撞到上限时 content 为空，
        # 只有 reasoning_content；这种情况要明确报出来，否则用户看到空回答。
        content = str(message.get("content") or "").strip()
        if not content:
            reason = choice.get("finish_reason") or "unknown"
            thinking = str(message.get("reasoning_content") or "")
            raise LlmError(
                f"模型只输出了思考过程（finish_reason={reason}，"
                f"思考 {len(thinking)} 字），请调大 llm.max_tokens"
            )
        return content
