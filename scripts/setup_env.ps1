param(
    [switch]$SelfTest,
    [ValidateSet("auto", "all", "mineru", "reducto", "python", "deps", "libreoffice", "webpage", "webreader")]
    [string]$Mode = "auto"
)

# One-click Windows environment + API setup & renewal for compile-enterprise-knowledge.
# Tokens stay in local Windows user environment variables and clipboard only; never sent to AI chat.
# The single-step modes (python / deps / libreoffice / webpage) run without prompts; the
# graphical wizard (安装向导-Windows.cmd) uses them so both share one install routine.

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "setup_common.ps1")
$CheckTools = Join-Path $PSScriptRoot "check_tools.py"
$MinerUScript = Join-Path $PSScriptRoot "setup_mineru.ps1"
$ReductoScript = Join-Path $PSScriptRoot "setup_reducto.ps1"

if ($SelfTest) {
    foreach ($req in @($CheckTools, $MinerUScript, $ReductoScript)) {
        if (-not (Test-Path -LiteralPath $req -PathType Leaf)) {
            throw "缺少必要脚本：$req"
        }
    }
    $py = Find-Python310Plus
    if (-not $py) { throw "自检未找到 Python 3.10+。" }
    Write-Host "Windows 一键安装脚本结构自检通过。Python $($py.Version): $($py.Path)" -ForegroundColor Green
    exit 0
}

switch ($Mode) {
    "python" { [void](Install-PythonStep); exit 0 }
    "deps" {
        $py = Find-Python310Plus
        if (-not $py) { throw "还没有 Python 3.10+，请先安装 Python。" }
        if (-not (Install-PdfDepsStep $py.Path)) { exit 4 }
        exit 0
    }
    "libreoffice" { if (Install-LibreOfficeStep) { exit 0 } else { exit 1 } }
    "webpage" { if (Install-WebpageSkillStep) { exit 0 } else { exit 1 } }
    "webreader" {
        $py = Find-Python310Plus
        if (-not $py) { throw "还没有 Python 3.10+，请先安装 Python。" }
        if (Install-WebReaderStep $py.Path) { exit 0 } else { exit 1 }
    }
}

Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "  企业知识库 · Windows 一键环境准备与 API 设置" -ForegroundColor Cyan
Write-Host "  （更推荐：双击 Skill 根目录的「安装向导-Windows.cmd」用图形界面完成）" -ForegroundColor Cyan
Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host ""

$pyInfo = Find-Python310Plus
$loPath = Find-LibreOffice
$mineruState = Get-MinerUState

if ($Mode -eq "auto" -and $pyInfo -and $loPath) {
    Write-Host "检测到基础环境已安装（Python $($pyInfo.Version) / LibreOffice）。" -ForegroundColor Green
    if ($mineruState.Configured) {
        if ($null -ne $mineruState.DaysLeft -and $mineruState.DaysLeft -le 14) {
            Write-Host "提醒：MinerU Token 到期日为 $($mineruState.ExpiresOn)（剩 $($mineruState.DaysLeft) 天），建议选 [2] 更新！" -ForegroundColor Yellow
        } elseif ($mineruState.ExpiresOn) {
            Write-Host "当前 MinerU Token 已绑定（到期日：$($mineruState.ExpiresOn)）。" -ForegroundColor Green
        } else {
            Write-Host "当前 MinerU Token 已绑定。" -ForegroundColor Green
        }
    } else {
        Write-Host "当前尚未绑定 MinerU Token。" -ForegroundColor Yellow
    }
    Write-Host ""
    Write-Host "请选择要执行的操作："
    Write-Host "  [1] 一键检查并补齐全部环境 + API"
    Write-Host "  [2] 仅绑定 / 90 天换新 MinerU Token"
    Write-Host "  [3] 仅配置 / 更新 Reducto API Key（可选，+86 暂缓期可跳过）"
    $pick = Read-Host "输入数字并按 Enter（直接按 Enter 默认选 1）"
    if ($pick -eq "2") { $Mode = "mineru" }
    elseif ($pick -eq "3") { $Mode = "reducto" }
    else { $Mode = "all" }
} elseif ($Mode -eq "auto") {
    $Mode = "all"
}

