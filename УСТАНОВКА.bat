@echo off
cd /d "%~dp0"
echo [1/4] Creating .venv...
if not exist ".venv\scripts\python.exe" python -m venv .venv
echo [2/4] Installing Python packages...
.venv\scripts\python.exe -m pip install -r requirements.txt
echo [3/4] Installing Frontend packages...
pushd frontend
call npm install
popd
echo [4/4] Done!
pause
