"""飞书适配器核心实现。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import contextlib
import json
import logging
from pathlib import Path
import tempfile
from typing import Any

from bridge.adapters.base import ActionHandler, Adapter, AdapterError, MessageHandler
from bridge.adapters.feishu.client import (
    FeishuClient,
    build_lark_cmd,
    card_arg,
    drop_file,
    terminate_proc,
)
from bridge.adapters.feishu.helpers import (
    DEFAULT_TIMEOUT,
    MAX_BACKOFF,
    SessionStore,
    _event_message_type,
    _media_for,
    _position_of,
    _split_content,
    event_to_message,
)
from bridge.core.models import ActionEvent, InboundMessage, Media, Reply

log = logging.getLogger("sw.bridge.feishu")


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

        self.client = FeishuClient(
            cli_path=self.cli_path,
            profile=self.profile,
            timeout=self._timeout,
        )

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
        return build_lark_cmd(self.cli_path, self.profile, *args)

    async def run(self, *args: str) -> dict:
        """执行一次 ``lark-cli`` 调用，返回解析后的 data。"""
        self.client.cli_path = self.cli_path
        self.client.profile = self.profile
        self.client.timeout = self._timeout
        return await self.client.run(*args)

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
        act = str(value.get("act") or value.get("action") or data.get("action_name") or "")
        if not act:
            return None
        choice = data.get("option") or value.get("name") or value.get("value") or data.get("input_value") or ""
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

    async def update_card_message(self, message_id: str, card: dict[str, Any]) -> None:
        """按 message_id 原地更新已发送的交互卡片。"""
        arg, path = self._card_arg({"content": json.dumps(card, ensure_ascii=False)})
        try:
            await self.run(
                "api", "PATCH", f"/open-apis/im/v1/messages/{message_id}",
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

    async def send_card(self, chat_id: str, card: dict) -> str | None:
        arg, path = self._card_arg(card)
        try:
            data = await self.run(
                "im", "+messages-send",
                "--as", "bot",
                "--chat-id", chat_id,
                "--msg-type", "interactive",
                "--content", arg,
            )
            if isinstance(data, dict):
                mid = data.get("message_id")
                if not (isinstance(mid, str) and mid.strip()):
                    inner = data.get("data")
                    if isinstance(inner, dict):
                        mid = inner.get("message_id")
                if isinstance(mid, str) and mid.strip():
                    return mid.strip()
            return None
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
        return card_arg(card)

    @staticmethod
    def _drop_file(path: Path | None) -> None:
        drop_file(path)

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
                "--type", "file" if media.kind == "audio" else media.kind,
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

    async def transcribe(self, audio_bytes: bytes, *, audio_format: str = "opus") -> str:
        """调用飞书开放平台自带 speech_to_text 识别现场语音。"""
        import base64
        import uuid

        payload = {
            "speech": {"speech": base64.b64encode(audio_bytes).decode("ascii")},
            "config": {
                "file_id": uuid.uuid4().hex[:16],
                "format": audio_format,
                "engine_type": "16k_auto",
            },
        }
        arg, path = self._card_arg(payload)
        try:
            data: dict[str, Any] | None = None
            for attempt in range(3):
                try:
                    data = await self.run(
                        "api", "POST", "/open-apis/speech_to_text/v1/speech/file_recognize",
                        "--as", "bot",
                        "--data", arg,
                    )
                    break
                except AdapterError as exc:
                    msg = str(exc)
                    is_rate_limit = (
                        "rate_limit" in msg
                        or "99991400" in msg
                        or "frequency limit" in msg
                    )
                    if not is_rate_limit:
                        raise
                    if attempt < 2:
                        delay = 1.0 * (2 ** attempt)
                        log.warning("飞书语音识别触发限流，%.1fs 后第 %d 次重试", delay, attempt + 2)
                        await asyncio.sleep(delay)
                    else:
                        raise AdapterError(
                            "飞书语音识别触发频率限制（99991400），请稍后重发语音或改用文字"
                        ) from exc
        finally:
            self._drop_file(path)
        return str((data or {}).get("recognition_text") or "").strip()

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
        await terminate_proc(proc)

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
