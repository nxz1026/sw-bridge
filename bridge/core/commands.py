"""聊天指令解析与回执渲染。

支持（不区分大小写，冒号可省，半角/全角冒号都行）::

    项目 X / 項目 X / project X / 项目：X
    活动 Y / activity Y
    状态 / status
    选择 / menu
    使用 / usage / 说明 / 怎么用
    帮助 / help / ? / ？
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .sessions import Session

CommandKind = Literal[
    "set_project",
    "set_activity",
    "status",
    "help",
    "menu",
    "usage",
    "note",
    "gen_brief",
    "check_missing",
    "submit_review",
]

_ALIASES: dict[str, CommandKind] = {
    "项目": "set_project",
    "項目": "set_project",
    "project": "set_project",
    "活动": "set_activity",
    "activity": "set_activity",
    "状态": "status",
    "status": "status",
    "选择": "menu",
    "選择": "menu",
    "menu": "menu",
    "使用": "usage",
    "说明": "usage",
    "怎么用": "usage",
    "usage": "usage",
    "帮助": "help",
    "help": "help",
    "?": "help",
    "？": "help",
    "速记": "note",
    "现场": "note",
    "记录": "note",
    "note": "note",
    "简报": "gen_brief",
    "生成简报": "gen_brief",
    "出简报": "gen_brief",
    "brief": "gen_brief",
    "缺什么": "check_missing",
    "缺件": "check_missing",
    "核对": "check_missing",
    "查缺件": "check_missing",
    "check": "check_missing",
    "提交审阅": "submit_review",
    "提交督导审阅": "submit_review",
    "送审": "submit_review",
    "submit": "submit_review",
}

# 关键字后面必须跟冒号或空白，避免把「项目管理」当成指令
_HEAD = re.compile(
    r"^(?P<kw>[^\s:：]+)(?:\s*(?P<colon>[:：])\s*|\s+)(?P<rest>.*)$"
)
_BARE = re.compile(r"^(?P<kw>\S+)$")


@dataclass
class Command:
    kind: CommandKind
    value: str | None = None


def parse(text: str) -> Command | None:
    """解析一条指令；认不出返回 ``None``。"""
    content = (text or "").strip()
    if not content:
        return None

    match = _HEAD.match(content)
    if match:
        kind = _ALIASES.get(match.group("kw").lower())
        if kind is None:
            return None
        rest = match.group("rest").strip()
    else:
        match = _BARE.match(content)
        if match is None:
            return None
        kind = _ALIASES.get(match.group("kw").lower())
        if kind is None:
            return None
        rest = ""

    if kind in ("set_project", "set_activity", "note"):
        return Command(kind, rest) if rest else None
    return Command(kind)


def render_help() -> str:
    return (
        "可用指令：\n"
        "  项目 <名称>   切换当前项目\n"
        "  活动 <名称>   切换当前活动\n"
        "  速记 <内容>   记录活动现场要点（写简报时优先引用）\n"
        "  生成简报      一键异步生成带图活动简报草稿\n"
        "  通讯录 <词>   查人（支持姓名/楼栋/电话尾号/标签，别名：查人/找人/谁是）\n"
        "  回访 <人> <文> 记一条互动记录（同名多人用 #编号）\n"
        "  新增人员 <信息> 速录新人（如：新增人员 王建国 3栋502 独居老人 13812345678，确认后入库）\n"
        "  状态          查看当前项目/活动\n"
        "  选择          弹出卡片选项目/活动\n"
        "  使用          看上手三步\n"
        "  帮助          显示本说明\n"
        "也可以直接发图片（OCR 改名入库）、语音（自动转文字记现场速记）或文档。"
    )


def render_usage() -> str:
    """给一线社工看的最短上手路径（不是技术文档）。"""
    return (
        "怎么用（三步）\n"
        "1. 选中归属：发「选择」，在卡片里点项目按钮，再在下拉里选活动。\n"
        "   也可以直接发「项目 惠民社区保障资金项目」「活动 01-走访调研-第一期」。\n"
        "2. 传材：选好后直接发照片/文档。\n"
        "   · 照片：自动 OCR 识别文字，按识别结果改名（识别不出就按日期编名）\n"
        "   · 文档：按扩展名进对应资料夹\n"
        "3. 查进度：直接问，比如「花都项目哪个活动材料缺得最多」。\n\n"
        "常用指令\n"
        "  选择   点卡片选项目和活动\n"
        "  状态   看当前归属\n"
        "  使用   看这份说明\n"
        "  帮助   看全部指令\n\n"
        "注意：没选项目和活动时发图片不会入库；归属不对要先重选。"
    )


def render_status(session: Session) -> str:
    project = session.project or "未选择"
    activity = session.activity or "未选择"
    return f"项目：{project}\n活动：{activity}"
