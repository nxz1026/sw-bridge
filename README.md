# sw-bridge-lark · 社工工作台 IM 桥接

把社工工作台（social-worker）接到即时通讯工具：单聊发图片/文档 → 端侧 OCR 改名 → 写入社工 API；机器人往群里发通知。

**多适配器结构**：飞书已上线，钉钉代码就绪等企业权限，企业微信因官方能力限制暂缓。加新的 IM 只要实现一个 `Adapter`，核心不动。

| 适配器 | 传输 | 状态 |
|---|---|---|
| 飞书 | 轮询 / 事件长连接 | 轮询已上线运行；长连接等专用应用凭据 |
| 钉钉 | Stream 长连接 | 代码完成，等企业内部应用权限 |
| 企业微信 | — | 占位，官方限制见方案文档 |

## 三层结构

```
bridge/
  __main__.py        入口：run / notify / bind / config
  config.py          配置加载（toml + 环境变量覆盖），脱敏输出
  core/              与 IM 无关的业务
    models.py          Media / InboundMessage / Reply
    sessions.py        会话上下文 + 读取断点
    commands.py        项目 / 活动 / 状态 / 帮助
    pipeline.py        图片流（OCR→改名→入库）、文件流
    runner.py          建 handler、每适配器一个 task、退避重启
  adapters/          IM 差异全在这里
    base.py            Adapter 契约
    feishu.py          飞书（poll / long 两种传输）
    dingtalk.py        钉钉 Stream
    wecom.py           企业微信占位
  ocr.py             RapidOCR 封装
  naming.py          从 OCR 文本生成文件名
  sw_client.py       社工 API 客户端
config/
  bridge.sample.toml 可入库的样例
  bridge.toml        真实配置（gitignore）
  bridge.env         只放 token（gitignore）
deploy/systemd/      systemd 单元
docs/                 方案、重构设计、机器人接口
tests/                124 条，全部离线
```

**为什么这样切**：新增一种 IM 时只写 `adapters/xxx.py`（实现 `start/stop/send_text/send_markdown/download`），OCR、改名、入库、会话上下文、重启退避全部复用。反过来，改业务只动 `core/`，不用碰任何 IM SDK。

## 启动

```bash
cp config/bridge.sample.toml config/bridge.toml   # 填飞书 chats、社工地址
printf 'SW_ADMIN_TOKEN=sk-sw-xxx\n' > config/bridge.env && chmod 600 config/bridge.env

.venv/bin/python -m bridge config        # 看脱敏后的生效配置与待补项
.venv/bin/python -m bridge run --once --dry-run   # 演练：只识别不写库
.venv/bin/python -m bridge run           # 常驻（systemd 跑的就是这个）
```

systemd 托管：

```bash
cp deploy/systemd/sw-bridge-lark.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sw-bridge-lark.service
journalctl --user -u sw-bridge-lark.service -f
```

常驻服务已在 portal 的 systemd 面板里可见（来源标注 `sw-bridge-lark`）。

## 端侧做什么

```
收到图片 → 下载 → RapidOCR 识别 → 改名「日期_识别文字.jpg」 → 按会话上下文选定的项目/活动上传
```

服务端**不做 OCR、不猜归属**：项目的活动目录必须在上传时给定，所以先在单聊里发 `项目 X`、`活动 Y`。改好的文件名会记进 `_photos.json` 的 `original`。

## 关键前提

- 社工服务端 `social-worker` **零改动**，只调它的 HTTP API
- API 在本机 `127.0.0.1:8001`，图片不出机器
- 飞书一个应用**同时只能一条事件长连接**，DSH 已占用 → 当前走轮询（最多 5 秒延迟）；要实时需再建一个专用应用并用 `profile` 隔离

## 历史

前几轮方案被官方能力限制证伪，证据在 [docs/方案.md](docs/方案.md)：

1. **企微 AIBot 长连接**：外部客户群不允许加机器人；群聊只收文本/图文
2. **企微自建应用回调**：只推通讯录变更，没有消息内容
3. **微信小程序**：需公网域名备案 + nginx 反代 sudo
4. **企微 HTTPS 桥接服务**（8002）：路线作废，代码已删

OCR、改名、社工客户端这三层在这几轮里一直复用，最终收敛成本仓的 `core/`。
