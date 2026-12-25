"""桥接器入口：``python -m bridge <子命令>``。

子命令
------
run      常驻，启动所有启用的适配器（systemd 用这个）
once     单轮，调试用
notify   往群里发通知
bind     登记单聊（仅轮询传输需要）
config   显示脱敏后的生效配置
"""

from __future__ import annotations

import argparse
import contextlib
import signal
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from bridge.config import Config, as_redacted, load, validate
from bridge.core import card_ui
from bridge.core.models import Media, Reply
from bridge.core.actions import Catalog, build_action_handler
from bridge.core.runner import Runner, build_handler
from bridge.core.sessions import SessionStore

logger = logging.getLogger("bridge")

#: lark-cli 的默认位置（profile 里有打包路径，环境变量可覆盖）
DEFAULT_LARK_CLI = (
    "/home/ubuntu/.dsh/profiles/web/node_modules/@larksuite/cli/bin/lark-cli"
)


def _resolve_feishu_app_id(cfg: Config) -> str:
    """优先取 bridge.toml / FEISHU_APP_ID；否则从本机 lark-cli 配置读取 profile 对应 appId。"""
    if cfg.feishu.app_id:
        return cfg.feishu.app_id.strip()
    profile = (cfg.feishu.profile or "").strip()
    if not profile:
        return ""
    for p in (
        Path.home() / ".lark-cli" / "config.json",
        Path.home() / ".lark-cli" / "profiles.json",
        Path.home() / ".config" / "lark-cli" / "config.json",
    ):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        apps = data.get("apps") or data.get("profiles") or []
        if isinstance(apps, list):
            for entry in apps:
                if isinstance(entry, dict) and (entry.get("name") == profile or entry.get("profile") == profile):
                    aid = str(entry.get("appId") or entry.get("app_id") or "").strip()
                    if aid:
                        return aid
        elif isinstance(apps, dict) and isinstance(apps.get(profile), dict):
            entry = apps[profile]
            aid = str(entry.get("appId") or entry.get("app_id") or "").strip()
            if aid:
                return aid
    return ""


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )


def _sessions(cfg: Config) -> SessionStore:
    store = SessionStore(
        str(Path(cfg.core.state_path).expanduser()),
        default_project=cfg.core.default_project or None,
        default_activity=cfg.core.default_activity or None,
    )
    return store


def _ocr() -> object:
    from bridge.ocr import OcrEngine

    return OcrEngine()


_CLIENTS: list = []


def _uploader(cfg: Config):
    """进程内复用同一个 httpx 客户端（能被统一关闭，也省连接池）。"""
    from bridge.sw_client import SocialWorkClient

    if not _CLIENTS or not isinstance(_CLIENTS[0], SocialWorkClient):
        _CLIENTS.insert(
            0,
            SocialWorkClient(base_url=cfg.sw.base_url, token=cfg.sw.token or None),
        )
    return _CLIENTS[0]


def build_adapters(cfg: Config, sessions: SessionStore, *, only: str | None = None):
    """按配置实例化适配器。缺凭据的跳过并记日志，不抛异常。"""
    adapters = []
    problems = validate(cfg)
    for problem in problems:
        logger.warning("配置问题：%s", problem)

    if cfg.feishu.enabled and only in (None, "feishu"):
        from bridge.adapters.feishu import FeishuAdapter

        adapters.append(
            FeishuAdapter(
                cli_path=os.environ.get("LARK_CLI", DEFAULT_LARK_CLI),
                profile=cfg.feishu.profile or None,
                transport=cfg.feishu.transport or "long",
                chats=list(cfg.feishu.chats),
                allow_from=list(cfg.feishu.allow_from),
                state=sessions,
            )
        )

    return adapters


