"""桥接器配置。

默认读取 ``<repo>/config/bridge.toml``（不入库），可用 ``BRIDGE_CONFIG`` 覆盖路径。
每一项都可以被同名环境变量覆盖。**缺文件不抛异常**：全部走默认值 + 环境变量，
再由 :func:`validate` 告诉调用方缺了什么。

文件末尾保留了旧的 ``BridgeConfig`` / ``load_config`` / ``ConfigError``，
因为 ``bridge/sw_client.py`` 仍然按旧契约引用它们（该文件不在本次改动范围内）。
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "bridge.toml"
DEFAULT_STATE_PATH = "~/.cache/sw-bridge/state.json"
DEFAULT_LLM_BASE_URL = "https://api.longcat.chat/openai/v1"
DEFAULT_LLM_MODEL = "LongCat-2.5"
DEFAULT_BASE_URL = "http://127.0.0.1:8001"
DEFAULT_TIMEOUT = 300.0
DEFAULT_TOKEN_ENV = "SW_ADMIN_TOKEN"
DEFAULT_UPLOAD_DEFAULTS: dict[str, Any] = {
    "shot_date": "",
    "scene": "",
    "note": "",
    "allow_duplicate": False,
    "compress": True,
}

_MISSING = object()


@dataclass
class CoreConfig:
    state_path: str = DEFAULT_STATE_PATH
    default_project: str = ""
    default_activity: str = ""
    log_level: str = "INFO"


@dataclass
class SwConfig:
    base_url: str = DEFAULT_BASE_URL
    token: str = ""
    #: 公共知识库入库用的长期 API Key（x-api-key 头，不过期）。
    #: 走 /api/kb/public/*；留空则链接入库功能关闭。
    kb_api_key: str = ""
    #: 是否透传 X-Feishu-Open-Id 让工作台按飞书绑定账号隔离权限（默认关闭，兼容旧单人模式）。
    pass_user_identity: bool = False


@dataclass
class FeishuConfig:
    enabled: bool = True
    transport: str = "long"
    profile: str = "lark-bridge"
    chats: list[str] = field(default_factory=list)
    allow_from: list[str] = field(default_factory=list)
    default_notify_chat: str = ""


@dataclass
class DingTalkConfig:
    enabled: bool = False
    app_key: str = ""
    app_secret: str = ""
    robot_code: str = ""
    default_notify_chat: str = ""


@dataclass
class WecomConfig:
    enabled: bool = False


@dataclass
class LlmConfig:
    """问答用的 OpenAI 兼容端点；留空则 RAG 功能关闭。"""

    base_url: str = DEFAULT_LLM_BASE_URL
    model: str = DEFAULT_LLM_MODEL
    api_key: str = ""
    temperature: float = 0.2
    max_tokens: int = 3000
    timeout: float = 60.0


@dataclass
class Config:
    core: CoreConfig = field(default_factory=CoreConfig)
    sw: SwConfig = field(default_factory=SwConfig)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    dingtalk: DingTalkConfig = field(default_factory=DingTalkConfig)
    wecom: WecomConfig = field(default_factory=WecomConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)


# ---------------------------------------------------------------------------
# 读取与合并
# ---------------------------------------------------------------------------


def _resolve_path(path: str | None) -> Path:
    if path:
        return Path(path).expanduser()
    env_path = os.environ.get("BRIDGE_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH


def _read_toml(path: Path) -> dict[str, Any]:
    """读 TOML；缺文件或格式错误都返回空字典（只警告，不抛）。"""
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"[config] 读取配置失败，改用默认值：{path}：{exc}", file=sys.stderr)
        return {}
    return raw if isinstance(raw, dict) else {}


def _number(raw: Mapping[str, Any], key: str, default: float) -> float:
    value = raw.get(key, default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _integer(raw: Mapping[str, Any], key: str, default: int) -> int:
    value = raw.get(key, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _section(raw: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = raw.get(name)
    return value if isinstance(value, Mapping) else {}


def _text(
    section: Mapping[str, Any], key: str, env: str | None, default: str = ""
) -> str:
    if env:
        value = os.environ.get(env)
        if value is not None:
            return value.strip()
    raw = section.get(key, _MISSING)
    if isinstance(raw, str):
        return raw.strip()
    return default


def _flag(section: Mapping[str, Any], key: str, default: bool) -> bool:
    raw = section.get(key, _MISSING)
    return raw if isinstance(raw, bool) else default


def _items(section: Mapping[str, Any], key: str, env: str) -> list[str]:
    value = os.environ.get(env)
    if value is not None:
        return [item.strip() for item in value.split(",") if item.strip()]
    raw = section.get(key, _MISSING)
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def load(path: str | None = None) -> Config:
    """加载配置。缺文件、坏文件都不抛异常，返回可用的默认配置。"""
    raw = _read_toml(_resolve_path(path))

    core_raw = _section(raw, "core")
    sw_raw = _section(raw, "sw")
    feishu_raw = _section(raw, "feishu")
    dingtalk_raw = _section(raw, "dingtalk")
    wecom_raw = _section(raw, "wecom")
    llm_raw = _section(raw, "llm")

    state_path = _text(core_raw, "state_path", "BRIDGE_STATE", DEFAULT_STATE_PATH)
    if state_path:
        state_path = Path(state_path).expanduser().as_posix()

    core = CoreConfig(
        state_path=state_path,
        default_project=_text(core_raw, "default_project", "BRIDGE_DEFAULT_PROJECT"),
        default_activity=_text(core_raw, "default_activity", "BRIDGE_DEFAULT_ACTIVITY"),
        log_level=_text(core_raw, "log_level", None, "INFO").upper() or "INFO",
    )
    env_pass_id = os.environ.get("SW_PASS_USER_IDENTITY", "").strip().lower()
    pass_id = (
        env_pass_id in {"1", "true", "yes", "on"}
        if env_pass_id
        else _flag(sw_raw, "pass_user_identity", False)
    )
    sw = SwConfig(
        base_url=_text(sw_raw, "base_url", "SW_API_BASE", DEFAULT_BASE_URL)
        or DEFAULT_BASE_URL,
        token=_text(sw_raw, "token", "SW_ADMIN_TOKEN"),
        kb_api_key=_text(sw_raw, "kb_api_key", "SW_KB_API_KEY"),
        pass_user_identity=pass_id,
    )
    feishu = FeishuConfig(
        enabled=_flag(feishu_raw, "enabled", True),
        transport=_text(feishu_raw, "transport", "FEISHU_TRANSPORT", "long").lower()
        or "long",
        profile=_text(feishu_raw, "profile", "FEISHU_PROFILE", "lark-bridge"),
        chats=_items(feishu_raw, "chats", "FEISHU_CHATS"),
        allow_from=_items(feishu_raw, "allow_from", "FEISHU_ALLOW_FROM"),
        default_notify_chat=_text(
            feishu_raw, "default_notify_chat", "FEISHU_NOTIFY_CHAT"
        ),
    )
    dingtalk = DingTalkConfig(
        enabled=_flag(dingtalk_raw, "enabled", False),
        app_key=_text(dingtalk_raw, "app_key", "DINGTALK_APP_KEY"),
        app_secret=_text(dingtalk_raw, "app_secret", "DINGTALK_APP_SECRET"),
        robot_code=_text(dingtalk_raw, "robot_code", "DINGTALK_ROBOT_CODE"),
        default_notify_chat=_text(dingtalk_raw, "default_notify_chat", None),
    )
    wecom = WecomConfig(enabled=_flag(wecom_raw, "enabled", False))
    llm = LlmConfig(
        base_url=_text(llm_raw, "base_url", None) or DEFAULT_LLM_BASE_URL,
        model=_text(llm_raw, "model", None) or DEFAULT_LLM_MODEL,
        api_key=_text(llm_raw, "api_key", "LLM_API_KEY"),
        temperature=_number(llm_raw, "temperature", 0.2),
        max_tokens=_integer(llm_raw, "max_tokens", 3000),
        timeout=_number(llm_raw, "timeout", 60.0),
    )

    return Config(
        core=core, sw=sw, feishu=feishu, dingtalk=dingtalk, wecom=wecom, llm=llm
    )


def validate(cfg: Config) -> list[str]:
    """返回缺失/非法项说明；空列表表示可以启动。不抛异常。"""
    problems: list[str] = []

    if not cfg.core.state_path:
        problems.append("core.state_path 为空")
    if not cfg.sw.base_url:
        problems.append("sw.base_url 为空")
    if not cfg.sw.token:
        problems.append("sw.token 为空（可用环境变量 SW_ADMIN_TOKEN 提供）")

    if cfg.feishu.enabled:
        # 空 profile 表示用默认应用；只有长连接模式才要求独占一个应用
        if not cfg.feishu.profile and cfg.feishu.transport == "long":
            problems.append(
                "feishu 长连接需要独立应用的 profile（lark-cli profile add --name ... 后再填）"
            )
        if cfg.feishu.transport not in {"long", "poll"}:
            problems.append(
                f"feishu.transport 必须是 long 或 poll，当前为 {cfg.feishu.transport!r}"
            )
        if cfg.feishu.transport == "poll" and not cfg.feishu.chats:
            problems.append("feishu 轮询模式需要至少一个 chats")

    if cfg.llm.api_key and not cfg.llm.base_url:
        problems.append("llm.api_key 已给但 llm.base_url 为空")

    if cfg.dingtalk.enabled:
        for name in ("app_key", "app_secret", "robot_code"):
            if not getattr(cfg.dingtalk, name):
                problems.append(f"dingtalk 已启用但 {name} 为空")

    return problems


def as_redacted(cfg: Config) -> dict[str, Any]:
    """导出配置字典，token / app_secret 打码，供 ``config show`` 使用。"""
    data = asdict(cfg)
    data["sw"]["token"] = "***" if cfg.sw.token else ""
    data["dingtalk"]["app_secret"] = "***" if cfg.dingtalk.app_secret else ""
    data["llm"]["api_key"] = "***" if cfg.llm.api_key else ""
    return data


# ---------------------------------------------------------------------------
# 旧接口兼容（bridge/sw_client.py 仍在使用）
# ---------------------------------------------------------------------------


class ConfigError(RuntimeError):
    """配置缺失或非法。"""


@dataclass(frozen=True)
class BridgeConfig:
    """旧版 ``bridge_config.json`` 配置，供 ``SocialWorkClient`` 使用。"""

    base_url: str = DEFAULT_BASE_URL
    token_env: str = DEFAULT_TOKEN_ENV
    timeout: float = DEFAULT_TIMEOUT
    upload_defaults: Mapping[str, Any] = field(
        default_factory=lambda: dict(DEFAULT_UPLOAD_DEFAULTS)
    )

    def resolve_token(self) -> str:
        """从环境变量读取 token；读不到时报错，绝不回退到硬编码值。"""
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ConfigError(
                f"环境变量 {self.token_env} 未设置或为空，"
                "请先导出社工工作台 API token"
            )
        return token


def load_config(path: str | os.PathLike[str] | None = None) -> BridgeConfig:
    """兼容旧调用：读 ``bridge_config.json``；缺失或损坏时返回默认值。"""
    config_path = Path(path) if path is not None else REPO_ROOT / "bridge_config.json"
    if not config_path.is_file():
        return BridgeConfig()
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return BridgeConfig()
    if not isinstance(raw, Mapping):
        return BridgeConfig()

    defaults = dict(DEFAULT_UPLOAD_DEFAULTS)
    upload_defaults = raw.get("upload_defaults")
    if isinstance(upload_defaults, Mapping):
        defaults.update(upload_defaults)

    timeout = raw.get("timeout", DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        timeout = DEFAULT_TIMEOUT

    return BridgeConfig(
        base_url=str(raw.get("base_url") or DEFAULT_BASE_URL).strip(),
        token_env=str(raw.get("token_env") or DEFAULT_TOKEN_ENV).strip(),
        timeout=float(timeout),
        upload_defaults=defaults,
    )
