"""适配器契约。

一个适配器 = 一个平台连接。它只做三件事：
  1. 收到消息时，翻译成 InboundMessage 交给 handler
  2. 把 Reply 发回去
  3. 按 Media.key 下载媒体字节

适配器之间互不依赖；核心不 import 任何具体适配器。
"""

from __future__ import annotations

import abc
from collections.abc import Awaitable, Callable

from bridge.core.models import ActionEvent, InboundMessage, Media, Reply

MessageHandler = Callable[[InboundMessage], Awaitable[Reply | None]]
ActionHandler = Callable[[ActionEvent], Awaitable[Reply | None]]


class AdapterError(RuntimeError):
    """适配器层错误。runner 会记录日志，尽量给用户回执。"""


class Adapter(abc.ABC):
    """平台连接的抽象。

    实现约定
    --------
    - ``start()`` 常驻直到 ``stop()``；内部网络异常要自己重启，不要冒泡，
      因为一个平台挂掉不应拖垮整个进程。
    - ``send_text`` / ``send_markdown`` 失败时抛 ``AdapterError``。
    - ``download`` 失败时抛 ``AdapterError``，不要返回空字节。
    """

    name: str = "base"

    @abc.abstractmethod
    async def start(
        self,
        handler: MessageHandler,
        on_action: ActionHandler | None = None,
    ) -> None:
        """常驻接收消息；``on_action`` 为卡片交互回调（平台不支持可忽略）。"""

    @abc.abstractmethod
    async def stop(self) -> None: ...

    @abc.abstractmethod
    async def send_text(self, chat_id: str, text: str) -> None: ...

    async def send_markdown(self, chat_id: str, text: str) -> None:
        """默认退化为纯文本，平台支持 markdown 时再覆盖。"""
        await self.send_text(chat_id, text)

    async def send_card(self, chat_id: str, card: dict) -> str | None:
        """发一张卡片。默认不支持，抛 :class:`AdapterError` 让上层退化成文本。

        返回平台消息 ID（支持时），供后续原地刷新使用。
        """
        raise AdapterError(f"{self.name} 不支持卡片")

    async def update_card_message(self, message_id: str, card: dict) -> None:
        """按 message_id 原地刷新已发送卡片。默认不支持，抛 :class:`AdapterError`。"""
        raise AdapterError(f"{self.name} 不支持原地刷新卡片")

    @abc.abstractmethod
    async def download(self, media: Media) -> bytes: ...

    async def __aenter__(self) -> "Adapter":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop()
