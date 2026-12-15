#!/usr/bin/env bash
# Dialog-based setup wizard for macOS (opened by 安装向导-Mac.command in the Skill root).
# Every question is a native macOS dialog; the Terminal window only shows install progress.
# Installs reuse setup_env.command's single-step modes. Secrets come from the clipboard only and
# are never shown, logged, or passed on a command line.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=setup_common.sh
. "$SCRIPT_DIR/setup_common.sh"
SETUP_ENV="$SCRIPT_DIR/setup_env.command"
CHECK_TOOLS="$SCRIPT_DIR/check_tools.py"
MINERU_CLIENT="$SCRIPT_DIR/mineru_client.py"
EXTEND_CLIENT="$SCRIPT_DIR/extend_client.py"
REDUCTO_CLIENT="$SCRIPT_DIR/reducto_client.py"
TITLE="企业知识库 · 安装向导"
PYTHON_DOWNLOAD="https://www.python.org/downloads/macos/"
LIBREOFFICE_DOWNLOAD="https://www.libreoffice.org/download/"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/cek-setup.XXXXXX")"
LOG="$WORK_DIR/setup.log"
trap 'rm -rf "$WORK_DIR"' EXIT

# Python snippets kept in variables: bash 3.2 mis-parses heredocs nested in $(...).
PARSE_CHECK='
import importlib.util, json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    d = {}
m = d.get("pymupdf", {})
missing = [n for n, ok in (("pypdf", d.get("pypdf", {}).get("ok")),
                           ("pymupdf", m.get("ok") or m.get("installed"))) if not ok]
if importlib.util.find_spec("PIL") is None:
    missing.append("pillow")
lo = d.get("libreoffice", {})
print("MISSING=" + "、".join(missing))
print("BLOCKED=" + ("1" if m.get("installed") and not m.get("ok") else "0"))
print("LO=" + ("ok" if lo.get("ok") else ("broken" if lo.get("found") else "missing")))
wr = d.get("web_reader", {})
print("READER=" + ("ok" if wr.get("ok") else ("broken" if wr.get("installed") else "missing")))
'
PARSE_FAILURE='
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    d = {}
print(d.get("failure_label") or "未知原因")
print("怎么办：" + (d.get("next_action") or "看终端窗口里的详细信息，或截图找知识库专员。"))
'

# ------------------------------------------------------------------ dialogs
# All text goes in as arguments so AppleScript never has to parse non-ASCII source.

ui_buttons() { # message button... -> prints the button pressed ("" if closed)
  osascript - "$TITLE" "$@" <<'OSA' 2>/dev/null
on run argv
  set t to item 1 of argv
  set msg to item 2 of argv
  set btns to items 3 thru -1 of argv
  activate
  set r to display dialog msg with title t buttons btns default button (count of btns)
  return button returned of r
end run
OSA
}

ui_info() { ui_buttons "$1" "好" >/dev/null; }

ui_ask() { # message default cancel ok -> prints text; returns 1 when cancelled
  osascript - "$TITLE" "$@" <<'OSA' 2>/dev/null
on run argv
  activate
  set r to display dialog (item 2 of argv) with title (item 1 of argv) default answer (item 3 of argv) buttons {item 4 of argv, item 5 of argv} default button 2 cancel button 1
  return text returned of r
end run
OSA
}

ui_choose() { # prompt item... -> prints the chosen item ("" if cancelled)
  osascript - "$TITLE" "$@" <<'OSA' 2>/dev/null
on run argv
  activate
  set picked to choose from list (items 3 thru -1 of argv) with title (item 1 of argv) with prompt (item 2 of argv)
  if picked is false then return ""
  return item 1 of picked
end run
OSA
}

ui_notify() {
  osascript - "$TITLE" "$1" <<'OSA' >/dev/null 2>&1 || true
on run argv
  display notification (item 2 of argv) with title (item 1 of argv)
end run
OSA
}

say() { echo "$*" | tee -a "$LOG"; }

run_step() { # mode title
  say ""
  say "▶ $2"
  ui_notify "正在：$2（进度显示在终端窗口里，请稍候）"
  bash "$SETUP_ENV" "$1" 2>&1 | tee -a "$LOG"
  return "${PIPESTATUS[0]}"
}

# ------------------------------------------------------------------ detection

