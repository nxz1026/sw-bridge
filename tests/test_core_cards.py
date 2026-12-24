"""卡片构造器测试：只验证结构合法，不联网。

要点（都是实测踩出来的）：
  - 卡片 2.0 不支持 ``action`` 容器与 ``note``/``plain_text`` 元素
  - 每张卡片都必须带 ``schema: "2.0"``
"""

from __future__ import annotations

import json

from bridge.core import cards


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _tags(card: dict) -> set[str]:
    return {n["tag"] for n in _walk(card) if isinstance(n.get("tag"), str)}


def _assert_card(card: dict) -> None:
    assert card["schema"] == "2.0"
    elements = card["body"]["elements"]
    assert elements
    # 正文「顶层元素」不能出现 2.0 已移除的标签；
    # button 里的 text、select 的 placeholder/options 用 plain_text 是合法的。
    top_tags = {e["tag"] for e in elements if isinstance(e.get("tag"), str)}
    assert "action" not in _tags(elements), "2.0 不支持 action 容器"
    assert "note" not in _tags(elements), "2.0 不支持 note"
    assert "plain_text" not in top_tags, "2.0 正文顶层不用 plain_text"
    json.dumps(card, ensure_ascii=False)  # 必须可序列化


def test_status_card_without_context() -> None:
    card = cards.status_card(project=None, activity=None, footer=["提示"])

    _assert_card(card)
    body = json.dumps(card, ensure_ascii=False)
    assert "未选择" in body


def test_status_card_with_pending() -> None:
    card = cards.status_card(project="花都", activity=None, pending="还差活动")

    _assert_card(card)
    assert "还差活动" in json.dumps(card, ensure_ascii=False)


def test_upload_card_ok_and_skipped_colors() -> None:
    ok = cards.upload_card(
        ok=True, media_kind="image", file_name=None, renamed="2026-12-06_家访.jpg",
        project="花都", activity="走访", path="11-活动照片资料/001.jpg", batch="b-1",
    )
    skipped = cards.upload_card(
        ok=False, skipped=True, media_kind="image", file_name=None, renamed="x.jpg",
        project="花都", activity="走访",
    )
    failed = cards.upload_card(
        ok=False, media_kind="file", file_name="报告.pdf", renamed=None,
        project="花都", activity=None,
    )

    for card in (ok, skipped, failed):
        _assert_card(card)
    assert ok["header"]["template"] == cards.GREEN
    assert skipped["header"]["template"] == cards.GREY
    assert failed["header"]["template"] == cards.RED


def test_upload_card_multi_detail() -> None:
    card = cards.upload_card(
        ok=True, media_kind="image", file_name="共 3 个", renamed=None,
        project="花都", activity="走访", detail="• a.jpg\n• b.jpg",
    )

    _assert_card(card)
    assert "共 3 个" in json.dumps(card, ensure_ascii=False)


def test_answer_and_usage_cards() -> None:
    answer = cards.answer_card(title="库内问答", text="**结论**：缺 9 项")
    usage = cards.usage_card("怎么用（三步）\n1. 选归属")

    for card in (answer, usage):
        _assert_card(card)
        assert any(n.get("tag") == "button" for n in _walk(card))


def test_problem_error_help_cards() -> None:
    for card in (
        cards.problem_card(title="还不能入库", message="缺活动", hint="发送 `活动 X`"),
        cards.problem_card(title="先选活动", message="缺活动", show_menu=True),
        cards.error_card(message="SwApiError: 409"),
        cards.help_card(),
    ):
        _assert_card(card)


