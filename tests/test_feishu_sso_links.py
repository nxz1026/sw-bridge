"""Stage B 测试：飞书卡片一键免登链接（feishu_login）。"""

from __future__ import annotations

import asyncio

from bridge.core import cards
from bridge.core.actions import build_action_handler
from bridge.core.card_ui import _act_url
from bridge.core.models import ActionEvent
from bridge.core.sessions import SessionStore
from bridge.sw_client import use_feishu_open_id


def _run(coro):
    return asyncio.run(coro)


def test_act_url_with_and_without_login_token():
    plain = _act_url("https://shegong.me", "A社区", "重阳茶话会")
    assert plain == "https://shegong.me/app/#/project/A%E7%A4%BE%E5%8C%BA/activity/%E9%87%8D%E9%98%B3%E8%8C%B6%E8%AF%9D%E4%BC%9A"

    sso = _act_url("https://shegong.me", "A社区", "重阳茶话会", login_token="tk_abc+1")
    assert "?feishu_login=tk_abc%2B1#/project/" in sso


def test_brief_and_workflow_cards_attach_login_token():
    bc = cards.brief_card(project="A社区", activity="重阳", result={"images": 2}, login_token="tk_1")
    el = bc["body"]["elements"][-1]; btn = el["columns"][0]["elements"][0] if "columns" in el else el
    from urllib.parse import unquote
    assert "feishu_login=tk_1" in unquote(btn["behaviors"][0]["default_url"])

    wc = cards.workflow_card(project="A社区", activity="重阳", workflow={"status": "submitted"}, login_token="tk_2")
    wbtn = wc["body"]["elements"][-1]
    assert "feishu_login=tk_2" in unquote(wbtn["behaviors"][0]["default_url"])


def test_submit_review_action_attaches_ticket_and_degrades_gracefully(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions.json"))
    sessions.set_project("feishu", "oc_1", "A社区")
    sessions.set_activity("feishu", "oc_1", "重阳")

    class _FakeCatalog:
        client = None

        async def projects(self, *, refresh: bool = False):
            return ["A社区"]

        async def activities(self, project: str | None, *, refresh: bool = False):
            return ["重阳"]

    class _FakeUploader:
        def __init__(self, fail_ticket: bool = False):
            self.fail_ticket = fail_ticket

        async def submit_workflow(self, project, activity, ai_precheck=True):
            return {"workflow": {"status": "submitted"}}

        async def create_feishu_login_token(self, open_id: str) -> str:
            if self.fail_ticket:
                raise RuntimeError("boom")
            assert open_id == "ou_alice"
            return "sso_tok_99"

    ev = ActionEvent(
        adapter="feishu",
        chat_id="oc_1",
        operator_id="ou_alice",
        message_id="om_1",
        act="submit_review",
        value="",
    )

    h_ok = build_action_handler(
        sessions=sessions, catalog=_FakeCatalog(), uploader=_FakeUploader(), pass_user_identity=True
    )
    rep_ok = _run(h_ok(ev))
    url_ok = rep_ok.card["body"]["elements"][-1]["behaviors"][0]["default_url"]
    from urllib.parse import unquote; assert "feishu_login=sso_tok_99" in unquote(url_ok)

    h_fail = build_action_handler(
        sessions=sessions, catalog=_FakeCatalog(), uploader=_FakeUploader(fail_ticket=True), pass_user_identity=True
    )
    rep_fail = _run(h_fail(ev))
    url_fail = rep_fail.card["body"]["elements"][-1]["behaviors"][0]["default_url"]
    from urllib.parse import unquote
    assert "feishu_login=" not in unquote(url_fail)
