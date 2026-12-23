"""飞书卡片构造器。

纯函数，不做 IO，不 import 任何平台 SDK。产出的是飞书卡片 JSON **2.0**
（``schema: "2.0"``），由适配器塞进 ``--content @file`` 发出去。

设计约束（实测得来）：
  - 2.0 不支持旧版 ``action`` 容器，按钮要直接放 ``body.elements``
  - 每个卡片都配一份 ``text`` 兜底，适配器发卡片失败时退化成文本
"""

from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import quote

Card = dict[str, Any]

# 语义化配色，飞书模板色
GREEN = "green"  # 成功
GREY = "grey"  # 跳过 / 无变化
RED = "red"  # 失败
BLUE = "blue"  # 信息
ORANGE = "orange"  # 待补全


def _md(content: str) -> Card:
    return {"tag": "markdown", "content": content}


def _hr() -> Card:
    return {"tag": "hr"}


def _note(lines: Iterable[str]) -> Card:
    """脚注：2.0 没有 ``note``/``plain_text``，用灰色 markdown 代替。"""
    text = "\n".join(f"<font color='grey'>{line}</font>" for line in lines if line)
    return _md(text)


def _fields(pairs: Iterable[tuple[str, str]]) -> Card:
    rows = [
        {"tag": "column", "width": "weighted", "weight": 1, "elements": [_md(f"**{k}**")]}
        for k, _ in pairs
    ]
    vals = [
        {"tag": "column", "width": "weighted", "weight": 3, "elements": [_md(str(v))]}
        for _, v in pairs
    ]
    return {"tag": "column_set", "flex_mode": "none", "columns": rows + vals}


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
    """飞书卡片 2.0 折叠面板（隐藏技术细节/次要操作，保持主视图清爽）。"""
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
    return f"https://applink.feishu.cn/client/web_url/open?mode=appCenter&url={quote(url, safe='')}"


def _url_button(text: str, url: str, *, kind: str = "primary") -> Card:
    """飞书卡片 2.0 原生跳转按钮（open_url）。"""
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": kind,
        "behaviors": [{"type": "open_url", "default_url": url}],
    }


