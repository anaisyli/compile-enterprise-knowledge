param(
    [switch]$SelfTest
)

# One-time MinerU setup for a computer. The token is read from the clipboard, saved as a
# Windows user environment variable, and never printed, logged, or written to a project.
# Graphical alternative: double-click 安装向导-Windows.cmd in the Skill root.

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "setup_common.ps1")
$Client = Join-Path $PSScriptRoot "mineru_client.py"

function Invoke-Client([string]$Python, [string[]]$Arguments) {
    # Show the JSON on screen; only the exit code is returned, or it would mix into the result.
    & $Python $Client @Arguments | Out-Host
    return [int]$LASTEXITCODE
}

Write-Host "MinerU 设置 / 90 天到期更新" -ForegroundColor Cyan
Write-Host "Token 只保存在本机 Windows 用户环境变量里，不会写进 Skill、客户项目或日志。"
Write-Host ""

if (-not (Test-Path -LiteralPath $Client -PathType Leaf)) {
    throw "找不到 mineru_client.py。请从完整的 Skill 目录运行本脚本。"
}
$pyInfo = Find-Python310Plus
if (-not $pyInfo) {
    throw "找不到 Python 3.10+。请先双击 Skill 根目录的「安装向导-Windows.cmd」安装，或先启动一次 Codex / Claude Code，再重新运行。"
}
$python = $pyInfo.Path

if ($SelfTest) {
    $saved = @($env:MINERU_API_TOKEN, $env:MINERU_API_EXPIRES_ON)
    try {
        $env:MINERU_API_TOKEN = "setup-self-test-token-000000"
        $env:MINERU_API_EXPIRES_ON = "2099-12-31"
        if ((Invoke-Client $python @("probe")) -ne 0) { throw "自检失败：probe 没有通过。" }
    }
    finally {
        $env:MINERU_API_TOKEN = $saved[0]
        $env:MINERU_API_EXPIRES_ON = $saved[1]
    }
    Write-Host "脚本结构自检通过。Python: $python" -ForegroundColor Green
    exit 0
}

Write-Host "第 1 步：打开 $MinerUTokenPage ，登录后创建 Token，并记下到期日。"
Write-Host "第 2 步：复制整行 Token（只复制 Token 本身，不要带 Bearer、引号或空格）。"
[void](Read-Host "复制好后回到这里按 Enter（不要把 Token 粘贴进这个窗口）")
$token = Read-ClipboardSecret -Label "MinerU Token"
Write-Host "已收到 Token：$($token.Length) 个字符（内容不显示）。" -ForegroundColor Green

$defaultExpiry = (Get-Date).AddDays(90).ToString("yyyy-MM-dd")
do {
    $rawExpiry = Read-Host "第 3 步：输入 Token 到期日（直接按 Enter 默认 90 天后：$defaultExpiry，或手输 YYYY-MM-DD）"
    $expiry = if ([string]::IsNullOrWhiteSpace($rawExpiry)) { $defaultExpiry } else { $rawExpiry.Trim() }
    $valid = Test-IsoDate $expiry
    if (-not $valid) { Write-Host "日期格式不对，例如 $defaultExpiry。" -ForegroundColor Yellow }
} until ($valid)

Save-MinerUToken $token $expiry
$token = $null

Write-Host ""
Write-Host "检查 1/2：本机配置..."
if ((Invoke-Client $python @("probe")) -ne 0) { throw "本机检查没通过。Token 已保存，但还不能用。" }

Write-Host ""
Write-Host "检查 2/2：上传一个不含客户信息的测试 PDF，验证 Token、上传、解析、下载..."
$health = Invoke-Client $python @("health-check", "--force")
if ($health -eq 3) {
    Write-Host ""
    Write-Host "本机设置已完成，但在线验证暂时没通过（网络或服务临时问题）。" -ForegroundColor Yellow
    Write-Host "请完全退出并重新打开 AI 工具，之后需要时会自动重试。不要因此重新输入 Token。"
    exit 0
}
if ($health -ne 0) { throw "在线检查失败。看上面的 failure_label 和 next_action 判断是 Token、网络还是额度问题。" }

Write-Host ""
Write-Host "设置完成。请完全退出并重新打开 Codex / Claude Code，新的环境变量才会生效。" -ForegroundColor Green
Write-Host "之后同事只要把 PDF 交给 AI 并说“用 MinerU 解析”，不需要再接触 Token 或命令。"
