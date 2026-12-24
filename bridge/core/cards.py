"""飞书卡片 2.0 构造器统一入口（向后兼容门面）。

实际实现已按职责拆至：
  - ``card_ui.py``        移动端优先设计原语与统一卡片壳
  - ``cards_guide.py``    引导、状态、选择、问答、绑定、问题与错误卡片
  - ``cards_workflow.py`` 采集、入库、速记、简报、缺件、审阅与语音卡片
"""

from __future__ import annotations

from .card_ui import (
    BLUE,
    Card,
    GREEN,
    GREY,
    ORANGE,
    RED,
    card,
    feishu_in_app_url,
)
from .cards_guide import (
    answer_card,
    bind_prompt_card,
    error_card,
    help_card,
    problem_card,
    quick_help_card,
    selection_card,
    status_card,
    usage_card,
)
from .cards_people import (
    people_list_card,
    person_card,
    person_confirm_card,
)
from .cards_workflow import (
    batch_photo_card,
    brief_card,
    field_note_card,
    missing_card,
    upload_card,
    voice_plan_card,
    workflow_card,
)

__all__ = [
    "BLUE",
    "Card",
    "GREEN",
    "GREY",
    "ORANGE",
    "RED",
    "answer_card",
    "batch_photo_card",
    "bind_prompt_card",
    "brief_card",
    "card",
    "error_card",
    "feishu_in_app_url",
    "field_note_card",
    "help_card",
    "missing_card",
    "people_list_card",
    "person_card",
    "person_confirm_card",
    "problem_card",
    "quick_help_card",
    "selection_card",
    "status_card",
    "upload_card",
    "usage_card",
    "voice_plan_card",
    "workflow_card",
]
