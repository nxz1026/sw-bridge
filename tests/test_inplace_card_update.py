"""Stage A 测试：飞书长耗时操作原地刷新卡片（update_card_message）。"""

from __future__ import annotations

import asyncio
import json

from bridge.adapters.feishu.adapter import FeishuAdapter
from bridge.adapters.feishu.client import FeishuClient
from bridge.core.actions import Catalog, build_action_handler
from bridge.core.models import ActionEvent, InboundMessage, Reply
from bridge.core.runner import build_handler
from bridge.core.sessions import SessionStore


def _run(coro):
    return asyncio.run(coro)


class _FakeUploader:
    def __init__(self, status: str = "done"):
        self._status = status
        self.submitted = 0

    async def run_brief_async(self, project: str, activity: str, with_images: bool = True):
        self.submitted += 1
        return {"task_id": "t-123"}

    async def get_task(self, task_id: str):
        if self._status == "failed":
            return {"status": "failed", "error": "模拟失败"}
        return {"status": "done", "result": {"path": "08-简报.md", "images": 2}}


class _FakeCatalog:
    def __init__(self):
        self.client = self

    async def projects(self, *, refresh: bool = False):
        return ["惠民"]

    async def activities(self, project: str | None, *, refresh: bool = False):
        return ["重阳茶话会"]


def test_feishu_client_send_card_returns_message_id_and_patch():
    calls = []

    async def fake_run(*args):
        calls.append(args)
        if args[0] == "im":
            return {"data": {"message_id": "om_abc123"}}
        return {"code": 0}

    client = FeishuClient(cli_path="lark-cli")
    client.run = fake_run  # type: ignore[method-assign]

    mid = _run(client.send_card("oc_chat", {"schema": "2.0"}))
    assert mid == "om_abc123"

    _run(client.update_card_message("om_abc123", {"schema": "2.0", "body": {}}))
    assert calls[1][:4] == ("api", "PATCH", "/open-apis/im/v1/messages/om_abc123", "--as")


def test_feishu_adapter_send_card_and_patch_file_cleanup():
    captured = {}

    async def fake_run(*args):
        if args[0] == "api" and args[1] == "PATCH":
            data_arg = args[args.index("--data") + 1]
            with open(data_arg[1:], encoding="utf-8") as fh:
                captured["payload"] = json.load(fh)
            captured["path"] = data_arg[1:]
            return {}
        return {"message_id": "om_top_level"}

    adapter = FeishuAdapter(cli_path="lark-cli")
    adapter.run = fake_run  # type: ignore[method-assign]

    mid = _run(adapter.send_card("oc_chat", {"schema": "2.0"}))
    assert mid == "om_top_level"

    _run(adapter.update_card_message("om_top_level", {"header": {"title": {"content": "ok"}}}))
    assert json.loads(captured["payload"]["content"])["header"]["title"]["content"] == "ok"


