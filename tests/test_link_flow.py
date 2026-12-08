"""链接入库流水线的离线测试（不打真实 API）。"""
from __future__ import annotations

import pytest

from bridge.core.pipeline import LinkFlow, extract_wx_urls
from bridge.core.models import Reply
from bridge.sw_client import SwApiError


# ── URL 提取 ──────────────────────────────────────────────

def test_extract_single_url():
    assert extract_wx_urls("https://mp.weixin.qq.com/s/abc123") == [
        "https://mp.weixin.qq.com/s/abc123",
    ]


def test_extract_with_surrounding_text():
    text = "看看这篇 https://mp.weixin.qq.com/s/xyz 写的啥"
    assert extract_wx_urls(text) == ["https://mp.weixin.qq.com/s/xyz"]


def test_extract_trailing_chinese_punctuation():
    text = "https://mp.weixin.qq.com/s/abc。"
    assert extract_wx_urls(text) == ["https://mp.weixin.qq.com/s/abc"]


def test_extract_url_followed_by_chinese():
    # URL 字符集在中文处天然停住，不会把「还有」吃进链接
    text = "看 https://mp.weixin.qq.com/s/b，还有别的不"
    assert extract_wx_urls(text) == ["https://mp.weixin.qq.com/s/b"]


def test_extract_multiple_urls_dedup():
    text = "https://mp.weixin.qq.com/s/a 和 https://mp.weixin.qq.com/s/b，还有 a 的 https://mp.weixin.qq.com/s/a"
    assert extract_wx_urls(text) == [
        "https://mp.weixin.qq.com/s/a",
        "https://mp.weixin.qq.com/s/b",
    ]


def test_extract_non_wx_domain_ignored():
    assert extract_wx_urls("https://example.com/article") == []
    assert extract_wx_urls("https://feishu.cn/doc/123") == []


def test_extract_case_insensitive_scheme():
    assert extract_wx_urls("HTTPS://MP.WEIXIN.QQ.COM/S/ABC") == [
        "HTTPS://MP.WEIXIN.QQ.COM/S/ABC",
    ]


def test_extract_no_urls():
    assert extract_wx_urls("今天天气不错") == []
    assert extract_wx_urls("") == []


# ── LinkFlow ─────────────────────────────────────────────

class _FakeKbClient:
    def __init__(self, responses: list[dict] | None = None,
                 errors: dict[str, Exception] | None = None):
        self.responses = list(responses or [])
        self.errors = errors or {}
        self.calls: list[tuple[str, str]] = []

    async def ingest_url(self, url, *, category="时事资讯"):
        self.calls.append((url, category))
        if url in self.errors:
            raise self.errors[url]
        if self.responses:
            return self.responses.pop(0)
        return {"ok": True, "title": "fake", "cognee": "ok"}


@pytest.mark.asyncio
async def test_link_flow_success():
    client = _FakeKbClient([{"ok": True, "title": "某文章", "cognee": "ok"}])
    flow = LinkFlow(kb_client=client)
    reply = await flow.run(["https://mp.weixin.qq.com/s/a"])
    assert isinstance(reply, Reply)
    assert "已入库：某文章" in reply.text
    assert reply.data["ok"] is True
    assert reply.data["kind"] == "link"


@pytest.mark.asyncio
async def test_link_flow_duplicate_not_failure():
    client = _FakeKbClient([{"ok": False, "duplicate": True, "http_status": 409}])
    flow = LinkFlow(kb_client=client)
    reply = await flow.run(["https://mp.weixin.qq.com/s/a"])
    assert "已存在" in reply.text
    # duplicate 不算失败（数据在库里）
    assert reply.data["ok"] is True


@pytest.mark.asyncio
async def test_link_flow_failure():
    client = _FakeKbClient([{"ok": False, "http_status": 502}])
    flow = LinkFlow(kb_client=client)
    reply = await flow.run(["https://mp.weixin.qq.com/s/a"])
    assert "入库失败" in reply.text
    assert reply.data["ok"] is False


@pytest.mark.asyncio
async def test_link_flow_exception_captured():
    client = _FakeKbClient(
        errors={"https://mp.weixin.qq.com/s/x": SwApiError("FETCH_FAILED", "抓取失败")},
    )
    flow = LinkFlow(kb_client=client)
    reply = await flow.run(["https://mp.weixin.qq.com/s/x"])
    assert "入库失败" in reply.text
    assert "FETCH_FAILED" in reply.text


@pytest.mark.asyncio
async def test_link_flow_multiple_mixed():
    client = _FakeKbClient([
        {"ok": True, "title": "第一篇"},
        {"ok": False, "duplicate": True},
        {"ok": True, "title": "第二篇"},
    ])
    flow = LinkFlow(kb_client=client)
    urls = [
        "https://mp.weixin.qq.com/s/1",
        "https://mp.weixin.qq.com/s/2",
        "https://mp.weixin.qq.com/s/3",
    ]
    reply = await flow.run(urls)
    assert "已入库：第一篇" in reply.text
    assert "已存在" in reply.text
    assert "已入库：第二篇" in reply.text
    assert reply.data["ok"] is True  # 全成功或已存在


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_link_flow_busy_not_failure():
    client = _FakeKbClient([{"ok": False, "busy": True, "http_status": 409}])
    flow = LinkFlow(kb_client=client)
    reply = await flow.run(["https://mp.weixin.qq.com/s/a"])
    assert "忙" in reply.text
    assert reply.data["ok"] is True  # busy 不算失败


@pytest.mark.asyncio
async def test_link_flow_dry_run_no_client_call():
    client = _FakeKbClient()
    flow = LinkFlow(kb_client=client, dry_run=True)
    reply = await flow.run(["https://mp.weixin.qq.com/s/a"])
    assert "[演练]" in reply.text
    assert client.calls == []
