"""飞书卡片构造器。

纯函数，不做 IO，不 import 任何平台 SDK。产出的是飞书卡片 JSON **2.0**
（``schema: "2.0"``），由适配器塞进 ``--content @file`` 发出去。

设计约束（实测得来）：
  - 2.0 不支持旧版 ``action`` 容器，按钮要直接放 ``body.elements``
  - 每个卡片都配一份 ``text`` 兜底，适配器发卡片失败时退化成文本
"""

from __future__ import annotations

from typing import Any, Iterable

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


def card(
    *,
    title: str,
    body: list[Card],
    template: str = BLUE,
    subtitle: str | None = None,
    footer: Iterable[str] = (),
) -> Card:
    """拼一张卡片。``body`` 是 ``elements`` 列表。"""
    header: Card = {
        "title": {"tag": "plain_text", "content": title},
        "template": template,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}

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
    bottom_btns: list[tuple[str, dict[str, Any], bool]] = [("刷新清单", {"act": "refresh", "name": ""}, False)]
    if project and activity:
        bottom_btns.append(("✨ 生成简报草稿", {"act": "generate_brief", "name": ""}, True))
    elements += _button_rows(bottom_btns, per_row=2 if len(bottom_btns) > 1 else 1)

    if hint:
        elements.append(_note([hint]))

    return card(
        title="选择项目和活动",
        body=elements,
        subtitle="点一下就行",
        template=BLUE,
        footer=["换项目后请重新选活动", "选好后可直接发图片、语音速记或点按钮生成简报"],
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
        subtitle="写简报时将作为最高优先级一手事实引用",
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
    preview = str(res.get("preview") or "").strip()[:260]
    pairs: list[tuple[str, str]] = [
        ("项目", project),
        ("活动", activity),
        ("文件", f"`{path}`" if path else "已落盘"),
        ("配图", f"{imgs} 张" + (f" · 自检 {score} 分" if score is not None else "")),
    ]
    body = [_fields(pairs)]
    if preview:
        body += [_hr(), _md(f"**草稿节选**：\n{preview}…")]
    body.append(_md(f"👉 [点击前往社工工作台在线审阅与下载]({act_url})"))
    return card(
        title="带图简报草稿已就绪",
        subtitle="已自动引用现场速记与配图",
        body=body,
        template=GREEN,
    )


def batch_photo_card(
    *,
    project: str,
    activity: str,
    saved: int,
    skipped: int = 0,
    failed: int = 0,
    notes: int = 0,
) -> Card:
    """多图防抖聚合后的极简进度卡（隐藏入库名/路径/批次等技术词，只讲社工关心的结果）。"""
    parts: list[str] = []
    if saved:
        parts.append(f"新收录照片 **{saved}** 张")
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
    body += _button_rows(
        [
            ("✨ 生成简报草稿", {"act": "generate_brief", "name": ""}, True),
            ("切换活动", {"act": "menu", "name": ""}, False),
        ],
        per_row=2,
    )
    return card(
        title="现场素材已收录",
        body=body,
        template=GREEN if not failed else ORANGE,
    )
