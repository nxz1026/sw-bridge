"""飞书适配器辅助函数与常量定义。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Protocol

from bridge.adapters.base import AdapterError
from bridge.core.models import InboundMessage, Media

log = logging.getLogger("sw.bridge.feishu")

IMAGE_RE = re.compile(r"\[(?:Image|图片)\s*:\s*(img_[A-Za-z0-9_\-]+)\]", re.I)
FILE_RE = re.compile(
    r'<file\s+key="(file_[A-Za-z0-9_\-]+)"(?:\s+name="([^"]*)")?'
)
AUDIO_RE = re.compile(
    r'<(?:audio|voice)\s+key="(file_[A-Za-z0-9_\-]+)"|\[(?:Audio|语音)\s*:\s*(file_[A-Za-z0-9_\-]+)\]',
    re.I,
)
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

DEFAULT_TIMEOUT = 90.0
MAX_BACKOFF = 30.0

try:  # 核心会话存储可能尚未就绪，用协议描述适配器依赖的最小接口
    from bridge.core.sessions import SessionStore  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - 取决于仓库当前进度

    class SessionStore(Protocol):  # type: ignore[no-redef]
        def get_pos(self, adapter: str, chat_id: str) -> int | None: ...

        def set_pos(self, adapter: str, chat_id: str, pos: int) -> None: ...


# ── 解析辅助 ──────────────────────────────────────────────


def parse_image_key(content: str) -> str | None:
    """从渲染文本里取 image_key：``[Image: img_x]`` / ``[图片: img_x]``。"""
    match = IMAGE_RE.search(content or "")
    return match.group(1) if match else None


def parse_file(content: str) -> tuple[str, str | None] | None:
    """从渲染文本里取 ``(file_key, name)``；没有 name 属性时 name 为 None。"""
    match = FILE_RE.search(content or "")
    if not match:
        return None
    key, name = match.group(1), match.group(2)
    if name == "":
        name = "未命名文件"
    return key, name


def date_of(create_time: str) -> str:
    match = DATE_RE.match((create_time or "").strip())
    if match:
        return match.group(1)
    import time as _time

    return _time.strftime("%Y-%m-%d")


def lark_result(stdout: str) -> dict:
    """解析 ``lark-cli --json`` 输出，返回其中的 ``data``。

    兼容裸数据（没有 ``ok``/``data`` 包裹）的输入；``ok=false`` 或非法
    JSON 抛 ``AdapterError``。
    """
    text = (stdout or "").strip()
    if not text:
        raise AdapterError("lark-cli 无输出")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AdapterError(f"lark-cli 输出不是 JSON：{text[:300]}") from exc
    if not isinstance(payload, dict):
        raise AdapterError(f"lark-cli 输出不是 JSON 对象：{text[:300]}")

    if payload.get("ok") is False:
        error = payload.get("error") or {}
        if not isinstance(error, dict):
            error = {}
        raise AdapterError(
            f"{error.get('message') or 'lark-cli 调用失败'}"
            f"（{error.get('type')}/{error.get('subtype') or error.get('code')}）"
        )

    if "data" in payload:
        data = payload["data"]
        return data if isinstance(data, dict) else {"data": data}
    if "ok" in payload:
        return {}
    return payload


def _unwrap_event(event: dict) -> dict:
    inner = event.get("event")
    return inner if isinstance(inner, dict) else event


def _message_of(ev: dict) -> dict:
    message = ev.get("message")
    return message if isinstance(message, dict) else ev


def _sender_of(ev: dict) -> dict:
    sender = ev.get("sender")
    return sender if isinstance(sender, dict) else {}


def _sender_type(ev: dict, message: dict, sender: dict) -> str:
    value = (
        sender.get("sender_type")
        or message.get("sender_type")
        or ev.get("sender_type")
        or ""
    )
    return str(value).lower()


def _sender_id_of(sender: dict, ev: dict) -> str:
    sid = sender.get("sender_id")
    if isinstance(sid, dict):
        for key in ("open_id", "user_id", "union_id"):
            if sid.get(key):
                return str(sid[key])
    elif sid and not str(sid).startswith("om_"):
        return str(sid)
    for key in ("open_id", "user_id", "union_id", "sender_open_id", "sender_id", "id"):
        for src in (sender, ev):
            value = src.get(key)
            if isinstance(value, str) and value and not value.startswith("om_"):
                return value
    return ""


def _event_message_type(event: dict) -> str:
    if not isinstance(event, dict):
        return ""
    ev = _unwrap_event(event)
    message = _message_of(ev)
    value = (
        message.get("message_type")
        or message.get("msg_type")
        or ev.get("message_type")
        or ev.get("msg_type")
        or ""
    )
    return str(value).lower()


def _split_content(content: Any) -> tuple[str, dict | None]:
    """把消息 content 拆成 (渲染文本, 结构化数据)。

    飞书 API 的 content 是 JSON 字符串（``{"text": "..."}`` /
    ``{"image_key": "..."}``），而 ``lark-cli event consume`` 可能直接给
    渲染好的文本，两种都要兼容。
    """
    if isinstance(content, dict):
        data: dict | None = content
        text = data.get("text")
        return (text if isinstance(text, str) else ""), data

    raw = "" if content is None else str(content)
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            text = parsed.get("text")
            return (text if isinstance(text, str) else raw), parsed
    return raw, None


def _media_for(msg_type: str, rendered: str, data: dict | None) -> list[Media]:
    data = data or {}
    if msg_type == "image":
        key = parse_image_key(rendered) or data.get("image_key")
        if key:
            return [Media(kind="image", key=str(key))]
    elif msg_type == "file":
        parsed = parse_file(rendered)
        if parsed:
            key, name = parsed
        else:
            key = data.get("file_key")
            name = data.get("file_name") or data.get("name")
        if key:
            return [Media(kind="file", key=str(key), name=name or None)]
    elif msg_type == "audio":
        m = AUDIO_RE.search(rendered or "")
        key = (m.group(1) or m.group(2)) if m else data.get("file_key")
        if key:
            return [Media(kind="audio", key=str(key))]
    return []


def event_to_message(event: dict, *, adapter: str = "feishu") -> InboundMessage | None:
    """把一个飞书事件（或轮询返回的消息）翻译成 ``InboundMessage``。

    - ``sender_type == "app"`` 的消息直接丢弃，防止机器人回环。
    - 文本消息 ``text`` 为正文；图片/文件放进 ``media``，取不到 key 时
      交给适配器再调 ``messages-mget`` 补齐。
    - 缺 ``chat_id`` / ``message_id`` 的事件返回 ``None``。
    """
    if not isinstance(event, dict):
        return None
    ev = _unwrap_event(event)
    message = _message_of(ev)
    sender = _sender_of(ev)

    if _sender_type(ev, message, sender) == "app":
        return None

    chat_id = message.get("chat_id") or ev.get("chat_id") or ""
    message_id = message.get("message_id") or ev.get("message_id") or ""
    if not chat_id or not message_id:
        return None

    msg_type = _event_message_type(event)
    content = message.get("content")
    if content is None:
        body = message.get("body")
        if isinstance(body, dict):
            content = body.get("content")
    if content is None:
        content = ev.get("content")

    rendered, data = _split_content(content)
    media = _media_for(msg_type, rendered, data)

    text: str | None = None
    if msg_type == "text":
        text = rendered
    elif not media:
        text = rendered or None

    chat_type_raw = message.get("chat_type") or ev.get("chat_type")
    chat_type = "group" if chat_type_raw == "group" else "p2p"

    return InboundMessage(
        adapter=adapter,
        chat_id=str(chat_id),
        chat_type=chat_type,
        sender_id=_sender_id_of(sender, ev),
        message_id=str(message_id),
        text=text,
        media=media,
        raw=event,
    )


def _position_of(message: dict) -> int | None:
    value = message.get("message_position")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
