# sw-bridge · 社工工作台 IM 桥接

把社工工作台（social-worker）接到即时通讯工具：单聊发图片/文档 → 端侧 OCR 改名 → 写入社工 API；机器人往群里发通知。

**可扩展多适配器结构（v6 薄适配层）**：当前仅保留已上线的飞书适配器（钉钉/企业微信占位代码已清理，保留 `adapters/base.py` 扩展契约）。已移除桥接层内重复的“第二大脑”（本地 RAG/路由/意图解析/LLM 客户端），**所有自由文本与本机 `faster-whisper` 语音转写结果统一转发给 `social-worker` 服务端 `POST /api/copilot/chat`（`stream=false`）**。

| 适配器 | 传输 | 状态 |
|---|---|---|
| 飞书 | 事件长连接 / 轮询 | **事件长连接已上线**（`cli_aabfdf78d678dbc6` + `profile sw-bridge`，`transport = "long"`） |

## 三层结构

```
bridge/
  __main__.py        入口：run / notify / bind / config
  config.py          配置加载（toml + 环境变量覆盖），脱敏输出
  asr.py             本机 faster-whisper 语音转写
  ocr.py             端侧 OCR
  sw_client.py       social-worker HTTP 薄客户端（含 copilot_chat 非流式转发）
  core/              薄适配业务（无第二套大脑）
    models.py          Media / InboundMessage / Reply
    sessions.py        会话上下文（含 4 小时防传串超时）+ 读取断点
    inbox.py           先收后问暂存收件箱（未选活动/超时不拒收）
    debounce.py        照片批次防抖
    pipeline.py        图片三分流与文件入库流水线
    runner.py          调度器：媒体入库 + 自由文本/语音直转 /api/copilot/chat
    actions.py         卡片回调（选项目/选活动/查缺件/生成简报/审阅）
    cards.py / card_ui.py  合并后的飞书卡片 2.0 构造器
    library.py         统计快照（项目/活动/材料齐备计数）
    rag.py             库内问答：检索证据 + 手机一屏精简 LLM 合成
    actions.py         卡片回调（选项目/活动、刷新、生成简报、查缺件、提交审阅）
    card_ui.py         飞书卡片 JSON 2.0 移动端优先设计原语与卡片壳
    cards_guide.py     引导、状态、选择、问答、绑定、问题与错误卡片
    cards_people.py    人员通讯录详情、列表/待跟进、速录确认卡片
    cards_workflow.py  入库、多图汇总、速记、简报、缺件、审阅与语音卡片
    cards.py           卡片统一重导出门面（向后兼容入口）
    text_router.py     声明式 7 步顺序文本路由管线（从 runner.py 抽离）
    debounce.py        多图 3 秒防抖缓冲（连发合并成一张汇总卡片）
    pipeline.py        图片流（OCR→改名→三分流）、文件流（智能归目录）、公众号链接入库
    runner.py          建 handler（3 秒多图防抖、免前缀现场模式、极简 3 行兜底卡）、退避重启
  adapters/          IM 差异全在这里
    base.py            Adapter 契约
    feishu/            飞书（poll / long 两种传输）
    dingtalk.py        钉钉 Stream
    wecom.py           企业微信占位
  asr.py             本地 faster-whisper 语音识别（av 内存解码 16kHz + int8 CPU）
  ocr.py             RapidOCR 封装
  naming.py          从 OCR 文本生成文件名
  sw_client.py       社工 API 客户端
config/
  bridge.sample.toml 可入库的样例
  bridge.toml        真实配置（gitignore）
  bridge.env         只放 token（gitignore）
deploy/systemd/      systemd 单元
docs/                 方案、v2 重塑方案与实施记录、机器人接口
tests/                229 条，全部离线（含移动端卡片布局守卫）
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
cp deploy/systemd/sw-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sw-bridge.service
journalctl --user -u sw-bridge.service -f
```

常驻服务已在 portal 的 systemd 面板里可见（来源标注 `sw-bridge`）。

**上手说明**：单聊发 `使用` 会回一张三步卡片（选归属 → 传材 → 查进度），带「开始选择」按钮。

**库内问答**：直接问「A社区项目哪个活动缺得最多？」这类统计问题，走统计快照 + 文档片段 + LLM，
详见 [docs/机器人接口.md](docs/机器人接口.md#11-库内问答rag)。

当前线上状态：

| 项 | 值 |
|---|---|
| 应用 | `cli_aabfdf78d678dbc6`（社工工作台），lark-cli profile `sw-bridge` |
| 传输 | `transport = "long"`（事件长连接，独立应用独占一条） |
| 会话 | 单聊 `oc_32fe48f97a8b9071149cb20b149f48dc`；群 `oc_01c5a08b409573c29c7f0f482e359bfa`（shegongWokrplace，群通知默认发这里） |
| 服务 | `sw-bridge.service`（user 级，`enabled` + `active`） |

## 端侧做什么（v2.1 社工现场助理）

```
发语音 → 本地 faster-whisper 转写（SW_ASR_MODEL=small）→ LLM 多意图分析与代码约束
       → 自动匹配项目/活动 + 提炼速记 + 查缺件/问答/立即或发图后自动生成简报（提交审阅需二次确认；纯闲聊不入账）
发照片/文档 → 未选活动或超时 4h 自动暂存 → 点选活动一键全部归档
连发多图 → RapidOCR 改名 + 活动照/物资照/发票三分流 → 3 秒防抖合并成 1 张极简卡片
有效活动内发文字 → 自动记入现场速记 → 一键生成带图简报 → 查缺件 → 提交督导审阅（带 AI 预审）
通讯录指令 → 通讯录/查人 <关键词>（脱敏展示）· 回访 <姓名/#编号> <内容> · 新增人员 <姓名> [楼栋] [标签] [电话]（预览确认入库，重复可强制新增）
未命中意图 / 闲聊 → 推送极简 3 行使用说明卡（带快捷按钮）
```

详细设计与实施日志见 [docs/v2-重塑方案与实施记录.md](docs/v2-重塑方案与实施记录.md)。

## 关键前提

- 单聊里发 `选择` 会收到一张可点卡片：点项目按钮、选活动下拉，选完再发图片就直接归档；
  清单 60 秒自动过期，也可点卡片底部「刷新清单」立即重取
- 社工服务端 `social-worker` **零改动**，只调它的 HTTP API
- API 在本机 `127.0.0.1:8001`，图片不出机器
- 飞书一个应用**同时只能一条事件长连接**：当前线上用专用应用 `cli_aabfdf78d678dbc6`（lark-cli profile `sw-bridge`）独占一条 `transport = "long"`，`sw-bridge.service` 常驻；不要再在其它进程里跑同一应用的事件长连接，否则互踢。历史遗留的旧应用 `cli_a954bc4ca37ddcd4` 已弃用，仅 `docs/方案.md` 留档
- **`open_id` 是应用级的**：换应用后同一个人的 `open_id` 会变，旧值发给新应用报 `99992361 invalid open_id`

## 历史

前几轮方案被官方能力限制证伪，证据在 [docs/方案.md](docs/方案.md)：

1. **企微 AIBot 长连接**：外部客户群不允许加机器人；群聊只收文本/图文
2. **企微自建应用回调**：只推通讯录变更，没有消息内容
3. **微信小程序**：需公网域名备案 + nginx 反代 sudo
4. **企微 HTTPS 桥接服务**（8002）：路线作废，代码已删

OCR、改名、社工客户端这三层在这几轮里一直复用，最终收敛成本仓的 `core/`。
