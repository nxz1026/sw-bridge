"""v2.1 决策路由、图片/文档三分流、飞书卡片 2.0 与极简兜底说明卡测试。"""

from __future__ import annotations

import asyncio
import json

from bridge.core import cards, commands
from bridge.core.actions import Catalog, build_action_handler
from bridge.core.decision import (
    DecisionRouter,
    classify_document_rule,
    classify_photo_rule,
    route_intent_rule,
)
from bridge.core.models import ActionEvent, InboundMessage, Media
from bridge.core.pipeline import FileFlow, ImageFlow
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _assert_v2_card(card: dict) -> None:
    assert card["schema"] == "2.0"
    elements = card["body"]["elements"]
    assert elements
    tags = {n["tag"] for n in _walk(elements) if isinstance(n.get("tag"), str)}
    assert "action" not in tags
    assert "note" not in tags
    json.dumps(card, ensure_ascii=False)


def test_classify_photo_and_document_rules() -> None:
    assert classify_photo_rule("电子发票 价税合计 280.00") == "invoice"
    assert classify_photo_rule("矿泉水 劳保手套 物资领取") == "material"
    assert classify_photo_rule("社区义诊活动合影") == "activity"

    assert classify_document_rule("3月活动电子发票.pdf") == "12-发票"
    assert classify_document_rule("义诊签到表.xlsx") == "03-签到表"
    assert classify_document_rule("居民满意度问卷统计.docx") == "04-满意度调查表资料"
    assert classify_document_rule("活动物资清单.xlsx") == "10-物资照片资料"
    assert classify_document_rule("补充说明.pdf") == "13-其他佐证"


def test_route_intent_rules_and_unknown_fallback() -> None:
    assert route_intent_rule("你好", has_active_session=True)[0] == "unknown"
    assert route_intent_rule("哈哈", has_active_session=True)[0] == "unknown"
    assert route_intent_rule("还缺什么", has_active_session=True)[0] == "check_missing"
    intent_kb, conf_kb, _ = route_intent_rule("惠民项目哪个活动缺得最多？", has_active_session=True)
    assert intent_kb == "query_kb" and conf_kb >= 0.85
    assert route_intent_rule("提交督导审阅", has_active_session=True)[0] == "submit_review"
    assert route_intent_rule("今天来了 38 位老人，现场反响很好", has_active_session=True)[0] == "field_note"
    assert route_intent_rule("随便敲几个字", has_active_session=False)[0] == "unknown"

    # 回归：即使接入 LLM 且 LLM 试图误判为 check_missing，跨活动统计问句也必须直走 query_kb
    class _MisleadingLlm:
        async def chat(self, _msgs):
            return '{"intent":"check_missing","confidence":0.95,"reason":"misclassified"}'

    async def _check_cross() -> None:
        r = DecisionRouter(llm_client=_MisleadingLlm())
        intent, _c, _r = await r.route_intent(
            "惠民项目哪个活动缺得最多？",
            has_active_session=True,
            project="惠民社区保障资金项目",
            activity="11-共治行动-第一期",
        )
        assert intent == "query_kb"

    asyncio.run(_check_cross())


def test_new_cards_json20_features() -> None:
    sel = cards.selection_card(
        projects=["惠民项目"], activities=["01-走访"], project="惠民项目", activity="01-走访"
    )
    _assert_v2_card(sel)
    assert sel["header"]["text_tag_list"][0]["text"]["content"] == "采集中"
    assert any(n.get("tag") == "collapsible_panel" for n in _walk(sel))

    batch = cards.batch_photo_card(
        project="惠民项目",
        activity="01-走访",
        saved=5,
        activity_photos=3,
        material_photos=1,
        invoices=1,
        files_detail=["[活动照] a.jpg", "[物资照] b.jpg", "[发票] c.jpg"],
    )
    _assert_v2_card(batch)
    blob = json.dumps(batch, ensure_ascii=False)
    assert "活动照" in blob and "物资照" in blob and "发票" in blob
    assert any(n.get("tag") == "collapsible_panel" for n in _walk(batch))

    brief = cards.brief_card(
        project="惠民项目",
        activity="01-走访",
        result={"path": "简报.docx", "images": 4, "self_check": {"score": 92}, "preview": "活动顺利开展"},
    )
    _assert_v2_card(brief)
    assert any(
        b.get("type") == "open_url"
        for n in _walk(brief)
        for b in (n.get("behaviors") or [])
        if isinstance(b, dict)
    )

    missing = cards.missing_card(
        project="惠民项目",
        activity="01-走访",
        check_result={
            "summary": {"ok": 12, "total": 15},
            "items": [
                {"id": "01", "name": "方案", "status": "ok"},
                {"id": "03", "name": "签到表", "status": "missing"},
            ],
        },
    )
    _assert_v2_card(missing)
    assert "签到表" in json.dumps(missing, ensure_ascii=False)

    wf = cards.workflow_card(
        project="惠民项目",
        activity="01-走访",
        workflow={"status": "submitted"},
        precheck={"verdict": "ready", "issues": []},
    )
    _assert_v2_card(wf)

    qh = cards.quick_help_card()
    _assert_v2_card(qh)
    assert "3 秒上手" in json.dumps(qh, ensure_ascii=False)

    bp = cards.bind_prompt_card()
    _assert_v2_card(bp)


class _FakeOcr:
    def __init__(self, text: str) -> None:
        self.text = text

    def recognize_text(self, _raw: bytes) -> str:
        return self.text


