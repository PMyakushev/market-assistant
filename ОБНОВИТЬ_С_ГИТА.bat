@echo off
cd /d "%~dp0"
git stash
git pull --rebase origin main
taskkill /F /IM pythonw.exe 2>nul
start "" "%~dp0.venv\scripts\pythonw.exe" "%~dp0launch_silent.pyw"
