# 社工工作台 · IM 机器人接入

把社工工作台（social-worker）接到即时通讯工具：单聊发图片/文档 → 端侧 OCR 改名 → 写入社工 API；机器人往群里发通知。

**当前状态：飞书机器人已上线运行**（`sw-feishu-bot.service`），钉钉版本代码就绪、等企业权限。方案见 [docs/方案.md](docs/方案.md)，机器人接口见 [docs/机器人接口.md](docs/机器人接口.md)。

## 现在能做什么

| 能力 | 飞书 | 钉钉（待权限） |
|---|---|---|
| 机器人往群里发通知 | ✅ 已实测 | 代码就绪 |
| 单聊收图片 → OCR 改名 → 进活动相册 | ✅ 已实测 | 代码就绪 |
| 单聊收文档 → 进活动/项目目录 | ✅ 已实测（轮询） | 代码就绪 |
| 群里 @机器人 触发 | ❌ 需长连接 | ✅ |

端侧做的事（服务端**不做** OCR、不猜归属）：

```
收到图片 → 下载 → RapidOCR 识别 → 改名「日期_识别文字.jpg」 → 按会话上下文里选定的项目/活动上传
```

## 目录

```
bridge/
  feishu_bot.py          飞书轮询机器人（主路线）
  dingtalk_bot.py        钉钉 Stream 机器人（备选）
  sw_client.py           社工 API 客户端
  ocr.py                 RapidOCR 封装，按行聚类
  naming.py              从 OCR 文本生成文件名
  config.py              配置加载，token 走环境变量
  server.py              企微 HTTPS 版，已作废，保留备查
tests/                   42 条测试（feishu 14 / dingtalk 9 / server / sw_client / ocr / naming）
docs/方案.md              方案真相源
docs/机器人接口.md        机器人对外接口（指令 / CLI / Python API）
docs/接口契约.md          企微小程序路线的 HTTP 契约，已作废
deploy/                  nginx、systemd 辅助脚本
```

## 快速开始（飞书）

```bash
cd /home/ubuntu/DSH/sw-miniprogram
cp bridge_config.json.example bridge_config.json   # 可选；显式给 base_url+token 时不需要
cp .env.feishu.example .env.feishu                 # 填 token 与 chat_id

.venv/bin/python -m bridge.feishu_bot bind --staff ou_xxx     # 首次：登记某人的单聊
.venv/bin/python -m bridge.feishu_bot poll --once --dry-run    # 演练：只识别不写库
.venv/bin/python -m bridge.feishu_bot poll                     # 常驻
```

## 关键前提

- 社工服务端 `social-worker` **零改动**，桥接层只调它的 HTTP API
- 社工 API 在**大阪本机** `127.0.0.1:8001`，数据不出机器
- 图片的**项目/活动归属必须在上传时确定**——服务端不接受事后猜测，所以先在单聊里发 `项目 X` / `活动 Y`
- 端侧改好的文件名会记进 `_photos.json` 的 `original`；服务端仍按 `{shot_date}_{序号:03d}.jpg` 归档

## 为什么飞书走轮询

飞书一个应用同时只允许一条事件长连接，本机 DSH 已占用（`lark-cli event consume` 报 `another event bus is already connected to this app`）。轮询 `im +chat-messages-list` 拿到同样的消息、不干扰 DSH，代价是最多 5 秒延迟。要换回长连接，需要给机器人单独建一个飞书应用。

## 历史说明

前两轮方案均被官方能力限制证伪，证据见方案文档第 1 章：

1. **企微 AIBot 长连接**：外部客户群不允许加任何机器人；群聊只能收文本/图文，图片只在单聊可用
2. **企微自建应用 HTTPS 回调**：回调只推通讯录变更事件，没有聊天消息内容
3. **微信小程序**：需要公网域名与备案，nginx `/bridge/` 反代需 sudo

`bridge/` 的核心三层（OCR、改名、社工客户端）在这三轮里一直复用。
