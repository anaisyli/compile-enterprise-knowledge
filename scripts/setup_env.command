#!/usr/bin/env bash
# Double-clickable macOS Terminal setup & MinerU renewal helper for compile-enterprise-knowledge.
# Single-step modes (python / deps / libreoffice / webpage) run without prompts; the dialog
# wizard (安装向导-Mac.command in the Skill root) uses them so both share one install routine.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=setup_common.sh
. "$SCRIPT_DIR/setup_common.sh"
CHECK_TOOLS="$SCRIPT_DIR/check_tools.py"
MINERU_SH="$SCRIPT_DIR/setup_mineru.sh"
REDUCTO_SH="$SCRIPT_DIR/setup_reducto.sh"

install_python() {
  PY_BIN="$(find_python || true)"
  if [ -z "$PY_BIN" ] && command -v brew >/dev/null 2>&1; then
    echo "未找到 Python 3.10+，正在通过 Homebrew 安装 python@3.12..."
    brew install python@3.12 || true
    PY_BIN="$(find_python || true)"
  fi
  if [ -z "$PY_BIN" ]; then
    echo "错误：未安装 Python 3.10+。请打开 https://www.python.org/downloads/macos/ 安装后重试。" >&2
    return 1
  fi
  echo "  ✅ Python：$PY_BIN ($("$PY_BIN" --version 2>&1))"
}

install_deps() {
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
    "$PY_BIN" -m pip install --upgrade --break-system-packages pymupdf pypdf pillow -i https://pypi.tuna.tsinghua.edu.cn/simple || return 1
  fi
  echo "  ✅ pymupdf / pypdf / pillow 已就绪。"
}

install_libreoffice() {
  LO_BIN="$(find_libreoffice || true)"
  if [ -z "$LO_BIN" ] && command -v brew >/dev/null 2>&1; then
    echo "未找到 LibreOffice，正在通过 Homebrew 安装..."
    brew install --cask libreoffice || true
    LO_BIN="$(find_libreoffice || true)"
  fi
  if [ -n "$LO_BIN" ]; then
    echo "  ✅ LibreOffice：$LO_BIN"
  else
    echo "  ⚠ 未自动安装 LibreOffice（可从 https://www.libreoffice.org/download/ 手动安装）。"
    return 1
  fi
}

install_webpage() {
  local dir git_bin
  dir="$(webpage_dir)"
  if [ -f "$dir/SKILL.md" ]; then
    echo "  ✅ 已安装：$dir"
    return 0
  fi
  git_bin="$(find_git || true)"
  if [ -z "$git_bin" ]; then
    echo "  ⚠ 未检测到 git，跳过自动安装配套 Skill。"
    return 1
  fi
  "$git_bin" clone "$WEBPAGE_URL" "$dir" || { echo "  ⚠ 克隆未成功，可稍后手动安装 $WEBPAGE_URL"; return 1; }
  echo "  ✅ 已安装：$dir"
}

# Optional: reads websites a script builds in the browser. Never blocks a build when it fails.
install_webreader() {
  install_pw() {
    "$PY_BIN" -m pip install --upgrade "$@" playwright >/dev/null 2>&1
  }
  if install_pw || install_pw --user || install_pw --break-system-packages \
    || install_pw --break-system-packages -i https://pypi.tuna.tsinghua.edu.cn/simple; then
    :
  else
    echo "  ⚠ 网页补读（playwright）没装上，多半是网络问题。不影响建库，遇到现拼官网时会提示找知识库专员。"
    return 1
  fi
  if ! has_chromium_browser; then
    echo "没找到 Chrome / Edge，正在下载网页补读专用浏览器（约 150 MB）..."
    "$PY_BIN" -m playwright install chromium || true
  fi
  if "$PY_BIN" -c "import playwright" 2>/dev/null; then
    echo "  ✅ 网页补读（playwright）已就绪。"
  else
    echo "  ⚠ 网页补读（playwright）装好了但打不开，不影响建库。"
    return 1
  fi
}

MODE="${1:-auto}"
case "$MODE" in
  python) install_python; exit $? ;;
  deps)
    PY_BIN="$(find_python || true)"
    [ -n "$PY_BIN" ] || { echo "还没有 Python 3.10+，请先安装 Python。" >&2; exit 1; }
    install_deps; exit $? ;;
  libreoffice) install_libreoffice; exit $? ;;
  webpage) install_webpage; exit $? ;;
  webreader)
    PY_BIN="$(find_python || true)"
    [ -n "$PY_BIN" ] || { echo "还没有 Python 3.10+，请先安装 Python。" >&2; exit 1; }
    install_webreader; exit $? ;;
esac

load_saved_env

echo "====================================================="
echo "  企业知识库 · macOS 一键环境准备与 API 设置"
echo "  （更推荐：双击 Skill 根目录的「安装向导-Mac.command」用弹窗完成）"
echo "====================================================="
echo ""

PY_BIN="$(find_python || true)"
LO_BIN="$(find_libreoffice || true)"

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

echo "[1/6] 检查 Python 3.10+..."
install_python || exit 1

echo "[2/6] 安装 PDF 与图片依赖 (pymupdf, pypdf, pillow)..."
install_deps || echo "  ⚠ pip 安装失败，请检查网络后重试。"

echo "[3/6] 检查 LibreOffice..."
install_libreoffice || true

echo "[4/6] 检查配套网页 Skill (customer-confirmation-webpage)..."
install_webpage || true

echo "[5/6] 网页补读（可选，读浏览器现拼的官网；装不上也能建库）..."
install_webreader || true

echo "[6/6] MinerU / Reducto API 配置..."
if [ -n "${MINERU_API_TOKEN:-}" ]; then
  echo "  MinerU 当前已配置（到期日：${MINERU_API_EXPIRES_ON:-未记录}）。"
  read -r -p "  是否重新绑定 / 更新 MinerU Token？(y/N)：" ANS_M
  if [[ "$ANS_M" =~ ^[yY]$ ]]; then PYTHON_BIN="$PY_BIN" bash "$MINERU_SH" || true; fi
else
  read -r -p "  是否现在绑定 MinerU 免费 Token？(Y/n)：" ANS_M
  if [[ ! "$ANS_M" =~ ^[nN]$ ]]; then PYTHON_BIN="$PY_BIN" bash "$MINERU_SH" || true; fi
fi

echo ""
echo "  [可选] Reducto API Key（当前中国 +86 注册暂缓期可直接跳过）。"
read -r -p "  是否配置 Reducto API Key？(y/N)：" ANS_R
if [[ "$ANS_R" =~ ^[yY]$ ]]; then PYTHON_BIN="$PY_BIN" bash "$REDUCTO_SH" || true; fi

echo ""
echo "正在运行最终环境自检 (check_tools.py)..."
"$PY_BIN" "$CHECK_TOOLS" || true
echo ""
echo "全部完成！请完全退出（Cmd+Q）并重启 Codex / Claude Code。按回车关闭此窗口..."
read -r