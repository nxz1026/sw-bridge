"""飞书适配器单元测试（离线，不启动真实 lark-cli）。"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path

import pytest

from bridge.adapters.base import AdapterError
from bridge.adapters.feishu import (
    FeishuAdapter,
    event_to_message,
    lark_result,
    parse_file,
    parse_image_key,
)
from bridge.core.models import Media, Reply


def run_async(fn):
    """本仓库没装 pytest-asyncio，用同步包装跑协程测试（与现有测试一致）。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class FakeState:
    """实现 SessionStore 的 get_pos/set_pos 最小接口。"""

    def __init__(self, positions=None):
        self.positions = dict(positions or {})

    def get_pos(self, adapter, chat_id):
        return self.positions.get((adapter, chat_id))

    def set_pos(self, adapter, chat_id, pos):
        self.positions[(adapter, chat_id)] = int(pos)


def text_event(
    text="你好",
    *,
    sender_type="user",
    sender_id="ou_1",
    chat_id="oc_1",
    chat_type="p2p",
    message_id="om_1",
):
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {
                "sender_id": {"open_id": sender_id},
                "sender_type": sender_type,
            },
            "message": {
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_id": message_id,
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        },
    }


def media_event(msg_type, content, *, sender_type="user", chat_id="oc_1", message_id="om_1"):
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {
                "sender_id": {"open_id": "ou_1"},
                "sender_type": sender_type,
            },
            "message": {
                "chat_id": chat_id,
                "chat_type": "p2p",
                "message_id": message_id,
                "message_type": msg_type,
                "content": content,
            },
        },
    }


def poll_message(pos, *, text="新消息", msg_type="text", sender="user", chat_id="oc_1"):
    return {
        "chat_id": chat_id,
        "message_id": f"om_{pos}",
        "message_position": str(pos),
        "msg_type": msg_type,
        "content": text,
        "deleted": False,
        "sender": {"sender_type": sender, "id": "ou_1"},
    }


# ── 解析 ──────────────────────────────────────────────
def test_parse_image_key():
    assert parse_image_key("[Image: img_v3_02184_e153]") == "img_v3_02184_e153"
    assert parse_image_key("[图片: img_v3_abc]") == "img_v3_abc"
    assert parse_image_key("没有图片") is None
    assert parse_image_key("") is None


def test_parse_file():
    assert parse_file('<file key="file_v3_001_ab" name="家访.pdf"/>') == (
        "file_v3_001_ab",
        "家访.pdf",
    )
    assert parse_file('<file key="file_v3_001_ab" name=""/>') == (
        "file_v3_001_ab",
        "未命名文件",
    )
    assert parse_file('<file key="file_v3_001_ab"/>') == ("file_v3_001_ab", None)
    assert parse_file("x") is None


def test_lark_result_ok():
    assert lark_result('{"ok": true, "data": {"messages": []}}') == {"messages": []}
    # 裸数据也接受
    assert lark_result('{"messages": []}') == {"messages": []}


def test_lark_result_errors():
    with pytest.raises(AdapterError):
        lark_result('{"ok": false, "error": {"message": "boom"}}')
    with pytest.raises(AdapterError):
        lark_result("not json")
    with pytest.raises(AdapterError):
        lark_result("")


# ── 事件解析 ──────────────────────────────────────────
def test_event_to_message_text():
    msg = event_to_message(text_event("家访记录"))
    assert msg is not None
    assert msg.adapter == "feishu"
    assert msg.chat_id == "oc_1"
    assert msg.chat_type == "p2p"
    assert msg.sender_id == "ou_1"
    assert msg.message_id == "om_1"
    assert msg.text == "家访记录"
    assert msg.media == []


def test_event_to_message_image_rendered():
    msg = event_to_message(media_event("image", "[Image: img_v3_x]"))
    assert msg is not None
    assert msg.text is None
    assert msg.media == [Media(kind="image", key="img_v3_x")]


def test_event_to_message_image_json():
    msg = event_to_message(
        media_event("image", json.dumps({"image_key": "img_v3_y"}))
    )
    assert msg is not None
    assert msg.media == [Media(kind="image", key="img_v3_y")]


def test_event_to_message_file():
    msg = event_to_message(
        media_event("file", '<file key="file_v3_a" name="报告.pdf"/>')
    )
    assert msg is not None
    assert msg.media == [Media(kind="file", key="file_v3_a", name="报告.pdf")]


