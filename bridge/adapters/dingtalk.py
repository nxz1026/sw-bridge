"""钉钉适配器：Stream 模式收消息，服务端 API 发消息 / 下载媒体。

消息接入
--------
``dingtalk_stream`` 的 ``ChatbotHandler.process`` 是同步回调（跑在 Stream 客户端
自己的线程里）。这里把它转成 ``InboundMessage`` 后，用
``asyncio.run_coroutine_threadsafe`` 投回适配器自己的事件循环，等 handler 产出
``Reply``，再通过 ``sessionWebhook`` 回给用户；没有 webhook 时退回
``reply_text`` / ``reply_markdown``。

会话 id 约定
------------
钉钉群会话 id（``openConversationId``）以 ``cid`` 开头；飞书群以 ``oc_`` 开头。
适配器统一约定：

  - ``chat_id`` 以 ``cid`` 或 ``oc_`` 开头 → 群聊，走
    ``/v1.0/robot/groupMessages/send``；
  - 其余一律视为单聊的 userid（钉钉 ``senderStaffId``），走
    ``/v1.0/robot/oToMessages/batchSend``。

因此收消息时：群聊的 ``chat_id`` 取 ``conversationId``，单聊取 ``senderStaffId``，
保证发回去时能按上面的规则落到正确接口。

网络全部用 ``httpx`` 异步完成；token 带缓存，提前 5 分钟过期。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx
from dingtalk_stream import (
    AckMessage,
    ChatbotHandler,
    ChatbotMessage,
    Credential,
    DingTalkStreamClient,
)

from bridge.adapters.base import ActionHandler, Adapter, AdapterError, MessageHandler
from bridge.core.models import InboundMessage, Media, Reply

log = logging.getLogger("sw.adapters.dingtalk")

OAPI = "https://api.dingtalk.com"

#: 群聊 id 前缀：钉钉 cid...，兼容飞书风格的 oc_...
GROUP_PREFIXES = ("cid", "oc_")

#: 提前多久刷新 token（秒），避免边界过期
TOKEN_LEEWAY = 300


def is_group_chat(chat_id: str) -> bool:
    """按本模块 docstring 的约定判断 chat_id 是群还是单聊。"""
    return chat_id.startswith(GROUP_PREFIXES)


def markdown_title(text: str, limit: int = 30) -> str:
    """从 markdown 正文取第一行非空内容作为标题。"""
    for line in text.splitlines():
        title = line.strip().lstrip("#").strip()
        if title:
            return title[:limit]
    return "通知"


def parse_inbound(data: dict[str, Any]) -> InboundMessage | None:
    """把钉钉回调的 ``callback.data`` 翻成 ``InboundMessage``。

    支持 text / picture / file；其余类型（语音、富文本等）返回 ``None``，
    交给上层忽略。
    """
    msgtype = data.get("msgtype") or ""
    content = data.get("content") or {}
    conversation_type = str(data.get("conversationType") or "")
    chat_type = "group" if conversation_type == "2" else "p2p"

    sender_id = data.get("senderStaffId") or data.get("senderId") or ""
    if chat_type == "group":
        chat_id = (
            data.get("conversationId")
            or data.get("openConversationId")
            or sender_id
        )
    else:
        # 单聊没有稳定的 conversationId，用 userid 当会话 id，发送时也用它。
        chat_id = sender_id

    message_id = data.get("msgId") or data.get("messageId") or ""
    text: str | None = None
    media: list[Media] = []

    if msgtype == "text":
        text = ((data.get("text") or {}).get("content") or "").strip()
    elif msgtype == "picture":
        code = content.get("downloadCode") or content.get("pictureDownloadCode")
        if not code:
            return None
        media.append(Media(kind="image", key=code))
    elif msgtype == "file":
        code = content.get("downloadCode")
        if not code:
            return None
        media.append(
            Media(
                kind="file",
                key=code,
                name=content.get("fileName") or "未命名文件",
            )
        )
    else:
        return None

    return InboundMessage(
        adapter="dingtalk",
        chat_id=chat_id,
        chat_type=chat_type,  # type: ignore[arg-type]
        sender_id=sender_id,
        message_id=message_id,
        text=text,
        media=media,
        raw=data,
    )


class _BridgeChatbotHandler(ChatbotHandler):
    """把同步的 Stream 回调转交给适配器的异步处理。"""

    def __init__(self, adapter: "DingTalkAdapter") -> None:
        super().__init__()
        self.adapter = adapter
        self.logger = log

    def process(self, callback: Any):  # noqa: ANN201 - 框架约定返回 (code, msg)
        data = callback.data
        loop = self.adapter._loop
        if loop is None:
            log.error("钉钉回调到达时事件循环尚未就绪，丢弃消息")
            return AckMessage.STATUS_OK, "OK"
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.adapter._handle_callback(data), loop
            )
            future.result(timeout=120)
        except Exception:  # noqa: BLE001 - 机器人不能让异常终止 Stream
            self.logger.exception("处理钉钉消息失败")
        return AckMessage.STATUS_OK, "OK"


class DingTalkAdapter(Adapter):
    """钉钉企业内部应用机器人适配器。

    ``chat_id`` 约定见模块 docstring：``cid`` / ``oc_`` 前缀为群，其余为单聊
    userid。

    参数
    ----
    client_factory:
        可注入的 Stream 客户端工厂，签名 ``(app_key, app_secret) -> client``，
        默认构造真实的 ``DingTalkStreamClient``。测试用它避免触网。
    http_client / transport:
        可注入的 ``httpx.AsyncClient`` 或 transport，默认自建。
    """

    name = "dingtalk"

    def __init__(
        self,
        *,
        app_key: str,
        app_secret: str,
        robot_code: str,
        allow_from: list[str] | None = None,
        client_factory: Callable[[str, str], Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.app_key = app_key
        self.app_secret = app_secret
        self.robot_code = robot_code
        self.allow_from = allow_from or []
        self._client_factory = client_factory or (
            lambda key, secret: DingTalkStreamClient(Credential(key, secret))
        )

        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=timeout, transport=transport
        )
        self._closed = False

        self._token = ""
        self._token_deadline = 0.0
        self._token_lock = asyncio.Lock()

        self._handler: MessageHandler | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._stopped = threading.Event()
        self._stream_client: Any = None
        self._chatbot: _BridgeChatbotHandler | None = None

    # ── 生命周期 ──────────────────────────────────────────
    async def start(
        self,
        handler: MessageHandler,
        on_action: ActionHandler | None = None,
    ) -> None:
        """注册 Stream 回调并常驻，直到 ``stop()``。"""
        self._handler = handler
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._stopped.clear()

        chatbot = _BridgeChatbotHandler(self)
        self._chatbot = chatbot

        client = self._client_factory(self.app_key, self.app_secret)
        self._stream_client = client
        client.register_callback_handler(ChatbotMessage.TOPIC, chatbot)

        thread = threading.Thread(
            target=self._run_stream,
            args=(client,),
            name="dingtalk-stream",
            daemon=True,
        )
        thread.start()
        log.info("钉钉 Stream 已启动，等待消息……")
        await self._stop_event.wait()

    def _run_stream(self, client: Any) -> None:
        """跑 Stream 客户端；异常退避重连，不冒泡到主进程。"""
        delay = 1.0
        while not self._stopped.is_set():
            try:
                client.start_forever()
            except Exception:  # noqa: BLE001 - 一个平台挂了不能拖垮进程
                log.exception("钉钉 Stream 断开，准备重连")
                if self._stopped.wait(delay):
                    return
                delay = min(delay * 2, 60.0)
            else:
                return

    async def stop(self) -> None:
        self._stopped.set()
        if self._stop_event is not None:
            self._stop_event.set()
        if self._owns_http and not self._closed:
            self._closed = True
            await self._http.aclose()

    # ── 回调处理 ──────────────────────────────────────────
    async def _handle_callback(self, data: dict[str, Any]) -> Reply | None:
        msg = parse_inbound(data)
        if msg is None:
            return None
        if self.allow_from and msg.sender_id not in self.allow_from:
            log.info("忽略不在 allow_from 里的发送者：%s", msg.sender_id)
            return None
        if self._handler is None:
            log.warning("收到消息但尚未设置 handler")
            return None

        try:
            reply = await self._handler(msg)
        except Exception:  # noqa: BLE001 - handler 理论上不抛，兜底
            log.exception("handler 处理消息失败")
            return None

        if reply is None:
            return None
        try:
            await self._reply(data, reply)
        except Exception:  # noqa: BLE001 - 回复失败只记日志
            log.exception("回复钉钉消息失败")
        return reply

    async def _reply(self, data: dict[str, Any], reply: Reply) -> None:
        webhook = data.get("sessionWebhook")
        if webhook:
            payload: dict[str, Any]
            if reply.markdown:
                payload = {
                    "msgtype": "markdown",
                    "markdown": {
                        "title": markdown_title(reply.text),
                        "text": reply.text,
                    },
                }
            else:
                payload = {"msgtype": "text", "text": {"content": reply.text}}
            at_user = data.get("senderStaffId")
            if at_user:
                payload["at"] = {"atUserIds": [at_user]}
            try:
                resp = await self._http.post(webhook, json=payload)
            except httpx.HTTPError as exc:
                raise AdapterError(f"sessionWebhook 回复失败：{exc}") from exc
            if resp.status_code >= 400:
                raise AdapterError(
                    f"sessionWebhook 回复失败 HTTP {resp.status_code}：{resp.text[:200]}"
                )
            return

        if self._chatbot is not None:
            incoming = ChatbotMessage.from_dict(data)
            if reply.markdown:
                await asyncio.to_thread(
                    self._chatbot.reply_markdown,
                    markdown_title(reply.text),
                    reply.text,
                    incoming,
                )
            else:
                await asyncio.to_thread(
                    self._chatbot.reply_text, reply.text, incoming
                )
            return

        log.warning("消息既没有 sessionWebhook 也没有可用的 reply_text 通道")

    # ── 服务端 API ────────────────────────────────────────
    async def token(self) -> str:
        """取 access_token，带进程内缓存（提前 5 分钟过期）。"""
        now = time.time()
        if self._token and now < self._token_deadline:
            return self._token

        async with self._token_lock:
            now = time.time()
            if self._token and now < self._token_deadline:
                return self._token
            return await self._refresh_token(now)

    async def _refresh_token(self, now: float) -> str:
        try:
            resp = await self._http.post(
                f"{OAPI}/v1.0/oauth2/accessToken",
                json={"appKey": self.app_key, "appSecret": self.app_secret},
            )
        except httpx.HTTPError as exc:
            raise AdapterError(f"取 access_token 失败：{exc}") from exc
        if resp.status_code != 200:
            raise AdapterError(
                f"取 access_token 失败 HTTP {resp.status_code}：{resp.text[:200]}"
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise AdapterError("取 access_token 返回的不是 JSON") from exc
        token = data.get("accessToken")
        if not token:
            raise AdapterError("取 access_token 返回里没有 accessToken")
        self._token = token
        self._token_deadline = now + int(data.get("expireIn", 7200)) - TOKEN_LEEWAY
        return token

    async def download_url(self, download_code: str) -> str:
        data = await self._post_api(
            f"{OAPI}/v1.0/robot/messageFiles/download",
            {"downloadCode": download_code, "robotCode": self.robot_code},
            what="换下载链接",
        )
        url = data.get("downloadUrl")
        if not url:
            raise AdapterError("换下载链接返回里没有 downloadUrl")
        return url

    async def _post_api(
        self, url: str, payload: dict[str, Any], *, what: str
    ) -> dict[str, Any]:
        token = await self.token()
        try:
            resp = await self._http.post(
                url,
                json=payload,
                headers={"x-acs-dingtalk-access-token": token},
            )
        except httpx.HTTPError as exc:
            raise AdapterError(f"{what}失败：{exc}") from exc
        if resp.status_code != 200:
            raise AdapterError(
                f"{what}失败 HTTP {resp.status_code}：{resp.text[:200]}"
            )
        try:
            return resp.json()
        except ValueError:
            return {}

    async def send_text(self, chat_id: str, text: str) -> None:
        await self._send(chat_id, "sampleText", {"content": text})

    async def send_markdown(self, chat_id: str, text: str) -> None:
        await self._send(
            chat_id,
            "sampleMarkdown",
            {"title": markdown_title(text), "text": text},
        )

    async def _send(self, chat_id: str, msg_key: str, param: dict[str, Any]) -> None:
        """按 chat_id 前缀分发到群聊 / 单聊接口。"""
        msg_param = json.dumps(param, ensure_ascii=False)
        if is_group_chat(chat_id):
            await self._post_api(
                f"{OAPI}/v1.0/robot/groupMessages/send",
                {
                    "msgKey": msg_key,
                    "msgParam": msg_param,
                    "openConversationId": chat_id,
                    "robotCode": self.robot_code,
                },
                what="发群消息",
            )
        else:
            await self._post_api(
                f"{OAPI}/v1.0/robot/oToMessages/batchSend",
                {
                    "robotCode": self.robot_code,
                    "userIds": [chat_id],
                    "msgKey": msg_key,
                    "msgParam": msg_param,
                },
                what="发单聊消息",
            )

    async def download(self, media: Media) -> bytes:
        """downloadCode → downloadUrl → 字节。"""
        if not media.key:
            raise AdapterError("media.key 为空，无法下载")
        url = await self.download_url(media.key)
        try:
            resp = await self._http.get(url)
        except httpx.HTTPError as exc:
            raise AdapterError(f"下载文件失败：{exc}") from exc
        if resp.status_code != 200:
            raise AdapterError(f"下载文件失败 HTTP {resp.status_code}")
        return resp.content
