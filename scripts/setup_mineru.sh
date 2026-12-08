#!/usr/bin/env bash
# macOS MinerU API Token setup & 90-day renewal. Reads from clipboard, never echoes or logs the token.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENT="$SCRIPT_DIR/mineru_client.py"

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

echo "MinerU 设置 / 90 天到期更新 (macOS)"
echo "Token 只保存在本机环境变量和个人 Shell 配置中，不会写进 Skill 或客户项目。"
echo ""

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "错误：未找到 Python 3.10+。请先运行 setup_env.command 安装。" >&2
  exit 1
fi

echo "第 1 步：打开 https://mineru.net/apiManage/token ，登录后创建 Token。"
echo "第 2 步：点击「复制 Token」（只复制 Token 本身，不要带 Bearer、引号或空格）。"
read -r -p "复制好后回到这里按 Enter（不要把 Token 粘贴进这个窗口）..."

TOKEN="$(pbpaste || true)"
printf ' ' | pbcopy 2>/dev/null || true

if [ -z "${TOKEN// }" ]; then
  echo "错误：剪贴板是空的。复制 Token 后重新运行。" >&2
  exit 1
fi
case "$TOKEN" in
  *$'\n'*|*$'\r'*) echo "错误：剪贴板里有多行文字，只复制 Token 那一行。" >&2; exit 1 ;;
  Bearer\ *|bearer\ *) echo "错误：不要带 'Bearer ' 前缀，只复制 Token 本身。" >&2; exit 1 ;;
  \"*\"|\'*\') echo "错误：不要带引号，只复制 Token 本身。" >&2; exit 1 ;;
esac
TRIMMED="${TOKEN#"${TOKEN%%[![:space:]]*}"}"
TRIMMED="${TRIMMED%"${TRIMMED##*[![:space:]]}"}"
if [ "$TRIMMED" != "$TOKEN" ]; then
  echo "错误：Token 前后有空格，请只复制 Token 本身。" >&2
  exit 1
fi
if [ "${#TOKEN}" -lt 20 ]; then
  echo "错误：只收到 ${#TOKEN} 个字符，这不是完整的 MinerU Token。" >&2
  exit 1
fi
echo "已收到 Token：${#TOKEN} 个字符（内容不显示）。"

DEFAULT_EXPIRY="$("$PYTHON_BIN" -c 'from datetime import date, timedelta; print((date.today() + timedelta(days=90)).isoformat())')"
while true; do
  read -r -p "第 3 步：输入 Token 到期日（直接按 Enter 默认 90 天后：$DEFAULT_EXPIRY，或手输 YYYY-MM-DD）：" RAW_EXP
  EXPIRY="${RAW_EXP:-$DEFAULT_EXPIRY}"
  if "$PYTHON_BIN" -c 'import datetime, sys; datetime.date.fromisoformat(sys.argv[1])' "$EXPIRY" 2>/dev/null; then
    break
  fi
  echo "日期格式不对，例如 $DEFAULT_EXPIRY。"
done

BLOCK="$(cat <<EOF
export MINERU_API_TOKEN="$TOKEN"
export MINERU_API_EXPIRES_ON="$EXPIRY"
EOF
)"
upsert_block "$HOME/.zshrc" "MINERU" "$BLOCK"
upsert_block "$HOME/.bash_profile" "MINERU" "$BLOCK"
if command -v launchctl >/dev/null 2>&1; then
  launchctl setenv MINERU_API_TOKEN "$TOKEN" 2>/dev/null || true
  launchctl setenv MINERU_API_EXPIRES_ON "$EXPIRY" 2>/dev/null || true
fi
export MINERU_API_TOKEN="$TOKEN"
export MINERU_API_EXPIRES_ON="$EXPIRY"
unset TOKEN BLOCK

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
