"""图片/文件流水线、分发与 Runner 测试（离线，假 ocr / 假 uploader）。"""

from __future__ import annotations

import asyncio
import json
import functools
from pathlib import Path

import pytest

from bridge.adapters.base import Adapter
from bridge.core.models import InboundMessage, Media
from bridge.core.pipeline import FileFlow, ImageFlow
from bridge.core.runner import Runner, build_handler
from bridge.core.sessions import SessionStore


def run_async(fn):
    """本仓库没装 pytest-asyncio，用同步包装跑协程测试（与现有测试一致）。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class FakeOcr:
    def __init__(self, text: str = "现场走访 签到表") -> None:
        self.text = text
        self.calls: list[bytes] = []

    def recognize_text(self, data: bytes) -> str:
        self.calls.append(data)
        return self.text


class FakeUploader:
    def __init__(self) -> None:
        self.photo_calls: list[dict] = []
        self.activity_calls: list[tuple] = []
        self.project_calls: list[tuple] = []

    async def upload_photos(
        self,
        project: str,
        activity: str,
        files,
        shot_date: str,
        scene: str = "",
        note: str = "",
        allow_duplicate: bool = False,
        compress: bool = True,
    ) -> dict:
        self.photo_calls.append(
            {
                "project": project,
                "activity": activity,
                "files": list(files),
                "shot_date": shot_date,
            }
        )
        return {"renamed": [item[0] for item in files]}

    async def upload_activity_file(
        self, project: str, activity: str, file_path: str, sub: str = ""
    ) -> dict:
        path = Path(file_path)
        self.activity_calls.append(
            (project, activity, path.name, path.read_bytes(), sub)
        )
        return {"path": path.name}

    async def upload_project_file(self, project: str, file_path: str) -> dict:
        path = Path(file_path)
        self.project_calls.append((project, path.name, path.read_bytes()))
        return {"path": path.name}


# ---------------------------------------------------------------------------
# ImageFlow
# ---------------------------------------------------------------------------


@run_async
async def test_image_flow_dry_run_does_not_upload() -> None:
    ocr = FakeOcr()
    uploader = FakeUploader()
    flow = ImageFlow(ocr=ocr, uploader=uploader, dry_run=True)

    reply = await flow.run(
        b"jpeg-bytes", project="惠民项目", activity="走访", shot_date="2026-12-06"
    )

    assert reply.text.startswith("[演练] 将入库：")
    assert "2026-12-06_现场走访 签到表.jpg" in reply.text
    assert "识别文字：现场走访 签到表" in reply.text
    assert ocr.calls == [b"jpeg-bytes"]
    assert uploader.photo_calls == []


@run_async
async def test_image_flow_uploads_renamed_file() -> None:
    uploader = FakeUploader()
    flow = ImageFlow(ocr=FakeOcr("签到表"), uploader=uploader)

    reply = await flow.run(
        b"jpeg-bytes", project="惠民项目", activity="走访", shot_date="2026-12-06"
    )

    assert reply.text.startswith("已入库：2026-12-06_签到表.jpg")
    assert "识别文字：签到表" in reply.text
    assert "项目：惠民项目" in reply.text
    assert "活动：走访" in reply.text

    call = uploader.photo_calls[0]
    assert call["project"] == "惠民项目"
    assert call["activity"] == "走访"
    assert call["shot_date"] == "2026-12-06"
    name, content, content_type = call["files"][0]
    assert name == "2026-12-06_签到表.jpg"
    assert content == b"jpeg-bytes"
    assert content_type == "image/jpeg"


@run_async
async def test_image_flow_empty_ocr_uses_fallback_name() -> None:
    flow = ImageFlow(ocr=FakeOcr(""), uploader=FakeUploader())

    reply = await flow.run(
        b"x", project="P", activity="A", shot_date="2026-12-06"
    )

    # 没认到字时用「项目 + 活动」兜底，而不是无意义的「图片」
    assert "2026-12-06_P A.jpg" in reply.text
    assert "识别文字：（无）" in reply.text


# ---------------------------------------------------------------------------
# FileFlow
# ---------------------------------------------------------------------------


@run_async
async def test_file_flow_rejects_unknown_extension() -> None:
    uploader = FakeUploader()
    flow = FileFlow(uploader=uploader)

    reply = await flow.run(
        "病毒.exe", b"x", project="P", activity="A"
    )

    assert reply.text == "不支持的文件类型：.exe"
    # 文档不猜编号，统一进「13-其他佐证」
    assert uploader.activity_calls == []
    assert uploader.project_calls == []


@run_async
async def test_file_flow_rejects_missing_extension() -> None:
    flow = FileFlow(uploader=FakeUploader())

    reply = await flow.run("README", b"x", project="P", activity=None)

    assert reply.text.startswith("不支持的文件类型：")


@run_async
async def test_file_flow_with_activity_uploads_to_activity_dir() -> None:
    uploader = FakeUploader()
    flow = FileFlow(uploader=uploader)

    reply = await flow.run(
        "签到表.xlsx", b"xlsx-bytes", project="惠民", activity="端午活动"
    )

    assert "文档已入库：签到表.xlsx" in reply.text
    assert "活动：端午活动" in reply.text
    # v2.1 智能文档分流：「签到表.xlsx」直入 03-签到表
    assert uploader.activity_calls == [
        ("惠民", "端午活动", "签到表.xlsx", b"xlsx-bytes", "03-签到表")
    ]
    assert uploader.project_calls == []


@run_async
async def test_file_flow_without_activity_uploads_to_project_root() -> None:
    uploader = FakeUploader()
    flow = FileFlow(uploader=uploader)

    reply = await flow.run(
        "结项报告.pdf", b"pdf-bytes", project="惠民", activity=None
    )

    assert "位置：项目根" in reply.text
    assert uploader.project_calls == [("惠民", "结项报告.pdf", b"pdf-bytes")]
    # 文档不猜编号，统一进「13-其他佐证」
    assert uploader.activity_calls == []


@run_async
async def test_file_flow_strips_directory_from_filename() -> None:
    uploader = FakeUploader()
    flow = FileFlow(uploader=uploader)

    await flow.run("../../etc/签到表.csv", b"csv", project="P", activity="A")

    assert uploader.activity_calls[0][2] == "签到表.csv"


@run_async
async def test_file_flow_dry_run_does_not_upload() -> None:
    uploader = FakeUploader()
    flow = FileFlow(uploader=uploader, dry_run=True)

    reply = await flow.run("签到表.docx", b"x", project="P", activity="A")

    assert reply.text.startswith("[演练] 将入库：")
    assert "签到表.docx" in reply.text
    # 文档不猜编号，统一进「13-其他佐证」
    assert uploader.activity_calls == []


# ---------------------------------------------------------------------------
# build_handler 分发
# ---------------------------------------------------------------------------


def _store(
    tmp_path: Path, project: str | None = "惠民", activity: str | None = "走访"
) -> SessionStore:
    return SessionStore(
        str(tmp_path / "state.json"),
        default_project=project,
        default_activity=activity,
    )


def _msg(
    text: str | None = None, media: list[Media] | None = None
) -> InboundMessage:
    return InboundMessage(
        adapter="feishu",
        chat_id="oc_1",
        chat_type="p2p",
        sender_id="ou_1",
        message_id="om_1",
        text=text,
        media=list(media or []),
    )


def _handler(store: SessionStore, *, ocr=None, uploader=None, dry_run=False, download=None):
    return build_handler(
        sessions=store,
        ocr=ocr or FakeOcr(),
        uploader=uploader or FakeUploader(),
        dry_run=dry_run,
        download=download,
    )


@run_async
async def test_handler_image_uses_downloader_and_pipeline(tmp_path: Path) -> None:
    uploader = FakeUploader()
    handler = _handler(
        _store(tmp_path),
        uploader=uploader,
        download=lambda adapter, media: b"jpeg-bytes",
    )

    reply = await handler(_msg(media=[Media(kind="image", key="img_1")]))

    assert reply is not None
    assert reply.text.startswith("已入库：")
    assert uploader.photo_calls[0]["files"][0][1] == b"jpeg-bytes"


@run_async
async def test_handler_accepts_download_hook_in_raw(tmp_path: Path) -> None:
    handler = _handler(_store(tmp_path))
    message = _msg(media=[Media(kind="image", key="img_1")])
    message.raw["download"] = lambda media: b"from-raw"

    reply = await handler(message)

    assert reply is not None
    assert "已入库：" in reply.text


@run_async
async def test_handler_sets_project(tmp_path: Path) -> None:
    store = _store(tmp_path)
    handler = _handler(store)

    reply = await handler(_msg("项目 新项目"))

    assert reply is not None
    assert "项目已设为：新项目" in reply.text
    assert store.get("feishu", "oc_1").project == "新项目"


@run_async
async def test_handler_sets_activity(tmp_path: Path) -> None:
    store = _store(tmp_path)
    handler = _handler(store)

    reply = await handler(_msg("活动：第二期"))

    assert reply is not None
    assert "活动已设为：第二期" in reply.text
    assert store.get("feishu", "oc_1").activity == "第二期"


@run_async
async def test_handler_status(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_project("feishu", "oc_1", "A")
    store.set_activity("feishu", "oc_1", "B")
    handler = _handler(store)

    reply = await handler(_msg("状态"))

    assert reply is not None
    assert reply.text == "项目：A\n活动：B"


@run_async
async def test_handler_fallback_is_help(tmp_path: Path) -> None:
    handler = _handler(_store(tmp_path))

    reply = await handler(_msg("今天天气不错"))

    assert reply is not None
    assert "没看懂" in reply.text
    assert "可用指令" in reply.text


@run_async
async def test_handler_image_without_activity_is_refused(tmp_path: Path) -> None:
    handler = _handler(
        _store(tmp_path, activity=None),
        download=lambda adapter, media: b"x",
    )

    reply = await handler(_msg(media=[Media(kind="image", key="img_1")]))

    assert reply is not None
    assert "还没选好归属" in reply.text


@run_async
async def test_handler_file_without_project_is_refused(tmp_path: Path) -> None:
    handler = _handler(
        _store(tmp_path, project=None),
        download=lambda adapter, media: b"x",
    )

    reply = await handler(
        _msg(media=[Media(kind="file", key="file_1", name="a.pdf")])
    )

    assert reply is not None
    assert "还没选项目" in reply.text


@run_async
async def test_handler_never_raises(tmp_path: Path) -> None:
    class BoomOcr:
        def recognize_text(self, data: bytes) -> str:
            raise ValueError("识别炸了")

    handler = _handler(
        _store(tmp_path),
        ocr=BoomOcr(),
        download=lambda adapter, media: b"x",
    )

    reply = await handler(_msg(media=[Media(kind="image", key="img_1")]))

    assert reply is not None
    assert reply.text.startswith("处理失败：ValueError")


@run_async
async def test_handler_without_downloader_returns_failure(tmp_path: Path) -> None:
    handler = _handler(_store(tmp_path))

    reply = await handler(_msg(media=[Media(kind="image", key="img_1")]))

    assert reply is not None
    assert reply.text.startswith("处理失败：RuntimeError")


@run_async
async def test_handler_dry_run_prefix(tmp_path: Path) -> None:
    handler = _handler(
        _store(tmp_path),
        dry_run=True,
        download=lambda adapter, media: b"x",
    )

    reply = await handler(_msg(media=[Media(kind="image", key="img_1")]))

    assert reply is not None
    assert reply.text.startswith("[演练] 将入库：")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class FlakyAdapter(Adapter):
    name = "flaky"

    def __init__(self) -> None:
        self.starts = 0
        self.stopped = False
        self._block = asyncio.Event()

    async def start(self, handler, on_action=None) -> None:
        self.starts += 1
        if self.starts == 1:
            raise RuntimeError("第一次启动就崩")
        await self._block.wait()

    async def stop(self) -> None:
        self.stopped = True
        self._block.set()

    async def send_text(self, chat_id: str, text: str) -> None:
        return None

    async def download(self, media: Media) -> bytes:
        return b""


@run_async
async def test_runner_restarts_crashed_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Runner, "RESTART_DELAY", 0.01)
    adapter = FlakyAdapter()
    runner = Runner([adapter], _handler(_store(tmp_path)))

    task = asyncio.create_task(runner.run())
    for _ in range(200):
        if adapter.starts >= 2:
            break
        await asyncio.sleep(0.01)

    assert adapter.starts >= 2

    await runner.stop()
    await asyncio.wait_for(task, timeout=2)
    assert adapter.stopped


@run_async
async def test_runner_stop_is_idempotent(tmp_path: Path) -> None:
    adapter = FlakyAdapter()
    adapter.starts = 1
    runner = Runner([adapter], _handler(_store(tmp_path)))

    await runner.stop()
    await runner.stop()

    assert adapter.stopped


# ---------------------------------------------------------------------------
# 回复卡片（核心给 card，适配器负责发；失败退回 text）
# ---------------------------------------------------------------------------


@run_async
async def test_handler_status_returns_card(tmp_path: Path) -> None:
    handler = _handler(_store(tmp_path, project="花都", activity="走访"))

    reply = await handler(_msg("状态"))

    assert reply is not None
    assert reply.card is not None
    assert reply.card["schema"] == "2.0"
    assert "花都" in json.dumps(reply.card, ensure_ascii=False)
    assert reply.text  # 必须有文本兜底


@run_async
async def test_handler_upload_returns_card_with_result(tmp_path: Path) -> None:
    handler = _handler(_store(tmp_path), download=lambda adapter, media: b"jpeg")

    reply = await handler(_msg(media=[Media(kind="image", key="img_1")]))

    assert reply is not None
    assert reply.card is not None
    assert reply.data["kind"] == "image"
    assert reply.data["ok"] is True
    assert reply.data["renamed"].endswith(".jpg")


@run_async
async def test_handler_missing_activity_returns_problem_card(tmp_path: Path) -> None:
    handler = _handler(
        _store(tmp_path, project="花都", activity=None),
        download=lambda adapter, media: b"jpeg",
    )

    reply = await handler(_msg(media=[Media(kind="image", key="img_1")]))

    assert reply is not None
    assert reply.card is not None
    assert "还不能入库" in json.dumps(reply.card, ensure_ascii=False)
    assert "还没选好归属" in reply.text


@run_async
async def test_handler_unknown_text_returns_help_card(tmp_path: Path) -> None:
    handler = _handler(_store(tmp_path))

    reply = await handler(_msg("今天天气不错"))

    assert reply is not None
    assert reply.card is not None
    assert "指令速查" in json.dumps(reply.card, ensure_ascii=False)


class _DupUploader:
    """第一次撞 DUPLICATE_BATCH，第二次（带 allow_duplicate）成功。"""

    def __init__(self):
        self.calls: list[dict] = []

    async def upload_photos(self, project, activity, files, shot_date, **kwargs):
        self.calls.append({"project": project, "kwargs": dict(kwargs), "files": files})
        if not kwargs.get("allow_duplicate"):
            raise RuntimeError("SwApiError: [DUPLICATE_BATCH] 24 小时内已上传过同批次 (HTTP 409)")
        return {"saved": 1, "skipped": 0, "paths": ["x.jpg"]}


@run_async
async def test_image_flow_retries_when_duplicate_batch(tmp_path):
    uploader = _DupUploader()
    flow = ImageFlow(ocr=FakeOcr("会议记录"), uploader=uploader)

    reply = await flow.run(
        b"img", shot_date="2026-12-07", project="惠民", activity="01-走访调研-第一期"
    )

    assert len(uploader.calls) == 2
    assert uploader.calls[0]["kwargs"] == {}
    assert uploader.calls[1]["kwargs"] == {"allow_duplicate": True}
    assert reply.data["ok"] is True
    assert "已入库" in reply.text


@run_async
async def test_image_flow_does_not_retry_other_errors(tmp_path):
    class _Boom:
        async def upload_photos(self, *a, **kw):
            raise RuntimeError("SwApiError: [VALIDATION] 活动不存在 (HTTP 400)")

    flow = ImageFlow(ocr=FakeOcr("会议记录"), uploader=_Boom())
    try:
        await flow.run(b"img", shot_date="2026-12-07", project="惠民", activity="x")
    except RuntimeError as exc:
        assert "VALIDATION" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("应当抛出")
