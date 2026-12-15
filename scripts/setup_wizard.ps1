param(
    [switch]$SelfTest
)

# Graphical setup wizard for Windows (opened by 安装向导-Windows.cmd in the Skill root).
# Shows each requirement with ✔ / ✖ / ⚠, installs what is missing through setup_env.ps1's
# single-step modes, and binds MinerU / Reducto keys from the clipboard. Secrets are never
# shown, logged, or passed on a command line; they only go to user environment variables.

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "setup_common.ps1")
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$SetupEnv = Join-Path $PSScriptRoot "setup_env.ps1"
$CheckTools = Join-Path $PSScriptRoot "check_tools.py"
$MinerUClient = Join-Path $PSScriptRoot "mineru_client.py"
$ExtendClient = Join-Path $PSScriptRoot "extend_client.py"
$ReductoClient = Join-Path $PSScriptRoot "reducto_client.py"
$PowerShellExe = (Get-Process -Id $PID).Path
$PythonDownload = "https://www.python.org/downloads/"
$LibreOfficeDownload = "https://www.libreoffice.org/download/"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$script:Py = $null
$script:Queue = [System.Collections.Generic.Queue[object]]::new()
$script:Current = $null
$script:State = @{}
$script:AfterFixAll = $false
$script:PendingSecret = $null

$Green = [System.Drawing.Color]::FromArgb(22, 128, 61)
$Red = [System.Drawing.Color]::FromArgb(200, 40, 40)
$Orange = [System.Drawing.Color]::FromArgb(196, 110, 0)
$Gray = [System.Drawing.Color]::FromArgb(110, 110, 110)
$Blue = [System.Drawing.Color]::FromArgb(30, 90, 180)
$FontName = "Microsoft YaHei UI"
$FontNormal = New-Object System.Drawing.Font($FontName, 10)
$FontBold = New-Object System.Drawing.Font($FontName, 10, [System.Drawing.FontStyle]::Bold)
$FontTitle = New-Object System.Drawing.Font($FontName, 15, [System.Drawing.FontStyle]::Bold)
$FontStatus = New-Object System.Drawing.Font("Segoe UI Symbol", 16, [System.Drawing.FontStyle]::Bold)

# ---------------------------------------------------------------- helpers

function Show-Message([string]$Text, [string]$Icon = "Information", [string]$Buttons = "OK") {
    return [System.Windows.Forms.MessageBox]::Show($script:Form, $Text, "企业知识库 · 安装向导",
        [System.Windows.Forms.MessageBoxButtons]::$Buttons, [System.Windows.Forms.MessageBoxIcon]::$Icon)
}

function Write-Log([string]$Text) {
    if (-not $script:LogBox) { return }
    $stamp = (Get-Date).ToString("HH:mm:ss")
    $script:LogBox.AppendText("[$stamp] $Text`r`n")
}

function Open-Url([string]$Url) { try { Start-Process $Url } catch { Show-Message "请手动打开：$Url" } }

function Format-Arg([string]$Value) {
    if ($Value -match '[\s"]') { return '"' + ($Value -replace '"', '\"') + '"' }
    return $Value
}

