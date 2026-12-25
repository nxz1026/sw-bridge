# sw-bridge · 社工工作台 IM 桥接（v7 薄适配层）

将飞书消息、语音、图片与文档接到 `social-worker` v7 工作台：所有核心状态与业务大脑均在服务端，本仓只做 **IM 协议适配、端侧 OCR/ASR、收件箱投喂与移动端免登卡片**。

| 适配器 | 传输 | 状态 |
| --- | --- | --- |
| 飞书 | 事件长连接 | 已上线（`sw-bridge.service`，`transport = "long"`） |

## 核心能力（v7）

- **收件箱直投**：单聊发送照片、发票、音频、Word/Excel/PDF 直接调用 `POST /api/v7/units/{unit_id}/inbox`，由服务端自动识别、提取事实并挂接资产池。
- **三脉冲与红黄灯卡片**：卡片快捷触发 `pre_pack` / `post_pack` / `finance_pack` 生成与红黄灯体检，支持一键跳转移动端外勤轻应用 `#/m/units/<unit_id>`（带 `?feishu_login=<ticket>` 一键免登）。
- **语音转写 + Copilot 转发**：本地 `faster-whisper` 转写与自由文本统一转发至服务端 `POST /api/copilot/chat`（`stream=false`），不在桥接层维护第二套路由或 LLM 大脑。
- **通讯录快捷指令**：支持查询居民、新增跟进记录与脱敏卡片展示。

## 目录结构

```
bridge/
  __main__.py        CLI 入口：run / notify / bind / config
  config.py          配置加载（toml + 环境变量覆盖）
  asr.py             本地 faster-whisper 语音转写
  ocr.py             端侧 RapidOCR
  sw_client.py       social-worker v7 HTTP 薄客户端
  core/              适配器无关薄业务（sessions / inbox / debounce / pipeline / runner / actions / cards*）
  adapters/          IM 协议适配（base.py 契约 + feishu/）
config/              bridge.sample.toml（真实配置与 env 已 gitignore）
deploy/systemd/      sw-bridge.service 单元
tests/               离线 pytest 套件（55 passed）
```

## 启动与测试

```bash
cp config/bridge.sample.toml config/bridge.toml
printf 'SW_ADMIN_TOKEN=sk-sw-xxx\n' > config/bridge.env && chmod 600 config/bridge.env

.venv/bin/python -m bridge config
.venv/bin/python -m pytest -q
systemctl --user restart sw-bridge.service
journalctl --user -u sw-bridge.service -f
```

## 注意事项

- 飞书同一个应用同时只能保持一条事件长连接，勿在多进程重复启动同一应用。
- `open_id` 为应用级标识，更换应用后需重新完成绑定。
