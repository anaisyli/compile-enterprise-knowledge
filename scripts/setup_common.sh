#!/usr/bin/env bash
# Shared helpers for the macOS setup scripts and the dialog-based setup wizard.
# Source this file (bash 3.2 compatible). Secrets are read from the clipboard only and saved to
# launchctl plus marked blocks in ~/.zshrc and ~/.bash_profile; they are never printed or logged.

SETUP_SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SETUP_SKILL_ROOT="$(dirname "$SETUP_SCRIPTS_DIR")"
SETUP_SKILLS_HOME="$(dirname "$SETUP_SKILL_ROOT")"
WEBPAGE_URL="https://github.com/anaisyli/customer-confirmation-webpage.git"
MINERU_TOKEN_PAGE="https://mineru.net/apiManage/token"
EXTEND_KEY_PAGE="https://www.extend.ai/"
REDUCTO_KEY_PAGE="https://studio.reducto.ai"

# Finder starts .command files with a minimal PATH; Homebrew lives outside it.
case ":$PATH:" in *":/opt/homebrew/bin:"*) ;; *) PATH="/opt/homebrew/bin:/usr/local/bin:$PATH" ;; esac
export PATH

# /usr/bin/python3 and /usr/bin/git are stubs that pop up an Xcode installer until the
# command line tools exist, so only use them when the tools are really installed.
has_clt() { xcode-select -p >/dev/null 2>&1; }

find_python() {
  local p
  for p in "${PYTHON_BIN:-}" /opt/homebrew/bin/python3 /usr/local/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
    "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$p" ] && [ -x "$p" ] || continue
    if [ "$p" = "/usr/bin/python3" ] && ! has_clt; then continue; fi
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

find_git() {
  local g
  g="$(command -v git 2>/dev/null || true)"
  [ -n "$g" ] || return 1
  if [ "$g" = "/usr/bin/git" ] && ! has_clt; then return 1; fi
  echo "$g"
}

webpage_dir() { echo "$SETUP_SKILLS_HOME/customer-confirmation-webpage"; }

# Playwright drives the Chrome / Edge already on this Mac, so no extra browser download is needed.
has_chromium_browser() {
  local app
  for app in "/Applications/Google Chrome.app" "$HOME/Applications/Google Chrome.app" \
    "/Applications/Microsoft Edge.app" "$HOME/Applications/Microsoft Edge.app"; do
    [ -d "$app" ] && return 0
  done
  return 1
}

# Fill MINERU_* / REDUCTO_API_KEY from launchctl or ~/.zshrc when the shell did not load them
# (for example when started from Finder), without sourcing the user's shell profile.
load_saved_env() {
  local name val
  for name in MINERU_API_TOKEN MINERU_API_EXPIRES_ON EXTEND_API_KEY REDUCTO_API_KEY; do
    if [ -z "${!name:-}" ]; then
      val="$(launchctl getenv "$name" 2>/dev/null || true)"
      if [ -z "$val" ] && [ -f "$HOME/.zshrc" ]; then
        val="$(sed -n "s/^export $name=\"\(.*\)\"\$/\1/p" "$HOME/.zshrc" | tail -n 1)"
      fi
      if [ -n "$val" ]; then export "$name=$val"; fi
    fi
  done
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

# Read one secret from the clipboard and clear the clipboard. On success sets SECRET;
# on failure sets SECRET_ERR to a plain-language message and returns 1.
read_clipboard_secret() {
  local label="$1" env_name="${2:-}" value trimmed
  SECRET=""
  SECRET_ERR=""
  value="$(pbpaste 2>/dev/null || true)"
  printf ' ' | pbcopy 2>/dev/null || true
  if [ -z "${value// }" ]; then
    SECRET_ERR="剪贴板是空的。请先在网页上点「复制」，再试一次。"; return 1
  fi
  case "$value" in
    *$'\n'*|*$'\r'*) SECRET_ERR="剪贴板里有多行文字，只复制 $label 那一行。"; return 1 ;;
    Bearer\ *|bearer\ *) SECRET_ERR="不要带 'Bearer ' 前缀，只复制 $label 本身。"; return 1 ;;
    \"*\"|\'*\') SECRET_ERR="不要带引号，只复制 $label 本身。"; return 1 ;;
  esac
  if [ -n "$env_name" ]; then
    case "$value" in "$env_name"*) SECRET_ERR="不要带 '$env_name=' 前缀，只复制 $label 本身。"; return 1 ;; esac
  fi
  trimmed="${value#"${value%%[![:space:]]*}"}"
  trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
  if [ "$trimmed" != "$value" ]; then
    SECRET_ERR="$label 前后有空格，请只复制 $label 本身。"; return 1
  fi
  if [ "${#value}" -lt 20 ]; then
    SECRET_ERR="只收到 ${#value} 个字符，这不是完整的 $label。请回网页重新点「复制」。"; return 1
  fi
  SECRET="$value"
}

is_iso_date() {
  "$PYTHON_BIN" -c 'import datetime, sys; datetime.date.fromisoformat(sys.argv[1])' "$1" 2>/dev/null
}

default_expiry() {
  "$PYTHON_BIN" -c 'from datetime import date, timedelta; print((date.today() + timedelta(days=90)).isoformat())'
}

save_mineru() {
  local token="$1" expiry="$2" block
  block="$(printf 'export MINERU_API_TOKEN="%s"\nexport MINERU_API_EXPIRES_ON="%s"' "$token" "$expiry")"
  upsert_block "$HOME/.zshrc" "MINERU" "$block"
  upsert_block "$HOME/.bash_profile" "MINERU" "$block"
  if command -v launchctl >/dev/null 2>&1; then
    launchctl setenv MINERU_API_TOKEN "$token" 2>/dev/null || true
    launchctl setenv MINERU_API_EXPIRES_ON "$expiry" 2>/dev/null || true
  fi
  export MINERU_API_TOKEN="$token"
  export MINERU_API_EXPIRES_ON="$expiry"
}

save_extend() {
  local key="$1"
  upsert_block "$HOME/.zshrc" "EXTEND" "export EXTEND_API_KEY=\"$key\""
  upsert_block "$HOME/.bash_profile" "EXTEND" "export EXTEND_API_KEY=\"$key\""
  if command -v launchctl >/dev/null 2>&1; then
    launchctl setenv EXTEND_API_KEY "$key" 2>/dev/null || true
  fi
  export EXTEND_API_KEY="$key"
}

save_reducto() {
  local key="$1"
  upsert_block "$HOME/.zshrc" "REDUCTO" "export REDUCTO_API_KEY=\"$key\""
  upsert_block "$HOME/.bash_profile" "REDUCTO" "export REDUCTO_API_KEY=\"$key\""
  if command -v launchctl >/dev/null 2>&1; then
    launchctl setenv REDUCTO_API_KEY "$key" 2>/dev/null || true
  fi
  export REDUCTO_API_KEY="$key"
}