function Get-SetupEnvCommand([string]$Mode) {
    # Run setup_env.ps1 in a child PowerShell whose console encoding is UTF-8, so Chinese output survives.
    $path = $SetupEnv.Replace("'", "''")
    $cmd = "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding `$false; & '$path' -Mode $Mode; exit `$LASTEXITCODE"
    return @("-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $cmd)
}

function ConvertFrom-JsonText([string]$Text) {
    if ([string]::IsNullOrWhiteSpace($Text)) { return $null }
    $start = $Text.IndexOf("{")
    $end = $Text.LastIndexOf("}")
    if ($start -lt 0 -or $end -le $start) { return $null }
    try { return ($Text.Substring($start, $end - $start + 1) | ConvertFrom-Json) } catch { return $null }
}

# ---------------------------------------------------------------- background jobs

function Add-Job([string]$Title, [string]$File, [string[]]$Arguments, [scriptblock]$OnDone) {
    $script:Queue.Enqueue(@{ Title = $Title; File = $File; Arguments = $Arguments; OnDone = $OnDone })
    if (-not $script:Current) { Start-NextJob }
}

function Start-NextJob {
    if ($script:Queue.Count -eq 0) {
        $script:Current = $null
        $script:Timer.Stop()
        Set-Busy $false
        return
    }
    $job = $script:Queue.Dequeue()
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $job.File
    $info.Arguments = (($job.Arguments | ForEach-Object { Format-Arg $_ }) -join " ")
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $info.WorkingDirectory = $SetupSkillRoot
    Set-Busy $true $job.Title
    Write-Log "▶ $($job.Title)"
    try {
        $job.Process = [System.Diagnostics.Process]::Start($info)
        $job.OutTask = $job.Process.StandardOutput.ReadToEndAsync()
        $job.ErrTask = $job.Process.StandardError.ReadToEndAsync()
        $job.Started = Get-Date
        $script:Current = $job
        $script:Timer.Start()
    } catch {
        Write-Log "启动失败：$($_.Exception.Message)"
        $script:Current = $null
        if ($job.OnDone) { & $job.OnDone -1 "" $_.Exception.Message }
        Start-NextJob
    }
}

function Update-Job {
    $job = $script:Current
    if (-not $job) { $script:Timer.Stop(); return }
    if (-not ($job.Process.HasExited -and $job.OutTask.IsCompleted -and $job.ErrTask.IsCompleted)) {
        $elapsed = (Get-Date) - $job.Started
        $script:BusyLabel.Text = "正在：$($job.Title)…  已用 {0}:{1:00}（请不要关闭本窗口）" -f [int][math]::Floor($elapsed.TotalMinutes), $elapsed.Seconds
        return
    }
    $job.Process.WaitForExit()
    $code = $job.Process.ExitCode
    $out = $job.OutTask.Result
    $err = $job.ErrTask.Result
    foreach ($text in @($out, $err)) {
        if (-not [string]::IsNullOrWhiteSpace($text)) { $script:LogBox.AppendText(($text.TrimEnd() -replace "`r?`n", "`r`n") + "`r`n") }
    }
    Write-Log "■ $($job.Title) 结束（退出码 $code）"
    $script:Current = $null
    if ($job.OnDone) {
        try { & $job.OnDone $code $out $err } catch { Write-Log "处理结果出错：$($_.Exception.Message)" }
    }
    if (-not $script:Current) { Start-NextJob }
}

function Set-Busy([bool]$Busy, [string]$Title = "") {
    foreach ($row in $script:Rows.Values) { $row.Button.Enabled = -not $Busy }
    $script:RecheckButton.Enabled = -not $Busy
    $script:FixAllButton.Enabled = -not $Busy
    if ($Busy) {
        $script:BusyLabel.ForeColor = $Blue
        $script:BusyLabel.Text = "正在：$Title…（请不要关闭本窗口）"
        $script:Form.Cursor = [System.Windows.Forms.Cursors]::AppStarting
    } else {
        $script:Form.Cursor = [System.Windows.Forms.Cursors]::Default
        Update-Summary
    }
}

# ---------------------------------------------------------------- rows

function New-Row([string]$Key, [string]$Name, [System.Windows.Forms.TableLayoutPanel]$Table) {
    $status = New-Object System.Windows.Forms.Label
    $status.Font = $FontStatus
    $status.Size = New-Object System.Drawing.Size(40, 36)
    $status.TextAlign = "MiddleCenter"
    $status.Anchor = "Left"
    $title = New-Object System.Windows.Forms.Label
    $title.Text = $Name
    $title.Font = $FontBold
    $title.AutoSize = $true
    $title.Anchor = "Left"
    $detail = New-Object System.Windows.Forms.Label
    $detail.Font = $FontNormal
    $detail.AutoSize = $true
    $detail.MaximumSize = New-Object System.Drawing.Size(400, 0)
    $detail.Anchor = "Left"
    $detail.Margin = New-Object System.Windows.Forms.Padding(3, 8, 3, 8)
    $button = New-Object System.Windows.Forms.Button
    $button.Font = $FontNormal
    $button.Size = New-Object System.Drawing.Size(150, 34)
    $button.Anchor = "Right"
    $button.Visible = $false
    $button.Add_Click({ param($sender, $e) if ($sender.Tag -is [scriptblock]) { & $sender.Tag } })
    $index = $Table.RowCount
    $Table.RowCount = $index + 1
    [void]$Table.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::AutoSize)))
    $Table.Controls.Add($status, 0, $index)
    $Table.Controls.Add($title, 1, $index)
    $Table.Controls.Add($detail, 2, $index)
    $Table.Controls.Add($button, 3, $index)
    $row = @{ Key = $Key; Status = $status; Title = $title; Detail = $detail; Button = $button }
    $script:Rows[$Key] = $row
    return $row
}

function Set-Row([string]$Key, [string]$State, [string]$Detail, [string]$ButtonText = "", [scriptblock]$Action = $null) {
    $row = $script:Rows[$Key]
    $script:State[$Key] = $State
    switch ($State) {
        "ok" { $row.Status.Text = [string][char]0x2714; $row.Status.ForeColor = $Green }
        "bad" { $row.Status.Text = [string][char]0x2716; $row.Status.ForeColor = $Red }
        "warn" { $row.Status.Text = [string][char]0x26A0; $row.Status.ForeColor = $Orange }
        "wait" { $row.Status.Text = [string][char]0x2026; $row.Status.ForeColor = $Gray }
        default { $row.Status.Text = [string][char]0x25CB; $row.Status.ForeColor = $Gray }
    }
    $row.Detail.Text = $Detail
    $row.Detail.ForeColor = if ($State -eq "bad") { $Red } elseif ($State -eq "warn") { $Orange } else { [System.Drawing.SystemColors]::ControlText }
    $row.Button.Text = $ButtonText
    $row.Button.Tag = $Action
    $row.Button.Visible = [bool]$ButtonText
}

