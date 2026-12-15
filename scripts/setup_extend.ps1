param(
    [switch]$SelfTest
)

# One-time Extend API setup for a computer. The API key is read from the clipboard, saved as a
# Windows user environment variable, and never printed, logged, or written to a project.
# Graphical alternative: double-click 安装向导-Windows.cmd in the Skill root.

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "setup_common.ps1")
$Client = Join-Path $PSScriptRoot "extend_client.py"

function Invoke-Client([string]$Python, [string[]]$Arguments) {
    & $Python $Client @Arguments | Out-Host
    return [int]$LASTEXITCODE
}

Write-Host "Extend API 首次设置（必配）" -ForegroundColor Cyan
Write-Host "API Key 只保存在本机 Windows 用户环境变量里，不会写进 Skill、客户项目或日志。"
Write-Host ""

if (-not (Test-Path -LiteralPath $Client -PathType Leaf)) {
    throw "找不到 extend_client.py。请从完整的 Skill 目录运行本脚本。"
}
$pyInfo = Find-Python310Plus
if (-not $pyInfo) {
    throw "找不到 Python 3.10+。请先双击 Skill 根目录的「安装向导-Windows.cmd」安装，再重新运行。"
}
$python = $pyInfo.Path

if ($SelfTest) {
    $saved = $env:EXTEND_API_KEY
    try {
        $env:EXTEND_API_KEY = "setup-self-test-key-000000000000"
        if ((Invoke-Client $python @("probe")) -ne 0) { throw "自检失败：probe 没有通过。" }
    }
    finally { $env:EXTEND_API_KEY = $saved }
    Write-Host "脚本结构自检通过。Python: $python" -ForegroundColor Green
    exit 0
}

Write-Host "第 1 步：打开 $ExtendKeyPage 点「TRY FOR FREE」，用公司域名邮箱（如钉钉企业邮箱）或学校域名邮箱注册（普通 Gmail/Outlook 不行）。"
Write-Host "第 2 步：填好引导后选「My agent writes code」复制 API Key（只显示一次！没复制到去左侧 Home 右上角或 Developers → + Create new key 重建）。"
[void](Read-Host "复制好后回到这里按 Enter（不要把 Key 粘贴进这个窗口）")
$key = Read-ClipboardSecret -Label "Extend API Key" -EnvName "EXTEND_API_KEY"
Write-Host "已收到 Key：$($key.Length) 个字符（内容不显示）。" -ForegroundColor Green

Save-ExtendKey $key
$key = $null

Write-Host ""
Write-Host "检查 1/2：本机配置..."
if ((Invoke-Client $python @("probe")) -ne 0) { throw "本机检查没通过。Key 已保存，但还不能用。" }

Write-Host ""
Write-Host "检查 2/2：联网验证 Key（只查文件列表，不上传文件、不消耗额度）..."
$health = Invoke-Client $python @("health-check")
if ($health -eq 3) {
    Write-Host ""
    Write-Host "本机设置已完成，但在线验证暂时没通过（网络或服务临时问题）。" -ForegroundColor Yellow
    Write-Host "请完全退出并重新打开 AI 工具，之后需要时会自动重试。不要因此重新输入 Key。"
    exit 0
}
if ($health -ne 0) { throw "在线检查失败。看上面的 failure_label 和 next_action 判断是 Key、网络还是额度问题。" }

Write-Host ""
Write-Host "设置完成。请完全退出并重新打开 Codex / Claude Code，新的环境变量才会生效。" -ForegroundColor Green
