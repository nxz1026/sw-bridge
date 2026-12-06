"""钉钉适配器 / 企业微信占位测试（离线，不连钉钉）。"""

from __future__ import annotations

import asyncio
import functools
import json
import threading

import httpx
import pytest
from dingtalk_stream import ChatbotMessage

from bridge.adapters.base import AdapterError
from bridge.adapters.dingtalk import (
    DingTalkAdapter,
    is_group_chat,
    markdown_title,
    parse_inbound,
)
from bridge.adapters.wecom import WecomAdapter
from bridge.core.models import Media, Reply


def run_async(fn):
    """本仓库没装 pytest-asyncio，用同步包装跑协程测试（与现有测试一致）。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class FakeHttp:
    """httpx.MockTransport 的处理器：记录请求，按路由返回。"""

    def __init__(self, *, token="tok-1", expire_in=7200, download_url="https://dl.test/x"):
        self.token = token
        self.expire_in = expire_in
        self.download_url = download_url
        self.requests: list[httpx.Request] = []
        self.token_calls = 0
        self.payload = b"\x89PNG fake"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v1.0/oauth2/accessToken":
            self.token_calls += 1
            return httpx.Response(
                200, json={"accessToken": self.token, "expireIn": self.expire_in}
            )
        if path == "/v1.0/robot/messageFiles/download":
            return httpx.Response(200, json={"downloadUrl": self.download_url})
        if path == "/v1.0/robot/groupMessages/send":
            return httpx.Response(200, json={"processQueryKey": "q"})
        if path == "/v1.0/robot/oToMessages/batchSend":
            return httpx.Response(200, json={"processQueryKey": "q"})
        if request.url.host == "dl.test":
            return httpx.Response(200, content=self.payload)
        if request.url.host == "hook.test":
            return httpx.Response(200, json={"errcode": 0})
        return httpx.Response(404, text=f"unexpected {request.url}")

    def bodies(self, path: str) -> list[dict]:
        return [
            json.loads(r.content)
            for r in self.requests
            if r.url.path == path
        ]


def make_adapter(fake: FakeHttp, **kwargs) -> DingTalkAdapter:
    return DingTalkAdapter(
        app_key="key",
        app_secret="secret",
        robot_code="robot",
        transport=httpx.MockTransport(fake),
        **kwargs,
    )


def callback(**over) -> dict:
    data = {
        "msgtype": "text",
        "text": {"content": "hi"},
        "senderStaffId": "staff-1",
        "senderNick": "张三",
        "conversationType": "1",
        "conversationId": "cidGROUP",
        "sessionWebhook": "https://hook.test/reply",
        "msgId": "m1",
    }
    data.update(over)
    return data


# ── 解析 ──────────────────────────────────────────────
def test_parse_group_text():
    msg = parse_inbound(
        callback(
            text={"content": "  项目 惠民社区  "},
            conversationType="2",
            conversationId="cidABC",
        )
    )
    assert msg is not None
    assert msg.adapter == "dingtalk"
    assert msg.chat_type == "group"
    assert msg.chat_id == "cidABC"
    assert msg.sender_id == "staff-1"
    assert msg.message_id == "m1"
    assert msg.text == "项目 惠民社区"
    assert msg.media == []


def test_parse_p2p_picture_uses_sender_as_chat_id():
    msg = parse_inbound(
        callback(
            msgtype="picture",
            content={"downloadCode": "dc-1"},
            conversationType="1",
            senderStaffId="staff-9",
        )
    )
    assert msg is not None
    assert msg.chat_type == "p2p"
    assert msg.chat_id == "staff-9"
    assert msg.media == [Media(kind="image", key="dc-1")]
    assert msg.text is None


def test_parse_file_keeps_name():
    msg = parse_inbound(
        callback(
            msgtype="file",
            content={"downloadCode": "dc-2", "fileName": "签到表.xlsx"},
        )
    )
    assert msg is not None
    assert msg.media == [Media(kind="file", key="dc-2", name="签到表.xlsx")]


def test_parse_unsupported_or_missing_code_returns_none():
    assert parse_inbound(callback(msgtype="voice", content={})) is None
    assert parse_inbound(callback(msgtype="picture", content={})) is None


def test_chat_id_prefix_convention():
    assert is_group_chat("cidABC")
    assert is_group_chat("oc_123")
    assert not is_group_chat("staff-1")
    assert not is_group_chat("userid_abc")


def test_markdown_title_from_first_line():
    assert markdown_title("# 已入库\n正文") == "已入库"
    assert markdown_title("") == "通知"


# ── token / 下载 ──────────────────────────────────────
@run_async
async def test_token_is_cached_and_refreshed():
    fake = FakeHttp()
    adapter = make_adapter(fake)

    assert await adapter.token() == "tok-1"
    assert await adapter.token() == "tok-1"
    assert fake.token_calls == 1

    # 过期后重新取
    adapter._token_deadline = 0
    fake.token = "tok-2"
    assert await adapter.token() == "tok-2"
    assert fake.token_calls == 2


@run_async
async def test_token_error_raises_adapter_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    adapter = DingTalkAdapter(
        app_key="k",
        app_secret="s",
        robot_code="r",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(AdapterError):
        await adapter.token()


@run_async
async def test_download_code_to_bytes():
    fake = FakeHttp()
    adapter = make_adapter(fake)

    data = await adapter.download(Media(kind="image", key="dc-9"))
    assert data == fake.payload

    body = fake.bodies("/v1.0/robot/messageFiles/download")[0]
    assert body == {"downloadCode": "dc-9", "robotCode": "robot"}
    # 换链接的请求带了 token
    post = [r for r in fake.requests if r.url.path.endswith("messageFiles/download")][0]
    assert post.headers["x-acs-dingtalk-access-token"] == "tok-1"
    # 真正的字节走预签名 URL，不带 token
    get = [r for r in fake.requests if r.method == "GET"][0]
    assert str(get.url) == "https://dl.test/x"


@run_async
async def test_download_failure_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="nope")

    adapter = DingTalkAdapter(
        app_key="k",
        app_secret="s",
        robot_code="r",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(AdapterError):
        await adapter.download(Media(kind="file", key="bad"))


# ── 发送分支 ──────────────────────────────────────────
@run_async
async def test_send_text_group():
    fake = FakeHttp()
    adapter = make_adapter(fake)

    await adapter.send_text("cidGROUP", "你好")

    body = fake.bodies("/v1.0/robot/groupMessages/send")[0]
    assert body["msgKey"] == "sampleText"
    assert body["openConversationId"] == "cidGROUP"
    assert body["robotCode"] == "robot"
    assert json.loads(body["msgParam"]) == {"content": "你好"}
    assert fake.bodies("/v1.0/robot/oToMessages/batchSend") == []


@run_async
async def test_send_markdown_p2p():
    fake = FakeHttp()
    adapter = make_adapter(fake)

    await adapter.send_markdown("staff-1", "# 已入库\n详情")

    body = fake.bodies("/v1.0/robot/oToMessages/batchSend")[0]
    assert body["msgKey"] == "sampleMarkdown"
    assert body["userIds"] == ["staff-1"]
    param = json.loads(body["msgParam"])
    assert param["title"] == "已入库"
    assert param["text"] == "# 已入库\n详情"
    assert fake.bodies("/v1.0/robot/groupMessages/send") == []


@run_async
async def test_send_failure_raises_adapter_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": "t", "expireIn": 7200})
        return httpx.Response(500, text="send failed")

    adapter = DingTalkAdapter(
        app_key="k",
        app_secret="s",
        robot_code="r",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(AdapterError):
        await adapter.send_text("cidX", "hi")


# ── 回调 → handler → 回复 ─────────────────────────────
@run_async
async def test_callback_invokes_handler_and_posts_webhook():
    fake = FakeHttp()
    adapter = make_adapter(fake)
    seen = []

    async def handler(msg):
        seen.append(msg)
        return Reply("处理完成")

    adapter._handler = handler
    reply = await adapter._handle_callback(
        callback(text={"content": "状态"}, msgId="m42")
    )

    assert reply == Reply("处理完成")
    assert len(seen) == 1
    assert seen[0].text == "状态"
    hook = [r for r in fake.requests if r.url.host == "hook.test"][0]
    body = json.loads(hook.content)
    assert body["msgtype"] == "markdown"
    assert body["markdown"]["text"] == "处理完成"
    assert body["at"] == {"atUserIds": ["staff-1"]}


@run_async
async def test_callback_plain_text_reply_and_allow_from():
    fake = FakeHttp()
    adapter = make_adapter(fake, allow_from=["staff-1"])
    calls = []

    async def handler(msg):
        calls.append(msg)
        return Reply("纯文本", markdown=False)

    adapter._handler = handler

    await adapter._handle_callback(callback())
    hook = [r for r in fake.requests if r.url.host == "hook.test"][0]
    assert json.loads(hook.content)["msgtype"] == "text"

    # 不在白名单里的发送者被忽略，handler 不再调用
    assert await adapter._handle_callback(callback(senderStaffId="other")) is None
    assert len(calls) == 1


@run_async
async def test_callback_none_reply_sends_nothing():
    fake = FakeHttp()
    adapter = make_adapter(fake)

    async def handler(msg):
        return None

    adapter._handler = handler
    assert await adapter._handle_callback(callback()) is None
    assert not [r for r in fake.requests if r.url.host == "hook.test"]


# ── start / stop ──────────────────────────────────────
class FakeStreamClient:
    def __init__(self):
        self.topics: dict = {}
        self.started = threading.Event()
        self.release = threading.Event()

    def register_callback_handler(self, topic, handler):
        self.topics[topic] = handler

    def start_forever(self):
        self.started.set()
        self.release.wait(5)


@run_async
async def test_start_registers_stream_handler_and_stop_returns():
    fake = FakeHttp()
    client = FakeStreamClient()
    adapter = make_adapter(fake, client_factory=lambda key, secret: client)

    async def handler(msg):
        return None

    task = asyncio.create_task(adapter.start(handler))
    assert await asyncio.to_thread(client.started.wait, 2)
    assert ChatbotMessage.TOPIC in client.topics

    await adapter.stop()
    client.release.set()
    await asyncio.wait_for(task, 2)


# ── 企业微信占位 ──────────────────────────────────────
@run_async
async def test_wecom_raises_and_probes_reason():
    adapter = WecomAdapter()
    assert adapter.name == "wecom"

    async def handler(msg):
        return None

    with pytest.raises(AdapterError) as exc:
        await adapter.start(handler)
    assert "外部客户群" in str(exc.value)

    with pytest.raises(AdapterError):
        await adapter.send_text("chat", "hi")
    with pytest.raises(AdapterError):
        await adapter.download(Media(kind="image", key="k"))

    assert "外部客户群" in await adapter.probe()
    await adapter.stop()


@run_async
async def test_wecom_custom_reason():
    adapter = WecomAdapter(reason="自定义原因")
    with pytest.raises(AdapterError, match="自定义原因"):
        await adapter.send_text("chat", "hi")
    assert await adapter.probe() == "自定义原因"