def card(
    *,
    title: str,
    body: list[Card],
    template: str = BLUE,
    subtitle: str | None = None,
    footer: Iterable[str] = (),
    tags: Iterable[tuple[str, str]] = (),
) -> Card:
    """拼一张卡片。``body`` 是 ``elements`` 列表；``tags`` 最多 3 个状态徽章。"""
    header: Card = {
        "title": {"tag": "plain_text", "content": title},
        "template": template,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    tag_list = [_text_tag(t, c) for t, c in list(tags)[:3] if t]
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


def status_card(
    *,
    project: str | None,
    activity: str | None,
    pending: str | None = None,
    footer: Iterable[str] = (),
) -> Card:
    """当前归属。缺项目/活动时用橙色提醒还没选全。"""
    ready = bool(project and activity)
    template = GREEN if ready else ORANGE

    body: list[Card] = [
        _fields(
            [
                ("项目", project or "未选择"),
                ("活动", activity or "未选择"),
            ]
        )
    ]
    if ready:
        body.append(_md("发图片会自动 OCR 改名后入库；发文档按扩展名归档。"))
    else:
        body.append(
            _md("**归属还没选全**，现在发图片或文档不会入库。")
        )
        body.append(_md("点下面的按钮选，或直接发 `项目 <名称>`、`活动 <名称>`。"))

    if pending:
        body.append(_md(pending))

    elements = list(body)
    btns: list[tuple[str, dict[str, Any], bool]] = [("选择项目 / 活动", {"act": "menu", "name": ""}, False)]
    if ready:
        btns.append(("✨ 生成简报草稿", {"act": "generate_brief", "name": ""}, True))
    elements += _button_rows(btns)
    return card(
        title="社工工作台 · 当前归属",
        subtitle="单聊上传 → OCR 改名 → 入库",
        body=elements,
        template=template,
        footer=footer,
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
    """一次入库的结果。

    ``skipped`` 用于去重命中：不算失败，但也没写新文件。
    """
    if ok:
        template, title, verdict = GREEN, "已入库", "✅ 已入库"
    elif skipped:
        template, title, verdict = GREY, "已跳过", "⏭ 已存在，跳过"
    else:
        template, title, verdict = RED, "入库失败", "❌ 入库失败"

    pairs: list[tuple[str, str]] = [("类型", "图片" if media_kind == "image" else "文档")]
    if file_name:
        pairs.append(("原文件", file_name))
    if renamed:
        pairs.append(("入库名", renamed))
    pairs.append(("项目", project))
    if activity:
        pairs.append(("活动", activity))
    if path:
        pairs.append(("路径", f"`{path}`"))
    if batch:
        pairs.append(("批次", batch))

    body: list[Card] = [_md(f"**{verdict}**"), _hr(), _fields(pairs)]
    if detail:
        body.append(_md(detail))
    # 入库卡上留一个入口：写完这批想换项目/活动时不用再记指令
    if ok:
        body += _button_rows([("切换项目 / 活动", {"act": "menu", "name": ""}, False)])

    return card(title=title, subtitle=renamed or file_name, body=body, template=template)


def problem_card(*, title: str, message: str, hint: str | None = None) -> Card:
    """需要用户动作的问题：没选归属、文件类型不支持等。"""
    body: list[Card] = [_md(message)]
    if hint:
        body.append(_md(hint))
    return card(title=title, body=body, template=ORANGE)


def error_card(*, title: str = "处理失败", message: str) -> Card:
    body = [_md(f"```\n{message}\n```"), _md("把这条发给维护者，日志里有完整堆栈。")]
    return card(title=title, body=body, template=RED)


def answer_card(
    *,
    title: str,
    text: str,
    footer: Iterable[str] = ("继续问我：统计口径、缺项、某个活动做了什么",),
    template: str = BLUE,
) -> Card:
    """问答卡片：正文 markdown + 「切换项目/活动」入口。"""
    elements: list[Card] = [_md(text.strip() or "（空回答）")]
    rows = _button_rows(
        [("切换项目 / 活动", {"act": "menu", "name": ""}, False)], per_row=1
    )
    elements += rows
    return card(title=title, body=elements, template=template, footer=footer)


def usage_card(text: str) -> Card:
    """上手说明卡：正文 + 「开始选择」入口。"""
    rows = _button_rows([("开始选择项目 / 活动", {"act": "menu", "name": ""}, True)],
                        per_row=1)
    return card(
        title="怎么用",
        subtitle="三步：选归属 → 传材 → 查进度",
        body=[_md(text), *rows],
        template=GREEN,
    )


def help_card() -> Card:
    body = [
        _md(
            "**项目** `<名称>`　切换当前项目\n"
            "**活动** `<名称>`　切换当前活动\n"
            "**状态**　查看当前归属\n"
            "**通讯录 / 查人** `<关键词>`　查人（姓名/楼栋/尾号/标签）\n"
            "**回访** `<姓名/#编号>` `<内容>`　记互动\n"
            "**新增人员** `<姓名> [楼栋] [标签] [电话]`　速录并确认入库\n"
            "**帮助**　显示本说明"
        ),
        _hr(),
        _md("**图片**　OCR 识别 → 改名「日期_识别文字」→ 入活动相册\n"
            "**文档**　按扩展名归档到活动目录或项目根"),
    ]
    return card(title="社工工作台 · 用法", body=body, template=BLUE)


# ---------------------------------------------------------------------------
# 选择项目 / 活动
# ---------------------------------------------------------------------------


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


def _button_rows(
    items: Iterable[tuple[str, dict[str, Any], bool]], per_row: int = 2
) -> list[Card]:
    """把按钮排成若干行（每行 ``per_row`` 个），2.0 用 column_set 布局。"""
    rows: list[list[Card]] = []
    current: list[Card] = []
    for label, value, active in items:
        current.append(
            _button(label, value=value, kind="primary" if active else "default")
        )
        if len(current) == per_row:
            rows.append(current)
            current = []
    if current:
        rows.append(current)

    return [
        {
            "tag": "column_set",
            "flex_mode": "bisect",
            "columns": [
                {"tag": "column", "width": "weighted", "weight": 1, "elements": [btn]}
                for btn in row
            ],
        }
        for row in rows
    ]


def selection_card(
    *,
    projects: Iterable[str] = (),
    activities: Iterable[str] = (),
    project: str | None = None,
    activity: str | None = None,
    hint: str | None = None,
    show_public_kb: bool = False,
) -> Card:
    """选项目 + 选活动：项目点按钮，活动点下拉。

    项目最多 4 个，按钮最直观；活动动辄十几个，给下拉。
    """
    project_list = [p for p in projects if p]
    activity_list = [a for a in activities if a]

    elements: list[Card] = [
        _md(
            f"**当前项目**：{project or '未选择'}\n"
            f"**当前活动**：{activity or '未选择'}"
        ),
        _hr(),
        _md("**选择项目**"),
    ]

    if project_list:
        buttons = [
            (name, {"act": "project", "name": name}, name == project)
            for name in project_list
        ]
        elements += _button_rows(buttons)
    else:
        elements.append(_md("<font color='grey'>没有可用项目</font>"))

    elements.append(_hr())
    elements.append(_md("**选择活动**"))

    if not project:
        elements.append(_md("<font color='grey'>先选项目，再选活动</font>"))
    elif activity_list:
        elements.append(
            {
                "tag": "select_static",
                "placeholder": {"tag": "plain_text", "content": activity or "选择活动"},
                "options": [
                    {
                        "text": {"tag": "plain_text", "content": name},
                        "value": name,
                    }
                    for name in activity_list
                ],
                "behaviors": [{"type": "callback", "value": {"act": "activity"}}],
            }
        )
    else:
        elements.append(_md("<font color='grey'>该项目下没有活动目录</font>"))

    elements.append(_hr())
    if project and activity:
        elements += _button_rows(
            [
                ("✨ 生成简报", {"act": "generate_brief", "name": ""}, True),
                ("📋 查缺件", {"act": "check_missing", "name": ""}, False),
                ("📤 提交审阅", {"act": "submit_review", "name": ""}, False),
            ],
            per_row=3,
        )
    if show_public_kb:
        elements += _button_rows(
            [("📥 存入公共知识库", {"act": "ingest_public_kb", "name": ""}, False)],
            per_row=1,
        )
    elements.append(
        _collapsible(
            "更多操作（刷新清单 / 绑定账号）",
            [
                *_button_rows([("刷新项目与活动清单", {"act": "refresh", "name": ""}, False)], per_row=1),
                _url_button("绑定社工工作台账号", "https://shegong.me/app/#/settings/credentials", kind="default"),
            ],
            expanded=False,
        )
    )

    if hint:
        elements.append(_note([hint]))

    ready = bool(project and activity)
    return card(
        title="选择项目和活动",
        body=elements,
        subtitle="选定后直接发图、发语音或打字记录即可",
        template=GREEN if ready else BLUE,
        tags=[("采集中", GREEN)] if ready else [("待选活动", ORANGE)],
        footer=["换项目后请重新选活动；活动较多时可直接发「活动 名称」快速切换"],
    )


def field_note_card(
    *,
    project: str,
    activity: str,
    text: str,
    source: str = "feishu_text",
) -> Card:
    """现场速记入库回执卡片（支持语音转文字与文字速记）。"""
    src_label = "飞书语音转文字" if source == "feishu_voice" else "飞书现场文字"
    body: list[Card] = [
        _fields([("来源", src_label), ("项目", project), ("活动", activity)]),
        _hr(),
        _md(f"**已记录内容**：\n{text}"),
    ]
    body += _button_rows(
        [
            ("✨ 生成简报草稿", {"act": "generate_brief", "name": ""}, True),
            ("切换项目 / 活动", {"act": "menu", "name": ""}, False),
        ],
        per_row=2,
    )
    return card(
        title="已记入一线现场速记",
        subtitle="写简报时会优先把这条写进去",
        body=body,
        template=GREEN,
    )


def brief_card(
    *,
    project: str,
    activity: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    pending_task_id: str | None = None,
    public_url: str = "https://shegong.me",
) -> Card:
    """带图简报生成状态/结果卡片。"""
    from urllib.parse import quote

    act_url = (
        f"{public_url.rstrip('/')}/app/#/project/{quote(project, safe='')}"
        f"/activity/{quote(activity, safe='')}"
    )
    if pending_task_id:
        body: list[Card] = [
            _fields([("项目", project), ("活动", activity), ("任务号", f"`{pending_task_id}`")]),
            _md("正在结合现场照片与一线现场速记生成带图简报，预计 30–60 秒，完成后将自动推送结果。"),
        ]
        return card(title="正在生成简报草稿…", body=body, template=BLUE)

    if error:
        body = [
            _fields([("项目", project), ("活动", activity)]),
            _md(f"**失败原因**：{error}"),
            _md(f"[打开工作台查看]({act_url})"),
        ]
        return card(title="简报生成失败", body=body, template=RED)

    res = result or {}
    sc = res.get("self_check") if isinstance(res.get("self_check"), dict) else {}
    score = sc.get("score")
    imgs = res.get("images", 0)
    path = str(res.get("path") or "")
    preview = str(res.get("preview") or "").strip()[:320]
    tags: list[tuple[str, str]] = [(f"配图 {imgs} 张", GREEN)]
    if score is not None:
        tags.append((f"自检 {score} 分", BLUE if score >= 80 else ORANGE))

    body = [
        _md(f"**{project}** / **{activity}**\n已生成带图简报草稿" + (f"（`{path}`）" if path else "")),
    ]
    if preview:
        body.append(_collapsible("展开查看草稿节选", [_md(preview + "…")], expanded=False))
    body.append(
        {
            "tag": "column_set",
            "flex_mode": "bisect",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "elements": [_url_button("打开工作台审阅", act_url, kind="primary")],
                },
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "elements": [_button("📤 提交督导审阅", value={"act": "submit_review", "name": ""}, kind="default")],
                },
            ],
        }
    )
    return card(
        title="带图简报草稿已就绪",
        subtitle="已自动引用现场速记与配图",
        body=body,
        template=GREEN,
        tags=tags,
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
    """多图防抖聚合后的极简进度卡（隐藏入库名/路径/批次，明细收入折叠面板）。"""
    parts: list[str] = []
    if activity_photos or material_photos or invoices:
        if activity_photos:
            parts.append(f"活动照 **{activity_photos}** 张")
        if material_photos:
            parts.append(f"物资照 **{material_photos}** 张")
        if invoices:
            parts.append(f"发票 **{invoices}** 张")
        other_saved = max(0, saved - activity_photos - material_photos - invoices)
        if other_saved:
            parts.append(f"其他文件 **{other_saved}** 份")
    elif saved:
        parts.append(f"新收录 **{saved}** 项")
    if skipped:
        parts.append(f"重复跳过 {skipped} 张")
    if notes:
        parts.append(f"现场速记 **{notes}** 条")
    if failed:
        parts.append(f"失败 {failed} 项")
    summary = " · ".join(parts) or "已处理完成"
    body: list[Card] = [
        _md(f"**{project}** / **{activity}**\n{summary}"),
    ]
    detail_lines = [line for line in files_detail if line]
    if detail_lines:
        body.append(
            _collapsible(
                f"查看本次入库明细（{len(detail_lines)} 项）",
                [_md("\n".join(f"• {line}" for line in detail_lines[:20]))],
                expanded=False,
            )
        )
    body += _button_rows(
        [
            ("✨ 生成简报", {"act": "generate_brief", "name": ""}, True),
            ("📋 查缺件", {"act": "check_missing", "name": ""}, False),
            ("切换活动", {"act": "menu", "name": ""}, False),
        ],
        per_row=3,
    )
    return card(
        title="现场素材已收录",
        body=body,
        template=GREEN if not failed else ORANGE,
        tags=[("已收录", GREEN if not failed else ORANGE)],
    )


def missing_card(
    *,
    project: str,
    activity: str,
    check_result: dict[str, Any],
) -> Card:
    """归档材料缺件核对卡片（与跨活动台账统计统一口径：仅统计需提交项，不含不适用项）。"""
    items = check_result.get("items") or []
    applicable = [i for i in items if i.get("status") in ("ok", "partial", "missing")]
    na_cnt = max(0, len(items) - len(applicable))
    ok_cnt = sum(1 for i in applicable if i.get("status") == "ok")
    total_cnt = len(applicable) if applicable else int((check_result.get("summary") or {}).get("total") or 0)
    missing_items = [i for i in applicable if i.get("status") in ("missing", "partial")]
    na_note = f"（另有 {na_cnt} 项本次不适用）" if na_cnt else ""

    if not missing_items:
        headline = f"**{project}** / **{activity}**\n全部 {total_cnt} 项需交材料已齐备{na_note}，可以直接提交督导审阅。"
        template = GREEN
        tags = [("材料齐备", GREEN)]
    else:
        top_names = "、".join(
            str(i.get("name") or i.get("id") or "") for i in missing_items[:5]
        )
        more = f" 等 {len(missing_items)} 项" if len(missing_items) > 5 else f"（共 {len(missing_items)} 项）"
        headline = (
            f"**{project}** / **{activity}**\n"
            f"已齐 **{ok_cnt}/{total_cnt}** 项{na_note}，还缺：**{top_names}**{more}"
        )
        template = ORANGE
        tags = [(f"缺 {len(missing_items)} 项", ORANGE)]

    body: list[Card] = [_md(headline)]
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
                f"展开查看全部 {len(applicable)} 项核对明细",
                [_md("\n".join(detail_lines[:25]))],
                expanded=False,
            )
        )

    body += _button_rows(
        [
            ("✨ 生成简报", {"act": "generate_brief", "name": ""}, bool(missing_items)),
            ("📤 提交督导审阅", {"act": "submit_review", "name": ""}, not missing_items),
        ],
        per_row=2,
    )
    return card(
        title="活动材料缺件核对",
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
    """提交督导审阅结果 + AI 质检预审卡片。"""
    from urllib.parse import quote

    act_url = (
        f"{public_url.rstrip('/')}/app/#/project/{quote(project, safe='')}"
        f"/activity/{quote(activity, safe='')}"
    )
    status = str(workflow.get("status") or "submitted")
    pre = precheck or workflow.get("precheck") or {}
    verdict = str(pre.get("verdict") or "")
    issues = pre.get("issues") or []
    ready_flag = verdict != "needs_fix" and not issues

    lines = [f"**{project}** / **{activity}**\n审阅状态：**{status}**"]
    if pre:
        v_text = "通过，可直接送审" if ready_flag else "发现待补项，建议先补齐"
        lines.append(f"AI 预审结论：{v_text}")
    body: list[Card] = [_md("\n".join(lines))]
    if issues:
        body.append(
            _collapsible(
                f"查看 AI 预审发现的 {len(issues)} 条问题",
                [_md("\n".join(f"• {item}" for item in issues[:15]))],
                expanded=True,
            )
        )
    body.append(_url_button("前往工作台查看审阅进度", act_url, kind="primary"))
    return card(
        title="已提交督导审阅" if ready_flag else "提交前发现待补项",
        body=body,
        template=GREEN if ready_flag else ORANGE,
        tags=[("待督导审阅", GREEN)] if ready_flag else [("建议先补齐", ORANGE)],
    )


def quick_help_card(
    *,
    project: str | None = None,
    activity: str | None = None,
) -> Card:
    """未命中意图时的极简 3 行使用说明卡（面向一线社工，不堆技术指令）。"""
    body: list[Card] = [
        _md(
            "1. **传现场素材**：直接发照片、语音或文档（没选活动会自动暂存，点一下全归档）\n"
            "2. **问进度查缺件**：直接问，如「还缺什么」「惠民还有几场未做」\n"
            "3. **出简报送审**：点下方按钮或说「生成简报」「提交审阅」"
        ),
        *_button_rows(
            [
                ("选择项目 / 活动", {"act": "menu", "name": ""}, True),
                ("📋 查当前活动缺件", {"act": "check_missing", "name": ""}, False),
            ],
            per_row=2,
        ),
    ]
    subtitle = (
        f"当前正在采集：{project} / {activity}"
        if (project and activity)
        else "尚未选定活动，点下方按钮选一下即可"
    )
    return card(
        title="我是社工现场助理，你可以直接这样用",
        subtitle=subtitle,
        body=body,
        template=BLUE,
        tags=[("3 秒上手", BLUE)],
    )


def bind_prompt_card(
    *,
    public_url: str = "https://shegong.me",
    bind_token: str = "",
) -> Card:
    """未绑定飞书账号时的引导卡。"""
    base = f"{public_url.rstrip('/')}/app/"
    if bind_token:
        url = f"{base}?feishu_bind={quote(bind_token, safe='')}#/settings/credentials"
    else:
        url = f"{base}#/settings/credentials"
    body: list[Card] = [
        _md("你的飞书账号尚未绑定社工工作台，绑定后才能按个人项目权限安全操作。"),
        _url_button("前往工作台绑定飞书账号", url, kind="primary"),
    ]
    return card(
        title="请先绑定社工工作台账号",
        body=body,
        template=ORANGE,
        tags=[("待绑定", ORANGE)],
        footer=["登录社工工作台后会自动完成飞书账号绑定"],
    )


def voice_plan_card(
    *,
    title: str = "语音理解与执行结果",
    project: str | None = None,
    activity: str | None = None,
    transcript: str = "",
    lines: Iterable[str] = (),
    confirm_submit_review: bool = False,
    show_menu_button: bool = False,
    template: str = GREEN,
) -> Card:
    """语音多意图分析与执行摘要卡（含高风险动作二次确认按钮）。"""
    body: list[Card] = []
    if project or activity:
        body.append(_md(f"**当前归属**：{project or '未选项目'} / {activity or '未选活动'}"))
    bullet_lines = [line for line in lines if line]
    if bullet_lines:
        body.append(_md("\n".join(bullet_lines)))
    if transcript:
        snippet = transcript.strip()
        if len(snippet) > 800:
            snippet = snippet[:800] + "…"
        body.append(
            _collapsible(
                "查看语音转写原文",
                [_md(snippet)],
                expanded=False,
            )
        )
    buttons: list[tuple[str, dict[str, Any], bool]] = []
    if confirm_submit_review:
        buttons.append(("📤 确认提交督导审阅", {"act": "submit_review", "name": ""}, True))
    if show_menu_button:
        buttons.append(("选择 / 切换活动", {"act": "menu", "name": ""}, False))
    if buttons:
        body += _button_rows(buttons, per_row=2)
    return card(
        title=title,
        body=body,
        template=template,
        tags=[("待确认", ORANGE)] if confirm_submit_review else [("语音处理", template)],
    )
