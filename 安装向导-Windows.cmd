@echo off
rem Double-click to open the graphical setup wizard (no typing in this window).
chcp 65001 >nul
start "" powershell.exe -NoLogo -NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0scripts\setup_wizard.ps1"
exit /b 0
