@echo off
title Hirist (hirist.tech) SSO Login Launcher
cd /d "%~dp0"
echo ===================================================
echo Launching Hirist.tech SSO Login in Microsoft Edge...
echo ===================================================
".\.venv\Scripts\python.exe" -m src.automation.sso_manager --platform hirist
