#!/usr/bin/env bash
# macOS MinerU API Token setup & 90-day renewal. Reads from clipboard, never echoes or logs the token.
# Graphical alternative: double-click 安装向导-Mac.command in the Skill root.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENT="$SCRIPT_DIR/mineru_client.py"
# shellcheck source=setup_common.sh
. "$SCRIPT_DIR/setup_common.sh"

echo "MinerU 设置 / 90 天到期更新 (macOS)"
echo "Token 只保存在本机环境变量和个人 Shell 配置中，不会写进 Skill 或客户项目。"
echo ""

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "错误：未找到 Python 3.10+。请先双击 Skill 根目录的「安装向导-Mac.command」安装。" >&2
  exit 1
fi

echo "第 1 步：打开 $MINERU_TOKEN_PAGE ，登录后创建 Token。"
echo "第 2 步：点击「复制 Token」（只复制 Token 本身，不要带 Bearer、引号或空格）。"
read -r -p "复制好后回到这里按 Enter（不要把 Token 粘贴进这个窗口）..."

if ! read_clipboard_secret "MinerU Token"; then
  echo "错误：$SECRET_ERR" >&2
  exit 1
fi
echo "已收到 Token：${#SECRET} 个字符（内容不显示）。"

DEFAULT_EXPIRY="$(default_expiry)"
while true; do
  read -r -p "第 3 步：输入 Token 到期日（直接按 Enter 默认 90 天后：$DEFAULT_EXPIRY，或手输 YYYY-MM-DD）：" RAW_EXP
  EXPIRY="${RAW_EXP:-$DEFAULT_EXPIRY}"
  if is_iso_date "$EXPIRY"; then
    break
  fi
  echo "日期格式不对，例如 $DEFAULT_EXPIRY。"
done

save_mineru "$SECRET" "$EXPIRY"
unset SECRET

echo ""
echo "检查 1/2：本机配置..."
"$PYTHON_BIN" "$CLIENT" probe

echo ""
echo "检查 2/2：上传不含客户信息的测试 PDF 验证 Token..."
set +e
"$PYTHON_BIN" "$CLIENT" health-check --force
HEALTH_CODE=$?
set -e
if [ "$HEALTH_CODE" -eq 3 ]; then
  echo "本机配置已保存，但在线验证暂时没通过（网络或服务临时问题）。"
  echo "请完全退出并重启 Codex / Claude Code 后按需重试，不必重填 Token。"
  exit 0
elif [ "$HEALTH_CODE" -ne 0 ]; then
  echo "在线检查失败（退出码 $HEALTH_CODE），请查看上方提示信息。" >&2
  exit "$HEALTH_CODE"
fi

echo ""
echo "✅ MinerU 设置完成（有效期至 $EXPIRY）。请完全退出（Cmd+Q）并重新打开 Codex / Claude Code。"