def test_mobile_first_layout_constraints() -> None:
    """守卫手机端体验：禁止 >2 列并排、并排按钮文字 ≤5 字、标题简短。"""
    sample_cards = [
        cards.quick_help_card(),
        cards.quick_help_card(project="惠民社区保障资金项目", activity="01-义诊活动"),
        cards.usage_card("三步上手"),
        cards.help_card(),
        cards.status_card(project=None, activity=None),
        cards.status_card(project="惠民社区保障资金项目", activity="01-义诊活动"),
        cards.selection_card(
            projects=["惠民社区保障资金项目", "花都社区保障资金项目"],
            activities=["01-义诊活动", "02-走访调研"],
            project="惠民社区保障资金项目",
            activity="01-义诊活动",
            show_public_kb=True,
        ),
        cards.upload_card(
            ok=True, media_kind="image", file_name="a.jpg", renamed="2026-12-24_义诊.jpg",
            project="惠民社区保障资金项目", activity="01-义诊活动", path="11-活动照片资料/001.jpg",
        ),
        cards.batch_photo_card(
            project="惠民社区保障资金项目", activity="01-义诊活动",
            saved=3, activity_photos=2, material_photos=1, files_detail=["a.jpg"],
        ),
        cards.field_note_card(project="惠民", activity="01-义诊", text="来了28位老人"),
        cards.brief_card(
            project="惠民", activity="01-义诊",
            result={"images": 4, "self_check": {"score": 90}, "preview": "顺利开展"},
        ),
        cards.missing_card(
            project="惠民", activity="01-义诊",
            check_result={"items": [{"id": "01", "name": "方案", "status": "ok"},
                                    {"id": "03", "name": "签到表", "status": "missing"}]},
        ),
        cards.workflow_card(
            project="惠民", activity="01-义诊",
            workflow={"status": "submitted"},
            precheck={"verdict": "ready", "issues": []},
        ),
        cards.voice_plan_card(
            project="惠民", activity="01-义诊",
            lines=["已记速记"], transcript="原文",
            confirm_submit_review=True, show_menu_button=True,
        ),
        cards.bind_prompt_card(bind_token="tok"),
        cards.problem_card(title="先选活动", message="请先选定项目和活动", show_menu=True),
        cards.error_card(message="boom"),
        cards.answer_card(title="库内问答", text="缺 2 项"),
        cards.selection_card(
            projects=["惠民社区保障资金项目"],
            activities=["01-义诊活动"],
            project="惠民社区保障资金项目",
            activity="01-义诊活动",
            show_continue_last=True,
        ),
        cards.person_card(
            {
                "id": 12, "name": "王建国", "category_label": "居民",
                "phone_masked": "138****5678", "address_building": "3栋502",
                "tags": ["独居老人"], "traits": "戴眼镜",
                "next_follow_at": "2026-12-30", "last_contact_at": "2026-12-20",
                "notes": [{"noted_at": "2026-12-20", "content": "上门送药"}],
                "activities": [{"activity_dir": "01-义诊"}],
            },
            can_link=True,
        ),
        cards.people_list_card(
            title="待跟进",
            items=[{"id": 12, "name": "王建国", "category_label": "居民",
                    "address_building": "3栋502", "phone_masked": "138****5678"}],
            total=1,
            hint="发「回访 #编号 内容」",
        ),
        cards.person_confirm_card(
            {"name": "赵阿姨", "category": "resident", "address_building": "1栋101",
             "phone": "13800001111", "tags": ["独居"]},
            project="惠民社区保障资金项目",
            duplicate=True,
            duplicates=[{"id": 7, "name": "赵阿姨", "category_label": "居民",
                         "address_building": "1栋101", "phone_masked": "138****1111"}],
        ),
    ]
    for c in sample_cards:
        _assert_card(c)
        title = c["header"]["title"]["content"]
        assert len(title) <= 10, f"标题过长易换行：{title!r}"
        for node in _walk(c["body"]["elements"]):
            if node.get("tag") == "column_set":
                cols = node.get("columns") or []
                assert len(cols) <= 2, f"手机端禁止 >2 列：{len(cols)} ({title})"
                for col in cols:
                    for el in col.get("elements") or []:
                        if el.get("tag") == "button":
                            label = el["text"]["content"]
                            assert len(label) <= 5, f"并排按钮过长易截断：{label!r} ({title})"
