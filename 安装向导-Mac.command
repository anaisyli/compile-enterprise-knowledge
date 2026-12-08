#!/bin/bash
# Double-click in Finder to open the compile-enterprise-knowledge setup wizard.
# All questions appear as macOS dialogs; this Terminal window only shows install progress.
DIR="$(cd "$(dirname "$0")" && pwd)"
clear
echo "企业知识库 · 安装向导已打开：请在弹出的对话框里操作，这个终端窗口不用管（装软件时会在这里显示进度）。"
echo ""
bash "$DIR/scripts/setup_wizard_mac.sh"
echo ""
echo "可以关闭这个窗口了。"