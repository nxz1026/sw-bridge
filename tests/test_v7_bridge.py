"""v7 桥接适配层测试：不可变 ID 会话、统一收件箱、三脉冲、红黄灯与移动工作台链接。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import unquote

import httpx

from bridge.core import cards
from bridge.core.actions import Catalog, build_action_handler
from bridge.core.card_ui import _mobile_unit_url
from bridge.core.debounce import PhotoBatchBuffer
from bridge.core.models import ActionEvent, InboundMessage, Media, Reply
from bridge.core.pipeline import FileFlow, ImageFlow
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore
from bridge.sw_client import SocialWorkClient, SwApiError


def _run(coro):
    return asyncio.run(coro)


def test_mobile_unit_url_and_cards() -> None:
    plain = _mobile_unit_url("https://shegong.me", "unt_abc123")
    assert plain == "https://shegong.me/app/#/m/units/unt_abc123"
    sso = _mobile_unit_url("https://shegong.me", "unt_abc123", login_token="tk+9")
    assert "?feishu_login=tk%2B9#/m/units/unt_abc123" in sso

    bc = cards.batch_photo_card(
        project="A社区项目",
        activity="01-端午活动",
        saved=5,
        activity_photos=3,
        material_photos=1,
        invoices=1,
        invoice_amount=280.0,
        unit_id="unt_abc123",
    )
    dump = unquote(json.dumps(bc, ensure_ascii=False))
    assert "现场照 3 张" in dump
    assert "物资照 1 张" in dump
    assert "发票 1 张（¥280.00）" in dump
    assert "#/m/units/unt_abc123" in dump
    assert '"act": "generate_brief"' in dump

    mc = cards.missing_card(
        project="A社区项目",
        activity="01-端午活动",
        check_result={
            "red_lights": [{"code": "DUP_INVOICE", "title": "发现重复发票"}],
            "amber_lights": [{"code": "EXPENSE_MISSING_IN_BRIEF", "title": "物资未在简报提及"}],
        },
        unit_id="unt_abc123",
    )
    mdump = unquote(json.dumps(mc, ensure_ascii=False))
    assert "发现重复发票" in mdump
    assert "物资未在简报提及" in mdump
    assert "#/m/units/unt_abc123" in mdump


def test_sessions_persist_project_id_and_unit_id(tmp_path: Path) -> None:
    state_file = tmp_path / "sessions.json"
    store = SessionStore(str(state_file))
    store.set_project("feishu", "oc_1", "A社区项目", project_id="prj_001")
    store.set_activity("feishu", "oc_1", "01-端午活动", unit_id="unt_001")

    reloaded = SessionStore(str(state_file))
    s = reloaded.get("feishu", "oc_1")
    assert s.project == "A社区项目"
    assert s.activity == "01-端午活动"
    assert s.project_id == "prj_001"
    assert s.unit_id == "unt_001"

    reloaded.set_activity("feishu", "oc_1", "")
    assert reloaded.get("feishu", "oc_1").unit_id is None


def test_sw_client_v7_methods_and_copilot_unit_id() -> None:
    seen: list[tuple[str, str, str, bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("content-type", ""), request.content))
        if request.url.path == "/api/v7/projects":
            return httpx.Response(200, json={
                "items": [
                    {"id": "prj_1", "name": "A社区项目"},
                    {"id": "prj_kb", "name": "共享参考资料"},
                ]
            })
        if request.url.path == "/api/v7/projects/prj_1/units":
            return httpx.Response(200, json={"items": [{"id": "unt_1", "seq_no": 1, "title": "重阳茶话会"}]})
        if request.url.path == "/api/v7/units/unt_1":
            return httpx.Response(200, json={"unit": {"id": "unt_1"}, "audit": {"red_lights": [], "amber_lights": []}})
        if request.url.path == "/api/v7/units/unt_1/inbox":
            return httpx.Response(200, json={"items": [{"id": "inb_1", "detected_kind": "invoice_photo", "extracted_meta": {"amount": 120.5}}]})
        if request.url.path == "/api/v7/units/unt_1/packs/post_pack":
            return httpx.Response(200, json={"result": {"generated": [{"deliverable_key": "brief"}]}})
        if request.url.path == "/api/v7/units/unt_1/workflow":
            return httpx.Response(200, json={"unit": {"id": "unt_1", "workflow_stage": "submitted"}})
        if request.url.path == "/api/v7/assets/ast_1/tags":
            return httpx.Response(200, json={"asset": {"id": "ast_1", "extracted_meta": {"matched_items": ["纯牛奶"]}}})
        if request.url.path == "/api/copilot/chat":
            return httpx.Response(200, json={"reply": "ok", "session_id": "s1", "active_unit_id": "unt_1"})
        return httpx.Response(404, json={"detail": "not found"})

    async def _go():
        cli = SocialWorkClient(
            base_url="http://127.0.0.1:8001",
            token="sk-sw-test",
            transport=httpx.MockTransport(_handler),
        )
        try:
            projs = await cli.v7_list_projects()
            assert [p["id"] for p in projs] == ["prj_1"]
            units = await cli.v7_list_units("prj_1")
            assert units[0]["id"] == "unt_1"
            ws = await cli.v7_get_unit("unt_1")
            assert ws["unit"]["id"] == "unt_1"
            inb_file = await cli.v7_ingest_inbox("unt_1", files=[("inv.jpg", b"img", "image/jpeg")], auto_apply=True)
            assert inb_file["items"][0]["id"] == "inb_1"
            inb_txt = await cli.v7_ingest_inbox("unt_1", raw_text="今天到场32人", auto_apply=True)
            assert inb_txt["items"][0]["id"] == "inb_1"
            pack = await cli.v7_run_pack("unt_1", "post_pack")
            assert pack["result"]["generated"][0]["deliverable_key"] == "brief"
            wf = await cli.v7_submit_workflow("unt_1", action="submit")
            assert wf["unit"]["workflow_stage"] == "submitted"
            tag = await cli.v7_tag_asset("ast_1", ["纯牛奶"])
            assert tag["asset"]["extracted_meta"]["matched_items"] == ["纯牛奶"]
            cp = await cli.copilot_chat("你好", active_unit_id="unt_1")
            assert cp["active_unit_id"] == "unt_1"
        finally:
            await cli.aclose()

    _run(_go())
    copilot_req = [x for x in seen if x[1] == "/api/copilot/chat"][0]
    assert json.loads(copilot_req[3].decode("utf-8"))["active_unit_id"] == "unt_1"
    inb_reqs = [x for x in seen if x[1] == "/api/v7/units/unt_1/inbox"]
    assert "multipart/form-data" in inb_reqs[0][2]
    assert "application/json" in inb_reqs[1][2]


def test_v7_catalog_actions_and_aliases(tmp_path: Path) -> None:
    class _FakeV7:
        def __init__(self) -> None:
            self.pack_calls: list[tuple[str, str]] = []
            self.block_submit = False

        async def v7_list_projects(self):
            return [{"id": "prj_1", "name": "A社区项目"}]

        async def v7_list_units(self, project_id: str):
            assert project_id == "prj_1"
            return [{"id": "unt_1", "seq_no": 1, "title": "重阳茶话会"}]

        async def v7_run_pack(self, unit_id: str, pack_kind: str = "post_pack"):
            self.pack_calls.append((unit_id, pack_kind))
            return {"result": {"generated": [{"deliverable_key": "brief"}]}}

        async def v7_get_unit(self, unit_id: str):
            return {"audit": {"red_lights": [], "amber_lights": [{"code": "EXPENSE_MISSING_IN_BRIEF", "title": "缺物资描述"}]}}

        async def v7_submit_workflow(self, unit_id: str, action: str = "submit"):
            if self.block_submit:
                raise SwApiError("AUDIT_RED_LIGHTS", "存在红灯问题", status_code=422)
            return {"unit": {"workflow_stage": "submitted"}}

        async def create_feishu_login_token(self, open_id: str) -> str:
            return f"sso_{open_id}"

    v7 = _FakeV7()
    store = SessionStore(str(tmp_path / "sessions.json"))
    handler = build_action_handler(
        sessions=store,
        catalog=Catalog(v7),
        uploader=v7,
        pass_user_identity=True,
    )

    def _ev(act: str, value: str = "") -> ActionEvent:
        return ActionEvent(
            adapter="feishu", chat_id="oc_1", operator_id="ou_1",
            message_id="om_1", act=act, value=value,
        )

    r_p = _run(handler(_ev("pick_project", "A社区项目")))
    assert r_p is not None and store.get("feishu", "oc_1").project_id == "prj_1"

    r_a = _run(handler(_ev("pick_activity", "01-重阳茶话会")))
    assert r_a is not None and store.get("feishu", "oc_1").unit_id == "unt_1"

    r_b = _run(handler(_ev("gen_brief")))
    assert r_b is not None and v7.pack_calls == [("unt_1", "post_pack")]
    assert "#/m/units/unt_1" in unquote(json.dumps(r_b.card, ensure_ascii=False))

    r_c = _run(handler(_ev("check_missing")))
    assert r_c is not None and "缺物资描述" in json.dumps(r_c.card, ensure_ascii=False)

    v7.block_submit = True
    r_blk = _run(handler(_ev("submit_review")))
    assert r_blk is not None and "红灯" in r_blk.text

    v7.block_submit = False
    r_ok = _run(handler(_ev("submit_review")))
    assert r_ok is not None and "#/m/units/unt_1" in unquote(json.dumps(r_ok.card, ensure_ascii=False))


def test_v7_pipeline_runner_and_debounce(tmp_path: Path) -> None:
    class _V7Uploader:
        def __init__(self) -> None:
            self.inbox_calls: list[dict] = []
            self.copilot_calls: list[dict] = []

        async def v7_ingest_inbox(self, unit_id: str, *, files=None, raw_text: str = "", auto_apply: bool = True):
            self.inbox_calls.append({"unit_id": unit_id, "files": files, "raw_text": raw_text, "auto_apply": auto_apply})
            fname = files[0][0] if files else ""
            if "inv" in fname:
                return {"items": [{"id": "inb_inv", "detected_kind": "invoice_photo", "proposed_action": {"expense_row": {"amount": 280.0}}}]}
            return {"items": [{"id": "inb_doc", "detected_kind": "activity_photo", "extracted_meta": {}}]}

        async def copilot_chat(self, message: str, *, session_id=None, active_project=None, active_activity=None, active_unit_id=None):
            self.copilot_calls.append({"msg": message, "active_unit_id": active_unit_id})
            return {"reply": "收到", "session_id": "s1", "active_unit_id": active_unit_id}

    class _NoOcr:
        def recognize_text(self, _bytes: bytes) -> str:
            raise AssertionError("v7 收件箱模式下不应在本地重复调用旧 OCR")

    up = _V7Uploader()
    store = SessionStore(str(tmp_path / "s.json"))
    store.set_project("feishu", "oc_1", "A社区项目", project_id="prj_1")
    store.set_activity("feishu", "oc_1", "01-重阳", unit_id="unt_9")

    msg_handler = build_handler(
        sessions=store,
        ocr=_NoOcr(),
        uploader=up,
        download=lambda _a, _m: b"fake-bytes",
    )

    rep_img = _run(msg_handler(InboundMessage(
        adapter="feishu", chat_id="oc_1", chat_type="p2p",
        sender_id="ou_1", message_id="m1",
        media=[Media(kind="image", key="k1", name="inv_01.jpg")],
    )))
    assert rep_img is not None
    assert rep_img.data["category"] == "invoice"
    assert rep_img.data["invoice_amount"] == 280.0
    assert up.inbox_calls[0]["unit_id"] == "unt_9"

    rep_file = _run(FileFlow(uploader=up).run("签到表.xlsx", b"x", project="A社区项目", activity="01-重阳", unit_id="unt_9"))
    assert rep_file.data["unit_id"] == "unt_9"

    rep_cp = _run(msg_handler(InboundMessage(
        adapter="feishu", chat_id="oc_1", chat_type="p2p",
        sender_id="ou_1", message_id="m2", text="帮我查缺件",
    )))
    assert rep_cp is not None and up.copilot_calls[0]["active_unit_id"] == "unt_9"

    # 测试 PhotoBatchBuffer 累加发票金额并透传 unit_id
    pushed: list[Reply] = []

    async def _notify(_a, _c, r: Reply):
        pushed.append(r)

    async def _run_debounce():
        buf = PhotoBatchBuffer(debounce_seconds=0.01, notify=_notify, trigger_brief=None)
        m = InboundMessage(adapter="feishu", chat_id="oc_1", chat_type="p2p", sender_id="ou_1", message_id="m3")
        buf.record_debounced_photo(m, "A社区项目", "01-重阳", rep_img)
        await asyncio.sleep(0.05)

    _run(_run_debounce())
    assert len(pushed) == 1
    dump = unquote(json.dumps(pushed[0].card, ensure_ascii=False))
    assert "¥280.00" in dump
    assert "#/m/units/unt_9" in dump
