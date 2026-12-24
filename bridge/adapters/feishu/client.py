"""飞书 HTTP / CLI 客户端调用封装。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import tempfile
from typing import Any
import uuid

from bridge.adapters.base import AdapterError
from bridge.adapters.feishu.helpers import DEFAULT_TIMEOUT, lark_result
from bridge.core.models import Media

log = logging.getLogger("sw.bridge.feishu")


def build_lark_cmd(cli_path: str, profile: str | None, *args: str) -> list[str]:
    cmd = [cli_path]
    if profile:
        cmd += ["--profile", profile]
    cmd += list(args)
    # `event consume` 原生输出 NDJSON，不接受 --json，加了会直接退出
    if args and args[0] != "event":
        cmd.append("--json")
    return cmd


def card_arg(card: dict) -> tuple[str, Path]:
    """卡片 JSON 交给 ``--content @file``，避免命令行长度与转义问题。

    返回 ``(参数, 路径)``；调用方用完必须删文件（里面有卡片正文，
    更新卡片的还带回调 token）。
    """
    path = Path(tempfile.gettempdir()) / f"sw-card-{uuid.uuid4().hex}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(card, ensure_ascii=False))
    return f"@{path}", path


def drop_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


async def terminate_proc(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None:
        return
    if getattr(proc, "returncode", None) is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.shield(proc.wait())
    except Exception:  # noqa: BLE001 - 进程可能已经消失
        pass


def _extract_message_id(data: Any) -> str | None:
    """从 lark-cli messages-send 返回值中提取 message_id。"""
    if not isinstance(data, dict):
        return None
    mid = data.get("message_id")
    if isinstance(mid, str) and mid.strip():
        return mid.strip()
    inner = data.get("data")
    if isinstance(inner, dict):
        mid = inner.get("message_id")
        if isinstance(mid, str) and mid.strip():
            return mid.strip()
    return None


class FeishuClient:
    """飞书 CLI 客户端：包装 lark-cli 进程调用、消息收发与资源下载。"""

    def __init__(
        self,
        cli_path: str,
        profile: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_download_bytes: int = 50 * 1024 * 1024,
    ) -> None:
        self.cli_path = cli_path
        self.profile = (profile or "").strip()
        self.timeout = timeout
        self.max_download_bytes = max_download_bytes

    def build_cmd(self, *args: str) -> list[str]:
        return build_lark_cmd(self.cli_path, self.profile, *args)

    async def run(self, *args: str) -> dict:
        """执行一次 ``lark-cli`` 调用，返回解析后的 data。"""
        cmd = self.build_cmd(*args)
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout=self.timeout
            )
        except FileNotFoundError as exc:
            raise AdapterError(f"找不到 lark-cli：{self.cli_path}") from exc
        except asyncio.TimeoutError as exc:
            # wait_for 取消的是 communicate()，子进程还在跑，必须自己收尸
            await terminate_proc(proc)
            raise AdapterError(f"lark-cli 超时：{' '.join(args[:3])}") from exc
        except OSError as exc:
            raise AdapterError(f"启动 lark-cli 失败：{exc}") from exc

        text = out.decode("utf-8", "replace").strip()
        if not text:
            detail = err.decode("utf-8", "replace").strip()
            if detail.startswith("{"):
                return lark_result(detail)
            raise AdapterError(f"lark-cli 无输出（{proc.returncode}）：{detail[:300]}")
        return lark_result(text)

    async def list_messages(
        self, chat_id: str, *, page_size: int = 20, order: str = "desc"
    ) -> list[dict]:
        data = await self.run(
            "im", "+chat-messages-list",
            "--as", "bot",
            "--chat-id", chat_id,
            "--order", order,
            "--page-size", str(page_size),
        )
        return list(data.get("messages") or [])

    async def mget(self, message_id: str) -> dict:
        return await self.run(
            "im", "+messages-mget",
            "--as", "bot",
            "--message-ids", message_id,
        )

    async def send_text(self, chat_id: str, text: str) -> None:
        await self.run(
            "im", "+messages-send",
            "--as", "bot",
            "--chat-id", chat_id,
            "--text", text,
        )

    async def send_markdown(self, chat_id: str, text: str) -> None:
        await self.run(
            "im", "+messages-send",
            "--as", "bot",
            "--chat-id", chat_id,
            "--markdown", text,
        )

    async def send_card(self, chat_id: str, card: dict) -> str | None:
        arg, path = card_arg(card)
        try:
            data = await self.run(
                "im", "+messages-send",
                "--as", "bot",
                "--chat-id", chat_id,
                "--msg-type", "interactive",
                "--content", arg,
            )
            return _extract_message_id(data)
        finally:
            drop_file(path)

    async def update_card_message(self, message_id: str, card: dict[str, Any]) -> None:
        """按 message_id 调用飞书 PATCH 接口原地更新已发送卡片。"""
        arg, path = card_arg({"content": json.dumps(card, ensure_ascii=False)})
        try:
            await self.run(
                "api", "PATCH", f"/open-apis/im/v1/messages/{message_id}",
                "--as", "bot",
                "--data", arg,
            )
        finally:
            drop_file(path)

    async def update_card(self, token: str, card: dict[str, Any]) -> None:
        """用回调给的 token 原地更新卡片（30 分钟内最多 2 次）。"""
        arg, path = card_arg({"token": token, "card": card})
        try:
            await self.run(
                "api", "POST", "/open-apis/interactive/v1/card/update",
                "--as", "bot",
                "--data", arg,
            )
        finally:
            drop_file(path)

    async def reply(self, message_id: str, text: str) -> None:
        await self.run(
            "im", "+messages-reply",
            "--as", "bot",
            "--message-id", message_id,
            "--text", text,
        )

    async def download_resource(
        self, message_id: str, media: Media
    ) -> bytes:
        limit = self.max_download_bytes
        if media.size and media.size > limit:
            raise AdapterError(
                f"文件 {media.name or media.key} 有 {media.size / 1048576:.1f} MB，"
                f"超过 {limit // 1048576} MB 上限"
            )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "media.bin"
            await self.run(
                "im", "+messages-resources-download",
                "--as", "bot",
                "--message-id", message_id,
                "--file-key", media.key,
                "--type", "file" if media.kind == "audio" else media.kind,
                "--output", str(dest),
            )
            if not dest.is_file():
                raise AdapterError(f"下载 {media.key} 后没有生成文件")
            size = dest.stat().st_size
            if size > limit:
                raise AdapterError(
                    f"下载 {media.key} 得到 {size / 1048576:.1f} MB，"
                    f"超过 {limit // 1048576} MB 上限"
                )
            data = dest.read_bytes()
        if not data:
            raise AdapterError(f"下载 {media.key} 得到空文件")
        return data
