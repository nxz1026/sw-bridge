"""桥接器的中性数据结构。

适配器把各平台的消息翻译成 InboundMessage，核心产出 Reply 交给适配器发送。
这里不 import 任何平台 SDK，保证可单独测试。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


MediaKind = Literal["image", "file", "audio"]
ChatType = Literal["p2p", "group"]


@dataclass
class Media:
    """一条待下载的媒体。

    key 是平台自己的资源标识：
      - 飞书：``img_v3_xxx`` / ``file_v3_xxx``
      - 钉钉：downloadCode
    """

    kind: MediaKind
    key: str
    name: str | None = None
    size: int | None = None


@dataclass
class InboundMessage:
    adapter: str
    chat_id: str
    chat_type: ChatType
    sender_id: str
    message_id: str
    text: str | None = None
    media: list[Media] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_p2p(self) -> bool:
        return self.chat_type == "p2p"


@dataclass
class Reply:
    """要回给用户的内容。

    markdown=False 时适配器应退化成纯文本发送。
    ``card`` 是平台相关卡片结构（飞书见 ``core/cards.py``），
    为 None 时按 ``text`` 发；适配器发卡片失败要退化成 ``text``。
    ``data`` 放结构化结果，供卡片渲染与测试断言，不直接发给用户。
    """

    text: str
    markdown: bool = True
    card: dict[str, Any] | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ActionEvent:
    """卡片里的点击/选择。

    ``token`` 是飞书给的延迟更新令牌（30 分钟、最多 2 次），
    适配器拿它原地更新卡片；没有就退回「发一条新卡片」。
    """

    adapter: str
    chat_id: str
    operator_id: str
    message_id: str
    act: str
    value: str = ""
    token: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def session_key(self) -> tuple[str, str]:
        return (self.adapter, self.chat_id)
