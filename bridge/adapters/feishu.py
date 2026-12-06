"""飞书适配器：实时事件长连接 + 轮询兜底。

两种传输共用同一套解析与发送逻辑：

- ``transport="long"``：常驻 ``lark-cli event consume im.message.receive_v1``
  子进程，stdout 是 NDJSON，一行一个事件。子进程退出后指数退避重启。
- ``transport="poll"``：按 chat 轮询 ``im +chat-messages-list``，靠
  ``message_position`` 断点续读，首次见到会话时先建基线。

所有 ``lark-cli`` 调用都走 ``--json``；配置了 ``profile`` 时自动带
``--profile``。适配器只负责收发与下载，不碰 OCR/入库。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
import json
import logging
from collections import OrderedDict
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any, Protocol

from bridge.adapters.base import ActionHandler, Adapter, AdapterError, MessageHandler
from bridge.core.models import ActionEvent, InboundMessage, Media, Reply

log = logging.getLogger("sw.bridge.feishu")

IMAGE_RE = re.compile(r"\[(?:Image|图片)\s*:\s*(img_[A-Za-z0-9_\-]+)\]", re.I)
FILE_RE = re.compile(
    r'<file\s+key="(file_[A-Za-z0-9_\-]+)"(?:\s+name="([^"]*)")?'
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
    elif sid:
        return str(sid)
    for key in ("open_id", "user_id", "union_id", "id", "sender_id"):
        value = sender.get(key) or ev.get(key)
        if isinstance(value, str) and value:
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


# ── 适配器 ────────────────────────────────────────────────


class FeishuAdapter(Adapter):
    """飞书平台连接。"""

    name = "feishu"

    def __init__(
        self,
        *,
        cli_path: str,
        profile: str | None = None,
        transport: str = "long",
        chats: list[str] | None = None,
        allow_from: list[str] | None = None,
        poll_interval: float = 5.0,
        state: SessionStore | None = None,
    ) -> None:
        self.cli_path = cli_path
        self.profile = (profile or "").strip()
        self.transport = transport
        self.chats = [c for c in (chats or []) if c]
        self.allow_from = [s for s in (allow_from or []) if s]
        self.poll_interval = poll_interval
        self.state = state

        self._timeout = DEFAULT_TIMEOUT
        self._stopping = False
        self._stop_event = asyncio.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self._handler: MessageHandler | None = None

        # Media 只有 key，没有 message_id；下载时靠这里反查。
        self._card_proc: asyncio.subprocess.Process | None = None
        # 两个反查表只服务「最近处理的那批消息」，给个上限防止长驻进程涨内存
        self._media_messages: OrderedDict[str, str] = OrderedDict()
        self._message_chats: OrderedDict[str, str] = OrderedDict()
        self._map_limit = 500
        self._handling: set[asyncio.Task] = set()
        self._handle_sem = asyncio.Semaphore(3)
        self._max_download_bytes = 50 * 1024 * 1024
        self._memory_positions: dict[str, int] = {}
        #: 最近几行 lark-cli stderr，子进程秒退时用来定位原因
        self._stderr_tail: deque[str] = deque(maxlen=40)

    # ── lark-cli ──────────────────────────────────────────

    def _build_cmd(self, *args: str) -> list[str]:
        cmd = [self.cli_path]
        if self.profile:
            cmd += ["--profile", self.profile]
        cmd += list(args)
        # `event consume` 原生输出 NDJSON，不接受 --json，加了会直接退出
        if args and args[0] != "event":
            cmd.append("--json")
        return cmd

    async def run(self, *args: str) -> dict:
        """执行一次 ``lark-cli`` 调用，返回解析后的 data。"""
        cmd = self._build_cmd(*args)
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout=self._timeout
            )
        except FileNotFoundError as exc:
            raise AdapterError(f"找不到 lark-cli：{self.cli_path}") from exc
        except asyncio.TimeoutError as exc:
            # wait_for 取消的是 communicate()，子进程还在跑，必须自己收尸
            await self._terminate(proc)
            raise AdapterError(f"lark-cli 超时：{' '.join(args[:3])}") from exc
        except OSError as exc:
            raise AdapterError(f"启动 lark-cli 失败：{exc}") from exc

        text = out.decode("utf-8", "replace").strip()
        if not text:
            detail = err.decode("utf-8", "replace").strip()[:300]
            raise AdapterError(f"lark-cli 无输出（{proc.returncode}）：{detail}")
        return lark_result(text)

    async def list_messages(
        self, chat_id: str, *, page_size: int = 20, order: str = "desc"
    ) -> list[dict]:
        data = await self.run(
            "im", "+chat-messages-list",
            "--as", "bot",
            "--chat-id", chat_id,
            "--order", order,
            "--page-size", str(page_size),
        )
        return list(data.get("messages") or [])

    async def _mget(self, message_id: str) -> dict:
        return await self.run(
            "im", "+messages-mget",
            "--as", "bot",
            "--message-ids", message_id,
        )

    # ── 卡片回调 ──────────────────────────────────────────

    async def _spawn_card_events(self) -> asyncio.subprocess.Process:
        cmd = self._build_cmd(
            "event", "consume", "card.action.trigger", "--as", "bot"
        )
        return await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def _run_card_events(self, on_action: ActionHandler) -> None:
        delay = 1.0
        while not self._stopping:
            proc: asyncio.subprocess.Process | None = None
            try:
                proc = await self._spawn_card_events()
                self._card_proc = proc
                log.info("飞书卡片回调已启动 pid=%s", getattr(proc, "pid", "?"))
                await self._consume_card_events(proc, on_action)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("飞书卡片回调异常")
            finally:
                self._card_proc = None
                await self._terminate(proc)

            if self._stopping:
                break
            log.warning("飞书卡片回调断开，%.0fs 后重连", delay)
            await self._sleep(delay)
            delay = min(delay * 2, MAX_BACKOFF)

    async def _consume_card_events(
        self, proc: asyncio.subprocess.Process, on_action: ActionHandler
    ) -> int:
        stdout = proc.stdout
        if stdout is None:
            return 0
        count = 0
        drain = (
            asyncio.create_task(self._drain_stderr(proc))
            if proc.stderr is not None
            else None
        )
        try:
            while not self._stopping:
                line = await stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith("{"):
                    continue
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    log.warning("卡片回调不是合法 JSON：%s", text[:120])
                    continue
                payload = data.get("message") if isinstance(data.get("message"), dict) else data
                event = self._card_event_to_action(payload)
                if event is None:
                    continue
                await self._apply_action(event, on_action)
                count += 1
        finally:
            if drain is not None:
                drain.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await drain
            # 事件流结束（测试的假流、或 lark-cli 退出）时，把在跑的消息处理收干净
            await self._drain_handling()
        return count

    async def _drain_handling(self, timeout: float = 30.0) -> None:
        pending = [t for t in self._handling if not t.done()]
        if not pending:
            return
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True), timeout=timeout
            )

    def _card_event_to_action(self, data: dict[str, Any]) -> ActionEvent | None:
        raw_value = data.get("action_value") or ""
        value: dict[str, Any] = {}
        if isinstance(raw_value, dict):
            value = raw_value
        elif isinstance(raw_value, str) and raw_value.strip().startswith("{"):
            try:
                value = json.loads(raw_value)
            except json.JSONDecodeError:
                value = {}
        act = str(value.get("act") or data.get("action_name") or "")
        if not act:
            return None
        choice = data.get("option") or value.get("name") or data.get("input_value") or ""
        return ActionEvent(
            adapter=self.name,
            chat_id=str(data.get("chat_id") or ""),
            operator_id=str(data.get("operator_id") or ""),
            message_id=str(data.get("message_id") or ""),
            act=act,
            value=str(choice),
            token=str(data.get("token") or ""),
            raw=data,
        )

    async def _apply_action(
        self, event: ActionEvent, on_action: ActionHandler
    ) -> None:
        try:
            reply = await on_action(event)
        except Exception:  # noqa: BLE001 - 回调异常不能中断传输
            log.exception("处理卡片回调失败 chat=%s", event.chat_id)
            return
        if reply is None:
            return

        if reply.card is not None:
            if event.token:
                try:
                    await self.update_card(event.token, reply.card)
                    return
                except AdapterError as exc:
                    log.warning("原地更新卡片失败，改发新卡片：%s", exc)
            if event.chat_id:
                try:
                    await self.send_card(event.chat_id, reply.card)
                    return
                except AdapterError as exc:
                    log.warning("发新卡片失败，退回文本：%s", exc)

        if event.chat_id:
            try:
                await self.send_markdown(event.chat_id, reply.text)
            except AdapterError as exc:
                log.warning("交互回执发送失败：%s", exc)

    async def update_card(self, token: str, card: dict[str, Any]) -> None:
        """用回调给的 token 原地更新卡片（30 分钟内最多 2 次）。"""
        arg, path = self._card_arg({"token": token, "card": card})
        try:
            await self.run(
                "api", "POST", "/open-apis/interactive/v1/card/update",
                "--as", "bot",
                "--data", arg,
            )
        finally:
            self._drop_file(path)

    async def _reply(self, message_id: str, reply: Reply) -> None:
        if reply.card is not None:
            try:
                await self.send_card_to_message(message_id, reply.card)
                return
            except AdapterError as exc:
                log.warning("发卡片失败，退回文本：%s", exc)

        await self.run(
            "im", "+messages-reply",
            "--as", "bot",
            "--message-id", message_id,
            "--text", reply.text,
        )

    # ── 发送 ──────────────────────────────────────────────

    async def send_text(self, chat_id: str, text: str) -> None:
        await self.run(
            "im", "+messages-send",
            "--as", "bot",
            "--chat-id", chat_id,
            "--text", text,
        )

    async def send_markdown(self, chat_id: str, text: str) -> None:
        await self.run(
            "im", "+messages-send",
            "--as", "bot",
            "--chat-id", chat_id,
            "--markdown", text,
        )

    async def send_card(self, chat_id: str, card: dict) -> None:
        arg, path = self._card_arg(card)
        try:
            await self.run(
                "im", "+messages-send",
                "--as", "bot",
                "--chat-id", chat_id,
                "--msg-type", "interactive",
                "--content", arg,
            )
        finally:
            self._drop_file(path)

    async def send_card_to_message(self, message_id: str, card: dict) -> None:
        """卡片不支持 ``--reply-to``，直接按会话发送后再引用原消息。"""
        arg, path = self._card_arg(card)
        try:
            await self.run(
                "im", "+messages-send",
                "--as", "bot",
                "--chat-id", self._chat_of(message_id),
                "--msg-type", "interactive",
                "--content", arg,
            )
        finally:
            self._drop_file(path)

    def _chat_of(self, message_id: str) -> str:
        chat_id = self._message_chats.get(message_id)
        if not chat_id:
            raise AdapterError(f"不知道消息 {message_id} 属于哪个会话")
        return chat_id

    def _card_arg(self, card: dict) -> tuple[str, Path]:
        """卡片 JSON 交给 ``--content @file``，避免命令行长度与转义问题。

        返回 ``(参数, 路径)``；调用方用完必须删文件（里面有卡片正文，
        更新卡片的还带回调 token）。
        """
        path = Path(tempfile.gettempdir()) / f"sw-card-{uuid.uuid4().hex}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(card, ensure_ascii=False))
        return f"@{path}", path

    @staticmethod
    def _drop_file(path: Path | None) -> None:
        if path is None:
            return
        try:
            path.unlink()
        except OSError:
            pass

    async def download(self, media: Media) -> bytes:
        limit = self._max_download_bytes
        if media.size and media.size > limit:
            raise AdapterError(
                f"文件 {media.name or media.key} 有 {media.size / 1048576:.1f} MB，"
                f"超过 {limit // 1048576} MB 上限"
            )
        message_id = self._media_messages.get(media.key)
        if not message_id:
            raise AdapterError(f"缺少 {media.key} 对应的 message_id，无法下载")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "media.bin"
            await self.run(
                "im", "+messages-resources-download",
                "--as", "bot",
                "--message-id", message_id,
                "--file-key", media.key,
                "--type", media.kind,
                "--output", str(dest),
            )
            if not dest.is_file():
                raise AdapterError(f"下载 {media.key} 后没有生成文件")
            size = dest.stat().st_size
            if size > limit:
                raise AdapterError(
                    f"下载 {media.key} 得到 {size / 1048576:.1f} MB，"
                    f"超过 {limit // 1048576} MB 上限"
                )
            data = dest.read_bytes()
        if not data:
            raise AdapterError(f"下载 {media.key} 得到空文件")
        return data

    # ── 生命周期 ──────────────────────────────────────────

    async def start(
        self,
        handler: MessageHandler,
        on_action: ActionHandler | None = None,
    ) -> None:
        self._handler = handler
        self._stopping = False
        self._stop_event = asyncio.Event()
        if self.transport == "long":
            if on_action is None:
                await self._run_long(handler)
                return
            # 卡片回调与消息事件各占一条子进程，共用同一个本地 event bus
            cards_task = asyncio.create_task(
                self._run_card_events(on_action), name="feishu:card-actions"
            )
            try:
                await self._run_long(handler)
            finally:
                cards_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cards_task
        elif self.transport == "poll":
            await self._run_poll(handler)
        else:
            raise AdapterError(f"未知 transport：{self.transport}")

    async def stop(self) -> None:
        self._stopping = True
        self._stop_event.set()
        for task in list(self._handling):
            task.cancel()
        if self._handling:
            await asyncio.gather(*self._handling, return_exceptions=True)
        for proc in (self._proc, self._card_proc):
            if proc is not None:
                await self._terminate(proc)

    async def _sleep(self, delay: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)

    # ── long transport ────────────────────────────────────

    async def _spawn_event(self) -> asyncio.subprocess.Process:
        cmd = self._build_cmd(
            "event", "consume", "im.message.receive_v1", "--as", "bot"
        )
        # stdin 必须保持打开：EOF 会让 event consume 立即退出。
        return await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def _run_long(self, handler: MessageHandler) -> None:
        delay = 1.0
        while not self._stopping:
            proc: asyncio.subprocess.Process | None = None
            try:
                proc = await self._spawn_event()
                self._proc = proc
                if self._stopping:  # stop() 可能在 spawn 期间已经返回
                    break
                log.info("飞书事件长连接已启动 pid=%s", getattr(proc, "pid", "?"))
                await self._consume(proc, handler)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单次连接失败不能拖垮适配器
                log.exception("飞书事件长连接异常")
            finally:
                self._proc = None
                await self._terminate(proc)

            if self._stopping:
                break
            self._log_exit_reason()
            log.warning("飞书事件长连接已断开，%.0fs 后重连", delay)
            await self._sleep(delay)
            delay = min(delay * 2, MAX_BACKOFF)

    async def _consume(
        self, proc: asyncio.subprocess.Process, handler: MessageHandler
    ) -> int:
        stdout = proc.stdout
        if stdout is None:
            return 0
        count = 0
        drain = (
            asyncio.create_task(self._drain_stderr(proc))
            if proc.stderr is not None
            else None
        )
        try:
            while True:
                raw = await stdout.readline()
                if not raw:
                    break
                if self._stopping:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    log.debug("忽略非 JSON 事件行：%s", line[:200])
                    continue
                if not isinstance(event, dict):
                    continue
                message = event_to_message(event)
                if message is None or not self._accept(message):
                    continue
                # 不能让一条慢上传（OCR + 300s 超时）挡住后续事件
                self._spawn_handle(message, handler)
                count += 1
        finally:
            if drain is not None:
                drain.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await drain
            # 事件流结束（测试的假流、或 lark-cli 退出）时，把在跑的消息处理收干净
            await self._drain_handling()
        return count

    async def _drain_handling(self, timeout: float = 30.0) -> None:
        pending = [t for t in self._handling if not t.done()]
        if not pending:
            return
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True), timeout=timeout
            )

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        async for raw in stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                self._stderr_tail.append(line)
                log.debug("lark-cli event: %s", line)

    def _log_exit_reason(self) -> None:
        """子进程秒退时，把它 stderr 里真正说明原因的行提到 WARNING。

        整段 JSON 里最有用的只有 error.message 和 [event] 开头的进度行，
        剩下的是 _notice 里的版本更新提示，原样打出来反而遮住原因。
        """
        if not self._stderr_tail:
            return
        lines = list(self._stderr_tail)
        self._stderr_tail.clear()
        picked = [
            ln
            for ln in lines
            if ln.startswith("[event]")
            or '"message"' in ln
            or '"subtype"' in ln
            or '"hint"' in ln
        ]
        if not picked:
            picked = lines[:4]
        log.warning("lark-cli event 退出原因：%s", " | ".join(picked)[:600])

    async def _terminate(
        self, proc: asyncio.subprocess.Process | None
    ) -> None:
        if proc is None:
            return
        if getattr(proc, "returncode", None) is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            # close(cancel) 时 wait() 会立刻抛 CancelledError，必须吞掉再等一次
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(proc.wait())
        except Exception:  # noqa: BLE001 - 进程可能已经消失
            pass

    # ── poll transport ────────────────────────────────────

    async def _run_poll(self, handler: MessageHandler) -> None:
        if not self.chats:
            log.warning("飞书轮询没有配置 chats，适配器空转")
        log.info(
            "飞书轮询已启动，会话 %d 个，间隔 %.1fs",
            len(self.chats),
            self.poll_interval,
        )
        while not self._stopping:
            try:
                await self.poll_once(handler)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("飞书轮询异常，继续")
            await self._sleep(self.poll_interval)

    async def poll_once(self, handler: MessageHandler | None = None) -> int:
        """跑一轮轮询，返回本轮处理的消息数。首次见到会话只建基线。"""
        handler = handler or self._handler
        if handler is None:
            return 0

        processed = 0
        for chat_id in list(self.chats):
            try:
                messages = await self.list_messages(chat_id)
            except AdapterError as exc:
                log.warning("拉取会话 %s 失败：%s", chat_id, exc)
                continue

            positions = [
                p for p in (_position_of(m) for m in messages) if p is not None
            ]
            known = self._get_pos(chat_id)
            if known is None:
                self._set_pos(chat_id, max(positions) if positions else 0)
                log.info("会话 %s 建立基线 position=%s", chat_id, self._get_pos(chat_id))
                continue

            fresh = [
                m
                for m in messages
                if (_position_of(m) or 0) > known and not m.get("deleted")
            ]
            fresh.sort(key=lambda m: _position_of(m) or 0)
            for item in fresh:
                message = event_to_message(item)
                if message is not None and self._accept(message):
                    await self._handle(message, handler)
                    processed += 1

            if positions:
                self._set_pos(chat_id, max([known, *positions]))
        return processed

    # ── 分发 ──────────────────────────────────────────────

    def _accept(self, message: InboundMessage) -> bool:
        if self.chats and message.chat_id not in self.chats:
            return False
        if self.allow_from and message.sender_id not in self.allow_from:
            return False
        return True

    def _remember(self, table: OrderedDict[str, str], key: str, value: str) -> None:
        """写反查表并淘汰最旧的一条。"""
        table[key] = value
        table.move_to_end(key)
        while len(table) > self._map_limit:
            table.popitem(last=False)

    def _spawn_handle(
        self, message: InboundMessage, handler: MessageHandler
    ) -> None:
        """并发处理消息；并发度由 ``_handle_sem`` 兜底，读循环不等慢上传。"""
        task = asyncio.create_task(self._handle(message, handler))
        self._handling.add(task)
        task.add_done_callback(self._handling.discard)
        task.add_done_callback(self._log_task_error)

    @staticmethod
    def _log_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("处理消息任务失败：%s", exc, exc_info=exc)

    async def _handle(
        self, message: InboundMessage, handler: MessageHandler
    ) -> None:
        if not self._accept(message):
            return
        async with self._handle_sem:
            await self._handle_locked(message, handler)

    async def _handle_locked(
        self, message: InboundMessage, handler: MessageHandler
    ) -> None:
        try:
            await self._enrich_media(message)
        except Exception:  # noqa: BLE001 - 补媒体失败也要把消息交给核心
            log.exception("补全消息 %s 的媒体信息失败", message.message_id)

        self._remember(self._message_chats, message.message_id, message.chat_id)
        log.info(
            "收到消息 chat=%s type=%s sender=%s media=%d text=%r",
            message.chat_id,
            message.chat_type,
            message.sender_id,
            len(message.media),
            (message.text or "")[:40],
        )
        for media in message.media:
            self._remember(self._media_messages, media.key, message.message_id)

        try:
            reply = await handler(message)
        except Exception:  # noqa: BLE001 - 单条消息失败不能中断传输
            log.exception("处理消息 %s 失败", message.message_id)
            return

        if reply is not None:
            try:
                await self._reply(message.message_id, reply)
            except AdapterError as exc:
                log.warning("回复消息 %s 失败：%s", message.message_id, exc)

    async def _enrich_media(self, message: InboundMessage) -> None:
        """事件里只有渲染文本时，调 messages-mget 取 file_key。"""
        if message.media:
            return
        msg_type = _event_message_type(message.raw)
        if msg_type not in ("image", "file"):
            return
        try:
            data = await self._mget(message.message_id)
        except AdapterError as exc:
            log.warning("messages-mget %s 失败：%s", message.message_id, exc)
            return

        items = data.get("messages") or data.get("items") or []
        if isinstance(items, dict):
            items = [items]
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("message_id") and item["message_id"] != message.message_id:
                continue
            body = item.get("message")
            body = body if isinstance(body, dict) else item
            item_type = (
                body.get("message_type") or body.get("msg_type") or msg_type
            )
            content = body.get("content")
            if content is None:
                raw_body = body.get("body")
                if isinstance(raw_body, dict):
                    content = raw_body.get("content")
            rendered, parsed = _split_content(content)
            media = _media_for(str(item_type).lower() or msg_type, rendered, parsed)
            if media:
                message.media = media
                return

    # ── 断点 ──────────────────────────────────────────────

    def _get_pos(self, chat_id: str) -> int | None:
        if self.state is None:
            return self._memory_positions.get(chat_id)
        return self.state.get_pos(self.name, chat_id)

    def _set_pos(self, chat_id: str, position: int) -> None:
        if self.state is None:
            self._memory_positions[chat_id] = int(position)
            return
        self.state.set_pos(self.name, chat_id, int(position))