PY=""
PY_LINE="" ; DEPS_LINE="" ; LO_LINE="" ; WEB_LINE="" ; READER_LINE="" ; MINERU_LINE="" ; EXTEND_LINE="" ; REDUCTO_LINE=""
NEED_PY=0 ; NEED_DEPS=0 ; DEPS_BLOCKED=0 ; NEED_LO=0 ; NEED_WEB=0 ; NEED_READER=0 ; MINERU_OK=0 ; EXTEND_OK=0

detect_env() {
  NEED_PY=0 ; NEED_DEPS=0 ; DEPS_BLOCKED=0 ; NEED_LO=0 ; NEED_WEB=0 ; NEED_READER=0
  ui_notify "正在检测这台电脑的环境（约 10–60 秒）…"
  PY="$(find_python || true)"
  PYTHON_BIN="$PY"

  if [ -n "$PY" ]; then
    PY_LINE="✅ Python：已安装（$("$PY" --version 2>&1)）"
    local json="$WORK_DIR/check.json" lo_state missing blocked reader_state
    "$PY" "$CHECK_TOOLS" >"$json" 2>>"$LOG" || true
    missing="" ; blocked=0 ; lo_state="missing" ; reader_state="missing"
    "$PY" -c "$PARSE_CHECK" "$json" >"$WORK_DIR/check.env" 2>>"$LOG" || true
    while IFS='=' read -r k v; do
      v="${v%$'\r'}"
      case "$k" in
        MISSING) missing="$v" ;;
        BLOCKED) blocked="$v" ;;
        LO) lo_state="$v" ;;
        READER) reader_state="$v" ;;
      esac
    done <"$WORK_DIR/check.env"
    case "$reader_state" in
      ok) READER_LINE="✅ 网页补读（可选）：已就绪" ;;
      broken) NEED_READER=1 ; READER_LINE="⚠️ 网页补读（可选）：装了但打不开浏览器，不影响建库" ;;
      *) NEED_READER=1 ; READER_LINE="○ 网页补读（可选）：没装也能建库；读浏览器现拼的官网（如 Adobe 建的大品牌站）时用" ;;
    esac
    if [ "$blocked" = "1" ]; then
      DEPS_BLOCKED=1 ; NEED_DEPS=1
      DEPS_LINE="❌ PDF / 图片库：PyMuPDF 装了但打不开，点「一键补齐缺的」重装一次"
    elif [ -n "$missing" ]; then
      NEED_DEPS=1
      DEPS_LINE="❌ PDF / 图片库：缺少 $missing（读 PDF、画册和图片要用）"
    else
      DEPS_LINE="✅ PDF / 图片库：PyMuPDF / pypdf / Pillow 都能用"
    fi
    case "$lo_state" in
      ok) LO_LINE="✅ LibreOffice：已安装，试转换成功" ;;
      broken) LO_LINE="⚠️ LibreOffice：已安装，但试转换失败（详情见终端窗口）" ;;
      *) NEED_LO=1 ; LO_LINE="❌ LibreOffice：还没装（读旧版 .xls/.doc/.ppt、做 PPT 截图要用）" ;;
    esac
  else
    NEED_PY=1 ; NEED_DEPS=1
    PY_LINE="❌ Python 3.10+：还没装（AI 读文件要用它）"
    DEPS_LINE="○ PDF / 图片库：先装好 Python 再检测"
    NEED_READER=1 ; READER_LINE="○ 网页补读（可选）：先装好 Python 再检测"
    if [ -n "$(find_libreoffice || true)" ]; then
      LO_LINE="✅ LibreOffice：已安装"
    else
      NEED_LO=1 ; LO_LINE="❌ LibreOffice：还没装（读旧版 .xls/.doc/.ppt、做 PPT 截图要用）"
    fi
  fi

  if [ -f "$(webpage_dir)/SKILL.md" ]; then
    WEB_LINE="✅ 配套网页 Skill：已安装"
  else
    NEED_WEB=1 ; WEB_LINE="⚠️ 配套网页 Skill：还没装（阶段 4 生成客户确认网页用，不影响基础建库）"
  fi
}

