# Shared helpers for the Windows setup scripts and the graphical setup wizard.
# Dot-source this file. Secrets are only read from the clipboard and saved as user environment
# variables; nothing here prints, logs, or returns a secret except to the caller that saves it.

$SetupScriptsDir = $PSScriptRoot
$SetupSkillRoot = Split-Path $SetupScriptsDir -Parent
$SetupSkillsHome = Split-Path $SetupSkillRoot -Parent
$WebpageRepoUrl = "https://github.com/anaisyli/customer-confirmation-webpage.git"
$WebpageRepoPage = "https://github.com/anaisyli/customer-confirmation-webpage"
$MinerUTokenPage = "https://mineru.net/apiManage/token"
$ExtendKeyPage = "https://www.extend.ai/"
$ReductoKeyPage = "https://studio.reducto.ai"

function Find-Python310Plus {
    $candidates = [System.Collections.Generic.List[string]]::new()
    foreach ($name in @("python.exe", "python3.exe")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $candidates.Add($cmd.Source) }
    }
    foreach ($base in @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python"),
        "C:\Python313", "C:\Python312", "C:\Python311", "C:\Python310",
        "C:\Program Files\Python313", "C:\Program Files\Python312", "C:\Program Files\Python311"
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

function Get-WebpageSkillDir { return (Join-Path $SetupSkillsHome "customer-confirmation-webpage") }

function Test-WebpageSkill { return (Test-Path -LiteralPath (Join-Path (Get-WebpageSkillDir) "SKILL.md") -PathType Leaf) }

function Update-ProcessPath {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
}

function Get-UserSetting([string]$Name) {
    $value = [Environment]::GetEnvironmentVariable($Name, "Process")
    if ([string]::IsNullOrWhiteSpace($value)) { $value = [Environment]::GetEnvironmentVariable($Name, "User") }
    return $value
}

function Get-MinerUState {
    $token = Get-UserSetting "MINERU_API_TOKEN"
    if ([string]::IsNullOrWhiteSpace($token)) { $token = Get-UserSetting "MINERU_TOKEN" }
    $exp = Get-UserSetting "MINERU_API_EXPIRES_ON"
    $daysLeft = $null
    if ($exp -and ($exp -match '^\d{4}-\d{2}-\d{2}$')) {
        try {
            $dt = [datetime]::ParseExact($exp, "yyyy-MM-dd", [Globalization.CultureInfo]::InvariantCulture)
            $daysLeft = [int][math]::Floor(($dt - (Get-Date).Date).TotalDays)
        } catch {}
    }
    return @{ Configured = (-not [string]::IsNullOrWhiteSpace($token)); ExpiresOn = $exp; DaysLeft = $daysLeft }
}

function Test-ExtendConfigured { return (-not [string]::IsNullOrWhiteSpace((Get-UserSetting "EXTEND_API_KEY"))) }

function Test-ReductoConfigured { return (-not [string]::IsNullOrWhiteSpace((Get-UserSetting "REDUCTO_API_KEY"))) }

function Test-IsoDate([string]$Text) {
    $parsed = [datetime]::MinValue
    return [datetime]::TryParseExact($Text, "yyyy-MM-dd", [Globalization.CultureInfo]::InvariantCulture,
        [Globalization.DateTimeStyles]::None, [ref]$parsed)
}

function Read-ClipboardSecret {
    <# Reads a Token / Key from the clipboard, clears the clipboard, validates it and returns it.
       Throws a plain-language message when the clipboard does not hold exactly one secret. #>
    param(
        [Parameter(Mandatory)][string]$Label,
        [string]$EnvName = ""
    )
    $clipboard = Get-Clipboard -Raw -ErrorAction Stop
    try { Set-Clipboard -Value " " -ErrorAction Stop } catch {
        Write-Host "提醒：剪贴板没能清空，设置完成后请随便复制一段普通文字覆盖它。" -ForegroundColor Yellow
    }
    if ($null -eq $clipboard) { throw "剪贴板里没有文字。请先在网页上点「复制」，再试一次。" }
    $secret = $clipboard.TrimEnd([char[]]"`r`n")
    $clipboard = $null
    if ([string]::IsNullOrWhiteSpace($secret)) { throw "剪贴板是空的。请先在网页上点「复制」，再试一次。" }
    if ($secret.Contains("`r") -or $secret.Contains("`n")) { throw "剪贴板里有多行文字。只复制 $Label 那一行。" }
    if ($secret -ne $secret.Trim()) { throw "$Label 前后有空格。只复制 $Label 本身。" }
    if ($secret.StartsWith("Bearer ", [StringComparison]::OrdinalIgnoreCase)) { throw "不要带 'Bearer ' 前缀，只复制 $Label 本身。" }
    if ($EnvName -and $secret.StartsWith($EnvName, [StringComparison]::OrdinalIgnoreCase)) { throw "不要带 '$EnvName=' 前缀，只复制 $Label 本身。" }
    if (($secret.StartsWith('"') -and $secret.EndsWith('"')) -or ($secret.StartsWith("'") -and $secret.EndsWith("'"))) { throw "不要带引号，只复制 $Label 本身。" }
    if ($secret.Length -lt 20) { throw "只收到 $($secret.Length) 个字符，这不是完整的 $Label。请回网页重新点「复制」。" }
    return $secret
}

function Save-MinerUToken([string]$Token, [string]$Expiry) {
    [Environment]::SetEnvironmentVariable("MINERU_API_TOKEN", $Token, "User")
    [Environment]::SetEnvironmentVariable("MINERU_API_EXPIRES_ON", $Expiry, "User")
    $env:MINERU_API_TOKEN = $Token
    $env:MINERU_API_EXPIRES_ON = $Expiry
}

function Save-ExtendKey([string]$Key) {
    [Environment]::SetEnvironmentVariable("EXTEND_API_KEY", $Key, "User")
    $env:EXTEND_API_KEY = $Key
}

function Save-ReductoKey([string]$Key) {
    [Environment]::SetEnvironmentVariable("REDUCTO_API_KEY", $Key, "User")
    $env:REDUCTO_API_KEY = $Key
}

function Test-PythonImport([string]$Python, [string]$Module) {
    $code = 1
    try {
        $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
        & $Python -c "import $Module" 2>$null | Out-Null
        $code = $LASTEXITCODE
    } catch {} finally { $ErrorActionPreference = $old }
    return ($code -eq 0)
}

# ---- Install steps (each throws on a blocking failure; shared by setup_env.ps1 and the wizard) ----

function Install-PythonStep {
    $py = Find-Python310Plus
    if ($py) { Write-Host "  ✅ Python $($py.Version)：$($py.Path)" -ForegroundColor Green; return $py }
    $winget = Get-Command "winget.exe" -ErrorAction SilentlyContinue
    if ($winget) {
        Write-Host "未检测到 Python 3.10+，正在通过 winget 安装 Python 3.12（用户级）..." -ForegroundColor Yellow
        & $winget.Source install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements | Out-Host
        Update-ProcessPath
        $py = Find-Python310Plus
    }
    if (-not $py) {
        throw "未安装 Python 3.10+。请打开 https://www.python.org/downloads/ 下载安装 Python 3.12（务必勾选 Add python.exe to PATH），完成后重新检测。"
    }
    Write-Host "  ✅ Python $($py.Version)：$($py.Path)" -ForegroundColor Green
    return $py
}

function Install-PdfDepsStep([string]$Python) {
    $pipOk = $false
    try {
        & $Python -m pip install --upgrade pymupdf pypdf pillow | Out-Host
        if ($LASTEXITCODE -eq 0) { $pipOk = $true }
    } catch {}
    if (-not $pipOk) {
        Write-Host "官方源安装失败，尝试使用清华镜像重装..." -ForegroundColor Yellow
        & $Python -m pip install --upgrade pymupdf pypdf pillow -i https://pypi.tuna.tsinghua.edu.cn/simple | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "pip 安装 pymupdf / pypdf / pillow 失败，请检查网络后重试。" }
    }
    Write-Host "  ✅ pymupdf / pypdf / pillow 已就绪。" -ForegroundColor Green
    return (Test-PythonImport $Python "pymupdf")
}

function Test-ChromiumBrowser {
    # Playwright drives the Edge / Chrome already on this computer, so no extra browser download is needed.
    $roots = @(${env:ProgramFiles(x86)}, $env:ProgramFiles, $env:LOCALAPPDATA) | Where-Object { $_ }
    foreach ($root in $roots) {
        foreach ($rel in @("Microsoft\Edge\Application\msedge.exe", "Google\Chrome\Application\chrome.exe")) {
            if (Test-Path -LiteralPath "$root\$rel" -PathType Leaf) { return $true }
        }
    }
    return $false
}

# Optional: reads websites a script builds in the browser. Never blocks a build when it fails.
function Install-WebReaderStep([string]$Python) {
    $pipOk = $false
    try {
        & $Python -m pip install --upgrade playwright | Out-Host
        if ($LASTEXITCODE -eq 0) { $pipOk = $true }
    } catch {}
    if (-not $pipOk) {
        Write-Host "官方源安装失败，尝试使用清华镜像重装..." -ForegroundColor Yellow
        & $Python -m pip install --upgrade playwright -i https://pypi.tuna.tsinghua.edu.cn/simple | Out-Host
        if ($LASTEXITCODE -ne 0) {
            Write-Host "  ⚠ 网页补读（playwright）没装上，多半是网络问题。不影响建库，遇到现拼官网时会提示找知识库专员。" -ForegroundColor Yellow
            return $false
        }
    }
    if (-not (Test-ChromiumBrowser)) {
        Write-Host "没找到 Edge / Chrome，正在下载网页补读专用浏览器（约 150 MB）..." -ForegroundColor Yellow
        & $Python -m playwright install chromium | Out-Host
    }
    $ok = Test-PythonImport $Python "playwright"
    if ($ok) { Write-Host "  ✅ 网页补读（playwright）已就绪。" -ForegroundColor Green }
    return $ok
}

function Install-LibreOfficeStep {
    $lo = Find-LibreOffice
    if (-not $lo) {
        $winget = Get-Command "winget.exe" -ErrorAction SilentlyContinue
        if ($winget) {
            Write-Host "未检测到 LibreOffice，正在通过 winget 安装..." -ForegroundColor Yellow
            & $winget.Source install -e --id TheDocumentFoundation.LibreOffice --accept-package-agreements --accept-source-agreements | Out-Host
            $lo = Find-LibreOffice
        }
    }
    if ($lo) { Write-Host "  ✅ LibreOffice：$lo" -ForegroundColor Green }
    return $lo
}

function Install-WebpageSkillStep {
    $webpageDir = Get-WebpageSkillDir
    if (Test-WebpageSkill) { Write-Host "  ✅ 已安装：$webpageDir" -ForegroundColor Green; return $true }
    $git = Get-Command "git.exe" -ErrorAction SilentlyContinue
    if (-not $git) {
        Write-Host "  ⚠ 未检测到 git，跳过自动下载 $WebpageRepoUrl（不影响基础建库）。" -ForegroundColor Yellow
        return $false
    }
    Write-Host "未找到配套 Skill，正在克隆到 $webpageDir ..." -ForegroundColor Yellow
    try {
        & $git.Source clone $WebpageRepoUrl $webpageDir | Out-Host
        if ($LASTEXITCODE -eq 0) { Write-Host "  ✅ 已安装：$webpageDir" -ForegroundColor Green; return $true }
        Write-Host "  ⚠ 自动克隆未成功（可稍后在 Codex 中按 SOP 安装 $WebpageRepoUrl）。" -ForegroundColor Yellow
    } catch {
        Write-Host "  ⚠ 自动克隆失败：$($_.Exception.Message)" -ForegroundColor Yellow
    }
    return $false
}
