"""飞书卡片 2.0 构造器（移动端优先设计系统）。

纯函数，不做 IO，不 import 任何平台 SDK。产出飞书卡片 JSON **2.0**
（``schema: "2.0"``），由适配器发给用户。

手机端设计准则（按 ~375px 屏宽、卡片内宽 ~280px 设计）：
  1. **单行标题**：标题 ≤ 6–8 个字，状态徽章最多 1 个短词，避免换行挤压。
  2. **纵向优先**：绝不用多列 `column_set` 排键值对（手机端会挤成竖条）；
     统一用纵向 markdown 行（`_kv`）。
  3. **拇指友好按钮**：
     - 项目名等长文字按钮一律**单列全宽**（`per_row=1`），永不截断；
     - 并排按钮最多 **2 列**，文字严格 **2–4 个字**；
     - 3 个操作时采用「主操作全宽置顶 + 2 个次操作并排」，视觉重心清晰。
  4. **一屏可读**：主视图只留结论与动作，明细/原文/低频操作一律折叠进
     `collapsible_panel`（默认收起）。
  5. **无死胡同**：提示「请先选活动」的问题卡直接附带「选活动」按钮。
"""

from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import quote

Card = dict[str, Any]

# 语义化配色（飞书模板色）
GREEN = "green"    # 成功 / 就绪
GREY = "grey"      # 跳过 / 无变化
RED = "red"        # 失败
BLUE = "blue"      # 引导 / 进行中
ORANGE = "orange"  # 待处理 / 待确认


# ---------------------------------------------------------------------------
# 基础组件（设计原语）
# ---------------------------------------------------------------------------


def _md(content: str) -> Card:
    return {"tag": "markdown", "content": content}


def _hr() -> Card:
    return {"tag": "hr"}


def _note(lines: Iterable[str]) -> Card:
    """脚注：2.0 没有 ``note``/``plain_text``，用灰色 markdown 代替。"""
    text = "\n".join(f"<font color='grey'>{line}</font>" for line in lines if line)
    return _md(text)


def _ctx(project: str | None, activity: str | None = None) -> Card:
    """卡片顶部的轻量归属行（灰色单行，不抢正文焦点）。"""
    parts = [p for p in (project, activity) if p]
    label = " · ".join(parts) if parts else "未选定活动"
    return _md(f"<font color='grey'>{label}</font>")


def _kv(pairs: Iterable[tuple[str, str]]) -> Card:
    """纵向键值对：任何屏宽下都清晰可读，绝不横排挤压。"""
    lines = [
        f"<font color='grey'>{k}</font>　{v}"
        for k, v in pairs
        if v not in (None, "")
    ]
    return _md("\n".join(lines))


def _fields(pairs: Iterable[tuple[str, str]]) -> Card:
    """兼容旧名，统一走纵向 ``_kv``。"""
    return _kv(pairs)


def _text_tag(text: str, color: str = BLUE) -> Card:
    return {
        "tag": "text_tag",
        "text": {"tag": "plain_text", "content": text},
        "color": color,
    }


def _collapsible(
    title: str,
    elements: list[Card],
    *,
    expanded: bool = False,
) -> Card:
    """折叠面板：收纳明细/原文/低频按钮，保证主视图一屏清爽。"""
    return {
        "tag": "collapsible_panel",
        "expanded": bool(expanded),
        "background_color": "grey",
        "header": {
            "title": {"tag": "markdown", "content": title},
            "icon": {"tag": "standard_icon", "token": "down-bold_outlined"},
        },
        "elements": elements,
    }


def feishu_in_app_url(url: str) -> str:
    """包一层飞书 AppLink，使卡片链接在飞书内置浏览器打开而非跳出到系统浏览器。"""
    return (
        "https://applink.feishu.cn/client/web_url/open"
        f"?mode=appCenter&url={quote(url, safe='')}"
    )


def _button(
    text: str,
    *,
    value: dict[str, Any],
    kind: str = "default",
) -> Card:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": kind,
        "behaviors": [{"type": "callback", "value": value}],
    }


def _url_button(text: str, url: str, *, kind: str = "primary") -> Card:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": kind,
        "behaviors": [{"type": "open_url", "default_url": url}],
    }


def _row(btns: list[Card]) -> Card:
    """单行按钮容器：1 个直接全宽，2 个等分并排。"""
    if len(btns) == 1:
        return btns[0]
    return {
        "tag": "column_set",
        "flex_mode": "bisect",
        "columns": [
            {"tag": "column", "width": "weighted", "weight": 1, "elements": [b]}
            for b in btns
        ],
    }


