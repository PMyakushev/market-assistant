@echo off
cd /d "%~dp0"
tasklist /fi "imagename eq ollama.exe" 2>nul | find /i "ollama.exe" >nul
if errorlevel 1 start "ollama" /min cmd /c "ollama serve"
start "Market Assistant Backend" cmd /k ".venv\scripts\python.exe run.py"
start "Market Assistant Frontend" /d "%~dp0frontend" cmd /k "npm run dev"
timeout /t 4 /nobreak >nul
start "" "http://localhost:5174"
