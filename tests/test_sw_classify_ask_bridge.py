"""social-worker 统一 /api/sw/classify 与 /api/sw/ask 接入测试（全离线）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from bridge.config import BridgeConfig
from bridge.core.models import Reply  # noqa: F401 - 确保 models 可导入
from bridge.core.pipeline import FileFlow, ImageFlow
from bridge.core.rag import Answerer, Evidence
from bridge.sw_client import SocialWorkClient, SwApiError, use_feishu_open_id

BASE_URL = "http://127.0.0.1:8001"


def _run(coro):
    return asyncio.run(coro)


def test_sw_client_classify_request_and_response() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "kind": "photo",
                "category": "invoice",
                "subdir": "12-发票",
                "confidence": 0.95,
                "source": "decision_llm",
            },
        )

    async def main():
        client = SocialWorkClient(
            BridgeConfig(),
            base_url=BASE_URL,
            token="sk-sw-test",
            transport=httpx.MockTransport(handler),
        )
        async with client:
            with use_feishu_open_id("ou_test_open_id"):
                return await client.classify(
                    kind="photo",
                    filename="发票.jpg",
                    ocr_text="增值税电子普通发票",
                    caption="现场票据",
                    use_decision=True,
                )

    result = _run(main())

    assert result["category"] == "invoice"
    assert result["subdir"] == "12-发票"
    assert result["source"] == "decision_llm"
    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == "/api/sw/classify"
    assert request.headers["authorization"] == "Bearer sk-sw-test"
    assert request.headers["x-feishu-open-id"] == "ou_test_open_id"
    assert request.read().decode("utf-8") == (
        '{"kind":"photo","filename":"发票.jpg","ocr_text":"增值税电子普通发票",'
        '"caption":"现场票据","use_decision":true}'
    )


def test_sw_client_ask_request_and_response() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "answer": "一共有 2 个活动。",
                "sources": [{"title": "活动台账", "snippet": "共 2 个"}],
                "source": "llm",
            },
        )

    async def main():
        client = SocialWorkClient(
            BridgeConfig(),
            base_url=BASE_URL,
            token="sk-sw-test",
            transport=httpx.MockTransport(handler),
        )
        async with client:
            with use_feishu_open_id("ou_ask_open_id"):
                return await client.ask("一共有几个活动？", project="惠民项目")

    result = _run(main())

    assert result["answer"] == "一共有 2 个活动。"
    assert result["sources"][0]["title"] == "活动台账"
    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == "/api/sw/ask"
    assert request.headers["authorization"] == "Bearer sk-sw-test"
    assert request.headers["x-feishu-open-id"] == "ou_ask_open_id"
    assert request.read().decode("utf-8") == (
        '{"question":"一共有几个活动？","project":"惠民项目",'
        '"max_chars":220,"top_k":5}'
    )


class _RemoteClassifyUploader:
    def __init__(self, *, result=None, error: Exception | None = None) -> None:
        self.result = result or {}
        self.error = error
        self.classify_calls: list[dict] = []
        self.activity_calls: list[tuple] = []
        self.photo_calls: list[tuple] = []

    async def classify(self, **kwargs):
        self.classify_calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result

    async def upload_activity_bytes(self, project, activity, filename, data, sub=""):
        self.activity_calls.append((project, activity, filename, data, sub))
        return {"path": f"{sub}/{filename}"}

    async def upload_activity_file(self, project, activity, file_path, sub=""):
        path = Path(file_path)
        self.activity_calls.append((project, activity, path.name, path.read_bytes(), sub))
        return {"path": path.name}

    async def upload_photos(self, project, activity, files, shot_date, **kwargs):
        self.photo_calls.append((project, activity, list(files), shot_date))
        return {"renamed": [item[0] for item in files]}


class _FakeOcr:
    def __init__(self, text: str) -> None:
        self.text = text

    def recognize_text(self, data: bytes) -> str:
        return self.text


def test_image_flow_prefers_remote_category_and_subdir() -> None:
    uploader = _RemoteClassifyUploader(
        result={"category": "material", "subdir": "99-服务端物资"}
    )

    reply = _run(
        ImageFlow(ocr=_FakeOcr("居民议事会合影"), uploader=uploader).run(
            b"img", project="惠民项目", activity="端午活动", shot_date="2026-12-23"
        )
    )

    assert reply.data["category"] == "material"
    assert uploader.classify_calls[0]["kind"] == "photo"
    assert uploader.classify_calls[0]["ocr_text"] == "居民议事会合影"
    assert uploader.activity_calls[-1][4] == "99-服务端物资"
    assert uploader.photo_calls == []


def test_image_flow_falls_back_to_local_rule_on_remote_error() -> None:
    uploader = _RemoteClassifyUploader(error=SwApiError("HTTP_ERROR", "离线"))

    reply = _run(
        ImageFlow(ocr=_FakeOcr("增值税普通发票 价税合计"), uploader=uploader).run(
            b"img", project="惠民项目", activity="端午活动", shot_date="2026-12-23"
        )
    )

    assert reply.data["category"] == "invoice"
    assert uploader.activity_calls[-1][4] == "12-发票"


def test_file_flow_prefers_remote_subdir() -> None:
    uploader = _RemoteClassifyUploader(result={"subdir": "07-服务端文档"})

    _run(
        FileFlow(uploader=uploader).run(
            "未知材料.pdf", b"pdf", project="惠民项目", activity="端午活动"
        )
    )

    assert uploader.classify_calls[0]["kind"] == "document"
    assert uploader.classify_calls[0]["filename"] == "未知材料.pdf"
    assert uploader.activity_calls == [
        ("惠民项目", "端午活动", "未知材料.pdf", b"pdf", "07-服务端文档")
    ]


def test_file_flow_falls_back_to_local_rule_on_remote_error() -> None:
    uploader = _RemoteClassifyUploader(error=RuntimeError("boom"))

    _run(
        FileFlow(uploader=uploader).run(
            "义诊签到表.pdf", b"pdf", project="惠民项目", activity="端午活动"
        )
    )

    assert uploader.activity_calls[-1][4] == "03-签到表"


class _FakeAskSw:
    def __init__(self, *, result=None, error: Exception | None = None) -> None:
        self.result = result or {}
        self.error = error
        self.calls: list[dict] = []

    async def ask(self, question, *, project="", max_chars=220, top_k=5):
        self.calls.append(
            {
                "question": question,
                "project": project,
                "max_chars": max_chars,
                "top_k": top_k,
            }
        )
        if self.error is not None:
            raise self.error
        return self.result


class _FakeLlm:
    def __init__(self, *, ready: bool) -> None:
        self.ready = ready

    async def chat(self, messages):  # pragma: no cover - 本组用例不应调用
        raise AssertionError("不应调用本地 LLM")


class _FakeRetriever:
    def __init__(self, sw, *, fail: bool = False) -> None:
        self.sw = sw
        self.fail = fail
        self.evidence_calls = 0

    async def evidence(self, question, *, project=None):
        self.evidence_calls += 1
        if self.fail:
            raise AssertionError("服务端问答成功时不应走本地检索")
        return Evidence(
            summary={"活动数": 1},
            table="活动数=1",
            scope=project,
        )


def test_rag_prefers_remote_ask_when_no_local_llm() -> None:
    sw = _FakeAskSw(
        result={
            "ok": True,
            "answer": "一共 2 个活动。",
            "sources": [{"title": "活动台账", "snippet": "..."}],
            "source": "llm",
        }
    )
    retriever = _FakeRetriever(sw, fail=True)
    answerer = Answerer(_FakeLlm(ready=False), retriever)

    text, evidence = _run(answerer.answer("一共几个活动？", project="惠民项目"))

    assert "一共 2 个活动。" in text
    assert "活动台账" in text
    assert evidence.scope == "惠民项目"
    assert retriever.evidence_calls == 0
    assert sw.calls == [
        {
            "question": "一共几个活动？",
            "project": "惠民项目",
            "max_chars": 220,
            "top_k": 5,
        }
    ]


def test_rag_falls_back_to_local_when_remote_ask_fails() -> None:
    sw = _FakeAskSw(error=SwApiError("HTTP_ERROR", "离线"))
    retriever = _FakeRetriever(sw)
    answerer = Answerer(_FakeLlm(ready=False), retriever)

    text, evidence = _run(answerer.answer("一共几个活动？", project="惠民项目"))

    assert "未配置大模型" in text
    assert "活动数=1" in text
    assert evidence.table == "活动数=1"
    assert retriever.evidence_calls == 1
