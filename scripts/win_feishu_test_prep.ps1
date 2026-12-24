<#
.SYNOPSIS
  在 Windows 桌面生成 sw-bridge 飞书助理 v2.1 端到端测试素材（零第三方依赖）。
.DESCRIPTION
  使用 .NET System.Drawing 生成 3 张清晰中文图片（供 RapidOCR 触发活动照/物资照/发票三分流）
  与 1 份签到表文本文档，统一保存在 Desktop\sw-bridge-e2e-assets\。
#>

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing

$OutDir = Join-Path ([Environment]::GetFolderPath("Desktop")) "sw-bridge-e2e-assets"
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

function New-TextImage {
    param(
        [string]$FilePath,
        [string[]]$Lines,
        [string]$BgHex = "#FFFFFF"
    )
    $bmp = New-Object System.Drawing.Bitmap 960, 540
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
    $g.Clear([System.Drawing.ColorTranslator]::FromHtml($BgHex))

    $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(40, 100, 160), 6)
    $g.DrawRectangle($pen, 24, 24, 912, 492)

    $fontTitle = New-Object System.Drawing.Font("Microsoft YaHei", 32, [System.Drawing.FontStyle]::Bold)
    $fontBody  = New-Object System.Drawing.Font("Microsoft YaHei", 24, [System.Drawing.FontStyle]::Regular)
    $brush = [System.Drawing.Brushes]::Black

    $y = 70
    for ($i = 0; $i -lt $Lines.Length; $i++) {
        $f = if ($i -eq 0) { $fontTitle } else { $fontBody }
        $g.DrawString($Lines[$i], $f, $brush, 60, $y)
        $y += if ($i -eq 0) { 85 } else { 64 }
    }

    $bmp.Save($FilePath, [System.Drawing.Imaging.ImageFormat]::Png)
    $fontTitle.Dispose(); $fontBody.Dispose(); $pen.Dispose(); $g.Dispose(); $bmp.Dispose()
}

# 1. 活动现场照 → 预期归入 11-活动照片资料
New-TextImage `
    -FilePath (Join-Path $OutDir "01_WIN_E2E_活动现场照.png") `
    -Lines @(
        "A社区社区 居民议事会活动现场",
        "时间：2026年12月14日",
        "参与居民合影与现场交流",
        "标记：WIN_E2E_ACTIVITY"
    )

# 2. 物资实物照 → 预期触发物资分流 → 10-物资照片资料
New-TextImage `
    -FilePath (Join-Path $OutDir "02_WIN_E2E_采购物资照.png") `
    -Lines @(
        "活动采购物资领取实物照",
        "物品：矿泉水 2箱、劳保手套 30副",
        "物资清单核对现场",
        "标记：WIN_E2E_MATERIAL"
    )

# 3. 电子发票 → 预期触发发票分流 → 12-发票
New-TextImage `
    -FilePath (Join-Path $OutDir "03_WIN_E2E_电子发票.png") `
    -Lines @(
        "增值税电子普通发票",
        "发票号码：261214008899",
        "价税合计：180.00 元",
        "开票日期：2026年12月14日 WIN_E2E"
    )

# 4. 签到表文档 → 预期触发文档分流 → 03-签到表
$SignPath = Join-Path $OutDir "04_WIN_E2E_活动签到表.txt"
@"
A社区社区活动签到表（WIN_E2E 自动测试文件，测试后可删除）
1. 居民A - 已签到
2. 李大爷 - 已签到
3. 王师傅 - 已签到
"@ | Set-Content -Path $SignPath -Encoding UTF8

Write-Host "已生成 4 份测试素材到：$OutDir" -ForegroundColor Green
Get-ChildItem $OutDir | Select-Object Name, Length | Format-Table -AutoSize