detect_keys() {
  MINERU_OK=0
  EXTEND_OK=0
  load_saved_env

  if [ -z "${MINERU_API_TOKEN:-}" ]; then
    MINERU_LINE="❌ MinerU Token：还没绑定（免费，每天 5000 页额度）"
  else
    local days=""
    if [ -n "$PY" ] && [ -n "${MINERU_API_EXPIRES_ON:-}" ]; then
      days="$("$PY" -c 'import datetime, sys; print((datetime.date.fromisoformat(sys.argv[1]) - datetime.date.today()).days)' "$MINERU_API_EXPIRES_ON" 2>/dev/null || true)"
    fi
    if [ -z "$days" ]; then
      MINERU_OK=1 ; MINERU_LINE="✅ MinerU Token：已绑定（到期日：${MINERU_API_EXPIRES_ON:-未记录}）"
    elif [ "$days" -lt 0 ]; then
      MINERU_LINE="❌ MinerU Token：已于 $MINERU_API_EXPIRES_ON 过期，需要换新"
    elif [ "$days" -le 14 ]; then
      MINERU_LINE="⚠️ MinerU Token：$MINERU_API_EXPIRES_ON 到期（还剩 $days 天），建议现在换新"
    else
      MINERU_OK=1 ; MINERU_LINE="✅ MinerU Token：已绑定，$MINERU_API_EXPIRES_ON 到期（还剩 $days 天）"
    fi
  fi

  if [ -n "${EXTEND_API_KEY:-}" ]; then
    EXTEND_OK=1
    EXTEND_LINE="✅ Extend API Key：已绑定（复杂画册 / PPT 默认识别引擎）"
  else
    EXTEND_LINE="❌ Extend API Key：还没绑定（必配，公司/学校域名邮箱免费注册，送 10,000 额度）"
  fi

  if [ -n "${REDUCTO_API_KEY:-}" ]; then
    REDUCTO_LINE="✅ 进阶 · Reducto Key：已配置"
  else
    REDUCTO_LINE="○ 进阶 · Reducto Key：可选，不配也能正常建库（+86 注册暂缓期可跳过）"
  fi
}

summary_text() {
  printf '%s\n\n%s\n%s\n%s\n%s\n%s\n%s\n\n%s\n%s' \
    "从上往下看：✅ 是好了，❌ / ⚠️ 点下面的按钮处理。Token / Key 只存在这台电脑里，不要发给 AI。" \
    "$PY_LINE" "$DEPS_LINE" "$LO_LINE" "$WEB_LINE" "$MINERU_LINE" "$EXTEND_LINE" "$READER_LINE" "$REDUCTO_LINE"
}

# ------------------------------------------------------------------ installs

install_python_flow() {
  if command -v brew >/dev/null 2>&1; then
    run_step python "安装 Python 3.12（约 1–5 分钟）" && return 0
  fi
  open "$PYTHON_DOWNLOAD"
  ui_info "已打开 Python 官网。请点黄色按钮下载 macOS 安装包，双击后一路「继续」装好。

装好后回到这里，点「更多…」→「重新检测」。"
  return 1
}

install_libreoffice_flow() {
  if command -v brew >/dev/null 2>&1; then
    ui_info "接下来安装 LibreOffice（文件较大，约 3–10 分钟）。

如果终端窗口里要求输入「Password」，那是这台 Mac 的开机密码：切到终端输入后按回车（输入时不显示字符）。" >/dev/null
    run_step libreoffice "安装 LibreOffice" && return 0
  fi
  open "$LIBREOFFICE_DOWNLOAD"
  ui_info "已打开 LibreOffice 官网。请下载 macOS 版，打开后把 LibreOffice 拖进「应用程序」文件夹。装好后点「更多…」→「重新检测」。" >/dev/null
  return 1
}

install_webpage_flow() {
  if [ -n "$(find_git || true)" ]; then
    run_step webpage "下载配套网页 Skill" && return 0
    ui_info "下载配套网页 Skill 没成功，多半是网络问题。可以稍后重试，不影响基础建库。" >/dev/null
    return 1
  fi
  ui_info "这台 Mac 还没有 git，没法自动下载。最简单的办法：把下面这句话发给 Codex / Claude Code，让它帮你装：

帮我安装 https://github.com/anaisyli/customer-confirmation-webpage 到我的本地 skills 目录" >/dev/null
  return 1
}

