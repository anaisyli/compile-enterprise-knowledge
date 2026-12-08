#!/usr/bin/env bash
# Double-clickable macOS Terminal setup & MinerU renewal helper for compile-enterprise-knowledge.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_ROOT="$(dirname "$SCRIPT_DIR")"
SKILLS_HOME="$(dirname "$SKILL_ROOT")"
CHECK_TOOLS="$SCRIPT_DIR/check_tools.py"
MINERU_SH="$SCRIPT_DIR/setup_mineru.sh"
REDUCTO_SH="$SCRIPT_DIR/setup_reducto.sh"
WEBPAGE_URL="https://github.com/anaisyli/customer-confirmation-webpage.git"

# Load user shell env if launched directly from Finder
[ -f "$HOME/.zshrc" ] && source "$HOME/.zshrc" 2>/dev/null || true
[ -f "$HOME/.bash_profile" ] && source "$HOME/.bash_profile" 2>/dev/null || true

find_python() {
  for p in /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$p" ] && [ -x "$p" ] || continue
    if "$p" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

find_libreoffice() {
  if [ -n "${LIBREOFFICE_PATH:-}" ] && [ -x "$LIBREOFFICE_PATH" ]; then
    echo "$LIBREOFFICE_PATH"; return 0
  fi
  if [ -x "/Applications/LibreOffice.app/Contents/MacOS/soffice" ]; then
    echo "/Applications/LibreOffice.app/Contents/MacOS/soffice"; return 0
  fi
  command -v soffice 2>/dev/null || true
}

echo "====================================================="
echo "  企业知识库 · macOS 一键环境准备与 API 设置"
echo "====================================================="
echo ""

PY_BIN="$(find_python || true)"
LO_BIN="$(find_libreoffice || true)"
MODE="${1:-auto}"

if [ "$MODE" = "auto" ] && [ -n "$PY_BIN" ] && [ -n "$LO_BIN" ]; then
  echo "检测到基础环境已安装（Python + LibreOffice）。"
  if [ -n "${MINERU_API_TOKEN:-}" ]; then
    echo "当前 MinerU Token 已配置（到期日：${MINERU_API_EXPIRES_ON:-未记录}）。"
  else
    echo "当前尚未配置 MinerU Token。"
  fi
  echo ""
  echo "请选择要执行的操作："
  echo "  [1] 一键检查并补齐全部环境 + API"
  echo "  [2] 仅绑定 / 90 天换新 MinerU Token"
  echo "  [3] 仅配置 / 更新 Reducto API Key（可选，+86 暂缓期可跳过）"
  read -r -p "输入数字并按 Enter（直接按 Enter 默认选 1）：" PICK
  case "$PICK" in
    2) MODE="mineru" ;;
    3) MODE="reducto" ;;
    *) MODE="all" ;;
  esac
elif [ "$MODE" = "auto" ]; then
  MODE="all"
fi

if [ "$MODE" = "mineru" ]; then
  PYTHON_BIN="${PY_BIN:-}" bash "$MINERU_SH"
  exit $?
elif [ "$MODE" = "reducto" ]; then
  PYTHON_BIN="${PY_BIN:-}" bash "$REDUCTO_SH"
  exit $?
fi

echo "[1/5] 检查 Python 3.10+..."
if [ -z "$PY_BIN" ]; then
  if command -v brew >/dev/null 2>&1; then
    echo "未找到 Python 3.10+，正在通过 Homebrew 安装 python@3.12..."
    brew install python@3.12
    PY_BIN="$(find_python || true)"
  fi
fi
if [ -z "$PY_BIN" ]; then
  echo "错误：未安装 Python 3.10+。请打开 https://www.python.org/downloads/macos/ 安装后重试。" >&2
  exit 1
fi
echo "  ✅ Python：$PY_BIN ($("$PY_BIN" --version 2>&1))"

echo "[2/5] 安装 PDF 与图片依赖 (pymupdf, pypdf, pillow)..."
install_pip() {
  "$PY_BIN" -m pip install --upgrade "$@" pymupdf pypdf pillow >/dev/null 2>&1
}
if install_pip; then
  :
elif install_pip --user; then
  :
elif install_pip --break-system-packages; then
  :
else
  "$PY_BIN" -m pip install --upgrade --break-system-packages pymupdf pypdf pillow -i https://pypi.tuna.tsinghua.edu.cn/simple
fi
echo "  ✅ pymupdf / pypdf / pillow 已就绪。"

echo "[3/5] 检查 LibreOffice..."
if [ -z "$LO_BIN" ] && command -v brew >/dev/null 2>&1; then
  echo "未找到 LibreOffice，正在通过 Homebrew 安装..."
  brew install --cask libreoffice || true
  LO_BIN="$(find_libreoffice || true)"
fi
if [ -n "$LO_BIN" ]; then
  echo "  ✅ LibreOffice：$LO_BIN"
else
  echo "  ⚠ 未自动安装 LibreOffice（可从 https://www.libreoffice.org/download/ 手动安装）。"
fi

echo "[4/5] 检查配套网页 Skill (customer-confirmation-webpage)..."
WEBPAGE_DIR="$SKILLS_HOME/customer-confirmation-webpage"
if [ -f "$WEBPAGE_DIR/SKILL.md" ]; then
  echo "  ✅ 已安装：$WEBPAGE_DIR"
elif command -v git >/dev/null 2>&1; then
  git clone "$WEBPAGE_URL" "$WEBPAGE_DIR" || echo "  ⚠ 克隆未成功，可稍后手动安装 $WEBPAGE_URL"
else
  echo "  ⚠ 未检测到 git，跳过自动安装配套 Skill。"
fi

echo "[5/5] MinerU / Reducto API 配置..."
if [ -n "${MINERU_API_TOKEN:-}" ]; then
  echo "  MinerU 当前已配置（到期日：${MINERU_API_EXPIRES_ON:-未记录}）。"
  read -r -p "  是否重新绑定 / 更新 MinerU Token？(y/N)：" ANS_M
  [[ "$ANS_M" =~ ^[yY]$ ]] && PYTHON_BIN="$PY_BIN" bash "$MINERU_SH"
else
  read -r -p "  是否现在绑定 MinerU 免费 Token？(Y/n)：" ANS_M
  [[ ! "$ANS_M" =~ ^[nN]$ ]] && PYTHON_BIN="$PY_BIN" bash "$MINERU_SH"
fi

echo ""
echo "  [可选] Reducto API Key（当前中国 +86 注册暂缓期可直接跳过）。"
read -r -p "  是否配置 Reducto API Key？(y/N)：" ANS_R
[[ "$ANS_R" =~ ^[yY]$ ]] && PYTHON_BIN="$PY_BIN" bash "$REDUCTO_SH"

echo ""
echo "正在运行最终环境自检 (check_tools.py)..."
"$PY_BIN" "$CHECK_TOOLS" || true
echo ""
echo "全部完成！请完全退出（Cmd+Q）并重启 Codex / Claude Code。按回车关闭此窗口..."
read -r
