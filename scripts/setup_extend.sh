#!/usr/bin/env bash
# macOS Extend API Key setup (required). Reads from clipboard, never echoes or logs the key.
# Graphical alternative: double-click 安装向导-Mac.command in the Skill root.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENT="$SCRIPT_DIR/extend_client.py"
# shellcheck source=setup_common.sh
. "$SCRIPT_DIR/setup_common.sh"

echo "Extend API Key 设置 (macOS，必配)"
echo "API Key 只保存在本机环境变量和个人 Shell 配置中，不会写进 Skill 或客户项目。"
echo ""

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "错误：未找到 Python 3.10+。请先双击 Skill 根目录的「安装向导-Mac.command」安装。" >&2
  exit 1
fi

echo "第 1 步：打开 $EXTEND_KEY_PAGE 点「TRY FOR FREE」，用公司域名邮箱（钉钉企业邮箱）或学校域名邮箱注册（普通 Gmail/Outlook 不行）。"
echo "第 2 步：引导页选「My agent writes code」直接复制 API Key（只显示一次！没复制到去 Home 右上角或左侧 Developers → + Create new key 重建）。"
read -r -p "复制好后回到这里按 Enter（不要把 Key 粘贴进这个窗口）..."

if ! read_clipboard_secret "Extend API Key" "EXTEND_API_KEY"; then
  echo "错误：$SECRET_ERR" >&2
  exit 1
fi
echo "已收到 Key：${#SECRET} 个字符（内容不显示）。"

save_extend "$SECRET"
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
  echo "本机配置已保存，但在线验证暂时没通过。请完全退出（Cmd+Q）并重启 Codex / Claude Code。"
  exit 0
elif [ "$HEALTH_CODE" -ne 0 ]; then
  echo "在线检查失败（退出码 $HEALTH_CODE）。" >&2
  exit "$HEALTH_CODE"
fi

echo ""
echo "✅ Extend Key 设置完成。请完全退出（Cmd+Q）并重新打开 Codex / Claude Code。"
