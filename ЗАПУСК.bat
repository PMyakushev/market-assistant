@echo off
cd /d "%~dp0"
rem Самообновление при старте (30.12): тянем свежий код с GitHub до запуска.
rem Журналы data/ прячем в stash, чтобы «local changes» не срывали pull.
rem Если git в PATH нет — просто стартуем как раньше (без обновления).
where git >nul 2>nul
if errorlevel 1 goto start
git stash push -m "startup-journals" -- data >nul 2>nul
git pull --no-rebase -X ours >nul 2>nul
git stash pop >nul 2>nul
:start
start "" "%~dp0.venv\scripts\pythonw.exe" "%~dp0launch_silent.pyw"
