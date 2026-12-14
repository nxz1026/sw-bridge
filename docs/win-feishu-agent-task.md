# 飞书助理（sw-bridge v2.1）Windows Computer Use 全自动端到端测试任务单

> **给执行 Agent 的说明**：你是本次测试的执行者。请按照本文档从「步骤 0」到「步骤 9」顺序执行，**先在 Windows 上自动生成测试素材，再操作飞书桌面客户端与机器人「社工工作台」单聊完成逐项测试与视觉验收**，最后输出一份结构化测试报告。

---

## 安全边界（必须遵守）
1. **禁止点击卡片上的「📤 提交督导审阅 / 提交审阅」按钮**（避免修改生产活动审阅状态）。
2. 所有测试素材必须使用步骤 0 生成的 `WIN_E2E` 临时文件，不要上传用户电脑上的其他文件。
3. 每步发送消息或点击按钮后，常规卡片最多等待 **15 秒**，生成简报最多等待 **90 秒**；若超时或出现红色报错卡片，截图记录为 `FAIL` 后继续执行后续 Case。

---

## 步骤 0：在 Windows 上自动生成 4 份测试素材

请打开 PowerShell（或直接调用终端工具）执行下面这段脚本，会在桌面自动创建 `sw-bridge-e2e-assets` 文件夹并生成 3 张带清晰中文文字的图片（供 OCR 触发活动照/物资照/发票三分流）和 1 份签到表文本：

```powershell
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing

$OutDir = Join-Path ([Environment]::GetFolderPath("Desktop")) "sw-bridge-e2e-assets"
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

function New-TextImage {
    param([string]$FilePath, [string[]]$Lines)
    $bmp = New-Object System.Drawing.Bitmap 960, 540
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
    $g.Clear([System.Drawing.Color]::White)
    $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(40, 100, 160), 6)
    $g.DrawRectangle($pen, 24, 24, 912, 492)
    $fontTitle = New-Object System.Drawing.Font("Microsoft YaHei", 32, [System.Drawing.FontStyle]::Bold)
    $fontBody  = New-Object System.Drawing.Font("Microsoft YaHei", 24, [System.Drawing.FontStyle]::Regular)
    $y = 70
    for ($i = 0; $i -lt $Lines.Length; $i++) {
        $f = if ($i -eq 0) { $fontTitle } else { $fontBody }
        $g.DrawString($Lines[$i], $f, [System.Drawing.Brushes]::Black, 60, $y)
        $y += if ($i -eq 0) { 85 } else { 64 }
    }
    $bmp.Save($FilePath, [System.Drawing.Imaging.ImageFormat]::Png)
    $fontTitle.Dispose(); $fontBody.Dispose(); $pen.Dispose(); $g.Dispose(); $bmp.Dispose()
}

New-TextImage (Join-Path $OutDir "01_WIN_E2E_活动现场照.png") @(
    "惠民社区 居民议事会活动现场",
    "时间：2026年12月14日",
    "参与居民合影与现场交流",
    "标记：WIN_E2E_ACTIVITY"
)
New-TextImage (Join-Path $OutDir "02_WIN_E2E_采购物资照.png") @(
    "活动采购物资领取实物照",
    "物品：矿泉水 2箱、劳保手套 30副",
    "物资清单核对现场",
    "标记：WIN_E2E_MATERIAL"
)
New-TextImage (Join-Path $OutDir "03_WIN_E2E_电子发票.png") @(
    "增值税电子普通发票",
    "发票号码：261214008899",
    "价税合计：180.00 元",
    "开票日期：2026年12月14日 WIN_E2E"
)
@"
惠民社区活动签到表（WIN_E2E 自动测试文件，测试后可删除）
1. 张阿姨 - 已签到
2. 李大爷 - 已签到
3. 王师傅 - 已签到
"@ | Set-Content -Path (Join-Path $OutDir "04_WIN_E2E_活动签到表.txt") -Encoding UTF8

Get-ChildItem $OutDir | Select-Object Name, Length
```

确认桌面 `sw-bridge-e2e-assets` 中已存在 4 个文件后，切换到 **飞书桌面客户端**，打开与机器人 **「社工工作台」** 的单聊窗口。

---

## 步骤 1–9：飞书单聊逐项 UI 测试与验收标准

### Case 1：闲聊 / 未命中意图 → 极简 3 行使用说明卡
- **操作**：输入 `你好` 并发送。
- **验收标准**：
  - [ ] 收到蓝色卡片，标题为 **「我是社工现场助理，你可以直接这样用」**，顶部带 **「3 秒上手」** 徽章；
  - [ ] 正文为简洁的 3 行编号说明（传现场素材 / 问进度查缺件 / 出简报送审）；
  - [ ] 底部包含 **「选择项目 / 活动」** 与 **「📋 查当前活动缺件」** 两个按钮。