function Update-Summary {
    $required = @("python", "deps", "libreoffice", "mineru", "extend")
    $pending = @($required | Where-Object { $script:State[$_] -eq "wait" })
    $bad = @($required | Where-Object { $script:State[$_] -in @("bad", "warn") })
    if ($pending.Count -gt 0) {
        $script:BusyLabel.ForeColor = $Blue
        $script:BusyLabel.Text = "正在检测…"
    } elseif ($bad.Count -eq 0) {
        $script:BusyLabel.ForeColor = $Green
        $script:BusyLabel.Text = "√ 全部就绪！如果刚装了软件或换了 Token，请完全退出并重新打开 Codex / Claude Code。"
    } else {
        $script:BusyLabel.ForeColor = $Red
        $script:BusyLabel.Text = "还有 $($bad.Count) 项要处理：点每行右边的按钮，或点下方「一键补齐缺的」。"
    }
}

# ---------------------------------------------------------------- detection

function Start-Detect {
    Write-Log "开始检测本机环境"
    foreach ($key in @("python", "deps", "libreoffice", "webpage", "webreader", "mineru", "extend", "reducto")) { Set-Row $key "wait" "检测中…" }
    [System.Windows.Forms.Application]::DoEvents()
    Update-ProcessPath
    $script:Py = Find-Python310Plus

    if ($script:Py) {
        Set-Row "python" "ok" "已安装 Python $($script:Py.Version)。"
    } else {
        Set-Row "python" "bad" "还没装 Python 3.10 或更新版本（AI 读文件要用它）。" "安装 Python" { Install-Python }
    }

    if (Test-WebpageSkill) {
        Set-Row "webpage" "ok" "已安装（阶段 4 生成客户确认网页用）。"
    } else {
        Set-Row "webpage" "warn" "还没装。阶段 4 生成客户确认网页要用，不影响基础建库。" "安装" { Install-Webpage }
    }

    Update-MinerURow
    Update-ExtendRow
    Update-ReductoRow

    if (-not $script:Py) {
        $script:AfterFixAll = $false
        Set-Row "deps" "idle" "先装好上面的 Python，再点「重新检测」。"
        Set-Row "webreader" "idle" "可选。先装好 Python，再点「重新检测」。"
        $lo = Find-LibreOffice
        if ($lo) { Set-Row "libreoffice" "ok" "已安装。" }
        else { Set-Row "libreoffice" "bad" "还没装（读旧版 .xls/.doc/.ppt、做 PPT 截图要用）。" "安装 LibreOffice" { Install-LibreOffice } }
        Update-Summary
        return
    }

    $script:PillowOk = Test-PythonImport $script:Py.Path "PIL"
    Add-Job "检测 PDF 库与 LibreOffice（约 10–60 秒）" $script:Py.Path @($CheckTools) {
        param($code, $out, $err)
        Show-CheckResult (ConvertFrom-JsonText $out)
    }
}

function Show-CheckResult($Report) {
    if (-not $Report) {
        Set-Row "deps" "warn" "检测没有完成，点「查看详细日志」看原因，或点「重新检测」再试。" "重新安装" { Install-Deps }
        Set-Row "libreoffice" "warn" "检测没有完成，点「重新检测」再试。"
        Set-Row "webreader" "idle" "可选。检测没有完成，点「重新检测」再试。"
        return
    }
    $pymupdf = $Report.pymupdf
    $missing = @()
    if (-not $Report.pypdf.ok) { $missing += "pypdf" }
    if (-not $pymupdf.ok -and -not $pymupdf.installed) { $missing += "pymupdf" }
    if (-not $script:PillowOk) { $missing += "pillow" }
    if ($pymupdf.installed -and -not $pymupdf.ok) {
        Set-Row "deps" "bad" ("PyMuPDF 被 Windows「智能应用控制」拦住了（不是每台电脑都会）。点右边按钮 → 「智能应用控制设置」→ 选「关闭」，再点「重新检测」。" +
            "弄不好就先截图找知识库专员；不处理也能建库，但画册分栏、原页截图、AI 看图核对用不了。") "打开安全中心" { Open-Url "windowsdefender://appbrowser" }
    } elseif ($missing.Count -gt 0) {
        Set-Row "deps" "bad" "缺少：$($missing -join '、')（读 PDF、画册和图片要用）。" "一键安装" { Install-Deps }
    } else {
        Set-Row "deps" "ok" "PyMuPDF / pypdf / Pillow 都能正常使用。"
    }

    $reader = $Report.web_reader
    if ($reader -and $reader.ok) {
        Set-Row "webreader" "ok" "已就绪（用这台电脑的 $($reader.browser) 读浏览器现拼的官网）。"
    } elseif ($reader -and $reader.installed) {
        Set-Row "webreader" "warn" "已安装，但打不开浏览器：$($reader.fix)。不处理也能建库。" "重新安装" { Install-WebReader }
    } else {
        Set-Row "webreader" "warn" "可选，没装也能建库。遇到浏览器现拼的官网（如 Adobe 建的大品牌站）时用来读全；没装会提示找知识库专员。" "安装" { Install-WebReader }
    }

    $lo = $Report.libreoffice
    if ($lo.ok) {
        Set-Row "libreoffice" "ok" "已安装，试转换一个小表格成功。"
    } elseif ($lo.found) {
        Set-Row "libreoffice" "warn" "已安装，但试转换失败：$($lo.fix)"
    } else {
        Set-Row "libreoffice" "bad" "还没装（读旧版 .xls/.doc/.ppt、做 PPT 截图要用）。" "安装 LibreOffice" { Install-LibreOffice }
    }
    Update-Summary
    if ($script:AfterFixAll) {
        $script:AfterFixAll = $false
        if ($script:State["mineru"] -ne "ok") {
            $answer = Show-Message "软件部分处理完了。接下来绑定免费的 MinerU Token 吗？（大约 2 分钟）" "Question" "YesNo"
            if ($answer -eq [System.Windows.Forms.DialogResult]::Yes) { Show-SecretDialog "mineru" }
        }
        if ($script:State["extend"] -ne "ok") {
            $answer = Show-Message "接下来绑定必配的 Extend API Key 吗？（用公司/学校域名邮箱免费注册，送 10,000 额度）" "Question" "YesNo"
            if ($answer -eq [System.Windows.Forms.DialogResult]::Yes) { Show-SecretDialog "extend" }
        }
    }
}