def _button_rows(
    items: Iterable[tuple[str, dict[str, Any], bool]],
    per_row: int = 2,
) -> list[Card]:
    """把按钮排成移动端友好的行（上限 2 列；1 个时直接全宽）。"""
    cols = max(1, min(2, int(per_row)))
    built = [
        _button(label, value=value, kind="primary" if active else "default")
        for label, value, active in items
    ]
    rows: list[Card] = []
    for i in range(0, len(built), cols):
        rows.append(_row(built[i : i + cols]))
    return rows


def _action_stack(
    primary: Card | None = None,
    secondary: list[Card] | None = None,
) -> list[Card]:
    """移动端标准动作区：主操作全宽置顶 + 最多 2 个次操作等分在下方。"""
    out: list[Card] = []
    if primary is not None:
        out.append(primary)
    sec = list(secondary or [])
    for i in range(0, len(sec), 2):
        out.append(_row(sec[i : i + 2]))
    return out


def _act_url(public_url: str, project: str, activity: str) -> str:
    return (
        f"{public_url.rstrip('/')}/app/#/project/{quote(project, safe='')}"
        f"/activity/{quote(activity, safe='')}"
    )


def card(
    *,
    title: str,
    body: list[Card],
    template: str = BLUE,
    subtitle: str | None = None,
    footer: Iterable[str] = (),
    tags: Iterable[tuple[str, str]] = (),
) -> Card:
    """统一卡片壳（``schema: "2.0"``，``width_mode: "fill"``）。"""
    header: Card = {
        "title": {"tag": "plain_text", "content": title},
        "template": template,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    tag_list = [_text_tag(t, c) for t, c in list(tags)[:2] if t]
    if tag_list:
        header["text_tag_list"] = tag_list

    elements = list(body)
    footer_lines = [line for line in footer if line]
    if footer_lines:
        elements += [_hr(), _note(footer_lines)]

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": header,
        "body": {"elements": elements},
    }


# ---------------------------------------------------------------------------
# 引导与状态卡片
# ---------------------------------------------------------------------------


def quick_help_card(
    *,
    project: str | None = None,
    activity: str | None = None,
) -> Card:
    """未命中意图时的极简上手卡（一屏看懂，两个短按钮绝不截断）。"""
    body: list[Card] = []
    if project and activity:
        body.append(_ctx(project, activity))
    body.append(
        _md(
            "· **发素材**：照片、语音、文档直接发\n"
            "· **查进度**：直接问「还缺什么」\n"
            "· **查人员**：发「查人 张三」"
        )
    )
    body += _button_rows(
        [
            ("选活动", {"act": "menu", "name": ""}, True),
            ("查缺件", {"act": "check_missing", "name": ""}, False),
        ],
        per_row=2,
    )
    return card(
        title="社工助理",
        body=body,
        template=BLUE,
        tags=[("3 秒上手", BLUE)],
    )


def usage_card(text: str) -> Card:
    """上手说明卡。"""
    return card(
        title="怎么用",
        body=[
            _md(text),
            _button("选活动", value={"act": "menu", "name": ""}, kind="primary"),
        ],
        template=GREEN,
    )


def help_card() -> Card:
    """指令速查卡（短句分组，手机端易扫读）。"""
    body: list[Card] = [
        _md(
            "**活动**　`选择` · `状态` · `速记 内容` · `简报`\n"
            "**人员**　`查人 词` · `回访 人 内容` · `新增人员 信息`"
        ),
        _note(["直接发照片/语音/文档会自动归档"]),
        _button("选活动", value={"act": "menu", "name": ""}, kind="primary"),
    ]
    return card(title="指令速查", body=body, template=BLUE)


def status_card(
    *,
    project: str | None,
    activity: str | None,
    pending: str | None = None,
    footer: Iterable[str] = (),
) -> Card:
    """当前归属状态卡。"""
    ready = bool(project and activity)
    body: list[Card] = [
        _kv([("项目", project or "未选择"), ("活动", activity or "未选择")]),
    ]
    if ready:
        body.append(_md("<font color='grey'>直接发照片、语音或文档即可入库</font>"))
    else:
        body.append(_md("**还没选全**，先点下方按钮选活动。"))
    if pending:
        body.append(_md(pending))

    if ready:
        body += _action_stack(
            primary=_button("生成简报", value={"act": "generate_brief", "name": ""}, kind="primary"),
            secondary=[
                _button("查缺件", value={"act": "check_missing", "name": ""}),
                _button("换活动", value={"act": "menu", "name": ""}),
            ],
        )
    else:
        body.append(_button("选活动", value={"act": "menu", "name": ""}, kind="primary"))

    return card(
        title="当前归属",
        body=body,
        template=GREEN if ready else ORANGE,
        tags=[("采集中", GREEN)] if ready else [("待选活动", ORANGE)],
        footer=footer,
    )


