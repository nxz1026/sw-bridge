"""企业微信适配器（占位，暂缓接入）。

为什么暂缓
----------
1. 外部客户群无法添加机器人：企业微信的群机器人只能加在企业内部群里，客户群
   （外部群）没有可用的机器人入口，而本项目的主要场景恰恰是社区/客户群。
2. 群聊里机器人只能收文本 / 图文消息：图片、文件等媒体不会推给机器人，做不到
   「发图片自动 OCR 入库」的核心流程。

因此这里只保留契约形状：所有实际动作都抛 ``AdapterError``，由 runner 统一
记录并回执；等企业微信开放客户群机器人或群内媒体回调后再补实现。
"""

from __future__ import annotations

from bridge.adapters.base import ActionHandler, Adapter, AdapterError, MessageHandler
from bridge.core.models import Media

DEFAULT_REASON = "企业微信路线暂缓：外部客户群无法添加机器人"


class WecomAdapter(Adapter):
    """企业微信适配器占位。

    不做任何网络连接；``probe()`` 用来在注册表/自检里说明暂缓原因。
    """

    name = "wecom"

    def __init__(self, *, reason: str = DEFAULT_REASON) -> None:
        self.reason = reason

    async def probe(self) -> str:
        """返回暂缓原因，供启动自检或状态查询展示。"""
        return self.reason

    async def start(
        self,
        handler: MessageHandler,
        on_action: ActionHandler | None = None,
    ) -> None:
        raise AdapterError(self.reason)

    async def stop(self) -> None:
        """没有启动过，停止是空操作。"""
        return None

    async def send_text(self, chat_id: str, text: str) -> None:
        raise AdapterError(self.reason)

    async def download(self, media: Media) -> bytes:
        raise AdapterError(self.reason)