function Update-MinerURow {
    $m = Get-MinerUState
    if (-not $m.Configured) {
        Set-Row "mineru" "bad" "还没绑定。免费注册，每天 5000 页额度，PDF / 扫描件识别要用。" "绑定 Token" { Show-SecretDialog "mineru" }
    } elseif ($null -eq $m.DaysLeft) {
        Set-Row "mineru" "ok" "已绑定（没记录到期日，MinerU Token 一般 90 天有效）。" "更新 Token" { Show-SecretDialog "mineru" }
    } elseif ($m.DaysLeft -lt 0) {
        Set-Row "mineru" "bad" "已于 $($m.ExpiresOn) 过期，需要去网页换一个新 Token。" "更新 Token" { Show-SecretDialog "mineru" }
    } elseif ($m.DaysLeft -le 14) {
        Set-Row "mineru" "warn" "$($m.ExpiresOn) 到期（还剩 $($m.DaysLeft) 天），建议现在换新。" "更新 Token" { Show-SecretDialog "mineru" }
    } else {
        Set-Row "mineru" "ok" "已绑定，$($m.ExpiresOn) 到期（还剩 $($m.DaysLeft) 天）。" "更新 Token" { Show-SecretDialog "mineru" }
    }
}

function Update-ExtendRow {
    if (Test-ExtendConfigured) {
        Set-Row "extend" "ok" "已绑定（复杂画册 / PPT 默认识别引擎）。" "更新 Key" { Show-SecretDialog "extend" }
    } else {
        Set-Row "extend" "bad" "还没绑定（必配）。请用公司域名（钉钉邮箱）或学校域名邮箱注册，送 10,000 额度。" "绑定 Key" { Show-SecretDialog "extend" }
    }
}

function Update-ReductoRow {
    if (Test-ReductoConfigured) {
        Set-Row "reducto" "ok" "已配置。" "更新 Key" { Show-SecretDialog "reducto" }
    } else {
        Set-Row "reducto" "idle" "可选，不配也能正常建库。中国 +86 手机号注册暂时有问题，可以先跳过。" "配置 Key" { Show-SecretDialog "reducto" }
    }
}

# ---------------------------------------------------------------- installs

function Install-Python {
    if (-not (Get-Command "winget.exe" -ErrorAction SilentlyContinue)) {
        Open-Url $PythonDownload
        Show-Message ("已打开 Python 官网。请点黄色按钮下载 Python 3.12，双击安装时第一页务必勾选「Add python.exe to PATH」，再点 Install Now。" +
            "`n`n装好后回到这里点「重新检测」。")
        return $false
    }
    Add-Job "安装 Python 3.12（约 1–5 分钟）" $PowerShellExe (Get-SetupEnvCommand "python") {
        param($code, $out, $err)
        Update-ProcessPath
        if ($code -ne 0) {
            Open-Url $PythonDownload
            Show-Message ("自动安装 Python 没成功。已打开官网，请手动下载 Python 3.12，安装时务必勾选「Add python.exe to PATH」，装好后点「重新检测」。") "Warning"
        }
    }
    if (-not $script:AfterFixAll) { Add-Detect }
    return $true
}

function Install-Deps {
    if (-not $script:Py) { Show-Message "请先安装 Python。"; return }
    Add-Job "安装 PDF / 图片库（约 1–3 分钟）" $PowerShellExe (Get-SetupEnvCommand "deps") {
        param($code, $out, $err)
        if ($code -eq 4) { Write-Log "PyMuPDF 装好了但被系统拦截，见 PDF 行的提示。" }
        elseif ($code -ne 0) { Show-Message "安装没成功，多半是网络不稳定。稍后点「一键安装」再试；一直不行就截图找知识库专员。" "Warning" }
    }
    if (-not $script:AfterFixAll) { Add-Detect }
}