class _FakeUploader:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def upload_photos(self, project, activity, files, shot_date, **_kw):
        self.calls.append(("upload_photos", project, activity, [f[0] for f in files]))
        return {"saved": 1, "paths": ["11-活动照片资料/001.jpg"]}

    async def upload_activity_bytes(self, project, activity, filename, data, sub=""):
        self.calls.append(("upload_activity_bytes", project, activity, filename, sub))
        return {"ok": True, "path": f"{sub}/{filename}"}

    async def upload_activity_file(self, project, activity, path, sub=""):
        self.calls.append(("upload_activity_file", project, activity, sub))
        return {"ok": True, "path": f"{sub}/doc"}

    async def check_activity(self, project, activity):
        self.calls.append(("check_activity", project, activity))
        return {
            "summary": {"ok": 14, "total": 15},
            "items": [{"id": "03", "name": "签到表", "status": "missing"}],
        }

    async def submit_workflow(self, project, activity, *, ai_precheck=True):
        self.calls.append(("submit_workflow", project, activity, ai_precheck))
        return {"workflow": {"status": "submitted"}, "precheck": {"verdict": "ready", "issues": []}}

    async def add_field_note(self, project, activity, text, *, source="feishu_text"):
        self.calls.append(("add_field_note", project, activity, text, source))
        return {"ok": True}

    async def projects(self):
        return ["惠民项目"]

    async def activities(self, _p):
        return ["01-走访"]


def test_three_way_image_and_document_routing() -> None:
    async def _run() -> None:
        up = _FakeUploader()
        # 发票 → 12-发票
        r1 = await ImageFlow(ocr=_FakeOcr("增值税电子普通发票 价税合计 120"), uploader=up).run(
            b"img", project="惠民项目", activity="01-走访", shot_date="2026-12-14"
        )
        assert r1.data["category"] == "invoice"
        assert up.calls[-1][0] == "upload_activity_bytes" and up.calls[-1][4] == "12-发票"

        # 物资照 → 10-物资照片资料
        r2 = await ImageFlow(ocr=_FakeOcr("采购矿泉水与物资领取"), uploader=up).run(
            b"img", project="惠民项目", activity="01-走访", shot_date="2026-12-14"
        )
        assert r2.data["category"] == "material"
        assert up.calls[-1][0] == "upload_activity_bytes" and up.calls[-1][4] == "10-物资照片资料"

        # 活动照 → upload_photos
        r3 = await ImageFlow(ocr=_FakeOcr("居民议事会合影"), uploader=up).run(
            b"img", project="惠民项目", activity="01-走访", shot_date="2026-12-14"
        )
        assert r3.data["category"] == "activity"
        assert up.calls[-1][0] == "upload_photos"

        # 签到表文档 → 03-签到表
        await FileFlow(uploader=up).run("义诊签到表.pdf", b"pdf", project="惠民项目", activity="01-走访")
        assert up.calls[-1] == ("upload_activity_file", "惠民项目", "01-走访", "03-签到表")

    asyncio.run(_run())


def test_runner_decision_router_and_quick_help_and_actions(tmp_path) -> None:
    async def _run() -> None:
        sessions = SessionStore(str(tmp_path / "state.json"))
        sessions.set_project("feishu", "oc_1", "惠民项目")
        sessions.set_activity("feishu", "oc_1", "01-走访")
        up = _FakeUploader()
        router = DecisionRouter(llm_client=None)
        handler = build_handler(
            sessions=sessions,
            ocr=_FakeOcr(""),
            uploader=up,
            auto_field_note=True,
            decision_router=router,
        )

        # 未命中/闲聊 → 极简 3 行说明卡
        r_unknown = await handler(
            InboundMessage(adapter="feishu", chat_id="oc_1", chat_type="p2p", sender_id="u1", message_id="m1", text="你好")
        )
        assert r_unknown is not None and r_unknown.data["kind"] == "quick_help"
        _assert_v2_card(r_unknown.card)

        # 查缺件
        r_miss = await handler(
            InboundMessage(adapter="feishu", chat_id="oc_1", chat_type="p2p", sender_id="u1", message_id="m2", text="还缺什么")
        )
        assert r_miss is not None and r_miss.data["kind"] == "missing"
        assert any(c[0] == "check_activity" for c in up.calls)

        # 提交督导审阅
        r_sub = await handler(
            InboundMessage(adapter="feishu", chat_id="oc_1", chat_type="p2p", sender_id="u1", message_id="m3", text="提交督导审阅")
        )
        assert r_sub is not None and r_sub.data["kind"] == "workflow"
        assert any(c[0] == "submit_workflow" for c in up.calls)

        # 卡片按钮回调 check_missing & submit_review
        act_handler = build_action_handler(sessions=sessions, catalog=Catalog(up), uploader=up)
        a1 = await act_handler(ActionEvent("feishu", "oc_1", "u1", "c1", act="check_missing", value="", token="t1"))
        assert a1 is not None and a1.data["kind"] == "missing"
        a2 = await act_handler(ActionEvent("feishu", "oc_1", "u1", "c1", act="submit_review", value="", token="t2"))
        assert a2 is not None and a2.data["kind"] == "workflow"

        # 显式指令解析
        assert commands.parse("缺件").kind == "check_missing"
        assert commands.parse("送审").kind == "submit_review"

    asyncio.run(_run())
