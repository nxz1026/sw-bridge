"""配置加载测试（离线，不读真实凭据）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bridge.config import (
    BridgeConfig,
    Config,
    DingTalkConfig,
    FeishuConfig,
    SwConfig,
    as_redacted,
    load,
    load_config,
    validate,
)

_ENV_KEYS = [
    "BRIDGE_CONFIG",
    "SW_API_BASE",
    "SW_ADMIN_TOKEN",
    "FEISHU_TRANSPORT",
    "FEISHU_PROFILE",
    "FEISHU_CHATS",
    "FEISHU_ALLOW_FROM",
    "FEISHU_NOTIFY_CHAT",
    "DINGTALK_APP_KEY",
    "DINGTALK_APP_SECRET",
    "DINGTALK_ROBOT_CODE",
    "BRIDGE_STATE",
    "BRIDGE_DEFAULT_PROJECT",
    "BRIDGE_DEFAULT_ACTIVITY",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "bridge.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_file_uses_defaults_without_raising(tmp_path: Path) -> None:
    cfg = load(str(tmp_path / "nope.toml"))

    assert isinstance(cfg, Config)
    assert cfg.sw.base_url == "http://127.0.0.1:8001"
    assert cfg.core.log_level == "INFO"
    assert cfg.feishu.transport == "long"
    assert cfg.dingtalk.enabled is False
    assert cfg.wecom.enabled is False


def test_toml_values_are_loaded(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """
[core]
state_path = "~/state.json"
default_project = "惠民项目"
default_activity = "走访"
log_level = "debug"

[sw]
base_url = "http://10.0.0.2:9000"
token = "tok-from-file"

[feishu]
enabled = false
transport = "poll"
profile = "p1"
chats = ["oc_a", "oc_b"]
allow_from = ["ou_1"]
default_notify_chat = "oc_n"

[dingtalk]
enabled = true
app_key = "ak"
app_secret = "as"
robot_code = "rc"
default_notify_chat = "cid"

[wecom]
enabled = true
""",
    )

    cfg = load(str(path))

    assert cfg.core.default_project == "惠民项目"
    assert cfg.core.default_activity == "走访"
    assert cfg.core.log_level == "DEBUG"
    assert not cfg.core.state_path.startswith("~")
    assert cfg.core.state_path.endswith("state.json")
    assert cfg.sw.base_url == "http://10.0.0.2:9000"
    assert cfg.sw.token == "tok-from-file"
    assert cfg.feishu.enabled is False
    assert cfg.feishu.transport == "poll"
    assert cfg.feishu.chats == ["oc_a", "oc_b"]
    assert cfg.feishu.allow_from == ["ou_1"]
    assert cfg.dingtalk.enabled is True
    assert cfg.dingtalk.robot_code == "rc"
    assert cfg.wecom.enabled is True


def test_env_overrides_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(
        tmp_path,
        """