function Install-LibreOffice {
    if (-not (Get-Command "winget.exe" -ErrorAction SilentlyContinue)) {
        Open-Url $LibreOfficeDownload
        Show-Message "已打开 LibreOffice 官网，请下载 Windows 版并一路「下一步」安装。装好后点「重新检测」。"
        return $false
    }
    Add-Job "安装 LibreOffice（文件较大，约 3–10 分钟；如弹出「是否允许更改」请点「是」）" $PowerShellExe (Get-SetupEnvCommand "libreoffice") {
        param($code, $out, $err)
        if ($code -ne 0) {
            Open-Url $LibreOfficeDownload
            Show-Message "自动安装 LibreOffice 没成功。已打开官网，请手动下载安装，装好后点「重新检测」。" "Warning"
        }
    }
    if (-not $script:AfterFixAll) { Add-Detect }
    return $true
}

function Install-Webpage {
    if (-not (Get-Command "git.exe" -ErrorAction SilentlyContinue)) {
        Show-Message ("这台电脑没装 git，没法自动下载。最简单的办法：把下面这句话发给 Codex / Claude Code，让它帮你装：`n`n" +
            "帮我安装 https://github.com/anaisyli/customer-confirmation-webpage 到我的本地 skills 目录")
        return $false
    }
    Add-Job "下载配套网页 Skill" $PowerShellExe (Get-SetupEnvCommand "webpage") {
        param($code, $out, $err)
        if ($code -ne 0) { Show-Message "下载没成功，多半是网络问题。可以稍后重试，或让 AI 帮你安装 customer-confirmation-webpage。" "Warning" }
    }
    if (-not $script:AfterFixAll) { Add-Detect }
    return $true
}

function Install-WebReader {
    if (-not $script:Py) { Show-Message "请先安装 Python。"; return }
    Add-Job "安装网页补读（约 1–3 分钟）" $PowerShellExe (Get-SetupEnvCommand "webreader") {
        param($code, $out, $err)
        if ($code -ne 0) { Write-Log "网页补读没装上（多半是网络问题）。不影响建库，稍后可点「安装」再试。" }
    }
    if (-not $script:AfterFixAll) { Add-Detect }
}

function Add-Detect {
    # Queue a re-detect after the running jobs; Start-Detect itself is synchronous at first.
    $script:Queue.Enqueue(@{ Title = "重新检测"; File = $PowerShellExe; Arguments = @("-NoProfile", "-Command", "exit 0"); OnDone = { param($c, $o, $e) Start-Detect } })
    if (-not $script:Current) { Start-NextJob }
}

function Start-FixAll {
    $todo = @()
    if ($script:State["python"] -eq "bad") { $todo += "python" }
    $depsFixable = $script:Rows["deps"].Button.Visible -and ($script:Rows["deps"].Button.Text -in @("一键安装", "重新安装"))
    if ($script:State["python"] -eq "bad" -or $depsFixable) { $todo += "deps" }
    if ($script:State["libreoffice"] -eq "bad") { $todo += "libreoffice" }
    if ($script:State["webpage"] -eq "warn") { $todo += "webpage" }
    if ($script:State["webreader"] -eq "warn" -or ($script:State["python"] -eq "bad")) { $todo += "webreader" }
    if ($todo.Count -eq 0) {
        if ($script:State["deps"] -eq "bad") { Open-Url "windowsdefender://appbrowser"; Show-Message "软件都装好了，只剩 PyMuPDF 被系统拦截：在打开的窗口点「智能应用控制设置」→ 选「关闭」，再点「重新检测」。"; return }
        if ($script:State["mineru"] -ne "ok") { Show-SecretDialog "mineru"; return }
        Show-Message "全部就绪，没有需要补齐的了。"
        return
    }
    $script:AfterFixAll = $true
    if ($todo -contains "python") {
        if (-not (Install-Python)) { $script:AfterFixAll = $false; return }
    }
    if ($todo -contains "deps") {
        Add-Job "安装 PDF / 图片库（约 1–3 分钟）" $PowerShellExe (Get-SetupEnvCommand "deps") {
            param($code, $out, $err)
            if ($code -ne 0 -and $code -ne 4) { Write-Log "PDF / 图片库安装没成功，稍后可单独重试。" }
        }
    }
    if ($todo -contains "libreoffice") { [void](Install-LibreOffice) }
    if ($todo -contains "webpage") { [void](Install-Webpage) }
    if ($todo -contains "webreader") {
        Add-Job "安装网页补读（可选，约 1–3 分钟）" $PowerShellExe (Get-SetupEnvCommand "webreader") {
            param($code, $out, $err)
            if ($code -ne 0) { Write-Log "网页补读没装上，不影响建库，稍后可单独重试。" }
        }
    }
    Add-Detect
}

# ---------------------------------------------------------------- token / key dialog

