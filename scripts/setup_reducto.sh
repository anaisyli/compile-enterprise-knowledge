#!/usr/bin/env bash
# macOS Reducto API Key setup. Reads from clipboard, never echoes or logs the key.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENT="$SCRIPT_DIR/reducto_client.py"

find_python() {
  for p in "${PYTHON_BIN:-}" /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$p" ] && [ -x "$p" ] || continue
    if "$p" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

upsert_block() {
  local rc_file="$1"
  local tag="$2"
  local body="$3"
  mkdir -p "$(dirname "$rc_file")"
  touch "$rc_file"
  "$PYTHON_BIN" - "$rc_file" "$tag" "$body" <<'PY'
import re, sys
from pathlib import Path
rc, tag, body = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
start, end = f"# >>> compile-enterprise-knowledge {tag} >>>", f"# <<< compile-enterprise-knowledge {tag} <<<"
text = rc.read_text(encoding="utf-8") if rc.is_file() else ""
pattern = re.compile(re.escape(start) + r".*?" + re.escape(end) + r"\n?", re.S)
text = pattern.sub("", text).rstrip()
block = f"{start}\n{body.rstrip()}\n{end}\n"
rc.write_text((text + "\n\n" if text else "") + block, encoding="utf-8")
PY
}

echo "Reducto API Key 设置 (macOS，可选)"
echo "API Key 只保存在本机环境变量和个人 Shell 配置中，不会写进 Skill 或客户项目。"
echo ""

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "错误：未找到 Python 3.10+。请先运行 setup_env.command 安装。" >&2
  exit 1
fi

echo "第 1 步：打开 https://studio.reducto.ai 登录，左侧 API Keys → Create new API key。"
echo "第 2 步：复制整串 Key（不要带 Bearer、引号、空格或 REDUCTO_API_KEY=）。"
read -r -p "复制好后回到这里按 Enter（不要把 Key 粘贴进这个窗口）..."

KEY="$(pbpaste || true)"
printf ' ' | pbcopy 2>/dev/null || true

if [ -z "${KEY// }" ]; then
  echo "错误：剪贴板是空的。复制 Key 后重新运行。" >&2
  exit 1
fi
case "$KEY" in
  *$'\n'*|*$'\r'*) echo "错误：剪贴板里有多行文字，只复制 Key 那一串。" >&2; exit 1 ;;
  Bearer\ *|bearer\ *) echo "错误：不要带 'Bearer ' 前缀。" >&2; exit 1 ;;
  REDUCTO_API_KEY=*) echo "错误：不要带 'REDUCTO_API_KEY=' 前缀。" >&2; exit 1 ;;
  \"*\"|\'*\') echo "错误：不要带引号。" >&2; exit 1 ;;
esac
TRIMMED="${KEY#"${KEY%%[![:space:]]*}"}"
TRIMMED="${TRIMMED%"${TRIMMED##*[![:space:]]}"}"
if [ "$TRIMMED" != "$KEY" ]; then
  echo "错误：Key 前后有空格，请只复制 Key 本身。" >&2
  exit 1
fi
if [ "${#KEY}" -lt 20 ]; then
  echo "错误：只收到 ${#KEY} 个字符，这不是完整的 Reducto API Key。" >&2
  exit 1
fi
echo "已收到 Key：${#KEY} 个字符（内容不显示）。"

upsert_block "$HOME/.zshrc" "REDUCTO" "export REDUCTO_API_KEY=\"$KEY\""
upsert_block "$HOME/.bash_profile" "REDUCTO" "export REDUCTO_API_KEY=\"$KEY\""
if command -v launchctl >/dev/null 2>&1; then
  launchctl setenv REDUCTO_API_KEY "$KEY" 2>/dev/null || true
fi
export REDUCTO_API_KEY="$KEY"
unset KEY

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