[sw]
base_url = "http://file"
token = "file-token"
[feishu]
transport = "long"
profile = "file-profile"
chats = ["oc_file"]
""",
    )
    monkeypatch.setenv("SW_API_BASE", "http://env")
    monkeypatch.setenv("SW_ADMIN_TOKEN", "env-token")
    monkeypatch.setenv("FEISHU_TRANSPORT", "POLL")
    monkeypatch.setenv("FEISHU_PROFILE", "env-profile")
    monkeypatch.setenv("FEISHU_CHATS", "oc_1, oc_2 ,,")
    monkeypatch.setenv("FEISHU_ALLOW_FROM", "ou_1")
    monkeypatch.setenv("FEISHU_NOTIFY_CHAT", "oc_notify")
    monkeypatch.setenv("BRIDGE_DEFAULT_PROJECT", "env-project")
    monkeypatch.setenv("BRIDGE_DEFAULT_ACTIVITY", "env-activity")
    monkeypatch.setenv("BRIDGE_STATE", "~/env-state.json")

    cfg = load(str(path))

    assert cfg.sw.base_url == "http://env"
    assert cfg.sw.token == "env-token"
    assert cfg.feishu.transport == "poll"
    assert cfg.feishu.profile == "env-profile"
    assert cfg.feishu.chats == ["oc_1", "oc_2"]
    assert cfg.feishu.allow_from == ["ou_1"]
    assert cfg.feishu.default_notify_chat == "oc_notify"
    assert cfg.core.default_project == "env-project"
    assert cfg.core.default_activity == "env-activity"
    assert cfg.core.state_path.endswith("env-state.json")


def test_dingtalk_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path, '[sw]\ntoken = "t"\n[dingtalk]\nenabled = true\n')
    monkeypatch.setenv("DINGTALK_APP_KEY", "ak")
    monkeypatch.setenv("DINGTALK_APP_SECRET", "as")
    monkeypatch.setenv("DINGTALK_ROBOT_CODE", "rc")

    cfg = load(str(path))

    assert cfg.dingtalk.app_key == "ak"
    assert cfg.dingtalk.app_secret == "as"
    assert cfg.dingtalk.robot_code == "rc"
    assert validate(cfg) == []


def test_bridge_config_env_selects_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path, '[sw]\ntoken = "from-env-path"\n')
    monkeypatch.setenv("BRIDGE_CONFIG", str(path))

    assert load().sw.token == "from-env-path"


def test_broken_toml_falls_back_to_defaults(tmp_path: Path) -> None:
    path = _write(tmp_path, "[[[ not toml")

    cfg = load(str(path))

    assert cfg.sw.base_url == "http://127.0.0.1:8001"
    assert cfg.core.log_level == "INFO"


def test_validate_reports_missing_feishu_profile_for_long_only() -> None:
    # 空 profile 用默认应用：轮询可以，长连接不行（一个应用只能一条事件连接）
    long_cfg = Config(sw=SwConfig(token="t"), feishu=FeishuConfig(profile="", transport="long"))
    assert any("profile" in p for p in validate(long_cfg))

    poll_cfg = Config(
        sw=SwConfig(token="t"),
        feishu=FeishuConfig(profile="", transport="poll", chats=["oc_x"]),
    )
    assert not any("profile" in p for p in validate(poll_cfg))


def test_validate_reports_poll_without_chats() -> None:
    cfg = Config(
        sw=SwConfig(token="t"),
        feishu=FeishuConfig(transport="poll", profile="p", chats=[]),
    )

    assert "feishu 轮询模式需要至少一个 chats" in validate(cfg)


def test_validate_reports_dingtalk_fields() -> None:
    cfg = Config(
        sw=SwConfig(token="t"),
        feishu=FeishuConfig(enabled=False),
        dingtalk=DingTalkConfig(enabled=True),
    )

    problems = validate(cfg)

    assert "dingtalk 已启用但 app_key 为空" in problems
    assert "dingtalk 已启用但 app_secret 为空" in problems
    assert "dingtalk 已启用但 robot_code 为空" in problems


def test_validate_returns_empty_for_complete_config() -> None:
    cfg = Config(sw=SwConfig(token="t"))

    assert validate(cfg) == []


def test_as_redacted_masks_secrets() -> None:
    cfg = Config(
        sw=SwConfig(base_url="http://x", token="secret-token"),
        dingtalk=DingTalkConfig(enabled=True, app_secret="secret-as"),
    )

    data = as_redacted(cfg)

    assert data["sw"]["token"] == "***"
    assert data["sw"]["base_url"] == "http://x"
    assert data["dingtalk"]["app_secret"] == "***"
    assert "secret-token" not in str(data)


def test_legacy_bridge_config_still_importable(tmp_path: Path) -> None:
    """sw_client.py 仍按旧契约引用这三个名字。"""
    legacy = BridgeConfig()

    assert legacy.base_url == "http://127.0.0.1:8001"
    assert legacy.token_env == "SW_ADMIN_TOKEN"
    assert load_config(tmp_path / "missing.json").base_url == legacy.base_url
