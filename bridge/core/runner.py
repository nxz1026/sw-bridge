"""sw-bridge 薄适配调度器：只做飞书长连接/媒体/防抖/暂存/绑定引导。

所有自由文本与本机 faster-whisper 语音转写结果，统一转发给 social-worker
服务端 ``POST /api/copilot/chat``（非流式 JSON），不再在桥接层维护第二套大脑。
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import logging
from typing import Any, Callable

from bridge.sw_client import FEISHU_OPEN_ID, SwApiError, use_feishu_open_id

from . import cards
from .debounce import PhotoBatchBuffer
from .inbox import PendingInbox, StashedItem
from ..adapters.base import Adapter, MessageHandler
from .models import InboundMessage, Media, Reply
from .pipeline import FileFlow, ImageFlow
from .sessions import SessionStore

logger = logging.getLogger(__name__)

Downloader = Callable[[str, Media], Any]
Transcriber = Callable[[str, bytes], Any]

_MENU_WORDS = {"选择", "选活动", "切换", "切换活动", "菜单", "menu"}
_STATUS_WORDS = {"状态", "当前", "当前活动", "status"}


def _today() -> str:
    return _dt.date.today().isoformat()


def _render_status(session: Any) -> str:
    p = getattr(session, "project", None) or "未选"
    a = getattr(session, "activity", None) or "未选"
    return f"当前项目：{p}\n当前活动：{a}"


def _status_reply(session: Any, *, note: str | None = None) -> Reply:
    text = (note + "\n\n" if note else "") + _render_status(session)
    uid = getattr(session, "unit_id", None) or ""
    return Reply(
        text,
        card=cards.status_card(project=session.project, activity=session.activity, unit_id=uid),
        data={"kind": "status", "project": session.project, "activity": session.activity, "unit_id": uid or None},
    )


def _upload_reply(reply: Reply) -> Reply:
    d = reply.data or {}
    if reply.card is not None:
        return reply
    reply.card = cards.upload_card(
        ok=bool(d.get("ok", True)),
        media_kind=str(d.get("kind") or "image"),
        file_name=str(d.get("file_name") or ""),
        project=str(d.get("project") or ""),
        activity=d.get("activity"),
        renamed=str(d.get("renamed") or ""),
        subdir=str(d.get("subdir") or ""),
        detail=str(d.get("detail") or ""),
        unit_id=str(d.get("unit_id") or ""),
    )
    return reply


def _media_downloader(msg: InboundMessage, download: Downloader | None) -> Callable[[Media], Any]:
    if download is not None:
        return lambda media: download(msg.adapter, media)

    def missing(media: Media) -> bytes:
        raise RuntimeError(f"没有可用的媒体下载器（{media.kind}:{media.key}）")

    return missing


async def _resolve(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


def build_handler(
    *,
    sessions: SessionStore,
    ocr: Any,
    uploader: Any,
    default_project: str | None = None,
    default_activity: str | None = None,
    dry_run: bool = False,
    download: Downloader | None = None,
    transcribe: Transcriber | None = None,
    catalog: Any = None,
    inbox: PendingInbox | None = None,
    photo_debounce_seconds: float = 0.0,
    notify: Any = None,
    update_card: Any = None,
    pass_user_identity: bool = False,
    **_: Any,
) -> MessageHandler:
    image_flow = ImageFlow(ocr=ocr, uploader=uploader, dry_run=dry_run)
    file_flow = FileFlow(uploader=uploader, dry_run=dry_run)
    pending_brief_after_photos: dict[tuple[str, str], tuple[str, str]] = {}
    copilot_sessions: dict[tuple[str, str], str] = {}

    async def _trigger_brief_and_push(
        adapter_name: str,
        chat_id: str,
        project: str,
        activity: str,
        *,
        task_id: str = "",
        pending_message_id: str | None = None,
        open_id: str | None = None,
    ) -> None:
        if notify is None or uploader is None or dry_run:
            return
        try:
            tid = task_id
            if not tid:
                submitted = await _resolve(uploader.run_brief_async(project, activity, with_images=True))
                tid = str((submitted or {}).get("task_id") or "")
            if not tid:
                return
            pending_mid = (
                pending_message_id.strip()
                if isinstance(pending_message_id, str) and pending_message_id.strip()
                else None
            )
            if not pending_mid and update_card is not None:
                res_mid = await notify(
                    adapter_name,
                    chat_id,
                    Reply(
                        f"正在为 {project}/{activity} 生成带图简报…",
                        card=cards.brief_card(project=project, activity=activity, pending_task_id=tid),
                    ),
                )
                pending_mid = res_mid if isinstance(res_mid, str) and res_mid.strip() else None
            captured_oid = open_id if open_id is not None else (FEISHU_OPEN_ID.get() or None)
            reply = await _poll_brief_task(
                uploader, tid, project=project, activity=activity, open_id=captured_oid
            )
            if pending_mid and update_card is not None:
                await update_card(adapter_name, chat_id, pending_mid, reply)
            else:
                await notify(adapter_name, chat_id, reply)
        except Exception:  # noqa: BLE001
            logger.exception("后台生成并推送简报失败：%s/%s", project, activity)

    photo_buffer = PhotoBatchBuffer(
        debounce_seconds=photo_debounce_seconds,
        notify=notify,
        trigger_brief=_trigger_brief_and_push,
        pending_brief_after_photos=pending_brief_after_photos,
    )

    async def _forward_to_copilot(
        msg: InboundMessage,
        text: str,
        *,
        project: str | None,
        activity: str | None,
        session: Any,
        from_voice: bool = False,
    ) -> Reply:
        clean = (text or "").strip()
        if not clean:
            return Reply("未识别到有效文字内容。", card=cards.problem_card(title="内容为空", message="请重试。"))
        if dry_run or uploader is None or not hasattr(uploader, "copilot_chat"):
            return Reply(f"[演练] Copilot ← {clean}")
        key = (msg.adapter, msg.chat_id)
        cp_kwargs: dict[str, Any] = {
            "session_id": copilot_sessions.get(key),
            "active_project": project,
            "active_activity": activity,
        }
        uid = getattr(session, "unit_id", None)
        if uid:
            try:
                sig = inspect.signature(uploader.copilot_chat)
                if "active_unit_id" in sig.parameters:
                    cp_kwargs["active_unit_id"] = uid
            except (TypeError, ValueError):
                pass
        resp = await _resolve(uploader.copilot_chat(clean, **cp_kwargs))
        resp = resp if isinstance(resp, dict) else {}
        sid = str(resp.get("session_id") or "").strip()
        if sid:
            copilot_sessions[key] = sid
        new_p = str(resp.get("active_project") or "").strip()
        new_a = str(resp.get("active_activity") or "").strip()
        new_u = str(resp.get("active_unit_id") or "").strip()
        if new_p and new_p != "共享参考资料":
            if new_p != session.project and not new_u:
                session.unit_id = None
            session.project = new_p
            if new_a:
                session.activity = new_a
            if new_u:
                session.unit_id = new_u
            sessions.touch(msg.adapter, msg.chat_id)
        elif new_u:
            session.unit_id = new_u
            sessions.touch(msg.adapter, msg.chat_id)
        reply_text = str(resp.get("reply") or "").strip() or "已处理。"
        title = "🎤 语音已转达 AI 副驾" if from_voice else "AI 助手回复"
        body = f"> {clean}\n\n{reply_text}" if from_voice else reply_text
        return Reply(
            body,
            card=cards.answer_card(title=title, text=body),
            data={"ok": True, "kind": "copilot", "session_id": sid, "raw": resp},
        )

    async def _menu_reply(session: Any) -> Reply:
        if catalog is None:
            return _status_reply(session, note="发送任意自然语言可直接与 AI 副驾对话。")
        projects = await catalog.projects()
        activities = await catalog.activities(session.project)
        return Reply(
            _render_status(session),
            card=cards.selection_card(
                projects=projects,
                activities=activities,
                project=session.project,
                activity=session.activity,
            ),
            data={"kind": "selection", "project": session.project, "activity": session.activity},
        )

    async def handle(msg: InboundMessage) -> Reply | None:
        oid = msg.sender_id if (pass_user_identity and msg.adapter == "feishu") else None
        with use_feishu_open_id(oid):
            try:
                return await _handle_inner(msg)
            except SwApiError as exc:
                if exc.status_code == 403 and "尚未绑定" in str(exc):
                    bind_tok = ""
                    if oid and catalog is not None and hasattr(catalog.client, "create_feishu_bind_token"):
                        try:
                            bind_tok = await catalog.client.create_feishu_bind_token(oid)
                        except Exception:  # noqa: BLE001
                            logger.warning("签发飞书绑定 token 失败", exc_info=True)
                    return Reply("请先绑定社工工作台账号", card=cards.bind_prompt_card(bind_token=bind_tok))
                logger.exception("处理消息失败：%s", msg.message_id)
                message = f"{type(exc).__name__}: {exc}"
                return Reply(f"处理失败：{message}", card=cards.error_card(message=message))
            except Exception as exc:  # noqa: BLE001
                logger.exception("处理消息失败：%s", msg.message_id)
                message = f"{type(exc).__name__}: {exc}"
                return Reply(f"处理失败：{message}", card=cards.error_card(message=message))

    async def _handle_inner(msg: InboundMessage) -> Reply | None:
        session = sessions.get(msg.adapter, msg.chat_id)
        if session.project == "共享参考资料":
            session.project = None
            session.activity = None
        stale = sessions.is_stale(msg.adapter, msg.chat_id) if inbox is not None else False
        project = session.project or default_project
        activity = session.activity if session.project else (session.activity or default_activity)

        if msg.media:
            # 纯语音消息：本机 faster-whisper 转写后直接转发给主服务端 Copilot
            if all(m.kind == "audio" for m in msg.media) and transcribe is not None:
                getter = _media_downloader(msg, download)
                texts: list[str] = []
                for m in msg.media:
                    raw = await _resolve(getter(m))
                    t = str(await _resolve(transcribe(msg.adapter, raw)) or "").strip()
                    if t:
                        texts.append(t)
                return await _forward_to_copilot(
                    msg, "\n".join(texts), project=project, activity=activity, session=session, from_voice=True
                )

            # 先收后问：未选活动或会话过期时先暂存素材并弹选择卡
            if inbox is not None and (not project or not activity or stale):
                getter = _media_downloader(msg, download)
                stashed_cnt = 0
                for m in msg.media:
                    raw_bytes = await _resolve(getter(m))
                    stashed_cnt = inbox.stash(
                        msg.adapter,
                        msg.chat_id,
                        StashedItem(kind=m.kind, data=raw_bytes, name=m.name or ""),
                    )
                reason = (
                    f"距上次互动已超 4 小时，已先暂存 {stashed_cnt} 项素材，请确认或重选活动："
                    if stale
                    else f"已先为你暂存 {stashed_cnt} 项素材，点选活动后自动入库："
                )
                projects_list = await catalog.projects() if catalog is not None else []
                acts_list = await catalog.activities(project) if (catalog is not None and project) else []
                return Reply(
                    reason,
                    card=cards.selection_card(
                        projects=projects_list,
                        activities=acts_list,
                        project=project,
                        activity=activity,
                        hint=reason,
                        show_public_kb=True,
                        show_continue_last=bool(stale and project and activity),
                    ),
                    data={"ok": True, "kind": "stashed", "count": stashed_cnt},
                )

            res = await _handle_media(
                msg,
                project=project,
                activity=activity,
                session=session,
                image_flow=image_flow,
                file_flow=file_flow,
                download=download,
            )
            if session.updated_at:
                sessions.touch(msg.adapter, msg.chat_id)
            if (
                photo_debounce_seconds > 0
                and notify is not None
                and len(msg.media) == 1
                and msg.media[0].kind == "image"
                and project
                and activity
                and (res.data or {}).get("kind") == "image"
            ):
                photo_buffer.record_debounced_photo(msg, project, activity, res)
                return None
            return res

        text = (msg.text or "").strip()
        if not text:
            return await _menu_reply(session)
        lowered = text.lower()
        if lowered in _MENU_WORDS:
            return await _menu_reply(session)
        if lowered in _STATUS_WORDS:
            return _status_reply(session)
        return await _forward_to_copilot(
            msg, text, project=project, activity=activity, session=session, from_voice=False
        )

    return handle


async def _issue_login_token(uploader: Any, oid: str | None = None) -> str:
    target = oid if oid is not None else (FEISHU_OPEN_ID.get() or "")
    if not target or uploader is None or not hasattr(uploader, "create_feishu_login_token"):
        return ""
    try:
        return str(await _resolve(uploader.create_feishu_login_token(target)) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


async def _poll_brief_task(
    uploader: Any,
    task_id: str,
    *,
    project: str,
    activity: str,
    poll_interval: float = 2.0,
    timeout_seconds: float = 180.0,
    open_id: str | None = None,
) -> Reply:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        st = await _resolve(uploader.get_task(task_id))
        status = str((st or {}).get("status") or "")
        if status == "done":
            res = st.get("result") if isinstance(st, dict) else {}
            login_tok = await _issue_login_token(uploader, open_id)
            return Reply(
                f"简报草稿已生成：{(res or {}).get('path') or activity}",
                card=cards.brief_card(project=project, activity=activity, result=res, login_token=login_tok),
                data={"ok": True, "kind": "brief", "task_id": task_id, "result": res},
            )
        if status == "failed":
            err = str((st or {}).get("error") or "未知错误")
            login_tok = await _issue_login_token(uploader, open_id)
            return Reply(
                f"简报生成失败：{err}",
                card=cards.brief_card(project=project, activity=activity, error=err, login_token=login_tok),
                data={"ok": False, "kind": "brief", "task_id": task_id, "error": err},
            )
        await asyncio.sleep(poll_interval)
    return Reply(
        f"简报仍在后台生成中（task_id={task_id}），请稍后前往工作台查看。",
        card=cards.brief_card(project=project, activity=activity, pending_task_id=task_id),
    )


async def _handle_media(
    msg: InboundMessage,
    *,
    project: str | None,
    activity: str | None,
    session: Any,
    image_flow: ImageFlow,
    file_flow: FileFlow,
    download: Downloader | None = None,
) -> Reply:
    getter = _media_downloader(msg, download)
    replies: list[Reply] = []
    uid = getattr(session, "unit_id", None) or None
    for media in msg.media:
        data = await _resolve(getter(media))
        if media.kind == "image":
            if not project or not activity:
                replies.append(
                    Reply(
                        "还没选好归属，图片不能入库。\n\n" + _render_status(session),
                        card=cards.problem_card(title="先选活动", message="图片需要项目和活动都选好才会入库。", show_menu=True),
                    )
                )
                continue
            replies.append(
                await image_flow.run(
                    data,
                    project=project,
                    activity=activity,
                    shot_date=_today(),
                    filename=media.name or "",
                    unit_id=uid,
                )
            )
        else:
            if not project:
                replies.append(
                    Reply(
                        "还没选项目，文档不能入库。\n\n" + _render_status(session),
                        card=cards.problem_card(title="先选项目", message="文档归档需要先选项目。", show_menu=True),
                    )
                )
                continue
            replies.append(
                await file_flow.run(
                    media.name or "文件",
                    data,
                    project=project,
                    activity=activity,
                    unit_id=uid,
                )
            )

    text = "\n\n".join(r.text for r in replies)
    if len(replies) == 1:
        single = _upload_reply(replies[0])
        single.text = text
        return single
    return Reply(
        text,
        card=cards.upload_card(
            ok=all(bool(r.data.get("ok")) for r in replies),
            media_kind=(replies[0].data.get("kind") or "image") if replies else "image",
            file_name=f"共 {len(replies)} 个",
            project=(replies[0].data.get("project") or "") if replies else "",
            activity=replies[0].data.get("activity") if replies else None,
            unit_id=uid or "",
            lines=[f"• {r.data.get('renamed') or r.data.get('file_name') or '文件'}" for r in replies],
        ),
    )


class Runner:
    """每个适配器一个常驻 task；任一崩溃只重启它自己。"""

    RESTART_DELAY = 1.0
    MAX_RESTART_DELAY = 30.0
    STABLE_SECONDS = 60.0

    def __init__(self, adapters: list[Adapter], handler: MessageHandler, on_action: Any = None) -> None:
        self.adapters = list(adapters)
        self.handler = handler
        self.on_action = on_action
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = False

    async def run(self) -> None:
        self._stopping = False
        self._tasks = [
            asyncio.create_task(self._supervise(adapter), name=f"adapter:{adapter.name}")
            for adapter in self.adapters
        ]
        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            if not self._stopping:
                raise
        finally:
            await self._cancel_tasks()

    async def stop(self) -> None:
        self._stopping = True
        await self._cancel_tasks()
        for adapter in self.adapters:
            try:
                await adapter.stop()
            except Exception:  # noqa: BLE001
                logger.exception("停止适配器 %s 失败", adapter.name)

    async def _cancel_tasks(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _supervise(self, adapter: Adapter) -> None:
        delay = self.RESTART_DELAY
        loop = asyncio.get_running_loop()
        while not self._stopping:
            started = loop.time()
            try:
                await adapter.start(self.handler, self.on_action)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("适配器 %s 异常退出，%.1fs 后重启：%s", adapter.name, delay, exc)
            else:
                if self._stopping:
                    return
                logger.warning("适配器 %s 意外退出，%.1fs 后重启", adapter.name, delay)
            if self._stopping:
                return
            await asyncio.sleep(delay)
            stable = loop.time() - started >= self.STABLE_SECONDS
            delay = self.RESTART_DELAY if stable else min(delay * 2, self.MAX_RESTART_DELAY)