if ($Mode -eq "mineru") {
    & $MinerUScript
    exit $LASTEXITCODE
}
if ($Mode -eq "reducto") {
    & $ReductoScript
    exit $LASTEXITCODE
}

# 1. Python 3.10+
Write-Host "[1/6] 检查 Python 3.10+..." -ForegroundColor Cyan
$pyInfo = Install-PythonStep

# 2. Python packages
Write-Host "[2/6] 安装 / 检查 PDF 与图片依赖 (pymupdf, pypdf, pillow)..." -ForegroundColor Cyan
if (-not (Install-PdfDepsStep $pyInfo.Path)) {
    Write-Host "  ⚠ PyMuPDF 已安装但无法加载，通常是 Windows「智能应用控制」拦截了它（不是每台电脑都开着）。" -ForegroundColor Yellow
    Write-Host "    处理：Windows 安全中心 → 应用和浏览器控制 → 智能应用控制设置 → 选「关闭」，然后重新运行本脚本。" -ForegroundColor Yellow
    Write-Host "    还不行请先找知识库专员。不处理也能建库，但画册分栏、原页截图和 AI 看图核对会用不了。" -ForegroundColor Yellow
    try { Start-Process "windowsdefender://appbrowser" } catch {}
}

# 3. LibreOffice
Write-Host "[3/6] 检查 LibreOffice..." -ForegroundColor Cyan
if (-not (Install-LibreOfficeStep)) {
    Write-Host "  ⚠ 未自动安装 LibreOffice（仅影响旧版 .xls/.doc/.ppt 与 PPT 截图）。可前往 https://www.libreoffice.org/download/ 手动安装。" -ForegroundColor Yellow
}

# 4. Companion skill: customer-confirmation-webpage
Write-Host "[4/6] 检查配套网页 Skill (customer-confirmation-webpage)..." -ForegroundColor Cyan
[void](Install-WebpageSkillStep)

# 5. Optional website reader for script-built sites
Write-Host "[5/6] 网页补读（可选，读浏览器现拼的官网；装不上也能建库）..." -ForegroundColor Cyan
[void](Install-WebReaderStep $pyInfo.Path)

# 6. API Tokens
Write-Host "[6/6] MinerU / Reducto API 配置..." -ForegroundColor Cyan
$mineruState = Get-MinerUState
$needMinerU = (-not $mineruState.Configured) -or ($null -ne $mineruState.DaysLeft -and $mineruState.DaysLeft -le 14)
if ($mineruState.Configured) {
    $expNote = if ($mineruState.ExpiresOn) { "到期日：$($mineruState.ExpiresOn)" } else { "未记录到期日" }
    Write-Host "  MinerU 当前已绑定（$expNote）。" -ForegroundColor Green
} else {
    Write-Host "  MinerU 尚未绑定（推荐免费注册：https://mineru.net/）。" -ForegroundColor Yellow
}
$promptHint = if ($needMinerU) { "是否现在绑定 / 更新 MinerU Token？(Y/n，直接按 Enter 默认是)" } else { "是否重新绑定 / 更新 MinerU Token？(y/N，直接按 Enter 默认跳过)" }
$ansM = Read-Host "  $promptHint"
$doMinerU = if ($needMinerU) { $ansM -notmatch '^[nN]' } else { $ansM -match '^[yY]' }
if ($doMinerU) {
    & $MinerUScript
}

Write-Host ""
Write-Host "  [可选] Reducto API Key（当前中国 +86 注册暂缓期可直接跳过，直接按 Enter 跳过）。" -ForegroundColor DarkGray
$ansR = Read-Host "  是否已有 Reducto API Key 并现在配置？(y/N)"
if ($ansR -match '^[yY]') {
    & $ReductoScript
}

Write-Host ""
Write-Host "正在运行最终环境自检 (check_tools.py)..." -ForegroundColor Cyan
& $pyInfo.Path $CheckTools
Write-Host ""
Write-Host "全部完成！如本次刚安装软件或修改了 Token，请完全退出并重启 Codex / Claude Code。" -ForegroundColor Green
