"""bridge 配置加载。

配置来自仓库根目录的 ``bridge_config.json``，token 只从环境变量读取，
不在配置文件中保存明文。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "bridge_config.json"
DEFAULT_TOKEN_ENV = "SW_ADMIN_TOKEN"
DEFAULT_BASE_URL = "http://127.0.0.1:8001"
DEFAULT_TIMEOUT = 300.0

DEFAULT_UPLOAD_DEFAULTS: dict[str, Any] = {
    "shot_date": "",
    "scene": "",
    "note": "",
    "allow_duplicate": False,
    "compress": True,
}


class ConfigError(RuntimeError):
    """配置缺失或非法。"""


@dataclass(frozen=True)
class BridgeConfig:
    """bridge 运行配置。"""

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


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"配置字段 {name} 必须是对象")
    return value


def load_config(path: str | os.PathLike[str] | None = None) -> BridgeConfig:
    """加载并校验 ``bridge_config.json``。"""
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not config_path.is_file():
        raise ConfigError(f"找不到配置文件：{config_path}")

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"读取配置文件失败：{config_path}：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 JSON：{config_path}：{exc}") from exc

    if not isinstance(raw, Mapping):
        raise ConfigError(f"配置文件顶层必须是对象：{config_path}")

    base_url = raw.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        raise ConfigError("配置字段 base_url 必须是非空字符串")

    token_env = raw.get("token_env", DEFAULT_TOKEN_ENV)
    if not isinstance(token_env, str) or not token_env.strip():
        raise ConfigError("配置字段 token_env 必须是非空字符串")

    timeout = raw.get("timeout", DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ConfigError("配置字段 timeout 必须是数字")
    if timeout <= 0:
        raise ConfigError("配置字段 timeout 必须大于 0")

    upload_defaults = dict(DEFAULT_UPLOAD_DEFAULTS)
    upload_defaults.update(
        dict(_require_mapping(raw.get("upload_defaults"), "upload_defaults"))
    )

    return BridgeConfig(
        base_url=base_url.strip(),
        token_env=token_env.strip(),
        timeout=float(timeout),
        upload_defaults=upload_defaults,
    )