### Case 2：卡片点选项目与活动（JSON 2.0 交互）
- **操作**：点击 Case 1 卡片上的 **「选择项目 / 活动」** 按钮（若没找到按钮则直接发送 `选择`）。
- **操作**：在卡片上点击项目按钮 **「惠民社区保障资金项目」**，待卡片刷新后，在「选择活动」下拉框中选择 **「11-共治行动-第一期」**。
- **验收标准**：
  - [ ] 卡片原地刷新（无报错提示），顶部徽章变为绿色 **「采集中」**；
  - [ ] 显示 **「✨ 生成简报」「📋 查缺件」「📤 提交审阅」** 三个按钮（切勿点「提交审阅」）；
  - [ ] 存在默认折叠的面板 **「更多操作（刷新清单 / 绑定账号）」**，点开可见刷新与绑定按钮。

### Case 3：多图连发防抖聚合 + 图片三分流（核心验收）
- **操作**：从桌面 `sw-bridge-e2e-assets` **一次性同时多选发送** 以下 3 张图片：
  1. `01_WIN_E2E_活动现场照.png`
  2. `02_WIN_E2E_采购物资照.png`
  3. `03_WIN_E2E_电子发票.png`
- **等待**：全部发出后静候 **6 秒**。
- **验收标准**：
  - [ ] **防抖不刷屏**：聊天窗口只收到 **1 张** 绿色卡片 **「现场素材已收录」**（绝非 3 张卡）；
  - [ ] **三分流准确**：卡片正文同时包含 **活动照 1 张 · 物资照 1 张 · 发票 1 张**；
  - [ ] **折叠明细可用**：点击 **「查看本次入库明细」** 可展开看到 `[活动照]`、`[物资照]`、`[发票]` 三条记录。

### Case 4：文档智能归目录
- **操作**：发送文件 `Desktop\sw-bridge-e2e-assets\04_WIN_E2E_活动签到表.txt`。
- **验收标准**：
  - [ ] 收到绿色 **「已入库」** 卡片；
  - [ ] 路径包含 **`03-签到表/`**（而非 `13-其他佐证/`）。

### Case 5：免前缀自然现场速记
- **操作**：不加任何命令前缀，直接输入并发送：
  `今天来了 26 位老人，现场反响很好（WIN_E2E测试）`
- **验收标准**：
  - [ ] 收到绿色卡片 **「已记入一线现场速记」**，正文完整显示该句内容；
  - [ ] 底部带 **「✨ 生成简报草稿」** 按钮。

### Case 6：15 项归档材料缺件速查
- **操作**：点击卡片上的 **「📋 查缺件」** 按钮（或直接发送 `还缺什么`）。
- **验收标准**：
  - [ ] 收到 **「活动材料缺件核对」** 卡片，带橙色徽章 **`缺 N 项`**；
  - [ ] 正文明确列出「已齐 X/15 项，还缺：…」；
  - [ ] 点击 **「展开查看全部 15 项核对明细」** 折叠面板可正常展开。

### Case 7：跨活动库内问答（手机一屏精简 RAG）
- **操作**：输入并发送 `惠民项目哪个活动缺得最多？`
- **验收标准**：
  - [ ] 收到蓝色卡片 **「惠民 · 库内问答」**；
  - [ ] 结论先行、分条精简（一屏可读），无乱码或报错。

### Case 8（可选，仅在飞书后台已开通 `speech_to_text:speech` 时测）：语音转文字速记
- **操作**：在飞书单聊录制并发送一段 3–5 秒中文语音（如「今天现场来了三十位居民，反响很好」）。
- **验收标准**：
  - [ ] 收到绿色卡片 **「已记入一线现场速记」**，来源标注为 **「飞书语音转文字」**，识别文字基本准确。
  - 若报错（如租户权限限制或音频格式错误），记录原始错误文案并标记 `BLOCKED/FAIL`。

### Case 9（可选）：一键异步生成带图简报
- **操作**：点击卡片上的 **「✨ 生成简报」** 按钮。
- **验收标准**：
  - [ ] 立即收到蓝卡 **「正在生成简报草稿…」**；
  - [ ] 30–90 秒内自动推送绿卡 **「带图简报草稿已就绪」**，顶部带 `配图 N 张` / `自检 M 分` 徽章；
  - [ ] 底部有 **「打开工作台审阅」** 原生跳转按钮（再次提醒：**不要点击「提交督导审阅」**）。

---

## 输出报告格式要求

测试完成后，请直接输出如下汇总表，并附上任何失败或异常卡片的文字内容/截图观察：

| Case | 测试项 | 结果 (PASS/FAIL/SKIP) | 响应耗时 | 实际卡片标题与关键内容观察 |
|---|---|---|---|---|
| 1 | 闲聊 3 行兜底卡 | | | |
| 2 | 选项目/活动交互 | | | |
| 3 | 多图防抖 + 三分流 | | | |
| 4 | 签到表文档分流 | | | |
| 5 | 免前缀现场速记 | | | |
| 6 | 15 项缺件核对卡 | | | |
| 7 | 跨活动库内问答 | | | |
| 8 | 语音转文字（可选） | | | |
| 9 | 一键生成简报（可选） | | | |

---

## 附：测试完成后清理（由服务器维护者执行）

```bash
ACT_DIR="/srv/social-work/projects/惠民社区保障资金项目/活动/11-共治行动-第一期"
find "$ACT_DIR" -type f \( -name "*WIN_E2E*" -o -name "*2026-12-14_*活动现场*" -o -name "*2026-12-14_*物资*" -o -name "*2026-12-14_*发票*" \) -print -delete
```