def test_event_to_message_file_json():
    msg = event_to_message(
        media_event("file", json.dumps({"file_key": "file_v3_b", "file_name": "a.pdf"}))
    )
    assert msg is not None
    assert msg.media == [Media(kind="file", key="file_v3_b", name="a.pdf")]


def test_event_to_message_skips_app_sender():
    assert event_to_message(text_event("机器人自己", sender_type="app")) is None


def test_event_to_message_group_chat_type():
    msg = event_to_message(text_event("群消息", chat_type="group"))
    assert msg is not None and msg.chat_type == "group"


def test_event_to_message_flattened_poll_message():
    msg = event_to_message(poll_message(7))
    assert msg is not None
    assert msg.text == "新消息"
    assert msg.message_id == "om_7"
    assert msg.sender_id == "ou_1"


# ── 过滤 ──────────────────────────────────────────────
@run_async
async def test_chat_filter():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli", chats=["oc_allowed"])
    seen = []

    async def handler(message):
        seen.append(message)
        return None

    other = event_to_message(text_event("别人的会话", chat_id="oc_other"))
    allowed = event_to_message(text_event("允许的会话", chat_id="oc_allowed"))
    assert other is not None and allowed is not None
    await adapter._handle(other, handler)
    await adapter._handle(allowed, handler)

    assert [m.chat_id for m in seen] == ["oc_allowed"]


@run_async
async def test_allow_from_filter():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli", allow_from=["ou_ok"])
    seen = []

    async def handler(message):
        seen.append(message)
        return None

    stranger = event_to_message(text_event("陌生人", sender_id="ou_no"))
    allowed = event_to_message(text_event("白名单", sender_id="ou_ok"))
    assert stranger is not None and allowed is not None
    await adapter._handle(stranger, handler)
    await adapter._handle(allowed, handler)

    assert [m.sender_id for m in seen] == ["ou_ok"]


# ── 轮询基线 ──────────────────────────────────────────
@run_async
async def test_poll_baseline_then_incremental():
    state = FakeState()
    adapter = FeishuAdapter(
        cli_path="/fake/lark-cli",
        transport="poll",
        chats=["oc_1"],
        state=state,
    )
    pages = [
        [poll_message(5, text="历史消息")],
        [poll_message(6, text="新消息"), poll_message(5, text="历史消息")],
    ]
    calls = {"n": 0}

    async def fake_list(chat_id, *, page_size=20, order="desc"):
        page = pages[min(calls["n"], len(pages) - 1)]
        calls["n"] += 1
        return list(page)

    adapter.list_messages = fake_list
    seen = []

    async def handler(message):
        seen.append(message)
        return None

    assert await adapter.poll_once(handler) == 0
    assert seen == []
    assert state.get_pos("feishu", "oc_1") == 5

    assert await adapter.poll_once(handler) == 1
    assert [m.text for m in seen] == ["新消息"]
    assert state.get_pos("feishu", "oc_1") == 6


@run_async
async def test_poll_skips_app_messages_but_advances():
    adapter = FeishuAdapter(
        cli_path="/fake/lark-cli",
        transport="poll",
        chats=["oc_1"],
        state=FakeState({("feishu", "oc_1"): 1}),
    )

    async def fake_list(chat_id, *, page_size=20, order="desc"):
        return [poll_message(3, text="机器人", sender="app")]

    adapter.list_messages = fake_list
    seen = []

    async def handler(message):
        seen.append(message)
        return None

    assert await adapter.poll_once(handler) == 0
    assert seen == []


# ── 发送 / 下载 ───────────────────────────────────────
@run_async
async def test_send_text_builds_args():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli", profile="lark-bridge")
    calls = []

    async def fake_run(*args):
        calls.append(args)
        return {}

    adapter.run = fake_run
    await adapter.send_text("oc_1", "你好")

    assert calls == [
        ("im", "+messages-send", "--as", "bot", "--chat-id", "oc_1", "--text", "你好")
    ]
    assert adapter._build_cmd(*calls[0]) == [
        "/fake/lark-cli",
        "--profile",
        "lark-bridge",
        "im",
        "+messages-send",
        "--as",
        "bot",
        "--chat-id",
        "oc_1",
        "--text",
        "你好",
        "--json",
    ]