def test_action_generate_brief_updates_card_in_place(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions.json"))
    sessions.set_project("feishu", "oc_1", "惠民")
    sessions.set_activity("feishu", "oc_1", "重阳茶话会")

    updated = []
    notified = []

    async def fake_update(adapter_name, chat_id, message_id, reply):
        updated.append((adapter_name, chat_id, message_id, reply))

    async def fake_notify(adapter_name, chat_id, reply):
        notified.append((adapter_name, chat_id, reply))

    handler = build_action_handler(
        sessions=sessions,
        catalog=_FakeCatalog(),
        uploader=_FakeUploader(),
        notify=fake_notify,
        update_card=fake_update,
    )

    async def scenario():
        ev = ActionEvent(
            adapter="feishu",
            chat_id="oc_1",
            operator_id="ou_1",
            message_id="om_brief_1",
            act="generate_brief",
            value="",
        )
        rep = await handler(ev)
        assert rep is not None and rep.data["kind"] == "brief_pending"
        await asyncio.sleep(0.05)

    _run(scenario())
    assert len(updated) == 1
    assert updated[0][2] == "om_brief_1"
    assert updated[0][3].card is not None
    assert notified == []


def test_action_generate_brief_falls_back_to_notify_without_message_id(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions.json"))
    sessions.set_project("feishu", "oc_1", "惠民")
    sessions.set_activity("feishu", "oc_1", "重阳茶话会")

    updated = []
    notified = []

    async def fake_update(adapter_name, chat_id, message_id, reply):
        updated.append((adapter_name, chat_id, message_id, reply))

    async def fake_notify(adapter_name, chat_id, reply):
        notified.append((adapter_name, chat_id, reply))

    handler = build_action_handler(
        sessions=sessions,
        catalog=_FakeCatalog(),
        uploader=_FakeUploader(),
        notify=fake_notify,
        update_card=fake_update,
    )

    async def scenario():
        ev = ActionEvent(
            adapter="feishu",
            chat_id="oc_1",
            operator_id="ou_1",
            message_id="",
            act="generate_brief",
            value="",
        )
        await handler(ev)
        await asyncio.sleep(0.05)

    _run(scenario())
    assert updated == []
    assert len(notified) == 1


def test_text_query_kb_updates_card_in_place(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions.json"))
    sessions.set_project("feishu", "oc_1", "惠民")
    sessions.set_activity("feishu", "oc_1", "重阳茶话会")

    class _FakeRouter:
        async def route_intent(self, *args, **kwargs):
            return ("query_kb", 0.9, "test")

    class _FakeAsker:
        async def answer(self, q, project=None):
            return ("共完成 5 场", type("E", (), {"scope": "惠民"})())

    sent = []
    updated = []

    async def fake_notify(adapter_name, chat_id, reply):
        sent.append(reply)
        return "om_kb_1"

    async def fake_update(adapter_name, chat_id, message_id, reply):
        updated.append((message_id, reply))

    handler = build_handler(
        sessions=sessions,
        ocr=object(),
        uploader=_FakeUploader(),
        asker=_FakeAsker(),
        decision_router=_FakeRouter(),
        notify=fake_notify,
        update_card=fake_update,
    )

    msg = InboundMessage(
        adapter="feishu",
        chat_id="oc_1",
        chat_type="p2p",
        sender_id="ou_1",
        message_id="om_in_1",
        text="惠民做了几场活动？",
    )
    rep = _run(handler(msg))
    assert rep is None
    assert len(sent) == 1
    assert sent[0].card is not None
    assert len(updated) == 1
    assert updated[0][0] == "om_kb_1"
    assert "共完成 5 场" in updated[0][1].text


def test_explicit_gen_brief_command_updates_card_in_place(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions.json"))
    sessions.set_project("feishu", "oc_1", "惠民")
    sessions.set_activity("feishu", "oc_1", "重阳茶话会")

    sent = []
    updated = []

    async def fake_notify(adapter_name, chat_id, reply):
        sent.append(reply)
        return "om_cmd_brief_1"

    async def fake_update(adapter_name, chat_id, message_id, reply):
        updated.append((message_id, reply))

    handler = build_handler(
        sessions=sessions,
        ocr=object(),
        uploader=_FakeUploader(),
        notify=fake_notify,
        update_card=fake_update,
    )

    async def scenario():
        msg = InboundMessage(
            adapter="feishu",
            chat_id="oc_1",
            chat_type="p2p",
            sender_id="ou_1",
            message_id="om_in_2",
            text="生成简报",
        )
        rep = await handler(msg)
        assert rep is None
        await asyncio.sleep(0.05)

    _run(scenario())
    assert len(sent) == 1
    assert len(updated) == 1
    assert updated[0][0] == "om_cmd_brief_1"
    assert updated[0][1].card is not None


def test_debounce_passes_pending_message_id_to_trigger_brief():
    from bridge.core.debounce import PhotoBatchBuffer

    sent = []
    captured_kwargs = []

    async def fake_notify(adapter_name, chat_id, reply):
        sent.append(reply)
        return f"om_deb_{len(sent)}"

    async def fake_trigger(adapter_name, chat_id, project, activity, *, pending_message_id=None):
        captured_kwargs.append((project, activity, pending_message_id))

    buf = PhotoBatchBuffer(
        debounce_seconds=0.01,
        notify=fake_notify,
        trigger_brief=fake_trigger,
        pending_brief_after_photos={("feishu", "oc_1"): ("惠民", "重阳茶话会")},
    )
    msg = InboundMessage(
        adapter="feishu", chat_id="oc_1", chat_type="p2p", sender_id="ou_1", message_id="m1", text=""
    )
    buf.photo_batches[("feishu", "oc_1")] = {
        "project": "惠民", "activity": "重阳茶话会",
        "saved": 1, "skipped": 0, "failed": 0,
        "activity_photos": 1, "material_photos": 0, "invoices": 0,
        "files_detail": [], "task": None,
    }

    async def scenario():
        await buf.flush_photo_batch(("feishu", "oc_1"))
        await asyncio.sleep(0.02)

    _run(scenario())
    assert len(sent) == 2
    assert captured_kwargs == [("惠民", "重阳茶话会", "om_deb_2")]