fix_all() {
  local nothing=1
  if [ "$NEED_PY" = "1" ]; then
    nothing=0
    install_python_flow || return
    PY="$(find_python || true)"; PYTHON_BIN="$PY"
  fi
  if [ "$NEED_DEPS" = "1" ]; then
    nothing=0
    run_step deps "安装 PDF / 图片库（约 1–3 分钟）" || ui_info "PDF / 图片库安装没成功，多半是网络不稳定。稍后再点「一键补齐缺的」重试。" >/dev/null
  fi
  if [ "$NEED_LO" = "1" ]; then nothing=0; install_libreoffice_flow || true; fi
  if [ "$NEED_WEB" = "1" ]; then nothing=0; install_webpage_flow || true; fi
  if [ "$NEED_READER" = "1" ] && [ -n "$PY" ]; then
    nothing=0
    run_step webreader "安装网页补读（可选，约 1–3 分钟）" || say "网页补读没装上，不影响建库，稍后可在「更多…」里单独重试。"
  fi
  detect_env
  detect_keys
  if [ "$MINERU_OK" != "1" ]; then
    local b
    b="$(ui_buttons "软件部分处理完了。接下来绑定免费的 MinerU Token 吗？（大约 2 分钟）" "以后再说" "现在绑定")"
    [ "$b" = "现在绑定" ] && bind_secret mineru
  fi
  if [ "$EXTEND_OK" != "1" ]; then
    local b2
    b2="$(ui_buttons "接下来绑定必配的 Extend API Key 吗？（用公司/学校域名邮箱免费注册，送 10,000 额度）" "以后再说" "现在绑定")"
    [ "$b2" = "现在绑定" ] && bind_secret extend
  elif [ "$MINERU_OK" = "1" ] && [ "$nothing" = "1" ]; then
    ui_info "没有需要补齐的软件了。" >/dev/null
  fi
}

# ------------------------------------------------------------------ token / key

bind_secret() { # mineru | extend | reducto
  local kind="$1" label page site env_name step1 b expiry client report code
  if [ "$kind" = "mineru" ]; then
    label="MinerU Token"; page="$MINERU_TOKEN_PAGE"; site="MinerU"; env_name=""; client="$MINERU_CLIENT"
    step1="第 1 步：打开 MinerU 网页 → 登录（手机号 / 微信 / GitHub）→ 左侧「API 管理」→「+ 创建 Token」（名字随便填）→ 点「复制 Token」。"
  elif [ "$kind" = "extend" ]; then
    label="Extend API Key"; page="$EXTEND_KEY_PAGE"; site="Extend"; env_name="EXTEND_API_KEY"; client="$EXTEND_CLIENT"
    step1="第 1 步：打开 Extend 网页 → 点「TRY FOR FREE」→ 用公司域名邮箱（钉钉企业邮箱）或学校域名邮箱注册（Gmail/Outlook 不行）→ 选「My agent writes code」复制 API Key（只显示一次！没复制到去 Home 右上角或 Developers 重建）。"
  else
    label="Reducto API Key"; page="$REDUCTO_KEY_PAGE"; site="Reducto"; env_name="REDUCTO_API_KEY"; client="$REDUCTO_CLIENT"
    step1="第 1 步：打开 Reducto 网页 → 登录 → 左侧「API Keys」→「Create new API key」→ 复制整串 Key。"
  fi
  if [ -z "$PY" ]; then
    ui_info "请先装好 Python（点「一键补齐缺的」），再来绑定 $label。" >/dev/null
    return
  fi

  while true; do
    b="$(ui_buttons "【安全】$label 只保存在这台电脑里：不会显示出来、不写日志，也不要发给 AI 或同事。

$step1

第 2 步：在网页上点完「复制」后，回来点「我已复制」（不用粘贴到任何地方）。" "取消" "打开 $site 网页" "我已复制")"
    case "$b" in
      "打开 $site 网页") open "$page" ;;
      "我已复制")
        if read_clipboard_secret "$label" "$env_name"; then break; fi
        ui_info "❌ $SECRET_ERR" >/dev/null ;;
      *) return ;;
    esac
  done

  if [ "$kind" = "mineru" ]; then
    local def; def="$(default_expiry)"
    while true; do
      expiry="$(ui_ask "✅ 已收到 $label：${#SECRET} 个字符（内容不显示），剪贴板已清空。

第 3 步：确认到期日（格式 年-月-日，MinerU 网页上能看到；不确定就用默认的 90 天后）：" "$def" "取消" "保存并验证")" || { unset SECRET; return; }
      if is_iso_date "$expiry"; then break; fi
      ui_info "日期格式不对，例如 $def。" >/dev/null
    done
    save_mineru "$SECRET" "$expiry"
  elif [ "$kind" = "extend" ]; then
    save_extend "$SECRET"
  else
    save_reducto "$SECRET"
  fi
  unset SECRET
  say "$label 已保存到本机（内容不显示）。"

  ui_notify "正在在线验证 $label，请稍候（约 1 分钟）…"
  report="$WORK_DIR/verify.json"
  if [ "$kind" = "mineru" ]; then
    "$PY" "$client" health-check --force >"$report" 2>>"$LOG"; code=$?
  else
    "$PY" "$client" health-check >"$report" 2>>"$LOG"; code=$?
  fi
  cat "$report" >>"$LOG"
  if [ "$code" = "0" ]; then
    ui_info "✅ $label 设置完成，在线验证通过。

最后一步：请按 Cmd+Q 完全退出并重新打开 Codex / Claude Code，新设置才会生效。" >/dev/null
  elif [ "$code" = "3" ]; then
    ui_info "$label 已保存，但在线验证暂时没通过（网络或服务临时问题）。

不用重新复制。请按 Cmd+Q 完全退出并重新打开 Codex / Claude Code，之后用到时会自动再试。" >/dev/null
  else
    local why
    why="$("$PY" -c "$PARSE_FAILURE" "$report" 2>/dev/null)"
    ui_info "$label 已保存，但在线验证没通过：$why" >/dev/null
  fi
}