@run_async
async def test_send_markdown_builds_args():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli")
    calls = []

    async def fake_run(*args):
        calls.append(args)
        return {}

    adapter.run = fake_run
    await adapter.send_markdown("oc_1", "**加粗**")

    assert calls[0][:4] == ("im", "+messages-send", "--as", "bot")
    assert "--markdown" in calls[0]
    assert calls[0][-1] == "**加粗**"


@run_async
async def test_download_uses_remembered_message_id():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli")
    adapter._media_messages["img_v3_x"] = "om_1"
    calls = []

    async def fake_run(*args):
        calls.append(args)
        dest = Path(args[args.index("--output") + 1])
        dest.write_bytes(b"image-bytes")
        return {}

    adapter.run = fake_run
    data = await adapter.download(Media(kind="image", key="img_v3_x"))

    assert data == b"image-bytes"
    call = calls[0]
    assert call[:2] == ("im", "+messages-resources-download")
    assert ("--message-id", "om_1") == call[call.index("--message-id"):call.index("--message-id") + 2]
    assert ("--file-key", "img_v3_x") == call[call.index("--file-key"):call.index("--file-key") + 2]
    assert ("--type", "image") == call[call.index("--type"):call.index("--type") + 2]


@run_async
async def test_download_without_message_id_raises():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli")
    with pytest.raises(AdapterError):
        await adapter.download(Media(kind="image", key="img_missing"))


# ── 长连接事件消费 ────────────────────────────────────
class AsyncLines:
    def __init__(self, lines):
        self._lines = list(lines)

    async def readline(self):
        if not self._lines:
            return b""
        return self._lines.pop(0)

    def __aiter__(self):
        return self

    async def __anext__(self):
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line


class FakeProc:
    def __init__(self, lines):
        self.stdout = AsyncLines(lines)
        self.stderr = None
        self.stdin = None
        self.returncode = None
        self.pid = 123

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


@run_async
async def test_long_transport_consumes_event_and_replies():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli", transport="long")
    calls = []

    async def fake_run(*args):
        calls.append(args)
        return {}

    adapter.run = fake_run
    proc = FakeProc([json.dumps(text_event("在吗"), ensure_ascii=False).encode() + b"\n"])
    seen = []

    async def handler(message):
        seen.append(message)
        return Reply(text="收到")

    count = await adapter._consume(proc, handler)

    assert count == 1
    assert seen[0].text == "在吗"
    assert calls[0][:3] == ("im", "+messages-reply", "--as")
    assert "--message-id" in calls[0] and "om_1" in calls[0]
    assert "--text" in calls[0]


@run_async
async def test_media_key_falls_back_to_mget():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli")
    calls = []

    async def fake_run(*args):
        calls.append(args)
        return {
            "messages": [
                {
                    "message_id": "om_1",
                    "msg_type": "image",
                    "body": {"content": json.dumps({"image_key": "img_v3_z"})},
                }
            ]
        }

    adapter.run = fake_run
    message = event_to_message(media_event("image", "[图片: 无]"))
    assert message is not None and message.media == []
    seen = []

    async def handler(msg):
        seen.append(msg)
        return None

    await adapter._handle(message, handler)

    assert calls[0][:2] == ("im", "+messages-mget")
    assert seen[0].media == [Media(kind="image", key="img_v3_z")]


@run_async
async def test_long_transport_start_then_stop():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli", transport="long")
    proc = FakeProc([json.dumps(text_event("在吗"), ensure_ascii=False).encode() + b"\n"])

    async def spawn():
        return proc

    adapter._spawn_event = spawn
    seen = []

    async def handler(message):
        seen.append(message)
        return None

    task = asyncio.create_task(adapter.start(handler))
    for _ in range(100):
        if seen:
            break
        await asyncio.sleep(0.01)

    await adapter.stop()
    await asyncio.wait_for(task, 2)
    assert [m.text for m in seen] == ["在吗"]


@run_async
async def test_long_transport_backoff_doubles_to_cap():
    adapter = FeishuAdapter(cli_path="/fake/lark-cli", transport="long")
    delays = []
    procs = [FakeProc([]) for _ in range(6)]

    async def spawn():
        return procs.pop(0)

    async def fake_sleep(delay):
        delays.append(delay)
        if len(delays) >= 6:
            await adapter.stop()

    adapter._spawn_event = spawn
    adapter._sleep = fake_sleep

    async def handler(message):
        return None

    await asyncio.wait_for(adapter.start(handler), 2)
    assert delays == [1, 2, 4, 8, 16, 30]
