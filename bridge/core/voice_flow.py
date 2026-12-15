"""语音消息编排流水线：STT 转写 → 多意图分析 → 会话定位 → 动作执行与高风险确认。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from . import cards
from .inbox import PendingInbox, StashedItem
from .models import InboundMessage, Media, Reply
from .sessions import SessionStore
from .voice_intent import VoicePlan, match_catalog_name

logger = logging.getLogger(__name__)

Downloader = Callable[[str, Media], Awaitable[bytes] | bytes]
Transcriber = Callable[[str, bytes], Awaitable[str] | str]


async def _resolve(value: Any) -> Any:
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


async def _safe_projects(catalog: Any) -> list[str]:
    if catalog is None:
        return []
    try:
        return list(await _resolve(catalog.projects()))
    except Exception:  # noqa: BLE001 - 目录拉取失败不阻断语音主流程
        logger.warning("拉取项目列表失败", exc_info=True)
        return []


async def _safe_activities(catalog: Any, project: str | None) -> list[str]:
    if catalog is None or not project:
        return []
    try:
        return list(await _resolve(catalog.activities(project)))
    except Exception:  # noqa: BLE001 - 如共享参考资料无活动目录，允许返回空
        return []


async def _transcribe_audio_media(
    msg: InboundMessage,
    *,
    getter: Callable[[Media], Any],
    transcribe: Transcriber,
) -> tuple[str, Reply | None]:
    transcripts: list[str] = []
    for media in msg.media:
        raw = await _resolve(getter(media))
        try:
            txt = str(await _resolve(transcribe(msg.adapter, raw)) or "").strip()
        except Exception as exc:  # noqa: BLE001 - 语音识别失败给友好提示，不抛堆栈卡
            logger.warning("语音识别失败：%s", exc)
            return "", Reply(
                f"语音识别暂时不可用：{exc}",
                card=cards.problem_card(
                    title="语音识别暂时不可用",
                    message=str(exc),
                    hint="请稍后重发语音，或直接发送文字消息。",
                ),
                data={"ok": False, "kind": "voice_asr_error", "error": str(exc)},
            )
        if txt:
            transcripts.append(txt)
    transcript = "\n".join(transcripts).strip()
    if not transcript:
        return "", Reply(
            "没有听清这段语音，请重试或改用文字。",
            card=cards.problem_card(
                title="没听清这段语音",
                message="语音转写结果为空，请重发一段清晰语音或改用文字。",
            ),
            data={"ok": False, "kind": "voice_empty"},
        )
    return transcript, None


async def _apply_voice_target(
    plan: VoicePlan,
    *,
    msg: InboundMessage,
    project: str | None,
    activity: str | None,
    stale: bool,
    sessions: SessionStore,
    catalog: Any,
) -> tuple[str | None, str | None, bool]:
    if plan.target_project and plan.target_project != project:
        sessions.set_project(msg.adapter, msg.chat_id, plan.target_project)
        project = plan.target_project
        acts_list = await _safe_activities(catalog, project)
        if not plan.target_activity and plan.unmatched_activity:
            plan.target_activity = match_catalog_name(plan.unmatched_activity, acts_list)
        if not plan.target_activity:
            activity = None

    if plan.target_activity:
        sessions.set_activity(msg.adapter, msg.chat_id, plan.target_activity)
        activity = plan.target_activity
        stale = False

    return project, activity, stale


async def handle_voice_messages(
    msg: InboundMessage,
    *,
    project: str | None,
    activity: str | None,
    stale: bool,
    sessions: SessionStore,
    catalog: Any,
    uploader: Any,
    asker: Any,
    inbox: PendingInbox | None,
    voice_analyzer: Any,
    getter: Callable[[Media], Any],
    transcribe: Transcriber,
    notify: Any,
    trigger_brief: Any,
    sync_brief: Any,
    answer_reply: Any,
    pending_brief_after_photos: dict[tuple[str, str], tuple[str, str]],
    dry_run: bool = False,
) -> Reply:
    transcript, err_reply = await _transcribe_audio_media(
        msg, getter=getter, transcribe=transcribe
    )
    if err_reply is not None:
        return err_reply

    projects_list = await _safe_projects(catalog)
    acts_list = await _safe_activities(catalog, project)
    plan = await voice_analyzer.analyze(
        transcript,
        current_project=project,
        current_activity=activity if not stale else None,
        known_projects=projects_list,
        known_activities=acts_list,
    )
    project, activity, stale = await _apply_voice_target(
        plan,
        msg=msg,
        project=project,
        activity=activity,
        stale=stale,
        sessions=sessions,
        catalog=catalog,
    )

    if plan.is_chitchat and not plan.has_executable:
        return Reply(
            "没听出具体工作需求，你可以说选活动、记速记、查缺件或写简报。",
            card=cards.voice_plan_card(
                title="语音已收到（未识别到工作指令）",
                project=project,
                activity=activity if not stale else None,
                transcript=transcript,
                lines=[
                    "• 未识别到明确的活动记录或业务指令，未写入台账。",
                    "• 你可以直接说：「今天做的是 XX 活动，来了 20 位居民，顺便帮我写简报」。",
                ],
                show_menu_button=True,
                template=cards.BLUE,
            ),
            data={"ok": True, "kind": "voice_chitchat", "transcript": transcript},
        )

    if (
        not plan.field_note
        and len(plan.actions) == 1
        and plan.actions[0].kind == "query_kb"
        and asker is not None
    ):
        return await answer_reply(
            plan.actions[0].payload or transcript, project=project, asker=asker
        )

    lines: list[str] = []
    executed: list[str] = []
    confirm_submit = False
    need_select = not project or not activity or stale

    if plan.target_project or plan.target_activity:
        lines.append(f"🎯 **已定位归属**：{project or '未选项目'} / {activity or '未选活动'}")
    if plan.unmatched_activity and not plan.target_activity:
        lines.append(f"⚠️ 提到的活动「{plan.unmatched_activity}」未在当前项目目录中匹配到，请点下方按钮确认。")
        need_select = True

    if plan.field_note:
        if project and activity and not stale:
            if not dry_run:
                await _resolve(
                    uploader.add_field_note(
                        project, activity, plan.field_note, source="feishu_voice"
                    )
                )
            lines.append(f"📝 **已记入现场速记**：{plan.field_note}")
            executed.append("field_note")
        else:
            if inbox is not None:
                inbox.stash(
                    msg.adapter,
                    msg.chat_id,
                    StashedItem(
                        kind="text",
                        data=plan.field_note.encode("utf-8"),
                        name="语音速记.md",
                    ),
                )
            lines.append(f"📌 **已暂存提炼速记**（选定活动后自动入库）：{plan.field_note}")
            need_select = True

    for act in plan.actions:
        if act.kind == "query_kb" and asker is not None:
            ans = await answer_reply(act.payload or transcript, project=project, asker=asker)
            snippet = ans.text.strip().replace("\n", " ")
            if len(snippet) > 160:
                snippet = snippet[:160] + "…"
            lines.append(f"💬 **问答结果**：{snippet}")
            executed.append("query_kb")
        elif act.kind == "check_missing":
            if project and activity and not stale:
                if not dry_run:
                    chk = await _resolve(uploader.check_activity(project, activity))
                    missing_items = (chk or {}).get("missing") or []
                    if missing_items:
                        lines.append(
                            f"📋 **缺件核对**：当前缺少 {len(missing_items)} 项（"
                            + "、".join(str(x) for x in missing_items[:5])
                            + ("…" if len(missing_items) > 5 else "")
                            + "）"
                        )
                    else:
                        lines.append("📋 **缺件核对**：当前材料已齐全。")
                else:
                    lines.append("📋 **[演练] 将核对当前活动缺件**")
                executed.append("check_missing")
            else:
                lines.append("⚠️ 想核对缺件，请先选定项目和活动。")
                need_select = True
        elif act.kind == "gen_brief":
            if act.timing == "after_photos":
                if project and activity and not stale:
                    pending_brief_after_photos[(msg.adapter, msg.chat_id)] = (project, activity)
                    lines.append("📸 **已预约简报**：等你发完本批照片后自动生成带图简报。")
                    executed.append("gen_brief_after_photos")
                else:
                    lines.append("⚠️ 想预约「发完照片后写简报」，请先选定项目和活动。")
                    need_select = True
            else:
                if project and activity and not stale:
                    if dry_run:
                        lines.append(f"✨ **[演练] 将为 {project}/{activity} 生成带图简报**")
                    elif notify is not None:
                        submitted = await _resolve(
                            uploader.run_brief_async(project, activity, with_images=True)
                        )
                        tid = str((submitted or {}).get("task_id") or "")
                        if tid:
                            asyncio.create_task(
                                trigger_brief(
                                    msg.adapter, msg.chat_id, project, activity, task_id=tid
                                )
                            )
                        lines.append("✨ **已提交后台生成带图简报**，完成后会自动推送到这里。")
                    else:
                        brief_res = await sync_brief(
                            uploader=uploader, project=project, activity=activity, dry_run=dry_run
                        )
                        lines.append(f"✨ {brief_res.text}")
                    executed.append("gen_brief")
                else:
                    lines.append("⚠️ 想生成简报，请先选定项目和活动。")
                    need_select = True
        elif act.kind == "submit_review":
            confirm_submit = True
            lines.append("⚠️ **高风险操作待确认**：「提交督导审阅」不可撤回，请点击下方按钮确认。")

    if project and activity and not stale:
        sessions.touch(msg.adapter, msg.chat_id)

    summary = "；".join(lines) if lines else f"已识别语音：{transcript}"
    return Reply(
        summary,
        card=cards.voice_plan_card(
            project=project,
            activity=activity if not stale else None,
            transcript=transcript,
            lines=lines,
            confirm_submit_review=confirm_submit,
            show_menu_button=need_select,
            template=cards.ORANGE if (confirm_submit or need_select) else cards.GREEN,
        ),
        data={
            "ok": True,
            "kind": "voice_plan",
            "project": project,
            "activity": activity,
            "executed": executed,
            "confirm_submit_review": confirm_submit,
            "transcript": transcript,
        },
    )