def _make_handler(
    cfg: Config,
    sessions: SessionStore,
    adapters,
    *,
    dry_run: bool = False,
    catalog=None,
    asker=None,
    inbox=None,
    notify=None,
    update_card=None,
):
    """把「按名字找适配器下载」注入给核心，核心因此不依赖具体适配器。"""
    by_name = {a.name: a for a in adapters}

    async def download(adapter_name: str, media: Media) -> bytes:
        adapter = by_name.get(adapter_name)
        if adapter is None:
            raise RuntimeError(f"没有适配器 {adapter_name}")
        return await adapter.download(media)

    local_asr = None
    if os.environ.get("SW_ASR_ENABLED", "1").strip().lower() not in {"0", "false", "no"}:
        try:
            import faster_whisper  # noqa: F401
            from bridge.asr import LocalWhisperAsr

            local_asr = LocalWhisperAsr()
        except ImportError:
            logger.info("未安装 faster-whisper，语音识别将使用适配器接口")

    async def transcribe(adapter_name: str, audio_bytes: bytes) -> str:
        if local_asr is not None:
            try:
                return await local_asr.transcribe(audio_bytes)
            except Exception:
                logger.warning("本地语音识别失败，尝试回退适配器接口", exc_info=True)
        adapter = by_name.get(adapter_name)
        if adapter is None or not hasattr(adapter, "transcribe"):
            raise RuntimeError(f"适配器 {adapter_name} 不支持语音识别")
        return await adapter.transcribe(audio_bytes)

    return build_handler(
        sessions=sessions,
        ocr=_ocr(),
        uploader=_uploader(cfg),
        default_project=cfg.core.default_project or None,
        default_activity=cfg.core.default_activity or None,
        dry_run=dry_run,
        download=download,
        transcribe=transcribe,
        catalog=catalog,
        inbox=inbox,
        photo_debounce_seconds=3.0 if not dry_run else 0.0,
        notify=notify,
        update_card=update_card,
        pass_user_identity=cfg.sw.pass_user_identity,
    )


