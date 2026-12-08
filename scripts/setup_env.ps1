param(
    [switch]$SelfTest,
    [ValidateSet("auto", "all", "mineru", "reducto")]
    [string]$Mode = "auto"
)

# One-click Windows environment + API setup & renewal for compile-enterprise-knowledge.
# Tokens stay in local Windows user environment variables and clipboard only; never sent to AI chat.

$ErrorActionPreference = "Stop"
$SkillRoot = Split-Path $PSScriptRoot -Parent
$SkillsHome = Split-Path $SkillRoot -Parent
$CheckTools = Join-Path $PSScriptRoot "check_tools.py"
$MinerUScript = Join-Path $PSScriptRoot "setup_mineru.ps1"
$ReductoScript = Join-Path $PSScriptRoot "setup_reducto.ps1"
$WebpageRepoUrl = "https://github.com/anaisyli/customer-confirmation-webpage.git"

function Find-Python310Plus {
    $candidates = [System.Collections.Generic.List[string]]::new()
    foreach ($name in @("python.exe", "python3.exe")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $candidates.Add($cmd.Source) }
    }
    foreach ($base in @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python"),
        "C:\Python312", "C:\Python311", "C:\Python310",
        "C:\Program Files\Python312", "C:\Program Files\Python311"
    )) {
        if (Test-Path -LiteralPath $base) {
            Get-ChildItem -LiteralPath $base -Filter "python.exe" -Recurse -Depth 2 -ErrorAction SilentlyContinue |
                ForEach-Object { $candidates.Add($_.FullName) }
        }
    }
    $runtimeRoot = Join-Path $env:USERPROFILE ".cache\codex-runtimes"
    if (Test-Path -LiteralPath $runtimeRoot) {
        Get-ChildItem -LiteralPath $runtimeRoot -Recurse -Filter python.exe -File -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -like "*\dependencies\python\python.exe" } |
            ForEach-Object { $candidates.Add($_.FullName) }
    }
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        if (-not $candidate -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        try {
            $ver = & $candidate -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')" 2>$null
            if ($ver -match '^(\d+)\.(\d+)$') {
                $maj = [int]$Matches[1]; $min = [int]$Matches[2]
                if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 10)) {
                    return @{ Path = $candidate; Version = $ver }
                }
            }
        } catch {}
    }
    return $null
}

function Find-LibreOffice {
    if ($env:LIBREOFFICE_PATH -and (Test-Path -LiteralPath $env:LIBREOFFICE_PATH -PathType Leaf)) {
        return $env:LIBREOFFICE_PATH
    }
    $cmd = Get-Command "soffice.exe" -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @(
        "C:\Program Files\LibreOffice\program\soffice.exe",
        "C:\Program Files (x86)\LibreOffice\program\soffice.exe"
    )) {
        if (Test-Path -LiteralPath $p -PathType Leaf) { return $p }
    }
    return $null
}

function Get-MinerUState {
    $token = $env:MINERU_API_TOKEN
    if ([string]::IsNullOrWhiteSpace($token)) { $token = [Environment]::GetEnvironmentVariable("MINERU_API_TOKEN", "User") }
    if ([string]::IsNullOrWhiteSpace($token)) { $token = $env:MINERU_TOKEN }
    $exp = $env:MINERU_API_EXPIRES_ON
    if ([string]::IsNullOrWhiteSpace($exp)) { $exp = [Environment]::GetEnvironmentVariable("MINERU_API_EXPIRES_ON", "User") }
    $daysLeft = $null
    if ($exp -and ($exp -match '^\d{4}-\d{2}-\d{2}$')) {
        try {
            $dt = [datetime]::ParseExact($exp, "yyyy-MM-dd", [Globalization.CultureInfo]::InvariantCulture)
            $daysLeft = [int][math]::Floor(($dt - (Get-Date).Date).TotalDays)
        } catch {}
    }
    return @{ Configured = (-not [string]::IsNullOrWhiteSpace($token)); ExpiresOn = $exp; DaysLeft = $daysLeft }
}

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

Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "  企业知识库 · Windows 一键环境准备与 API 设置" -ForegroundColor Cyan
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
Write-Host "[1/5] 检查 Python 3.10+..." -ForegroundColor Cyan
if (-not $pyInfo) {
    $winget = Get-Command "winget.exe" -ErrorAction SilentlyContinue
    if ($winget) {
        Write-Host "未检测到 Python 3.10+，正在通过 winget 安装 Python 3.12（用户级）..." -ForegroundColor Yellow
        & $winget.Source install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
        $pyInfo = Find-Python310Plus
    }
    if (-not $pyInfo) {
        throw "未安装 Python 3.10+。请打开 https://www.python.org/downloads/ 下载安装 Python 3.12（务必勾选 Add python.exe to PATH），完成后重新运行本脚本。"
    }
}
Write-Host "  ✅ Python $($pyInfo.Version)：$($pyInfo.Path)" -ForegroundColor Green

