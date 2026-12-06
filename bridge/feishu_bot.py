"""飞书机器人：轮询单聊消息收图片/文档，OCR 改名后写入社工工作台。

为什么是轮询而不是长连接：飞书一个应用同时只允许一条长连接（event bus），
本机 DSH 自己已经占用（`lark-cli event consume` 会报
`another event bus is already connected to this app`）。因此这里改用
`im +chat-messages-list` 定时拉取新消息，能力等价，且不干扰 DSH。

入口：
    .venv/bin/python -m bridge.feishu_bot bind --staff ou_xxx
    .venv/bin/python -m bridge.feishu_bot notify --chat oc_xxx --text "..."
    .venv/bin/python -m bridge.feishu_bot poll        # 常驻
    .venv/bin/python -m bridge.feishu_bot poll --once  # 跑一轮（调试）

环境变量：
    SW_API_BASE             社工 API 地址，默认 http://127.0.0.1:8001
    SW_ADMIN_TOKEN          社工 API 的 admin token
    FEISHU_STAFF_IDS        逗号分隔的 open_id，首次 bind 后其单聊 chat_id 会缓存
    FEISHU_CHATS            逗号分隔的 chat_id，额外要轮询的会话（如群）
    FEISHU_NOTIFY_CHAT      群通知默认发往的 chat_id
    FEISHU_POLL_INTERVAL    轮询间隔秒，默认 5
    FEISHU_STATE            状态文件，默认 ~/.cache/sw-feishu-bot/state.json
    BRIDGE_DEFAULT_PROJECT  / BRIDGE_DEFAULT_ACTIVITY  默认上传归属

单聊里先发一条上下文指令，再发图片/文件：

    项目 惠民社区保障资金项目 活动 01-走访调研-第一期
    项目 惠民社区保障资金项目          # 只切项目，活动保持
    活动 01-走访调研-第一期            # 只切活动
    状态                               # 看当前上下文
    帮助
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .naming import make_photo_name
from .ocr import OcrEngine
from .sw_client import SocialWorkClient, SwApiError

log = logging.getLogger("sw.feishu")

LARK_CLI = os.environ.get(
    "LARK_CLI",
    "/home/ubuntu/.dsh/profiles/web/node_modules/@larksuite/cli/bin/lark-cli",
)

DOC_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv", ".zip"}

# [Image: img_v3_xxx]  或  [图片: img_v3_xxx]
IMAGE_RE = re.compile(r"\[(?:Image|图片)\s*:\s*(img_[A-Za-z0-9_\-]+)\]", re.I)
FILE_RE = re.compile(r'<file\s+key="(file_[A-Za-z0-9_\-]+)"\s+name="([^"]*)"')
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


class FeishuError(Exception):
    """lark-cli 调用失败。"""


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


def parse_image_key(content: str) -> str | None:
    m = IMAGE_RE.search(content or "")
    return m.group(1) if m else None


def parse_file(content: str) -> tuple[str, str] | None:
    m = FILE_RE.search(content or "")
    if not m:
        return None
    return m.group(1), m.group(2) or "未命名文件"


def date_of(create_time: str) -> str:
    m = DATE_RE.match((create_time or "").strip())
    if m:
        return m.group(1)
    import time as _time

    return _time.strftime("%Y-%m-%d")


class LarkCli:
    """lark-cli 的最小异步封装（全部走 --json）。"""

    def __init__(self, cli: str = LARK_CLI, *, timeout: float = 90.0, as_identity: str = "bot"):
        self.cli = cli
        self.timeout = timeout
        self.as_identity = as_identity

    async def run(self, *args: str) -> dict:
        cmd = [self.cli, *args, "--json"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        except FileNotFoundError as exc:
            raise FeishuError(f"找不到 lark-cli：{self.cli}") from exc
        except asyncio.TimeoutError as exc:
            raise FeishuError(f"lark-cli 超时：{' '.join(args[:3])}") from exc

        text = out.decode("utf-8", "replace").strip()
        if not text:
            detail = err.decode("utf-8", "replace").strip()[:300]
            raise FeishuError(f"lark-cli 无输出（{proc.returncode}）：{detail}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise FeishuError(f"lark-cli 输出不是 JSON：{text[:300]}") from exc

        if not payload.get("ok"):
            error = payload.get("error") or {}
            raise FeishuError(
                f"{error.get('message') or 'lark-cli 调用失败'}"
                f"（{error.get('type')}/{error.get('subtype') or error.get('code')}）"
            )
        return payload.get("data") or {}

    # ── 消息 ──────────────────────────────────────────────
    async def list_messages(self, chat_id: str, *, page_size: int = 20, order: str = "desc") -> list[dict]:
        data = await self.run(
            "im", "+chat-messages-list",
            "--as", self.as_identity,
            "--chat-id", chat_id,
            "--order", order,
            "--page-size", str(page_size),
        )
        return list(data.get("messages") or [])

    async def download(self, message_id: str, file_key: str, kind: str, dest: str) -> str:
        data = await self.run(
            "im", "+messages-resources-download",
            "--as", self.as_identity,
            "--message-id", message_id,
            "--file-key", file_key,
            "--type", kind,
            "--output", dest,
        )
        return data.get("saved_path") or dest

    async def reply(self, message_id: str, text: str) -> None:
        await self.run(
            "im", "+messages-reply",
            "--as", self.as_identity,
            "--message-id", message_id,
            "--text", text,
        )

    async def send_text(self, chat_id: str, text: str) -> dict:
        return await self.run(
            "im", "+messages-send",
            "--as", self.as_identity,
            "--chat-id", chat_id,
            "--text", text,
        )

    async def send_to_user(self, open_id: str, text: str) -> dict:
        return await self.run(
            "im", "+messages-send",
            "--as", self.as_identity,
            "--user-id", open_id,
            "--text", text,
        )

    async def send_markdown(self, chat_id: str, markdown: str) -> dict:
        return await self.run(
            "im", "+messages-send",
            "--as", self.as_identity,
            "--chat-id", chat_id,
            "--markdown", markdown,
        )


class FeishuSwBot:
    """拉取新消息 → 下载 → OCR/改名 → 上传社工工作台。"""

    def __init__(
        self,
        cli: LarkCli,
        sw: SocialWorkClient,
        *,
        chats: Iterable[str] = (),
        state_path: str | Path | None = None,
        default_project: str = "",
        default_activity: str = "",
        ocr: OcrEngine | None = None,
        dry_run: bool = False,
    ):
        self.cli = cli
        self.sw = sw
        self.ocr = ocr or OcrEngine()
        self.chats = [c for c in chats if c]
        self.state_path = Path(
            state_path or os.environ.get("FEISHU_STATE", str(Path.home() / ".cache/sw-feishu-bot/state.json"))
        )
        self.sessions: dict[str, Session] = {}
        self.default_project = default_project
        self.default_activity = default_activity
        self.dry_run = dry_run
        self._state: dict[str, Any] = {"chats": {}, "chats_meta": {}}
        self.load_state()

    # ── 状态 ──────────────────────────────────────────────
    def load_state(self) -> None:
        try:
            raw = json.loads(self.state_path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            self._state["chats"] = {str(k): int(v) for k, v in (raw.get("chats") or {}).items() if _is_int(v)}
            self._state["chats_meta"] = dict(raw.get("chats_meta") or {})

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.state_path)

    def register_chat(self, chat_id: str, *, baseline: bool = True, position: int | None = None) -> None:
        """把会话纳入轮询；baseline=True 时把现有历史标记为已读，避免重复入库。"""
        if chat_id in self._state["chats"]:
            return
        self._state["chats"][chat_id] = position if position is not None else (0 if not baseline else 0)
        if chat_id not in self.chats:
            self.chats.append(chat_id)

    # ── 轮询 ──────────────────────────────────────────────
    async def poll_once(self) -> int:
        processed = 0
        for chat_id in list(self.chats):
            try:
                messages = await self.cli.list_messages(chat_id, page_size=20, order="desc")
            except FeishuError as exc:
                log.warning("拉取会话 %s 失败：%s", chat_id, exc)
                continue
            fresh = self._fresh(chat_id, messages)
            for msg in sorted(fresh, key=lambda m: int(m.get("message_position") or 0)):
                try:
                    await self.dispatch(msg)
                except SwApiError as exc:
                    await self._safe_reply(msg, f"上传失败：{exc.code} {exc.message}")
                except FeishuError as exc:
                    await self._safe_reply(msg, f"飞书接口出错：{exc}")
                except Exception as exc:  # noqa: BLE001 - 机器人不能因单条消息崩掉
                    log.exception("处理消息失败 %s", msg.get("message_id"))
                    await self._safe_reply(msg, f"处理失败：{type(exc).__name__}: {exc}")
                self._state["chats"][chat_id] = int(msg.get("message_position") or 0)
                processed += 1
            if fresh:
                self.save_state()
        return processed

    def _fresh(self, chat_id: str, messages: list[dict]) -> list[dict]:
        known = int(self._state["chats"].get(chat_id) or 0)
        out = []
        for msg in messages:
            pos = msg.get("message_position")
            if not _is_int(pos) or int(pos) <= known:
                continue
            sender = (msg.get("sender") or {}).get("sender_type")
            if sender == "app":  # 机器人自己发的，不回环
                self._state["chats"][chat_id] = max(int(pos), known)
                continue
            if msg.get("deleted"):
                continue
            out.append(msg)
        return out

    async def run_forever(self, interval: float = 5.0) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:  # noqa: BLE001
                log.exception("轮询异常，继续")
            await asyncio.sleep(interval)

    # ── 分派 ──────────────────────────────────────────────
    async def dispatch(self, msg: dict[str, Any]) -> None:
        msgtype = (msg.get("msg_type") or "").lower()
        content = msg.get("content") or ""
        if msgtype == "image":
            await self.on_image(msg, content)
        elif msgtype == "file":
            await self.on_file(msg, content)
        elif msgtype == "text":
            await self.on_text(msg, content)
        elif msgtype in {"post", "interactive", "audio", "media", "sticker"}:
            await self._safe_reply(msg, f"暂不支持 {msgtype} 消息，请直接发文字、图片或文档。")
        else:
            await self._safe_reply(msg, f"暂不支持 {msgtype or '未知'} 消息。")

    def session_of(self, msg: dict[str, Any]) -> Session:
        chat_id = msg.get("chat_id") or "unknown"
        sess = self.sessions.get(chat_id)
        if sess is None:
            sess = Session(project=self.default_project, activity=self.default_activity)
            self.sessions[chat_id] = sess
        return sess

    async def on_text(self, msg: dict[str, Any], text: str) -> None:
        text = (text or "").strip()
        sess = self.session_of(msg)

        m = re.match(r"^(?:项目|project)\s*[:：]?\s*(.+)$", text, re.I)
        if m:
            sess.project = m.group(1).strip()
            await self._safe_reply(msg, f"已切换项目：{sess.project}\n\n{sess.describe()}")
            return

        m = re.match(r"^(?:活动|activity)\s*[:：]?\s*(.+)$", text, re.I)
        if m:
            sess.activity = m.group(1).strip()
            await self._safe_reply(msg, f"已切换活动：{sess.activity}\n\n{sess.describe()}")
            return

        if text in {"状态", "status", "/status"}:
            await self._safe_reply(msg, sess.describe())
            return

        if text in {"帮助", "help", "/help", "?", "？"}:
            await self._safe_reply(
                msg,
                "用法：\n"
                "1. 发「项目 惠民社区保障资金项目」选定项目\n"
                "2. 发「活动 01-走访调研-第一期」选定活动\n"
                "3. 直接发图片（自动 OCR 改名后进活动相册）或文档（进活动/项目目录）\n"
                "4. 发「状态」查看当前上下文",
            )
            return

        await self._safe_reply(msg, f"收到：{text[:50]}\n\n{sess.describe()}")

    async def on_image(self, msg: dict[str, Any], content: str) -> None:
        sess = self.session_of(msg)
        if not sess.project or not sess.activity:
            await self._safe_reply(msg, f"还没选好归属，图片不能入库。\n\n{sess.describe()}")
            return

        key = parse_image_key(content)
        if not key:
            await self._safe_reply(msg, "图片消息里没有 image_key，无法下载。")
            return

        message_id = msg.get("message_id") or ""
        shot_date = date_of(msg.get("create_time") or "")
        with tempfile.TemporaryDirectory() as tmp:
            raw_path = Path(tmp) / "download.bin"
            await self.cli.download(message_id, key, "image", str(raw_path))
            data = raw_path.read_bytes()
            text = self.ocr.recognize_text(data)
            name = make_photo_name(text, shot_date, ext=".jpg")
            path = Path(tmp) / name
            path.write_bytes(data)
            if self.dry_run:
                await self._safe_reply(
                    msg,
                    f"[演练] 将入库：{name}\n识别文字：{(text or '（无）')[:80]}\n项目：{sess.project}\n活动：{sess.activity}",
                )
                return
            result = await self.sw.upload_photos(
                project=sess.project, activity=sess.activity, files=[path], shot_date=shot_date
            )

        saved = result.get("saved", 0) if isinstance(result, dict) else 0
        if saved:
            await self._safe_reply(msg, f"已入库：{name}\n项目：{sess.project}\n活动：{sess.activity}")
        else:
            await self._safe_reply(msg, f"服务端跳过（可能重复）：{name}")

    async def on_file(self, msg: dict[str, Any], content: str) -> None:
        sess = self.session_of(msg)
        if not sess.project:
            await self._safe_reply(msg, f"还没选项目，文档不能入库。\n\n{sess.describe()}")
            return

        parsed = parse_file(content)
        if not parsed:
            await self._safe_reply(msg, "文件消息里没有 file_key，无法下载。")
            return
        key, filename = parsed

        ext = Path(filename).suffix.lower()
        if ext not in DOC_EXT:
            await self._safe_reply(msg, f"暂不处理 {ext or '无扩展名'} 文件，支持：{', '.join(sorted(DOC_EXT))}")
            return

        message_id = msg.get("message_id") or ""
        safe = re.sub(r'[\\/:*?"<>|]', "_", filename)[:120] or "未命名文件"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / safe
            await self.cli.download(message_id, key, "file", str(path))
            if self.dry_run:
                target = f"{sess.project}/{sess.activity}" if sess.activity else f"{sess.project}/（项目根）"
                await self._safe_reply(msg, f"[演练] 将入库：{safe} → {target}")
                return
            if sess.activity:
                await self.sw.upload_activity_file(sess.project, sess.activity, str(path))
            else:
                await self.sw.upload_project_file(sess.project, str(path))

        await self._safe_reply(
            msg,
            f"文档已入库：{safe}\n项目：{sess.project}\n活动：{sess.activity or '（项目根）'}",
        )

    async def _safe_reply(self, msg: dict[str, Any], text: str) -> None:
        message_id = msg.get("message_id")
        if not message_id:
            return
        try:
            await self.cli.reply(message_id, text)
        except FeishuError:
            log.warning("回复失败 %s", message_id)


def _is_int(value: Any) -> bool:
    try:
        int(value)
        return True
    except (TypeError, ValueError):
        return False


# ── 对外：群通知 ──────────────────────────────────────────
async def notify_group(chat_id: str, text: str, *, cli: LarkCli | None = None) -> dict:
    """机器人往群里发通知（markdown）。"""
    api = cli or LarkCli()
    return await api.send_markdown(chat_id, text)


async def bind_staff(open_id: str, *, cli: LarkCli | None = None, text: str = "社工机器人已就绪，可以直接发图片或文档。") -> str:
    """给某人发一条消息，顺带拿到单聊 chat_id。"""
    api = cli or LarkCli()
    data = await api.send_to_user(open_id, text)
    chat_id = data.get("chat_id")
    if not chat_id:
        raise FeishuError("发消息成功但没返回 chat_id")
    return chat_id


# ── CLI ──────────────────────────────────────────────────
def _build_sw() -> SocialWorkClient:
    return SocialWorkClient(
        base_url=os.environ.get("SW_API_BASE", "http://127.0.0.1:8001"),
        token=os.environ.get("SW_ADMIN_TOKEN", ""),
    )


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [x.strip() for x in raw.split(",") if x.strip()]


async def _cmd_poll(args: argparse.Namespace) -> int:
    cli = LarkCli()
    bot = FeishuSwBot(
        cli,
        _build_sw(),
        chats=_env_list("FEISHU_CHATS"),
        state_path=args.state,
        default_project=os.environ.get("BRIDGE_DEFAULT_PROJECT", ""),
        default_activity=os.environ.get("BRIDGE_DEFAULT_ACTIVITY", ""),
        dry_run=getattr(args, "dry_run", False),
    )

    # 首次运行：把已有历史标记为基线，避免一次性回灌旧消息
    for chat_id in list(bot.chats):
        if chat_id in bot._state["chats"]:
            continue
        try:
            messages = await cli.list_messages(chat_id, page_size=1, order="desc")
        except FeishuError as exc:
            log.warning("初始化会话 %s 基线失败：%s", chat_id, exc)
            continue
        top = messages[0].get("message_position") if messages else 0
        bot._state["chats"][chat_id] = int(top) if _is_int(top) else 0
        log.info("会话 %s 基线 position=%s", chat_id, bot._state["chats"][chat_id])
    bot.save_state()

    if args.once:
        n = await bot.poll_once()
        log.info("本轮处理 %d 条", n)
        return 0

    log.info("飞书轮询已启动，会话 %d 个，间隔 %.1fs", len(bot.chats), args.interval)
    await bot.run_forever(args.interval)
    return 0


async def _cmd_bind(args: argparse.Namespace) -> int:
    cli = LarkCli()
    bot = FeishuSwBot(cli, _build_sw(), chats=_env_list("FEISHU_CHATS"), state_path=args.state)
    for open_id in args.staff:
        chat_id = await bind_staff(open_id, cli=cli)
        bot._state["chats_meta"][chat_id] = {"open_id": open_id}
        log.info("%s -> %s", open_id, chat_id)
        if chat_id not in bot._state["chats"]:
            bot._state["chats"][chat_id] = 0
        if chat_id not in bot.chats:
            bot.chats.append(chat_id)
    bot.save_state()
    print(json.dumps({"ok": True, "chats": bot.chats}, ensure_ascii=False))
    return 0


async def _cmd_notify(args: argparse.Namespace) -> int:
    chat_id = args.chat or os.environ.get("FEISHU_NOTIFY_CHAT", "")
    if not chat_id:
        raise SystemExit("缺少 --chat 或 FEISHU_NOTIFY_CHAT")
    text = args.text
    if args.file:
        text = Path(args.file).read_text("utf-8")
    await notify_group(chat_id, text)
    print(json.dumps({"ok": True, "chat_id": chat_id}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bridge.feishu_bot", description="飞书机器人（轮询）")
    parser.add_argument("--state", default=os.environ.get("FEISHU_STATE"), help="状态文件路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_poll = sub.add_parser("poll", help="常驻轮询")
    p_poll.add_argument("--once", action="store_true", help="只跑一轮")
    p_poll.add_argument("--interval", type=float, default=float(os.environ.get("FEISHU_POLL_INTERVAL", "5")))
    p_poll.add_argument("--dry-run", action="store_true", help="只识别不写库")
    p_poll.set_defaults(func=_cmd_poll)

    p_bind = sub.add_parser("bind", help="给 open_id 发消息并记录单聊 chat_id")
    p_bind.add_argument("--staff", nargs="+", required=True)
    p_bind.set_defaults(func=_cmd_bind)

    p_notify = sub.add_parser("notify", help="群通知")
    p_notify.add_argument("--chat", default="")
    p_notify.add_argument("--text", default="")
    p_notify.add_argument("--file", default="")
    p_notify.set_defaults(func=_cmd_notify)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return asyncio.run(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