function Show-SecretDialog([string]$Kind) {
    $isMinerU = $Kind -eq "mineru"
    $isExtend = $Kind -eq "extend"
    $label = if ($isMinerU) { "MinerU Token" } elseif ($isExtend) { "Extend API Key" } else { "Reducto API Key" }
    $page = if ($isMinerU) { $MinerUTokenPage } elseif ($isExtend) { $ExtendKeyPage } else { $ReductoKeyPage }
    $siteName = if ($isMinerU) { "MinerU" } elseif ($isExtend) { "Extend" } else { "Reducto" }
    $script:PendingSecret = $null

    $dlg = New-Object System.Windows.Forms.Form
    $dlg.Text = "绑定 / 更新 $label"
    $dlg.Font = $FontNormal
    $dlg.StartPosition = "CenterParent"
    $dlg.FormBorderStyle = "FixedDialog"
    $dlg.MaximizeBox = $false
    $dlg.MinimizeBox = $false
    $dlg.AutoScaleMode = "Font"
    $dlg.ClientSize = New-Object System.Drawing.Size(600, 430)

    $flow = New-Object System.Windows.Forms.FlowLayoutPanel
    $flow.Dock = "Fill"
    $flow.FlowDirection = "TopDown"
    $flow.WrapContents = $false
    $flow.Padding = New-Object System.Windows.Forms.Padding(16)
    $flow.AutoScroll = $true
    $dlg.Controls.Add($flow)

    function Add-Text([string]$Text, $Font = $FontNormal, $Color = $null) {
        $l = New-Object System.Windows.Forms.Label
        $l.Text = $Text; $l.Font = $Font; $l.AutoSize = $true
        $l.MaximumSize = New-Object System.Drawing.Size(560, 0)
        $l.Margin = New-Object System.Windows.Forms.Padding(0, 6, 0, 4)
        if ($Color) { $l.ForeColor = $Color }
        $flow.Controls.Add($l)
        return $l
    }

    [void](Add-Text "【安全】$label 只保存在这台电脑里：不会显示出来、不写日志，也不要发给 AI 或同事。" $FontNormal $Gray)
    if ($isMinerU) {
        [void](Add-Text "第 1 步：打开 MinerU 网页 → 登录（手机号 / 微信 / GitHub）→ 左侧「API 管理」→「+ 创建 Token」（名字随便填）→ 点「复制 Token」。" $FontBold)
    } elseif ($isExtend) {
        [void](Add-Text "第 1 步：打开 Extend 网页 → 点「TRY FOR FREE」→ 用公司域名邮箱（钉钉企业邮箱）或学校域名邮箱注册（Gmail/Outlook 不行）→ 引导页选「My agent writes code」直接复制 API Key（只显示一次！没复制到去左侧 Home 右上角或 Developers 重建）。" $FontBold)
    } else {
        [void](Add-Text "第 1 步：打开 Reducto 网页 → 登录 → 左侧「API Keys」→「Create new API key」→ 复制整串 Key。" $FontBold)
    }
    $openBtn = New-Object System.Windows.Forms.Button
    $openBtn.Text = "打开 $siteName 网页"
    $openBtn.AutoSize = $true
    $openBtn.Add_Click({ Open-Url $script:Dlg.Page })
    $flow.Controls.Add($openBtn)

    [void](Add-Text "第 2 步：在网页上点完「复制」后，回来点下面这个按钮（不用粘贴到任何地方）：" $FontBold)
    $readBtn = New-Object System.Windows.Forms.Button
    $readBtn.Text = "我已复制，读取 $label"
    $readBtn.AutoSize = $true
    $flow.Controls.Add($readBtn)
    $result = Add-Text " "

    $picker = $null
    if ($isMinerU) {
        [void](Add-Text "第 3 步：确认到期日（MinerU 网页上能看到；不确定就用默认的 90 天后）：" $FontBold)
        $picker = New-Object System.Windows.Forms.DateTimePicker
        $picker.Format = "Custom"
        $picker.CustomFormat = "yyyy-MM-dd"
        $picker.Value = (Get-Date).Date.AddDays(90)
        $picker.Width = 160
        $flow.Controls.Add($picker)
    }

    $buttons = New-Object System.Windows.Forms.FlowLayoutPanel
    $buttons.AutoSize = $true
    $buttons.Margin = New-Object System.Windows.Forms.Padding(0, 14, 0, 0)
    $saveBtn = New-Object System.Windows.Forms.Button
    $saveBtn.Text = "保存并验证"
    $saveBtn.AutoSize = $true
    $saveBtn.Enabled = $false
    $cancelBtn = New-Object System.Windows.Forms.Button
    $cancelBtn.Text = "取消"
    $cancelBtn.AutoSize = $true
    $cancelBtn.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
    $buttons.Controls.Add($saveBtn)
    $buttons.Controls.Add($cancelBtn)
    $flow.Controls.Add($buttons)
    $dlg.CancelButton = $cancelBtn

    $script:Dlg = @{ Form = $dlg; Page = $page; Label = $label; Result = $result; Save = $saveBtn; Picker = $picker
        EnvName = $(if ($isMinerU) { "" } elseif ($isExtend) { "EXTEND_API_KEY" } else { "REDUCTO_API_KEY" }) }
    $readBtn.Add_Click({
        $d = $script:Dlg
        try {
            $script:PendingSecret = Read-ClipboardSecret -Label $d.Label -EnvName $d.EnvName
            $d.Result.ForeColor = $Green
            $d.Result.Text = "√ 已收到 $($d.Label)：$($script:PendingSecret.Length) 个字符（内容不显示）。剪贴板已清空。"
            $d.Save.Enabled = $true
        } catch {
            $script:PendingSecret = $null
            $d.Result.ForeColor = $Red
            $d.Result.Text = "× $($_.Exception.Message)"
            $d.Save.Enabled = $false
        }
    })

    $saveBtn.Add_Click({
        $d = $script:Dlg
        $d.Form.Tag = if ($d.Picker) { $d.Picker.Value.ToString("yyyy-MM-dd") } else { "" }
        $d.Form.DialogResult = [System.Windows.Forms.DialogResult]::OK
    })

    $answer = $dlg.ShowDialog($script:Form)
    $expiry = [string]$dlg.Tag
    $dlg.Dispose()
    $script:Dlg = $null
    if ($answer -ne [System.Windows.Forms.DialogResult]::OK -or -not $script:PendingSecret) {
        $script:PendingSecret = $null
        return
    }
    if ($isMinerU) { Save-MinerUToken $script:PendingSecret $expiry } elseif ($isExtend) { Save-ExtendKey $script:PendingSecret } else { Save-ReductoKey $script:PendingSecret }
    $script:PendingSecret = $null
    Write-Log "$label 已保存到本机用户环境变量（内容不显示）。"
    Update-MinerURow
    Update-ExtendRow
    Update-ReductoRow
    Update-Summary

    if (-not $script:Py) {
        Show-Message "$label 已保存。装好 Python 后点「重新检测」即可；最后请完全退出并重新打开 Codex / Claude Code。"
        return
    }
    if ($isMinerU) {
        Add-Job "在线验证 MinerU Token（上传一个不含客户信息的测试 PDF，约 1 分钟）" $script:Py.Path @($MinerUClient, "health-check", "--force") {
            param($code, $out, $err)
            Show-VerifyResult "MinerU Token" $code (ConvertFrom-JsonText $out)
        }
    } elseif ($isExtend) {
        Add-Job "在线验证 Extend Key（不上传文件、不扣额度）" $script:Py.Path @($ExtendClient, "health-check") {
            param($code, $out, $err)
            Show-VerifyResult "Extend API Key" $code (ConvertFrom-JsonText $out)
        }
    } else {
        Add-Job "在线验证 Reducto Key（不上传文件、不扣额度）" $script:Py.Path @($ReductoClient, "health-check") {
            param($code, $out, $err)
            Show-VerifyResult "Reducto API Key" $code (ConvertFrom-JsonText $out)
        }
    }
}