async def _cmd_run(cfg: Config, *, only: str | None, once: bool, dry_run: bool) -> int:
    sessions = _sessions(cfg)
    adapters = build_adapters(cfg, sessions, only=only)
    if not adapters:
        logger.error("没有可启动的适配器，检查 config/bridge.toml")
        return 2

    from bridge.core import cards as _cards
    from bridge.core.inbox import PendingInbox
    from bridge.core.pipeline import FileFlow, ImageFlow
    from bridge.core.runner import _today

    inbox = PendingInbox()
    by_name = {a.name: a for a in adapters}

    async def notify(adapter_name: str, chat_id: str, reply: Reply) -> str | None:
        adapter = by_name.get(adapter_name)
        if adapter is None:
            return None
        if reply.card is not None and hasattr(adapter, "send_card"):
            try:
                res = await adapter.send_card(chat_id, reply.card)
                return res if isinstance(res, str) and res.strip() else None
            except Exception:
                logger.warning("推送卡片失败，降级文本", exc_info=True)
        await adapter.send_markdown(chat_id, reply.text)
        return None

    async def update_card_msg(
        adapter_name: str, chat_id: str, message_id: str | None, reply: Reply
    ) -> None:
        adapter = by_name.get(adapter_name)
        if adapter is None:
            return
        if (
            message_id
            and reply.card is not None
            and hasattr(adapter, "update_card_message")
        ):
            try:
                await adapter.update_card_message(message_id, reply.card)
                return
            except Exception:
                logger.warning("原地刷新卡片失败，降级新发消息 message_id=%s", message_id, exc_info=True)
        await notify(adapter_name, chat_id, reply)

    async def flush_inbox(adapter_name: str, chat_id: str, project: str, activity: str, items) -> None:
        up = _uploader(cfg)
        session = sessions.get(adapter_name, chat_id)
        unit_id = getattr(session, "unit_id", None) or None
        img_flow = ImageFlow(ocr=_ocr(), uploader=up, dry_run=dry_run)
        f_flow = FileFlow(uploader=up, dry_run=dry_run)
        saved = skipped = notes = failed = 0
        activity_photos = material_photos = invoices = 0
        invoice_amount = 0.0
        files_detail: list[str] = []
        adapter = by_name.get(adapter_name)
        for it in items:
            try:
                if it.kind == "image":
                    r = await img_flow.run(
                        it.data,
                        project=project,
                        activity=activity,
                        shot_date=_today(),
                        filename=it.name or "",
                        unit_id=unit_id,
                    )
                    rdata = r.data or {}
                    res = rdata.get("result") or {}
                    cat = str(rdata.get("category") or "activity")
                    renamed = str(rdata.get("renamed") or it.name or "")
                    if res.get("skipped") and not res.get("saved"):
                        skipped += 1
                    else:
                        saved += 1
                        if cat == "invoice":
                            invoices += 1
                            try:
                                invoice_amount += float(rdata.get("invoice_amount") or 0.0)
                            except (TypeError, ValueError):
                                pass
                            if renamed:
                                files_detail.append(f"[发票] {renamed}")
                        elif cat == "material":
                            material_photos += 1
                            if renamed:
                                files_detail.append(f"[物资照] {renamed}")
                        else:
                            activity_photos += 1
                            if renamed:
                                files_detail.append(f"[活动照] {renamed}")
                elif it.kind == "text":
                    txt = it.data.decode("utf-8", errors="replace").strip()
                    if txt and unit_id:
                        await up.v7_ingest_inbox(unit_id, raw_text=txt, auto_apply=True)
                        notes += 1
                elif it.kind == "audio" and adapter is not None and hasattr(adapter, "transcribe"):
                    txt = await adapter.transcribe(it.data)
                    if txt and unit_id:
                        await up.v7_ingest_inbox(unit_id, raw_text=txt, auto_apply=True)
                        notes += 1
                elif it.kind == "file":
                    await f_flow.run(
                        it.name or "文件",
                        it.data,
                        project=project,
                        activity=activity,
                        unit_id=unit_id,
                    )
                    saved += 1
                    if it.name:
                        files_detail.append(f"[文档] {it.name}")
            except Exception:
                logger.exception("归档暂存素材失败 kind=%s", it.kind)
                failed += 1
        card = _cards.batch_photo_card(
            project=project,
            activity=activity,
            saved=saved,
            skipped=skipped,
            failed=failed,
            notes=notes,
            activity_photos=activity_photos,
            material_photos=material_photos,
            invoices=invoices,
            invoice_amount=invoice_amount,
            unit_id=unit_id or "",
            files_detail=files_detail,
        )
        await notify(adapter_name, chat_id, Reply(f"暂存素材已全部归档至 {project}/{activity}", card=card))

    app_id = _resolve_feishu_app_id(cfg)
    card_ui.set_feishu_app_id(app_id)
    if app_id:
        logger.info("飞书网页应用 AppLink 已启用：app_id=%s", app_id)

    catalog = Catalog(_uploader(cfg))
    handler = _make_handler(
        cfg, sessions, adapters, dry_run=dry_run, catalog=catalog,
        inbox=inbox, notify=notify, update_card=update_card_msg,
    )
    on_action = build_action_handler(
        sessions=sessions,
        catalog=catalog,
        uploader=_uploader(cfg),
        notify=notify,
        update_card=update_card_msg,
        inbox=inbox,
        flush_inbox=flush_inbox,
        pass_user_identity=cfg.sw.pass_user_identity,
    )
    logger.info("适配器：%s", ", ".join(a.name for a in adapters))

    if once:
        from bridge.adapters.feishu import FeishuAdapter

        for adapter in adapters:
            if isinstance(adapter, FeishuAdapter) and hasattr(adapter, "poll_once"):
                count = await adapter.poll_once(handler)
                logger.info("%s 单轮处理 %d 条", adapter.name, count)
        return 0

    runner = Runner(adapters, handler, on_action)
    stop = asyncio.Event()

    def _on_signal() -> None:
        logger.info("收到退出信号，正在停止适配器")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, ValueError):
            loop.add_signal_handler(sig, _on_signal)

    run_task = asyncio.create_task(runner.run())
    stop_task = asyncio.create_task(stop.wait())
    try:
        done, _pending = await asyncio.wait(
            {run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        stop_task.cancel()
        await runner.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await run_task
        await _close_clients(cfg)
    return 0


async def _close_clients(cfg: Config) -> None:
    """关掉进程里所有 httpx 连接池；不关会在 systemd 重启时留下半开连接。"""
    for client in _CLIENTS:
        aclose = getattr(client, "aclose", None)
        if aclose is None:
            continue
        try:
            await aclose()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不影响退出
            logger.debug("关闭客户端失败：%s", exc)
    _CLIENTS.clear()


async def _cmd_notify(cfg: Config, *, adapter: str, chat: str, text: str) -> int:
    sessions = _sessions(cfg)
    adapters = build_adapters(cfg, sessions, only=adapter)
    if not adapters:
        logger.error("没有可用的适配器 %s", adapter)
        return 2
    target = chat or _default_notify_chat(cfg, adapter)
    if not target:
        logger.error("没有收件会话：给 --chat，或在配置里设 default_notify_chat")
        return 2
    await adapters[0].send_markdown(target, text)
    logger.info("已发送到 %s", target)
    return 0


def _default_notify_chat(cfg: Config, adapter: str) -> str:
    if adapter == "feishu":
        return cfg.feishu.default_notify_chat
    return ""


async def _cmd_bind(cfg: Config, *, staff: str, text: str) -> int:
    """给某个 open_id 发一条消息，换出单聊 chat_id（轮询传输才需要）。"""
    sessions = _sessions(cfg)
    adapters = build_adapters(cfg, sessions, only="feishu")
    if not adapters:
        logger.error("飞书适配器未启用")
        return 2
    adapter = adapters[0]
    result = await adapter.run(
        "im", "+messages-send", "--as", "bot", "--user-id", staff, "--text", text
    )
    data = result.get("data") or {}
    chat_id = data.get("chat_id", "")
    print(f"chat_id={chat_id}")
    print("把它加进 config/bridge.toml 的 [feishu].chats 后重启服务")
    return 0


def _cmd_config(cfg: Config) -> int:
    import json

    print(json.dumps(as_redacted(cfg), ensure_ascii=False, indent=2))
    problems = validate(cfg)
    if problems:
        print("\n待补：")
        for p in problems:
            print(f"  - {p}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bridge", description="社工工作台 IM 桥接")
    parser.add_argument("--config", help="配置文件路径，默认 config/bridge.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="常驻，启动所有启用的适配器")
    p_run.add_argument("--only", help="只启动某个适配器")
    p_run.add_argument("--once", action="store_true", help="单轮后退出（调试）")
    p_run.add_argument("--dry-run", action="store_true", help="只识别不写库")

    p_notify = sub.add_parser("notify", help="发群通知")
    p_notify.add_argument("--adapter", default="feishu")
    p_notify.add_argument("--chat", default="")
    p_notify.add_argument("--text", required=True)

    p_bind = sub.add_parser("bind", help="登记单聊（轮询用）")
    p_bind.add_argument("--staff", required=True, help="对方 open_id")
    p_bind.add_argument("--text", default="社工机器人已就绪，直接发图片或文档即可。")

    sub.add_parser("config", help="显示脱敏后的生效配置")

    args = parser.parse_args(argv)
    if args.config:
        os.environ["BRIDGE_CONFIG"] = args.config
    cfg = load(args.config)
    _setup_logging(cfg.core.log_level)

    if args.cmd == "config":
        return _cmd_config(cfg)
    if args.cmd == "notify":
        return asyncio.run(_cmd_notify(cfg, adapter=args.adapter, chat=args.chat, text=args.text))
    if args.cmd == "bind":
        return asyncio.run(_cmd_bind(cfg, staff=args.staff, text=args.text))
    if args.cmd == "run":
        try:
            return asyncio.run(
                _cmd_run(cfg, only=args.only, once=args.once, dry_run=args.dry_run)
            )
        except KeyboardInterrupt:
            logger.info("收到中断，退出")
            return 0
    parser.error(f"未知子命令 {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
