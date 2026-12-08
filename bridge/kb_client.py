"""公共知识库（共享参考资料）HTTP 客户端。

独立于 :class:`bridge.sw_client.SocialWorkClient`——后者走 ``/api/sw/*``，
用 Bearer 会话 token；本模块走 ``/api/kb/public/*``，用 ``X-Api-Key`` 头
（长期 API Key，不过期）。两条通道凭据体系不同，混用一个 client 会让
「会话 token 过期 → 入库断」变成静默故障，所以拆开。

端点契约（见 social-worker/docs/API-使用说明.md §4.5.1）::

    POST /api/kb/public/ingest
        body: {"url": "...", "category": "时事资讯|政策文件|其他"}
        成功: {"ok": true, "token": "local-...", "title": "...", "cognee": "ok|skip", ...}
        409:  DUPLICATE（同 URL 已入库）/ BUSY（另一入库任务在跑）
        400:  INVALID_URL / INVALID_CATEGORY / INVALID
        502:  FETCH_FAILED
        503:  ARCHIVE_FAILED
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit

import httpx

from .sw_client import SwApiError, normalize_base_url

__all__ = ["KbIngestClient"]

#: 从 bridge 配置 / 环境变量读 API Key 的键名（优先级：env > config 字段）。
API_KEY_ENV = "SW_KB_API_KEY"


class KbIngestClient:
    """公共知识库入库端点的 async 客户端（X-Api-Key 鉴权）。

    用法::

        client = KbIngestClient(base_url="http://127.0.0.1:8001",
                                api_key="sk-sw-xxx")
        result = await client.ingest_url(
            "https://mp.weixin.qq.com/s/...", category="时事资讯")
        await client.aclose()
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 300.0,
        transport: Any = None,
    ) -> None:
        if not api_key:
            raise ValueError("api_key 不能为空")
        self.base_url = normalize_base_url(base_url)
        self.timeout = float(timeout)
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            verify=True,
            timeout=self.timeout,
            transport=transport,
            headers={"X-Api-Key": api_key.strip()},
        )

    @classmethod
    def from_config(cls, cfg: Any) -> "KbIngestClient | None":
        """从 :class:`bridge.config.Config` 构造；缺 key 时返回 None（不启功能）。"""
        api_key = (
            os.environ.get(API_KEY_ENV)
            or getattr(cfg, "kb_api_key", "")
            or ""
        ).strip()
        if not api_key:
            return None
        return cls(
            base_url=cfg.sw.base_url,
            api_key=api_key,
            timeout=cfg.sw.timeout if hasattr(cfg.sw, "timeout") else 300.0,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def ingest_url(
        self,
        url: str,
        *,
        category: str = "时事资讯",
    ) -> dict[str, Any]:
        """按 URL 入库；返回服务端 JSON（ok=True 才表示成功）。

        重复链接（409 DUPLICATE）不视为错误，返回 ``{"ok": False, "duplicate": True, ...}``
        让调用方决定话术。其它非 2xx 抛 :class:`SwApiError`。
        """
        host = urlsplit(url).hostname or ""
        if not host.lower().endswith("mp.weixin.qq.com"):
            raise SwApiError(
                "INVALID_URL",
                "仅支持公众号链接（mp.weixin.qq.com）",
                hint="其它链接请先在浏览器打开、复制正文后用 /kb/public/text-ingest",
            )

        resp = await self._client.post(
            "/api/kb/public/ingest",
            json={"url": url, "category": category},
        )

        if resp.status_code == 409:
            code = ""
            try:
                body = resp.json()
                code = str(body.get("error", {}).get("code") or body.get("code") or "")
            except (ValueError, AttributeError):
                pass
            duplicate = "DUPLICATE" in code.upper()
            return {
                "ok": False,
                "duplicate": duplicate,
                "busy": not duplicate,
                "http_status": 409,
            }

        if resp.status_code >= 400:
            code = ""
            message = resp.text[:300]
            try:
                body = resp.json()
                err = body.get("error", body) if isinstance(body, dict) else {}
                code = str(err.get("code") or "")
                message = str(err.get("message") or message)
            except (ValueError, AttributeError):
                pass
            raise SwApiError(
                code or "HTTP_ERROR",
                message,
                hint=str(url),
                status_code=resp.status_code,
            )

        try:
            data = resp.json()
        except ValueError:
            raise SwApiError("BAD_RESPONSE", "入库端点返回了非 JSON 响应", hint=url)
        return data