function Show-VerifyResult([string]$Label, [int]$Code, $Report) {
    if ($Code -eq 0) {
        Show-Message "✔ $Label 设置完成，在线验证通过。`n`n最后一步：请完全退出并重新打开 Codex / Claude Code，新设置才会生效。"
        return
    }
    if ($Code -eq 3) {
        Show-Message ("$Label 已保存，但在线验证暂时没通过（网络或服务临时问题）。`n`n不用重新复制。请完全退出并重新打开 Codex / Claude Code，之后用到时会自动再试。") "Warning"
        return
    }
    $why = if ($Report -and $Report.failure_label) { $Report.failure_label } else { "未知原因" }
    $todo = if ($Report -and $Report.next_action) { $Report.next_action } else { "点「查看详细日志」看原因，或截图找知识库专员。" }
    Show-Message "$Label 已保存，但在线验证没通过：$why`n`n怎么办：$todo" "Warning"
}

# ---------------------------------------------------------------- main window

function New-WizardForm {
    $script:Rows = @{}
    $form = New-Object System.Windows.Forms.Form
    $form.Text = "企业知识库 · 安装向导"
    $form.Font = $FontNormal
    $form.AutoScaleMode = "Font"
    $form.StartPosition = "CenterScreen"
    $form.ClientSize = New-Object System.Drawing.Size(900, 640)
    $form.MinimumSize = New-Object System.Drawing.Size(820, 560)
    $script:Form = $form

    $root = New-Object System.Windows.Forms.TableLayoutPanel
    $root.Dock = "Fill"
    $root.ColumnCount = 1
    $root.Padding = New-Object System.Windows.Forms.Padding(16, 12, 16, 12)
    foreach ($style in @("AutoSize", "AutoSize", "AutoSize", "AutoSize", "AutoSize", "Percent")) {
        if ($style -eq "Percent") { [void]$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Percent, 100))) }
        else { [void]$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::AutoSize))) }
    }
    $form.Controls.Add($root)

    $title = New-Object System.Windows.Forms.Label
    $title.Text = "企业知识库 · 安装向导"
    $title.Font = $FontTitle
    $title.AutoSize = $true
    $root.Controls.Add($title, 0, 0)

    $intro = New-Object System.Windows.Forms.Label
    $intro.Text = "从上往下看：绿色 √ 是好了；红色 × / 橙色 ! 点右边的按钮就能处理。全部变绿后，完全退出并重新打开 Codex / Claude Code 就能开始建库。"
    $intro.AutoSize = $true
    $intro.MaximumSize = New-Object System.Drawing.Size(860, 0)
    $intro.Margin = New-Object System.Windows.Forms.Padding(3, 6, 3, 10)
    $root.Controls.Add($intro, 0, 1)

    $table = New-Object System.Windows.Forms.TableLayoutPanel
    $table.Dock = "Fill"
    $table.AutoSize = $true
    $table.AutoSizeMode = "GrowAndShrink"
    $table.ColumnCount = 4
    $table.CellBorderStyle = "Single"
    [void]$table.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Absolute, 48)))
    [void]$table.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Absolute, 220)))
    [void]$table.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Percent, 100)))
    [void]$table.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Absolute, 166)))
    $table.RowCount = 0
    [void](New-Row "python" "① Python 3.10+" $table)
    [void](New-Row "deps" "② PDF / 图片库" $table)
    [void](New-Row "libreoffice" "③ LibreOffice" $table)
    [void](New-Row "webpage" "④ 配套网页 Skill" $table)
    [void](New-Row "mineru" "⑤ MinerU Token" $table)
    [void](New-Row "extend" "⑥ Extend API Key" $table)
    [void](New-Row "webreader" "⑦ 网页补读（可选）" $table)
    [void](New-Row "reducto" "进阶 · Reducto Key（可选）" $table)
    $script:Rows["reducto"].Title.ForeColor = $Gray
    $root.Controls.Add($table, 0, 2)

    $busy = New-Object System.Windows.Forms.Label
    $busy.AutoSize = $true
    $busy.MaximumSize = New-Object System.Drawing.Size(860, 0)
    $busy.Font = $FontBold
    $busy.Margin = New-Object System.Windows.Forms.Padding(3, 10, 3, 6)
    $script:BusyLabel = $busy
    $root.Controls.Add($busy, 0, 3)

    $bar = New-Object System.Windows.Forms.FlowLayoutPanel
    $bar.AutoSize = $true
    $bar.Dock = "Fill"
    $fix = New-Object System.Windows.Forms.Button
    $fix.Text = "一键补齐缺的"
    $fix.Font = $FontBold
    $fix.AutoSize = $true
    $fix.Add_Click({ Start-FixAll })
    $recheck = New-Object System.Windows.Forms.Button
    $recheck.Text = "重新检测"
    $recheck.AutoSize = $true
    $recheck.Add_Click({ Start-Detect })
    $logToggle = New-Object System.Windows.Forms.Button
    $logToggle.Text = "查看详细日志"
    $logToggle.AutoSize = $true
    $logToggle.Add_Click({ $script:LogBox.Visible = -not $script:LogBox.Visible })
    $close = New-Object System.Windows.Forms.Button
    $close.Text = "关闭"
    $close.AutoSize = $true
    $close.Add_Click({ $script:Form.Close() })
    foreach ($b in @($fix, $recheck, $logToggle, $close)) { $bar.Controls.Add($b) }
    $script:FixAllButton = $fix
    $script:RecheckButton = $recheck
    $root.Controls.Add($bar, 0, 4)

    $log = New-Object System.Windows.Forms.TextBox
    $log.Multiline = $true
    $log.ReadOnly = $true
    $log.ScrollBars = "Vertical"
    $log.Height = 160
    $log.Dock = "Fill"
    $log.Font = New-Object System.Drawing.Font("Consolas", 9)
    $log.Visible = $false
    $script:LogBox = $log
    $root.Controls.Add($log, 0, 5)

    $timer = New-Object System.Windows.Forms.Timer
    $timer.Interval = 500
    $timer.Add_Tick({ Update-Job })
    $script:Timer = $timer

    $form.Add_Shown({ Start-Detect })
    $form.Add_FormClosing({
        param($sender, $e)
        if ($script:Current) {
            $answer = Show-Message "还有任务在进行（$($script:Current.Title)）。确定要关闭吗？" "Warning" "YesNo"
            if ($answer -ne [System.Windows.Forms.DialogResult]::Yes) { $e.Cancel = $true }
        }
    })
    return $form
}

