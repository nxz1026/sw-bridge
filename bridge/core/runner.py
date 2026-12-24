"""组装与分发：``build_handler`` 生成永不抛异常的处理器，``Runner`` 托管适配器。

分发顺序：媒体（图片/文件）→ 指令 → 兜底帮助。
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Awaitable, Callable

from ..adapters.base import Adapter, MessageHandler
from bridge.sw_client import FEISHU_OPEN_ID, SwApiError, use_feishu_open_id

from . import cards, commands
from .debounce import PhotoBatchBuffer
from .inbox import PendingInbox, StashedItem
from .models import InboundMessage, Media, Reply
from .people_cmd import PeopleCommands
from .pipeline import FileFlow, ImageFlow, LinkFlow
from .sessions import SessionStore
from .text_router import route_text_message
from .voice_flow import handle_voice_messages
from .voice_intent import VoiceIntentAnalyzer

logger = logging.getLogger(__name__)

Downloader = Callable[[str, Media], Awaitable[bytes] | bytes]
Transcriber = Callable[[str, bytes], Awaitable[str] | str]


DEFAULT_TZ = "Asia/Shanghai"


def _today() -> str:
    """业务时区的今天（默认 Asia/Shanghai，可用 ``BRIDGE_TZ`` 覆盖）。

    服务器跑在 UTC：北京时间 00:00–08:00 时 UTC 还是昨天，
    照片会被记到前一天的活动相册里，所以不能直接用本机时区。
    """
    try:
        zone = ZoneInfo(os.environ.get("BRIDGE_TZ", DEFAULT_TZ))
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc
    return datetime.now(zone).strftime("%Y-%m-%d")


def _status_reply(session: Any, *, note: str | None = None) -> Reply:
    project, activity = session.project, session.activity
    text = (note + "\n\n" if note else "") + commands.render_status(session)
    return Reply(
        text,
        card=cards.status_card(project=project, activity=activity),
    )


def _upload_reply(reply: Reply) -> Reply:
    """把流水线结果补成卡片；流水线没给结构化结果时原样返回。"""
    data = reply.data or {}
    if not data.get("kind"):
        return reply

    result = data.get("result") or {}
    paths = result.get("paths") or []
    saved = result.get("saved")
    skipped = bool(result.get("skipped")) and not saved
    path = paths[0] if paths and isinstance(paths[0], str) else None
    # 文档走 upload_activity_file/upload_project_file，路径在 data["path"]
    path = path or data.get("path") or None

    return Reply(
        reply.text,
        card=cards.upload_card(
            ok=bool(data.get("ok")) and not skipped,
            skipped=skipped,
            media_kind=data.get("kind"),
            file_name=data.get("file_name"),
            renamed=data.get("renamed"),
            project=data.get("project") or "",
            activity=data.get("activity"),
            path=path,
            batch=result.get("batch_id") or result.get("batch"),
        ),
        data=data,
    )


def _media_downloader(
    msg: InboundMessage, download: Downloader | None
) -> Callable[[Media], Awaitable[bytes] | bytes]:
    """下载器优先级：显式注入 → 消息 raw 里的钩子 → 报错。"""
    if download is not None:
        return lambda media: download(msg.adapter, media)

    hook = msg.raw.get("download") if isinstance(msg.raw, dict) else None
    if callable(hook):
        return hook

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
    asker: Any = None,
    link_flow: LinkFlow | None = None,
    inbox: PendingInbox | None = None,
    photo_debounce_seconds: float = 0.0,
    notify: Any = None,
    update_card: Any = None,
    auto_field_note: bool = False,
    decision_router: Any = None,
    voice_analyzer: Any = None,
    pass_user_identity: bool = False,
    people: Any = None,
) -> MessageHandler:
    # 通讯录指令：uploader 是真实的社工 API 客户端（有 people_search）才启用，
    # 单测里的假 uploader 不受影响。
    if people is None and uploader is not None and hasattr(uploader, "people_search"):
        people = PeopleCommands(uploader)
    image_flow = ImageFlow(ocr=ocr, uploader=uploader, dry_run=dry_run)
    file_flow = FileFlow(uploader=uploader, dry_run=dry_run)
    # pending_brief_after_photos 必须保持同一个 dict：voice_flow 往里写、
    # PhotoBatchBuffer 读后清，跨函数共享是防抖触发自动简报的关键。
    pending_brief_after_photos: dict[tuple[str, str], tuple[str, str]] = {}
    if voice_analyzer is None:
        voice_analyzer = VoiceIntentAnalyzer(
            llm_client=getattr(decision_router, "llm", None)
        )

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
                submitted = await _resolve(
                    uploader.run_brief_async(project, activity, with_images=True)
                )
                tid = str((submitted or {}).get("task_id") or "")
            if not tid:
                return
            pending_mid: str | None = (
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
        except Exception:  # noqa: BLE001 - 后台推送失败不能炸进程
            logger.exception("后台生成并推送简报失败：%s/%s", project, activity)

    photo_buffer = PhotoBatchBuffer(
        debounce_seconds=photo_debounce_seconds,
        notify=notify,
        trigger_brief=_trigger_brief_and_push,
        pending_brief_after_photos=pending_brief_after_photos,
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
                        except Exception:  # noqa: BLE001 - 取 token 失败仍退回普通绑定引导
                            logger.warning("签发飞书绑定 token 失败", exc_info=True)
                    return Reply(
                        "请先绑定社工工作台账号",
                        card=cards.bind_prompt_card(bind_token=bind_tok),
                    )
                logger.exception("处理消息失败：%s", msg.message_id)
                message = f"{type(exc).__name__}: {exc}"
                return Reply(f"处理失败：{message}", card=cards.error_card(message=message))
            except Exception as exc:  # noqa: BLE001 - 契约要求永不抛
                logger.exception("处理消息失败：%s", msg.message_id)
                message = f"{type(exc).__name__}: {exc}"
                return Reply(f"处理失败：{message}", card=cards.error_card(message=message))

    async def _handle_inner(msg: InboundMessage) -> Reply | None:
        if True:
            session = sessions.get(msg.adapter, msg.chat_id)
            if session.project == "共享参考资料":
                session.project = None
                session.activity = None
            stale = sessions.is_stale(msg.adapter, msg.chat_id) if inbox is not None else False
            # 项目一旦在会话里选过，活动就以会话为准——哪怕它是空串
            # （点项目会刻意清空活动，防止照片串到旧活动目录）。
            project = session.project or default_project
            if session.project:
                activity = session.activity
            else:
                activity = session.activity or default_activity

            if msg.media:
                # 纯语音消息优先走 STT + LLM 多意图分析，不再先按二进制暂存
                if (
                    all(m.kind == "audio" for m in msg.media)
                    and transcribe is not None
                ):
                    return await handle_voice_messages(
                        msg,
                        project=project,
                        activity=activity,
                        stale=stale,
                        sessions=sessions,
                        catalog=catalog,
                        uploader=uploader,
                        asker=asker,
                        inbox=inbox,
                        voice_analyzer=voice_analyzer,
                        getter=_media_downloader(msg, download),
                        transcribe=transcribe,
                        notify=notify,
                        trigger_brief=_trigger_brief_and_push,
                        sync_brief=_handle_gen_brief,
                        answer_reply=_answer_reply,
                        pending_brief_after_photos=pending_brief_after_photos,
                        dry_run=dry_run,
                    )
                # 先收后问：未选定活动或会话超过 4 小时未互动时，先暂存素材并弹选活动卡片，绝不拒收丢图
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
                        f"距上次互动已超 4 小时，为防传串活动已先暂存 {stashed_cnt} 项素材，请确认或重选活动："
                        if stale
                        else f"已先为你暂存 {stashed_cnt} 项素材，点选下方活动后自动一键全部入库："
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
                    uploader=uploader,
                    dry_run=dry_run,
                    download=download,
                    transcribe=transcribe,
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

            return await route_text_message(
                msg,
                session=session,
                sessions=sessions,
                project=project,
                activity=activity,
                stale=stale,
                uploader=uploader,
                catalog=catalog,
                asker=asker,
                link_flow=link_flow,
                people=people,
                decision_router=decision_router,
                notify=notify,
                update_card=update_card,
                auto_field_note=auto_field_note,
                dry_run=dry_run,
                handlers={
                    "status": _status_reply,
                    "menu": _menu_reply,
                    "field_note": _handle_field_note,
                    "gen_brief": _handle_gen_brief,
                    "check_missing": _handle_check_missing,
                    "submit_review": _handle_submit_review,
                    "answer": _answer_reply,
                },
                is_question=looks_like_question,
            )

    return handle


async def _handle_field_note(
    *,
    uploader: Any,
    project: str | None,
    activity: str | None,
    text: str,
    source: str = "feishu_text",
    dry_run: bool = False,
) -> Reply:
    if not project or not activity:
        return Reply(
            "还没选好项目和活动，无法记录现场速记。请先发「选择」选定活动。",
            card=cards.problem_card(
                title="先选活动",
                message="记速记需要先选定项目和活动。",
                show_menu=True,
            ),
        )
    clean = (text or "").strip()
    if not clean:
        return Reply(
            "未识别到有效文字内容。",
            card=cards.problem_card(title="内容为空", message="未识别到有效速记文字，请重试。"),
        )
    if dry_run:
        return Reply(f"[演练] 将记录现场速记（{project}/{activity}）：{clean}")
    await _resolve(uploader.add_field_note(project, activity, clean, source=source))
    return Reply(
        f"已记录现场速记（{project}/{activity}）：{clean}",
        card=cards.field_note_card(project=project, activity=activity, text=clean, source=source),
        data={"ok": True, "kind": "field_note", "project": project, "activity": activity, "text": clean, "source": source},
    )


async def _issue_login_token(uploader: Any, oid: str | None = None) -> str:
    """为已绑定的飞书用户申请 60s 一次性 Web 免登票据，失败静默降级为普通 URL。"""
    target = oid if oid is not None else (FEISHU_OPEN_ID.get() or "")
    if not target or uploader is None or not hasattr(uploader, "create_feishu_login_token"):
        return ""
    try:
        return str(await _resolve(uploader.create_feishu_login_token(target)) or "").strip()
    except Exception:  # noqa: BLE001 - 签发失败不能影响卡片正常推送
        logger.debug("签发飞书免登票据失败，降级普通链接", exc_info=True)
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
                card=cards.brief_card(
                    project=project, activity=activity, result=res, login_token=login_tok
                ),
                data={"ok": True, "kind": "brief", "task_id": task_id, "result": res},
            )
        if status == "failed":
            err = str((st or {}).get("error") or "未知错误")
            login_tok = await _issue_login_token(uploader, open_id)
            return Reply(
                f"简报生成失败：{err}",
                card=cards.brief_card(
                    project=project, activity=activity, error=err, login_token=login_tok
                ),
                data={"ok": False, "kind": "brief", "task_id": task_id, "error": err},
            )
        await asyncio.sleep(poll_interval)
    return Reply(
        f"简报仍在后台生成中（task_id={task_id}），请稍后前往工作台查看。",
        card=cards.brief_card(project=project, activity=activity, pending_task_id=task_id),
    )


async def _handle_gen_brief(
    *,
    uploader: Any,
    project: str | None,
    activity: str | None,
    dry_run: bool = False,
    poll_interval: float = 2.0,
    timeout_seconds: float = 180.0,
) -> Reply:
    if not project or not activity:
        return Reply(
            "还没选好项目和活动，无法生成简报。请先发「选择」选定活动。",
            card=cards.problem_card(
                title="先选活动",
                message="生成简报需要先选定项目和活动。",
                show_menu=True,
            ),
        )
    if dry_run:
        return Reply(f"[演练] 将为 {project}/{activity} 异步生成带图简报草稿")
    submitted = await _resolve(uploader.run_brief_async(project, activity, with_images=True))
    task_id = str((submitted or {}).get("task_id") or "")
    if not task_id:
        return Reply(
            "简报生成已提交但未返回 task_id",
            card=cards.brief_card(project=project, activity=activity, result=submitted),
        )
    return await _poll_brief_task(
        uploader,
        task_id,
        project=project,
        activity=activity,
        poll_interval=poll_interval,
        timeout_seconds=timeout_seconds,
    )


async def _handle_check_missing(
    *,
    uploader: Any,
    project: str | None,
    activity: str | None,
    dry_run: bool = False,
) -> Reply:
    if not project or not activity:
        return Reply(
            "还没选好项目和活动，无法核对缺件。请先发「选择」选定活动。",
            card=cards.problem_card(
                title="先选活动",
                message="查缺件需要先选定项目和活动。",
                show_menu=True,
            ),
        )
    if dry_run:
        return Reply(f"[演练] 将核对 {project}/{activity} 的 15 项归档材料缺件")
    chk = await _resolve(uploader.check_activity(project, activity))
    return Reply(
        f"已完成 {project}/{activity} 材料缺件核对",
        card=cards.missing_card(project=project, activity=activity, check_result=chk or {}),
        data={"ok": True, "kind": "missing", "project": project, "activity": activity, "check": chk},
    )


async def _handle_submit_review(
    *,
    uploader: Any,
    project: str | None,
    activity: str | None,
    dry_run: bool = False,
) -> Reply:
    if not project or not activity:
        return Reply(
            "还没选好项目和活动，无法提交督导审阅。请先发「选择」选定活动。",
            card=cards.problem_card(
                title="先选活动",
                message="提交审阅需要先选定项目和活动。",
                show_menu=True,
            ),
        )
    if dry_run:
        return Reply(f"[演练] 将为 {project}/{activity} 提交督导审阅（含 AI 预审）")
    res = await _resolve(uploader.submit_workflow(project, activity, ai_precheck=True))
    wf = res.get("workflow") if isinstance(res, dict) and isinstance(res.get("workflow"), dict) else (res or {})
    pre = res.get("precheck") if isinstance(res, dict) else None
    login_tok = await _issue_login_token(uploader)
    return Reply(
        f"已提交 {project}/{activity} 督导审阅",
        card=cards.workflow_card(
            project=project, activity=activity, workflow=wf, precheck=pre, login_token=login_tok
        ),
        data={"ok": True, "kind": "workflow", "project": project, "activity": activity, "result": res},
    )


async def _handle_media(
    msg: InboundMessage,
    *,
    project: str | None,
    activity: str | None,
    session: Any,
    image_flow: ImageFlow,
    file_flow: FileFlow,
    uploader: Any = None,
    dry_run: bool = False,
    download: Downloader | None = None,
    transcribe: Transcriber | None = None,
) -> Reply:
    getter = _media_downloader(msg, download)
    replies: list[Reply] = []

    for media in msg.media:
        data = await _resolve(getter(media))
        if media.kind == "audio":
            if not project or not activity:
                replies.append(
                    Reply(
                        "还没选好项目和活动，语音速记无法归档。\n\n" + commands.render_status(session),
                        card=cards.problem_card(
                            title="先选活动",
                            message="语音速记需要先选定项目和活动。",
                            show_menu=True,
                        ),
                    )
                )
                continue
            if transcribe is None:
                replies.append(
                    Reply(
                        "当前适配器暂不支持语音转文字，请用 `速记 <内容>` 发送文字。",
                        card=cards.problem_card(
                            title="未启用语音识别",
                            message="当前入口未配置语音转文字能力。",
                            hint="可直接发送 `速记 今天来了 30 位居民…`。",
                        ),
                    )
                )
                continue
            recognized = str(await _resolve(transcribe(msg.adapter, data)) or "").strip()
            reply = await _handle_field_note(
                uploader=uploader,
                project=project,
                activity=activity,
                text=recognized,
                source="feishu_voice",
                dry_run=dry_run,
            )
        elif media.kind == "image":
            if not project or not activity:
                replies.append(
                    Reply(
                        "还没选好归属，图片不能入库。\n\n"
                        + commands.render_status(session),
                        card=cards.problem_card(
                            title="还不能入库",
                            message="图片需要项目和活动都选好才会入库。",
                            hint="发送 `项目 <名称>`、`活动 <名称>` 选定后再发。",
                        ),
                    )
                )
                continue
            reply = await image_flow.run(
                data,
                project=project,
                activity=activity,
                shot_date=_today(),
                filename=media.name or "",
            )
        else:
            if not project:
                replies.append(
                    Reply(
                        "还没选项目，文档不能入库。\n\n"
                        + commands.render_status(session),
                        card=cards.problem_card(
                            title="还不能入库",
                            message="文档归档需要先选项目。",
                            hint="发送 `项目 <名称>` 选定后再发。",
                        ),
                    )
                )
                continue
            reply = await file_flow.run(
                media.name or "文件",
                data,
                project=project,
                activity=activity,
            )
        replies.append(reply)

    text = "\n\n".join(r.text for r in replies)
    if len(replies) == 1:
        single = _upload_reply(replies[0])
        single.text = text
        return single
    if replies and all(r.card for r in replies):
        return Reply(text, card=_multi_card(replies))
    return Reply(text)


def _multi_card(replies: list[Reply]) -> dict[str, Any]:
    """一次发多张图/多个文件时，汇总成一张卡片。"""
    lines = [f"• {r.data.get('renamed') or r.data.get('file_name') or '文件'}" for r in replies]
    first = replies[0]
    return cards.upload_card(
        ok=all(bool(r.data.get("ok")) for r in replies),
        media_kind=first.data.get("kind") or "image",
        file_name=f"共 {len(replies)} 个",
        renamed=None,
        project=first.data.get("project") or "",
        activity=first.data.get("activity"),
        detail="\n".join(lines),
    )


class Runner:
    """每个适配器一个常驻 task；任一崩溃只重启它自己。"""

    RESTART_DELAY = 1.0
    MAX_RESTART_DELAY = 30.0
    # 运行超过这么久再崩，退避从头开始
    STABLE_SECONDS = 60.0

    def __init__(
        self,
        adapters: list[Adapter],
        handler: MessageHandler,
        on_action: Any = None,
    ) -> None:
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
            except Exception:  # noqa: BLE001 - 停止失败只记日志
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
            except Exception as exc:  # noqa: BLE001 - 平台故障不能拖垮进程
                logger.exception(
                    "适配器 %s 异常退出，%.1fs 后重启：%s", adapter.name, delay, exc
                )
            else:
                if self._stopping:
                    return
                logger.warning("适配器 %s 意外退出，%.1fs 后重启", adapter.name, delay)

            if self._stopping:
                return

            await asyncio.sleep(delay)
            stable = loop.time() - started >= self.STABLE_SECONDS
            delay = (
                self.RESTART_DELAY
                if stable
                else min(delay * 2, self.MAX_RESTART_DELAY)
            )


QUESTION_MARKERS = ("？", "?", "多少", "几个", "几次", "哪", "有没有",
                    "统计", "汇总", "情况", "进展", "缺", "齐备", "完成了")


def looks_like_question(text: str) -> bool:
    """判断一句自由文本是不是在问库里的事（而不是乱敲）。"""
    text = (text or "").strip()
    if len(text) < 3:
        return False
    return any(marker in text for marker in QUESTION_MARKERS)


async def _answer_reply(question: str, *, project: str | None, asker: Any) -> Reply:
    """调 RAG 回答，失败退回纯统计文本。"""
    try:
        text, evidence = await asker.answer(question, project=project)
    except Exception as exc:  # noqa: BLE001 - 问答失败不影响其他功能
        logger.warning("问答失败：%s", exc)
        return Reply(
            f"这个问题我没查成：{type(exc).__name__}: {exc}",
            card=cards.error_card(message=str(exc)),
        )
    # 卡片标题用「实际统计范围」，不是会话默认项目：问惠民时标题就该是惠民
    shown = getattr(evidence, "scope", None) or project
    title = "库内问答"
    if shown:
        short = shown.replace("社区", "").replace("资金项目", "").replace("项目", "")
        title = f"{short or shown} · 库内问答"
    return Reply(text, card=cards.answer_card(title=title, text=text))


async def _menu_reply(session: Any, msg: InboundMessage, catalog: Any) -> Reply:
    """`选择` 指令：给一张可点的卡片；没有 catalog 就退化成文字提示。"""
    if catalog is None:
        return _status_reply(session, note="用 `项目 X` / `活动 Y` 设置归属")

    projects = await catalog.projects()
    activities = await catalog.activities(session.project)
    return Reply(
        commands.render_status(session),
        card=cards.selection_card(
            projects=projects,
            activities=activities,
            project=session.project,
            activity=session.activity,
        ),
        data={"kind": "selection", "project": session.project,
              "activity": session.activity},
    )
