"""飞书采集、入库、简报、核对、审阅与语音类卡片。"""

from __future__ import annotations

from typing import Any, Iterable

from .card_ui import (
    BLUE,
    Card,
    GREEN,
    GREY,
    ORANGE,
    RED,
    _act_url,
    _action_stack,
    _button,
    _button_rows,
    _collapsible,
    _ctx,
    _kv,
    _md,
    _note,
    _row,
    _url_button,
    card,
)

def upload_card(
    *,
    ok: bool,
    skipped: bool = False,
    media_kind: str,
    file_name: str | None,
    renamed: str | None,
    project: str,
    activity: str | None,
    path: str | None = None,
    batch: str | None = None,
    detail: str | None = None,
) -> Card:
    """单次入库结果卡（技术路径收纳进折叠面板，主视图只留关键结论）。"""
    if ok:
        template, title = GREEN, "已入库"
    elif skipped:
        template, title = GREY, "已跳过"
    else:
        template, title = RED, "入库失败"

    kind_label = "图片" if media_kind == "image" else "文档"
    headline = renamed or file_name or kind_label
    body: list[Card] = [
        _ctx(project, activity),
        _md(f"**{headline}**"),
    ]
    if detail:
        body.append(_md(detail))

    meta: list[tuple[str, str]] = [("类型", kind_label)]
    if file_name and file_name != headline:
        meta.append(("原文件", file_name))
    if path:
        meta.append(("路径", f"`{path}`"))
    if batch:
        meta.append(("批次", batch))
    if meta:
        body.append(_collapsible("详情", [_kv(meta)], expanded=False))

    if ok:
        body.append(_button("换活动", value={"act": "menu", "name": ""}, kind="default"))

    return card(
        title=title,
        body=body,
        template=template,
        tags=[(kind_label, template)],
    )


def batch_photo_card(
    *,
    project: str,
    activity: str,
    saved: int,
    skipped: int = 0,
    failed: int = 0,
    notes: int = 0,
    activity_photos: int = 0,
    material_photos: int = 0,
    invoices: int = 0,
    files_detail: Iterable[str] = (),
) -> Card:
    """多图防抖聚合进度卡：主操作全宽 + 2 个次操作并排。"""
    parts: list[str] = []
    if activity_photos or material_photos or invoices:
        if activity_photos:
            parts.append(f"活动照 **{activity_photos}**")
        if material_photos:
            parts.append(f"物资照 **{material_photos}**")
        if invoices:
            parts.append(f"发票 **{invoices}**")
        other_saved = max(0, saved - activity_photos - material_photos - invoices)
        if other_saved:
            parts.append(f"其他 **{other_saved}**")
    elif saved:
        parts.append(f"已收录 **{saved}** 项")
    if skipped:
        parts.append(f"跳过 {skipped}")
    if notes:
        parts.append(f"速记 **{notes}**")
    if failed:
        parts.append(f"失败 {failed}")

    body: list[Card] = [
        _ctx(project, activity),
        _md(" · ".join(parts) or "已处理完成"),
    ]
    detail_lines = [line for line in files_detail if line]
    if detail_lines:
        body.append(
            _collapsible(
                f"明细（{len(detail_lines)} 项）",
                [_md("\n".join(f"• {line}" for line in detail_lines[:20]))],
                expanded=False,
            )
        )
    body += _action_stack(
        primary=_button("生成简报", value={"act": "generate_brief", "name": ""}, kind="primary"),
        secondary=[
            _button("查缺件", value={"act": "check_missing", "name": ""}),
            _button("换活动", value={"act": "menu", "name": ""}),
        ],
    )
    return card(
        title="素材已收录",
        body=body,
        template=GREEN if not failed else ORANGE,
        tags=[("已收录", GREEN if not failed else ORANGE)],
    )