# ---------------------------------------------------------------- entry

if ($SelfTest) {
    foreach ($req in @($SetupEnv, $CheckTools, $MinerUClient, $ExtendClient, $ReductoClient)) {
        if (-not (Test-Path -LiteralPath $req -PathType Leaf)) { throw "缺少必要文件：$req" }
    }
    $form = New-WizardForm
    foreach ($key in @("python", "deps", "libreoffice", "webpage", "webreader", "mineru", "extend", "reducto")) {
        if (-not $script:Rows.ContainsKey($key)) { throw "界面缺少一行：$key" }
    }
    $sample = ConvertFrom-JsonText "noise`n{`"ok`": false, `"failure_label`": `"测试`"}`n"
    if ($sample.failure_label -ne "测试") { throw "JSON 解析自检失败。" }
    Update-MinerURow
    Update-ExtendRow
    Update-ReductoRow
    $py = Find-Python310Plus
    $form.Dispose()
    $pyText = if ($py) { "Python $($py.Version): $($py.Path)" } else { "未找到 Python 3.10+" }
    Write-Host "图形安装向导自检通过。$pyText" -ForegroundColor Green
    exit 0
}

try {
    [System.Windows.Forms.Application]::EnableVisualStyles()
    $form = New-WizardForm
    [void]$form.ShowDialog()
} catch {
    [void][System.Windows.Forms.MessageBox]::Show(
        "安装向导出错了：$($_.Exception.Message)`n`n可以截图找知识库专员，或改用 scripts 文件夹里的 setup_env.cmd。",
        "企业知识库 · 安装向导", "OK", "Error")
    exit 1
}
