#!/usr/bin/env bash
# macOS Reducto API Key setup. Reads from clipboard, never echoes or logs the key.
# Graphical alternative: double-click 安装向导-Mac.command in the Skill root.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENT="$SCRIPT_DIR/reducto_client.py"
# shellcheck source=setup_common.sh
. "$SCRIPT_DIR/setup_common.sh"

echo "Reducto API Key 设置 (macOS，可选)"
echo "API Key 只保存在本机环境变量和个人 Shell 配置中，不会写进 Skill 或客户项目。"
echo ""

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "错误：未找到 Python 3.10+。请先双击 Skill 根目录的「安装向导-Mac.command」安装。" >&2
  exit 1
fi

echo "第 1 步：打开 $REDUCTO_KEY_PAGE 登录，左侧 API Keys → Create new API key。"
echo "第 2 步：复制整串 Key（不要带 Bearer、引号、空格或 REDUCTO_API_KEY=）。"
read -r -p "复制好后回到这里按 Enter（不要把 Key 粘贴进这个窗口）..."

if ! read_clipboard_secret "Reducto API Key" "REDUCTO_API_KEY"; then
  echo "错误：$SECRET_ERR" >&2
  exit 1
fi
echo "已收到 Key：${#SECRET} 个字符（内容不显示）。"

save_reducto "$SECRET"
unset SECRET

echo ""
echo "检查 1/2：本机配置..."
"$PYTHON_BIN" "$CLIENT" probe

echo ""
echo "检查 2/2：联网验证 Key（不上传文件、不消耗额度）..."
set +e
"$PYTHON_BIN" "$CLIENT" health-check
HEALTH_CODE=$?
set -e
if [ "$HEALTH_CODE" -eq 3 ]; then
  echo "本机配置已保存，但在线验证暂时没通过。请完全退出并重启 Codex / Claude Code。"
  exit 0
elif [ "$HEALTH_CODE" -ne 0 ]; then
  echo "在线检查失败（退出码 $HEALTH_CODE）。" >&2
  exit "$HEALTH_CODE"
fi

echo ""
echo "✅ Reducto Key 设置完成。请完全退出（Cmd+Q）并重新打开 Codex / Claude Code。"