# ------------------------------------------------------------------ main

if [ "${1:-}" = "--self-test" ]; then
  for f in "$SETUP_ENV" "$CHECK_TOOLS" "$MINERU_CLIENT" "$EXTEND_CLIENT" "$REDUCTO_CLIENT"; do
    [ -f "$f" ] || { echo "缺少必要文件：$f" >&2; exit 1; }
  done
  echo "macOS 安装向导结构自检通过。"
  exit 0
fi

if ! command -v osascript >/dev/null 2>&1; then
  echo "这个安装向导只能在 macOS 上使用。" >&2
  exit 1
fi

say "企业知识库 · 安装向导已打开：请在弹出的窗口里操作，这个终端窗口只显示安装进度。"
NEED_DETECT=1
while true; do
  if [ "$NEED_DETECT" = "1" ]; then detect_env; NEED_DETECT=0; fi
  detect_keys
  if [ "$NEED_PY$NEED_DEPS$NEED_LO$NEED_WEB" != "0000" ] || [ "$MINERU_OK" != "1" ] || [ "$EXTEND_OK" != "1" ]; then
    if [ "$NEED_PY$NEED_DEPS$NEED_LO$NEED_WEB" != "0000" ]; then
      choice="$(ui_buttons "$(summary_text)" "更多…" "绑定 / 更新 MinerU" "一键补齐缺的")"
    elif [ "$MINERU_OK" != "1" ]; then
      choice="$(ui_buttons "$(summary_text)" "更多…" "绑定 Extend Key" "绑定 / 更新 MinerU")"
    else
      choice="$(ui_buttons "$(summary_text)" "更多…" "完成" "绑定 Extend Key")"
    fi
  else
    choice="$(ui_buttons "$(summary_text)

✅ 全部就绪！如果刚装了软件或换了 Token / Key，请按 Cmd+Q 完全退出并重新打开 Codex / Claude Code。" "更多…" "更新 MinerU / Extend" "完成")"
  fi
  case "$choice" in
    "一键补齐缺的") fix_all ;;
    "绑定 / 更新 MinerU"|"更新 MinerU Token") bind_secret mineru ;;
    "绑定 Extend Key") bind_secret extend ;;
    "更新 MinerU / Extend")
      sub="$(ui_choose "要更新哪一个？" "更新 MinerU Token" "更新 Extend API Key" "取消")"
      case "$sub" in
        "更新 MinerU Token") bind_secret mineru ;;
        "更新 Extend API Key") bind_secret extend ;;
      esac ;;
    "更多…")
      more="$(ui_choose "想做什么？" "重新检测" "绑定 / 更新 Extend Key（必配）" "绑定 / 更新 MinerU Token" "安装网页补读（可选）" "配置 / 更新 Reducto Key（进阶 · 可选）" "退出向导")"
      case "$more" in
        "重新检测") NEED_DETECT=1 ;;
        "绑定 / 更新 Extend Key（必配）") bind_secret extend ;;
        "绑定 / 更新 MinerU Token") bind_secret mineru ;;
        "安装网页补读（可选）")
          if [ -n "$PY" ]; then
            run_step webreader "安装网页补读（约 1–3 分钟）" || ui_info "网页补读没装上，多半是网络问题。不影响建库，稍后可再试。" >/dev/null
            NEED_DETECT=1
          else
            ui_info "请先装好 Python（点「一键补齐缺的」），再装网页补读。" >/dev/null
          fi ;;
        "配置 / 更新 Reducto Key（进阶 · 可选）") bind_secret reducto ;;
        "退出向导") break ;;
      esac ;;
    *) break ;;
  esac
done
say "安装向导已结束，可以关闭这个终端窗口。"
