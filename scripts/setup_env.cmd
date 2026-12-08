@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_env.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if "%EXIT_CODE%"=="0" (
  echo 环境检查与设置已完成。如刚安装或更新了软件/Token，请完全退出并重启 Codex / Claude Code。
) else (
  echo 设置未能全部完成，请查看上方提示信息。
)
pause
exit /b %EXIT_CODE%