def field_note_card(
    *,
    project: str,
    activity: str,
    text: str,
    source: str = "feishu_text",
) -> Card:
    """现场速记入库回执卡。"""
    src_label = "语音转写" if source == "feishu_voice" else "文字速记"
    body: list[Card] = [
        _ctx(project, activity),
        _md(text),
        _note([f"来源：{src_label} · 出简报时优先引用"]),
    ]
    body += _button_rows(
        [
            ("生成简报", {"act": "generate_brief", "name": ""}, True),
            ("换活动", {"act": "menu", "name": ""}, False),
        ],
        per_row=2,
    )
    return card(
        title="已记速记",
        body=body,
        template=GREEN,
        tags=[(src_label, GREEN)],
    )


# ---------------------------------------------------------------------------
# 简报 / 核对 / 审阅卡片
# ---------------------------------------------------------------------------


def brief_card(
    *,
    project: str,
    activity: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    pending_task_id: str | None = None,
    public_url: str = "https://shegong.me",
    login_token: str = "",
) -> Card:
    """带图简报生成状态/结果卡。"""
    act_url = _act_url(public_url, project, activity, login_token=login_token)

    if pending_task_id:
        body: list[Card] = [
            _ctx(project, activity),
            _md("正在结合照片与现场速记生成，约 30–60 秒后推送。"),
            _note([f"任务号：`{pending_task_id}`"]),
        ]
        return card(title="正在生成简报草稿…", body=body, template=BLUE)

    if error:
        body = [
            _ctx(project, activity),
            _md(error),
            _url_button("去查看", act_url, kind="primary"),
        ]
        return card(title="简报生成失败", body=body, template=RED)

    res = result or {}
    sc = res.get("self_check") if isinstance(res.get("self_check"), dict) else {}
    score = sc.get("score")
    imgs = res.get("images", 0)
    path = str(res.get("path") or "")
    preview = str(res.get("preview") or "").strip()[:320]

    tags: list[tuple[str, str]] = []
    if score is not None:
        tags.append((f"自检 {score}", BLUE if score >= 80 else ORANGE))
    else:
        tags.append((f"配图 {imgs}", GREEN))

    summary_bits = [f"配图 **{imgs}** 张"]
    if score is not None:
        summary_bits.append(f"自检 **{score}** 分")
    body = [
        _ctx(project, activity),
        _md(" · ".join(summary_bits)),
    ]
    if path:
        body.append(_note([f"`{path}`"]))
    if preview:
        body.append(_collapsible("草稿节选", [_md(preview + "…")], expanded=False))
    body.append(_row([
        _url_button("去审阅", act_url, kind="primary"),
        _button("提交审阅", value={"act": "submit_review", "name": ""}, kind="default"),
    ]))
    return card(
        title="简报已生成",
        body=body,
        template=GREEN,
        tags=tags,
    )