# 2. Python packages
Write-Host "[2/5] 安装 / 检查 PDF 与图片依赖 (pymupdf, pypdf, pillow)..." -ForegroundColor Cyan
$pipOk = $false
try {
    & $pyInfo.Path -m pip install --upgrade pymupdf pypdf pillow
    if ($LASTEXITCODE -eq 0) { $pipOk = $true }
} catch {}
if (-not $pipOk) {
    Write-Host "官方源安装失败，尝试使用清华镜像重装..." -ForegroundColor Yellow
    & $pyInfo.Path -m pip install --upgrade pymupdf pypdf pillow -i https://pypi.tuna.tsinghua.edu.cn/simple
    if ($LASTEXITCODE -ne 0) { throw "pip 安装 pymupdf / pypdf / pillow 失败，请检查网络后重试。" }
}
Write-Host "  ✅ pymupdf / pypdf / pillow 已就绪。" -ForegroundColor Green
& $pyInfo.Path -c "import pymupdf" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "  ⚠ PyMuPDF 已安装但无法加载，通常是 Windows「智能应用控制」拦截了它（不是每台电脑都开着）。" -ForegroundColor Yellow
    Write-Host "    处理：Windows 安全中心 → 应用和浏览器控制 → 智能应用控制设置 → 选「关闭」，然后重新运行本脚本。" -ForegroundColor Yellow
    Write-Host "    公司统一管理、改不了的电脑请找 IT。不处理也能建库，但画册分栏、原页截图和 AI 看图核对会用不了。" -ForegroundColor Yellow
    try { Start-Process "windowsdefender://appbrowser" } catch {}
}

# 3. LibreOffice
Write-Host "[3/5] 检查 LibreOffice..." -ForegroundColor Cyan
if (-not $loPath) {
    $winget = Get-Command "winget.exe" -ErrorAction SilentlyContinue
    if ($winget) {
        Write-Host "未检测到 LibreOffice，正在通过 winget 安装..." -ForegroundColor Yellow
        & $winget.Source install -e --id TheDocumentFoundation.LibreOffice --accept-package-agreements --accept-source-agreements
        $loPath = Find-LibreOffice
    }
}
if ($loPath) {
    Write-Host "  ✅ LibreOffice：$loPath" -ForegroundColor Green
} else {
    Write-Host "  ⚠ 未自动安装 LibreOffice（仅影响旧版 .xls/.doc/.ppt 与 PPT 截图）。可前往 https://www.libreoffice.org/download/ 手动安装。" -ForegroundColor Yellow
}

# 4. Companion skill: customer-confirmation-webpage
Write-Host "[4/5] 检查配套网页 Skill (customer-confirmation-webpage)..." -ForegroundColor Cyan
$webpageDir = Join-Path $SkillsHome "customer-confirmation-webpage"
if (Test-Path -LiteralPath (Join-Path $webpageDir "SKILL.md") -PathType Leaf) {
    Write-Host "  ✅ 已安装：$webpageDir" -ForegroundColor Green
} else {
    $git = Get-Command "git.exe" -ErrorAction SilentlyContinue
    if ($git) {
        Write-Host "未找到配套 Skill，正在克隆到 $webpageDir ..." -ForegroundColor Yellow
        try {
            & $git.Source clone $WebpageRepoUrl $webpageDir
            if ($LASTEXITCODE -eq 0) {
                Write-Host "  ✅ 已安装：$webpageDir" -ForegroundColor Green
            } else {
                Write-Host "  ⚠ 自动克隆未成功（可稍后在 Codex 中按 SOP 安装 $WebpageRepoUrl）。" -ForegroundColor Yellow
            }
        } catch {
            Write-Host "  ⚠ 自动克隆失败：$($_.Exception.Message)" -ForegroundColor Yellow
        }
    } else {
        Write-Host "  ⚠ 未检测到 git，跳过自动下载 $WebpageRepoUrl（不影响基础建库）。" -ForegroundColor Yellow
    }
}

# 5. API Tokens
Write-Host "[5/5] MinerU / Reducto API 配置..." -ForegroundColor Cyan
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
