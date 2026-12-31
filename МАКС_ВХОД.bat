@echo off
chcp 65001 >nul
cd /d %~dp0
echo === MAX: первый вход от своего имени (SMS-код спросит здесь же) ===
if exist .venv\Scripts\python.exe (
  .venv\Scripts\python.exe -m pip show maxapi-python >nul 2>&1 || .venv\Scripts\python.exe -m pip install maxapi-python
  .venv\Scripts\python.exe scripts\max_user_login.py
) else (
  py -3 -m pip show maxapi-python >nul 2>&1 || py -3 -m pip install maxapi-python
  py -3 scripts\max_user_login.py
)
echo.
pause
