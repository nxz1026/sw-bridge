# 社工工作台 · 微信小程序接入

把社工工作台（social-worker）接到微信小程序：拍照/选文件 → OCR 识别 → 自动改文件名 → 写入社工 API。

**当前状态：方案阶段，未写代码。** 方案全文见 [docs/方案.md](docs/方案.md)。

## 背景

前两轮方案（企业微信 AIBot 长连接、企微自建应用 HTTPS 回调）均被官方能力限制证伪，具体证据见方案文档第 1 章。本项目是第三次架构转向的产物。

## 目录

```
bridge/                  桥接层（Python，复用自旧仓，已通过测试）
  config.py              配置加载，token 走环境变量
  sw_client.py           社工 API 客户端（测过 10 passed）
  ocr.py                 RapidOCR 封装，按行聚类
  naming.py              从 OCR 文本生成文件名
docs/方案.md             方案真相源
bridge_config.json.example
.gitignore
```

## 关键前提

- 社工服务端 `social-worker` **零改动**
- 社工服务器与 API 服务端都在**大阪本机**（127.0.0.1:8001）
- 桥接层用本机回环调社工 API，数据不出机器
- 小程序 → 云函数 → nginx `/bridge/` → 桥接层 → 社工 API

## 历史说明

`bridge/` 下 620 行代码是在上一轮（企微 AIBot 方案）中完成并验收的，随旧仓删除前已备份至此。原测试文件（`tests/test_sw_client.py`、`tests/test_ocr.py`、`tests/test_naming.py`）在旧仓中，未一并保留，后续需要在本仓重建。
