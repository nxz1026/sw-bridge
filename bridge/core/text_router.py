"""声明式文本消息路由管线（从 ``runner.py`` 抽离，消除 9 层嵌套）。

顺序约定（优先级由高到低）：
  1. 公众号链接入库（``link_flow``）
  2. 通讯录指令（``people_cmd``）
  3. 显式指令（``commands.parse``）
  4. 决策意图路由（``decision_router``）
  5. 问答（``asker`` + ``looks_like_question``）
  6. 4h 有效会话内的免前缀现场速记（``auto_field_note``）
  7. 极简上手卡 / 帮助卡兜底
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from . import cards, commands
from .models import InboundMessage, Reply
from .pipeline import extract_wx_urls


async def _run_brief_inplace(
    msg: InboundMessage,
    *,
    uploader: Any,
    project: str | None,
    activity: str | None,
    notify: Any,
    update_card: Any,
    dry_run: bool,
    fallback: Callable[..., Awaitable[Reply]],
) -> Reply | None:
    """统一简报生成路径：有 notify+update_card 时先发处理中卡再原地刷新，否则走同步 fallback。"""
    if notify is not None and update_card is not None and not dry_run and project and activity:
        submitted = await uploader.run_brief_async(project, activity, with_images=True)
        tid = str((submitted or {}).get("task_id") or "")
        if not tid:
            return Reply(
                "简报生成已提交但未返回 task_id",
                card=cards.brief_card(project=project, activity=activity, result=submitted),
            )
        pending_reply = Reply(
            f"正在生成简报草稿（task_id={tid}）…",
            card=cards.brief_card(project=project, activity=activity, pending_task_id=tid),
            data={"kind": "brief_pending", "task_id": tid, "project": project, "activity": activity},
        )
        mid = await notify(msg.adapter, msg.chat_id, pending_reply)
        from .runner import _poll_brief_task

        if isinstance(mid, str) and mid.strip():
            import asyncio
            from bridge.sw_client import FEISHU_OPEN_ID

            captured_oid = FEISHU_OPEN_ID.get() or None

            async def _finish_brief() -> None:
                try:
                    done_reply = await _poll_brief_task(
                        uploader,
                        tid,
                        project=project,
                        activity=activity,
                        open_id=captured_oid,
                    )
                    await update_card(msg.adapter, msg.chat_id, mid, done_reply)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("原地更新简报卡片失败 task_id=%s", tid)

            asyncio.create_task(_finish_brief())
            return None
        return await _poll_brief_task(uploader, tid, project=project, activity=activity)
    return await fallback(
        uploader=uploader, project=project, activity=activity, dry_run=dry_run
    )


async def route_text_message(
    msg: InboundMessage,
    *,
    session: Any,
    sessions: Any,
    project: str | None,
    activity: str | None,
    stale: bool,
    uploader: Any,
    catalog: Any,
    asker: Any,
    link_flow: Any,
    people: Any,
    decision_router: Any,
    notify: Any,
    auto_field_note: bool,
    dry_run: bool,
    handlers: dict[str, Callable[..., Awaitable[Reply]]],
    is_question: Callable[[str], bool],
    update_card: Any = None,
) -> Reply | None:
    """按清晰顺序把纯文本消息分发到对应处理器。"""
    text = msg.text or ""

    # 1. 链接优先（不依赖项目/活动）
    if link_flow is not None:
        urls = extract_wx_urls(text)
        if urls:
            return await link_flow.run(urls)

    # 2. 通讯录指令
    if people is not None and not dry_run:
        people_reply = await people.try_handle(msg, session)
        if people_reply is not None:
            sessions.touch(msg.adapter, msg.chat_id)
            return people_reply

    # 3. 显式指令
    command = commands.parse(text)
    if command is not None:
        return await _dispatch_command(
            command,
            msg,
            session=session,
            sessions=sessions,
            project=project,
            activity=activity,
            uploader=uploader,
            catalog=catalog,
            dry_run=dry_run,
            handlers=handlers,
            notify=notify,
            update_card=update_card,
        )

    # 4. 决策意图路由
    if decision_router is not None:
        has_active = bool(project and activity and not stale)
        intent, _conf, _reason = await decision_router.route_intent(
            text,
            has_active_session=has_active,
            project=project,
            activity=activity,
        )
        if intent == "check_missing":
            return await handlers["check_missing"](
                uploader=uploader, project=project, activity=activity, dry_run=dry_run
            )
        if intent == "submit_review":
            return await handlers["submit_review"](
                uploader=uploader, project=project, activity=activity, dry_run=dry_run
            )
        if intent == "gen_brief":
            return await _run_brief_inplace(
                msg,
                uploader=uploader,
                project=project,
                activity=activity,
                notify=notify,
                update_card=update_card,
                dry_run=dry_run,
                fallback=handlers["gen_brief"],
            )
        if intent == "switch_activity":
            return await handlers["menu"](session, msg, catalog)
        if intent == "query_kb" and asker is not None:
            pending_mid: str | None = None
            if notify is not None:
                try:
                    sent = await notify(
                        msg.adapter,
                        msg.chat_id,
                        Reply(
                            "正在翻台账核对，请稍等几秒…",
                            card=cards.answer_card(
                                title="正在核对台账…",
                                text="正在翻阅台账与历史记录，请稍等几秒…",
                            ),
                        ),
                    )
                    if isinstance(sent, str) and sent.strip():
                        pending_mid = sent.strip()
                except Exception:
                    pass
            ans = await handlers["answer"](text, project=project, asker=asker)
            if pending_mid and update_card is not None:
                await update_card(msg.adapter, msg.chat_id, pending_mid, ans)
                return None
            return ans
        if intent == "field_note" and has_active and auto_field_note:
            sessions.touch(msg.adapter, msg.chat_id)
            return await handlers["field_note"](
                uploader=uploader,
                project=project,
                activity=activity,
                text=text,
                source="feishu_text",
                dry_run=dry_run,
            )
        return Reply(
            "我是社工现场助理：直接发照片/语音自动归档，问进度查缺件，或点按钮生成简报与提交审阅。",
            card=cards.quick_help_card(
                project=project if not stale else None,
                activity=activity if not stale else None,
            ),
            data={"kind": "quick_help"},
        )

    # 5. 无决策路由器时：问句直走 RAG
    if asker is not None and is_question(text):
        return await handlers["answer"](text, project=project, asker=asker)

    # 6. 有效会话内免前缀现场速记
    if auto_field_note and project and activity and not stale and text.strip():
        sessions.touch(msg.adapter, msg.chat_id)
        return await handlers["field_note"](
            uploader=uploader,
            project=project,
            activity=activity,
            text=text,
            source="feishu_text",
            dry_run=dry_run,
        )

    # 7. 兜底帮助卡
    return Reply("没看懂这条消息。\n\n" + commands.render_help(), card=cards.help_card())


def _is_safe_name(value: str) -> bool:
    """拦截明显非法的项目/活动名（防乱输路径穿越污染 session）。"""
    raw = (value or "").strip()
    if not raw or "\x00" in raw:
        return False
    if raw in (".", "..") or "/" in raw or "\\" in raw or ".." in raw:
        return False
    return True


async def _dispatch_command(
    command: Any,
    msg: InboundMessage,
    *,
    session: Any,
    sessions: Any,
    project: str | None,
    activity: str | None,
    uploader: Any,
    catalog: Any,
    dry_run: bool,
    handlers: dict[str, Callable[..., Awaitable[Reply]]],
    notify: Any = None,
    update_card: Any = None,
) -> Reply | None:
    kind = command.kind
    if kind == "set_project":
        val = (command.value or "").strip()
        if not _is_safe_name(val):
            return Reply(
                f"项目名非法：{val or '（空）'}。请发送「选择」点选项目。",
                card=cards.problem_card(title="项目名非法", message="不能包含 /、\\ 或 ..", show_menu=True),
            )
        session = sessions.set_project(msg.adapter, msg.chat_id, val)
        return handlers["status"](session, note=f"项目已设为：{val}")
    if kind == "set_activity":
        val = (command.value or "").strip()
        if not _is_safe_name(val):
            return Reply(
                f"活动名非法：{val or '（空）'}。请发送「选择」点选活动。",
                card=cards.problem_card(title="活动名非法", message="不能包含 /、\\ 或 ..", show_menu=True),
            )
        session = sessions.set_activity(msg.adapter, msg.chat_id, val)
        return handlers["status"](session, note=f"活动已设为：{val}")
    if kind == "status":
        return handlers["status"](session)
    if kind == "usage":
        usage = commands.render_usage()
        return Reply(usage, card=cards.usage_card(usage))
    if kind == "menu":
        return await handlers["menu"](session, msg, catalog)
    if kind == "note":
        return await handlers["field_note"](
            uploader=uploader,
            project=project,
            activity=activity,
            text=command.value or "",
            source="feishu_text",
            dry_run=dry_run,
        )
    if kind == "gen_brief":
        return await _run_brief_inplace(
            msg,
            uploader=uploader,
            project=project,
            activity=activity,
            notify=notify,
            update_card=update_card,
            dry_run=dry_run,
            fallback=handlers["gen_brief"],
        )
    if kind == "check_missing":
        return await handlers["check_missing"](
            uploader=uploader, project=project, activity=activity, dry_run=dry_run
        )
    if kind == "submit_review":
        return await handlers["submit_review"](
            uploader=uploader, project=project, activity=activity, dry_run=dry_run
        )
    return Reply(commands.render_help(), card=cards.help_card())
