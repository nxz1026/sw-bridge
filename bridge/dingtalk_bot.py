"""钉钉机器人：Stream 模式收单聊图片/文档，OCR 改名后写入社工工作台。

入口：
    .venv/bin/python -m bridge.dingtalk_bot

环境变量：
    DINGTALK_APP_KEY     企业内部应用 AppKey（clientId）
    DINGTALK_APP_SECRET  企业内部应用 AppSecret（clientSecret）
    DINGTALK_ROBOT_CODE  机器人 robotCode
    SW_API_BASE          社工 API 地址，默认 http://127.0.0.1:8001
    SW_ADMIN_TOKEN       社工 API 的 admin token
    BRIDGE_CONFIG        可选，bridge_config.json 路径

单聊里先发一条上下文指令，再发图片/文件：

    项目 惠民社区保障资金项目 活动 01-走访调研-第一期
    项目 惠民社区保障资金项目          # 只切项目，活动保持
    活动 01-走访调研-第一期            # 只切活动
    状态                               # 看当前上下文
    帮助

图片走 OCR 改名为「日期_识别文字.jpg」后进活动相册；
文档按扩展名走活动目录（有活动）或项目目录。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from dingtalk_stream import (
    AckMessage,
    ChatbotHandler,
    ChatbotMessage,
    Credential,
    DingTalkStreamClient,
)

from .naming import make_photo_name
from .ocr import OcrEngine
from .sw_client import SocialWorkClient, SwApiError

log = logging.getLogger("sw.dingtalk")

OAPI = "https://api.dingtalk.com"
DOC_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv", ".zip"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".gif"}


class DingTalkError(Exception):
    """钉钉接口或网络错误。"""


@dataclass
class Session:
    """一个人的上传上下文。"""

    project: str = ""
    activity: str = ""

    def describe(self) -> str:
        if not self.project:
            return "还没选项目，先发「项目 <项目名>」"
        if not self.activity:
            return f"项目：{self.project}\n活动：未设置（发「活动 <活动名>」）"
        return f"项目：{self.project}\n活动：{self.activity}"


class DingTalkApi:
    """最小钉钉服务端 API：access_token / 下载消息文件 / 发群消息。"""

    def __init__(self, app_key: str, app_secret: str, robot_code: str, *, timeout: float = 60.0):
        self.app_key = app_key
        self.app_secret = app_secret
        self.robot_code = robot_code
        self._token = ""
        self._token_deadline = 0.0
        self._client = httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def token(self) -> str:
        if self._token and time.time() < self._token_deadline:
            return self._token
        try:
            resp = await self._client.post(
                f"{OAPI}/v1.0/oauth2/accessToken",
                json={"appKey": self.app_key, "appSecret": self.app_secret},
            )
        except httpx.HTTPError as exc:
            raise DingTalkError(f"取 access_token 失败：{exc}") from exc
        if resp.status_code != 200:
            raise DingTalkError(f"取 access_token 失败 HTTP {resp.status_code}：{resp.text[:200]}")
        data = resp.json()
        self._token = data["accessToken"]
        # 提前 5 分钟过期，避免边界
        self._token_deadline = time.time() + int(data.get("expireIn", 7200)) - 300
        return self._token

    async def download_url(self, download_code: str) -> str:
        try:
            resp = await self._client.post(
                f"{OAPI}/v1.0/robot/messageFiles/download",
                headers={"x-acs-dingtalk-access-token": await self.token()},
                json={"downloadCode": download_code, "robotCode": self.robot_code},
            )
        except httpx.HTTPError as exc:
            raise DingTalkError(f"换下载链接失败：{exc}") from exc
        if resp.status_code != 200:
            raise DingTalkError(f"换下载链接失败 HTTP {resp.status_code}：{resp.text[:200]}")
        return resp.json()["downloadUrl"]

    async def download(self, download_code: str) -> bytes:
        url = await self.download_url(download_code)
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError as exc:
            raise DingTalkError(f"下载文件失败：{exc}") from exc
        if resp.status_code != 200:
            raise DingTalkError(f"下载文件失败 HTTP {resp.status_code}")
        return resp.content

    async def send_group_markdown(self, open_conversation_id: str, title: str, text: str) -> dict:
        """机器人往群里发 Markdown 通知。"""
        try:
            resp = await self._client.post(
                f"{OAPI}/v1.0/robot/groupMessages/send",
                headers={"x-acs-dingtalk-access-token": await self.token()},
                json={
                    "msgKey": "sampleMarkdown",
                    "msgParam": json.dumps(
                        {"title": title, "text": text}, ensure_ascii=False
                    ),
                    "openConversationId": open_conversation_id,
                    "robotCode": self.robot_code,
                },
            )
        except httpx.HTTPError as exc:
            raise DingTalkError(f"发群消息失败：{exc}") from exc
        if resp.status_code != 200:
            raise DingTalkError(f"发群消息失败 HTTP {resp.status_code}：{resp.text[:200]}")
        return resp.json()


class SwBotHandler(ChatbotHandler):
    """收到单聊/群聊消息 → 下载 → OCR/改名 → 上传社工工作台。"""

    def __init__(self, api: DingTalkApi, sw: SocialWorkClient, *, default_project: str = "", default_activity: str = ""):
        super().__init__()
        self.api = api
        self.sw = sw
        self.ocr = OcrEngine()
        self.sessions: dict[str, Session] = {}
        self.default_project = default_project
        self.default_activity = default_activity
        self.logger = log

    # ── 上下文 ────────────────────────────────────────────
    def session_of(self, msg: ChatbotMessage) -> Session:
        key = msg.sender_staff_id or msg.sender_id or msg.chatbot_user_id or "unknown"
        sess = self.sessions.get(key)
        if sess is None:
            sess = Session(project=self.default_project, activity=self.default_activity)
            self.sessions[key] = sess
        return sess

    # ── 入口 ──────────────────────────────────────────────
    async def process(self, callback):
        msg = ChatbotMessage.from_dict(callback.data)
        try:
            await self.dispatch(msg, callback.data)
        except SwApiError as exc:
            await self.reply(f"上传失败：{exc.code} {exc.message}", msg)
        except DingTalkError as exc:
            await self.reply(f"钉钉接口出错：{exc}", msg)
        except Exception as exc:  # noqa: BLE001 - 机器人不能让异常终止进程
            self.logger.exception("处理消息失败")
            await self.reply(f"处理失败：{type(exc).__name__}: {exc}", msg)
        return AckMessage.STATUS_OK, "OK"

    async def dispatch(self, msg: ChatbotMessage, raw: dict) -> None:
        msgtype = raw.get("msgtype") or msg.message_type
        if msgtype == "text":
            await self.on_text(msg)
        elif msgtype == "picture":
            await self.on_picture(msg, raw)
        elif msgtype == "file":
            await self.on_file(msg, raw)
        else:
            await self.reply(f"暂不支持 {msgtype} 消息，目前支持文字、图片、文档。", msg)

    # ── 文字指令 ──────────────────────────────────────────
    async def on_text(self, msg: ChatbotMessage) -> None:
        text = (msg.text.content if msg.text else "").strip()
        sess = self.session_of(msg)

        m = re.match(r"^(?:项目|project)\s*[:：]?\s*(.+)$", text, re.I)
        if m:
            sess.project = m.group(1).strip()
            await self.reply(f"已切换项目：{sess.project}\n\n{sess.describe()}", msg)
            return

        m = re.match(r"^(?:活动|activity)\s*[:：]?\s*(.+)$", text, re.I)
        if m:
            sess.activity = m.group(1).strip()
            await self.reply(f"已切换活动：{sess.activity}\n\n{sess.describe()}", msg)
            return

        if text in {"状态", "status", "/status"}:
            await self.reply(sess.describe(), msg)
            return

        if text in {"帮助", "help", "/help", "?", "？"}:
            await self.reply(
                "用法：\n"
                "1. 发「项目 惠民社区保障资金项目」选定项目\n"
                "2. 发「活动 01-走访调研-第一期」选定活动\n"
                "3. 直接发图片（自动 OCR 改名后进活动相册）或文档（进活动/项目目录）\n"
                "4. 发「状态」查看当前上下文",
                msg,
            )
            return

        await self.reply(f"收到：{text[:50]}\n\n{sess.describe()}", msg)

    # ── 图片 ──────────────────────────────────────────────
    async def on_picture(self, msg: ChatbotMessage, raw: dict) -> None:
        sess = self.session_of(msg)
        if not sess.project or not sess.activity:
            await self.reply(f"还没选好归属，图片不能入库。\n\n{sess.describe()}", msg)
            return

        content = raw.get("content") or {}
        code = content.get("downloadCode") or content.get("pictureDownloadCode")
        if not code:
            await self.reply("图片消息里没有 downloadCode，无法下载。", msg)
            return

        data = await self.api.download(code)
        shot_date = time.strftime("%Y-%m-%d")
        text = self.ocr.recognize_text(data)
        name = make_photo_name(text, shot_date, ext=".jpg")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / name
            path.write_bytes(data)
            result = await self.sw.upload_photos(
                project=sess.project, activity=sess.activity, files=[path], shot_date=shot_date
            )

        saved = result.get("saved", 0) if isinstance(result, dict) else 0
        if saved:
            await self.reply(f"已入库：{name}\n项目：{sess.project}\n活动：{sess.activity}", msg)
        else:
            await self.reply(f"服务端跳过（可能重复）：{name}", msg)

    # ── 文档 ──────────────────────────────────────────────
    async def on_file(self, msg: ChatbotMessage, raw: dict) -> None:
        sess = self.session_of(msg)
        if not sess.project:
            await self.reply(f"还没选项目，文档不能入库。\n\n{sess.describe()}", msg)
            return

        content = raw.get("content") or {}
        code = content.get("downloadCode")
        filename = content.get("fileName") or "未命名文件"
        if not code:
            await self.reply("文件消息里没有 downloadCode，无法下载。", msg)
            return

        ext = Path(filename).suffix.lower()
        if ext not in DOC_EXT:
            await self.reply(f"暂不处理 {ext or '无扩展名'} 文件，支持：{', '.join(sorted(DOC_EXT))}", msg)
            return

        data = await self.api.download(code)
        safe = re.sub(r'[\\/:*?"<>|]', "_", filename)[:120]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / safe
            path.write_bytes(data)
            if sess.activity:
                result = await self.sw.upload_activity_file(sess.project, sess.activity, str(path))
            else:
                result = await self.sw.upload_project_file(sess.project, str(path))

        await self.reply(f"文档已入库：{safe}\n项目：{sess.project}\n活动：{sess.activity or '（项目根）'}", msg)

    # ── 回复 ──────────────────────────────────────────────
    async def reply(self, text: str, msg: ChatbotMessage) -> None:
        # reply_text 内部用 requests 同步 POST，丢线程池避免卡住 Stream 事件循环
        try:
            await asyncio.to_thread(self.reply_text, text, msg)
        except Exception:  # noqa: BLE001
            self.logger.exception("回复失败")


def build_client() -> tuple[DingTalkStreamClient, SwBotHandler]:
    app_key = os.environ.get("DINGTALK_APP_KEY", "").strip()
    app_secret = os.environ.get("DINGTALK_APP_SECRET", "").strip()
    robot_code = os.environ.get("DINGTALK_ROBOT_CODE", "").strip()
    missing = [k for k, v in [
        ("DINGTALK_APP_KEY", app_key),
        ("DINGTALK_APP_SECRET", app_secret),
        ("DINGTALK_ROBOT_CODE", robot_code),
    ] if not v]
    if missing:
        raise SystemExit(f"缺少环境变量：{', '.join(missing)}")

    api = DingTalkApi(app_key, app_secret, robot_code)
    sw = SocialWorkClient(
        base_url=os.environ.get("SW_API_BASE", "http://127.0.0.1:8001"),
        token=os.environ.get("SW_ADMIN_TOKEN", ""),
    )
    handler = SwBotHandler(
        api,
        sw,
        default_project=os.environ.get("DINGTALK_DEFAULT_PROJECT", ""),
        default_activity=os.environ.get("DINGTALK_DEFAULT_ACTIVITY", ""),
    )
    client = DingTalkStreamClient(Credential(app_key, app_secret))
    client.register_callback_handler(ChatbotMessage.TOPIC, handler)
    return client, handler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    client, _ = build_client()
    log.info("钉钉 Stream 已启动，等待消息……")
    client.start_forever()


if __name__ == "__main__":
    main()