def missing_card(
    *,
    project: str,
    activity: str,
    check_result: dict[str, Any],
) -> Card:
    """材料缺件核对卡。"""
    items = check_result.get("items") or []
    applicable = [i for i in items if i.get("status") in ("ok", "partial", "missing")]
    na_cnt = max(0, len(items) - len(applicable))
    ok_cnt = sum(1 for i in applicable if i.get("status") == "ok")
    total_cnt = (
        len(applicable)
        if applicable
        else int((check_result.get("summary") or {}).get("total") or 0)
    )
    missing_items = [i for i in applicable if i.get("status") in ("missing", "partial")]

    if not missing_items:
        headline = f"已齐 **{ok_cnt}/{total_cnt}** 项，可直接提交审阅。"
        template = GREEN
        tags = [("已齐备", GREEN)]
    else:
        top_names = "、".join(
            str(i.get("name") or i.get("id") or "") for i in missing_items[:4]
        )
        suffix = f" 等 {len(missing_items)} 项" if len(missing_items) > 4 else ""
        headline = f"已齐 **{ok_cnt}/{total_cnt}** 项\n缺：{top_names}{suffix}"
        template = ORANGE
        tags = [(f"缺 {len(missing_items)} 项", ORANGE)]

    body: list[Card] = [_ctx(project, activity), _md(headline)]
    if na_cnt:
        body.append(_note([f"另有 {na_cnt} 项不适用"]))
    if applicable:
        detail_lines = []
        for it in applicable:
            st = it.get("status")
            icon = "✅" if st == "ok" else ("⚠️" if st == "partial" else "❌")
            nm = it.get("name") or it.get("id") or ""
            hint = it.get("detail") or it.get("hint") or ""
            detail_lines.append(f"{icon} {nm}" + (f"（{hint}）" if hint else ""))
        body.append(
            _collapsible(
                f"全部明细（{len(applicable)} 项）",
                [_md("\n".join(detail_lines[:25]))],
                expanded=False,
            )
        )

    body += _button_rows(
        [
            ("生成简报", {"act": "generate_brief", "name": ""}, bool(missing_items)),
            ("提交审阅", {"act": "submit_review", "name": ""}, not missing_items),
        ],
        per_row=2,
    )
    return card(
        title="缺件核对",
        body=body,
        template=template,
        tags=tags,
    )


def workflow_card(
    *,
    project: str,
    activity: str,
    workflow: dict[str, Any],
    precheck: dict[str, Any] | None = None,
    public_url: str = "https://shegong.me",
    login_token: str = "",
) -> Card:
    """提交督导审阅结果 + AI 预审卡。"""
    act_url = _act_url(public_url, project, activity, login_token=login_token)
    status = str(workflow.get("status") or "submitted")
    pre = precheck or workflow.get("precheck") or {}
    verdict = str(pre.get("verdict") or "")
    issues = pre.get("issues") or []
    ready_flag = verdict != "needs_fix" and not issues

    lines = [f"状态：**{status}**"]
    if pre:
        lines.append("AI 预审：" + ("通过" if ready_flag else "有待补项"))
    body: list[Card] = [_ctx(project, activity), _md("\n".join(lines))]
    if issues:
        body.append(
            _collapsible(
                f"待补项（{len(issues)} 条）",
                [_md("\n".join(f"• {item}" for item in issues[:15]))],
                expanded=True,
            )
        )
    body.append(_url_button("查看进度", act_url, kind="primary"))
    return card(
        title="已提交审阅" if ready_flag else "待补齐送审",
        body=body,
        template=GREEN if ready_flag else ORANGE,
        tags=[("待审阅", GREEN)] if ready_flag else [("待补齐", ORANGE)],
    )


def voice_plan_card(
    *,
    title: str = "语音处理结果",
    project: str | None = None,
    activity: str | None = None,
    transcript: str = "",
    lines: Iterable[str] = (),
    confirm_submit_review: bool = False,
    show_menu_button: bool = False,
    template: str = GREEN,
) -> Card:
    """语音多意图分析与执行摘要卡。"""
    body: list[Card] = []
    if project or activity:
        body.append(_ctx(project, activity))
    bullet_lines = [line for line in lines if line]
    if bullet_lines:
        body.append(_md("\n".join(bullet_lines)))
    if transcript:
        snippet = transcript.strip()
        if len(snippet) > 800:
            snippet = snippet[:800] + "…"
        body.append(_collapsible("转写原文", [_md(snippet)], expanded=False))

    buttons: list[tuple[str, dict[str, Any], bool]] = []
    if confirm_submit_review:
        buttons.append(("确认送审", {"act": "submit_review", "name": ""}, True))
    if show_menu_button:
        buttons.append(("换活动", {"act": "menu", "name": ""}, False))
    if buttons:
        body += _button_rows(buttons, per_row=2)

    return card(
        title=title,
        body=body,
        template=template,
        tags=[("待确认", ORANGE)] if confirm_submit_review else [("语音", template)],
    )