def selection_card(
    *,
    projects: Iterable[str] = (),
    activities: Iterable[str] = (),
    project: str | None = None,
    activity: str | None = None,
    hint: str | None = None,
    show_public_kb: bool = False,
) -> Card:
    """选项目与活动卡。

    项目名称通常 8–12 字，**单列全宽**避免手机端截断；活动走原生下拉。
    """
    project_list = [p for p in projects if p]
    activity_list = [a for a in activities if a]
    ready = bool(project and activity)

    elements: list[Card] = []
    if hint:
        elements.append(_md(hint))
    if project or activity:
        elements.append(_ctx(project, activity))

    elements.append(_md("**① 选项目**"))
    if project_list:
        buttons = [
            (name, {"act": "project", "name": name}, name == project)
            for name in project_list
        ]
        # 项目名较长：单列全宽，手机端绝不截断
        elements += _button_rows(buttons, per_row=1)
    else:
        elements.append(_note(["没有可用项目"]))

    elements.append(_md("**② 选活动**"))
    if not project:
        elements.append(_note(["先在上方点选项目"]))
    elif activity_list:
        elements.append(
            {
                "tag": "select_static",
                "placeholder": {"tag": "plain_text", "content": activity or "点此选择活动"},
                "options": [
                    {"text": {"tag": "plain_text", "content": name}, "value": name}
                    for name in activity_list
                ],
                "behaviors": [{"type": "callback", "value": {"act": "activity"}}],
            }
        )
    else:
        elements.append(_note(["该项目下暂无活动目录"]))

    if ready:
        elements.append(_hr())
        elements += _action_stack(
            primary=_button("生成简报", value={"act": "generate_brief", "name": ""}, kind="primary"),
            secondary=[
                _button("查缺件", value={"act": "check_missing", "name": ""}),
                _button("提交审阅", value={"act": "submit_review", "name": ""}),
            ],
        )

    if show_public_kb:
        elements.append(
            _button("存知识库", value={"act": "ingest_public_kb", "name": ""}, kind="default")
        )

    elements.append(
        _collapsible(
            "更多操作",
            [
                _row([
                    _button("刷新清单", value={"act": "refresh", "name": ""}),
                    _url_button(
                        "绑定账号",
                        "https://shegong.me/app/#/settings/credentials",
                        kind="default",
                    ),
                ]),
            ],
            expanded=False,
        )
    )

    return card(
        title="选项目与活动",
        body=elements,
        template=GREEN if ready else BLUE,
        tags=[("采集中", GREEN)] if ready else [("待选活动", ORANGE)],
    )


# ---------------------------------------------------------------------------
# 采集与入库回执卡片
# ---------------------------------------------------------------------------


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
) -> Card:
    """带图简报生成状态/结果卡。"""
    act_url = _act_url(public_url, project, activity)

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
) -> Card:
    """提交督导审阅结果 + AI 预审卡。"""
    act_url = _act_url(public_url, project, activity)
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


# ---------------------------------------------------------------------------
# 问答 / 语音 / 绑定 / 问题与错误卡片
# ---------------------------------------------------------------------------


def answer_card(
    *,
    title: str,
    text: str,
    footer: Iterable[str] = ("可直接追问进度、缺项或活动详情",),
    template: str = BLUE,
) -> Card:
    """问答卡片。"""
    return card(
        title=title,
        body=[
            _md(text.strip() or "（空回答）"),
            _button("换活动", value={"act": "menu", "name": ""}, kind="default"),
        ],
        template=template,
        footer=footer,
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


def bind_prompt_card(
    *,
    public_url: str = "https://shegong.me",
    bind_token: str = "",
) -> Card:
    """未绑定飞书账号引导卡。"""
    base = f"{public_url.rstrip('/')}/app/"
    if bind_token:
        url = f"{base}?feishu_bind={quote(bind_token, safe='')}#/settings/credentials"
    else:
        url = f"{base}#/settings/credentials"
    return card(
        title="请先绑定账号",
        body=[
            _md("绑定后按个人权限操作。"),
            _url_button("去绑定", url, kind="primary"),
        ],
        template=ORANGE,
        tags=[("待绑定", ORANGE)],
        footer=["登录后自动完成绑定"],
    )


def problem_card(
    *,
    title: str,
    message: str,
    hint: str | None = None,
    show_menu: bool = False,
) -> Card:
    """需要用户动作的提示卡；``show_menu=True`` 时直接附「选活动」按钮，不留死胡同。"""
    body: list[Card] = [_md(message)]
    if hint:
        body.append(_note([hint]))
    if show_menu:
        body.append(_button("选活动", value={"act": "menu", "name": ""}, kind="primary"))
    return card(title=title, body=body, template=ORANGE)


def error_card(*, title: str = "处理失败", message: str) -> Card:
    return card(
        title=title,
        body=[
            _md(f"```\n{message}\n```"),
            _note(["把这条发给维护者排查"]),
        ],
        template=RED,
    )
