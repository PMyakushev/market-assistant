@echo off
chcp 65001 >nul
title Market Assistant - установка Ollama и модели (под ключ)
cd /d "%~dp0"

rem ============================================================
rem  ОДИН скрипт для установки "мозгов" приложения:
rem  1) если Ollama не установлена - откроется страница загрузки,
rem     ставишь (Next-Install-Finish), возвращаешься сюда
rem  2) качает базовую модель (спросит какую: 32b / 14b / qwen3)
rem  3) регистрирует её в Ollama под именем qwen-coder-32k
rem     (это имя уже прописано в .env - ничего менять не надо)
rem  4) делает пробный запрос
rem  Скрипт можно запускать повторно - он ничего не ломает.
rem ============================================================

echo ============================================================
echo  Market Assistant - установка Ollama и модели (под ключ)
echo ============================================================
echo.

set "MODEL=qwen-coder-32k"

rem --- [1/5] Ollama установлена? ---
where ollama >nul 2>nul
if not errorlevel 1 goto ollama_ok
echo [1/5] Ollama НЕ установлена. Открываю страницу загрузки...
start "" https://ollama.com/download
echo.
echo   Скачай "Download for Windows" и запусти установщик (Next - Install - Finish).
echo   Потом вернись в ЭТО окно и нажми любую клавишу - я проверю ещё раз.
echo.
pause
where ollama >nul 2>nul
if errorlevel 1 (
    echo ОШИБКА: ollama всё ещё не найдена.
    echo Обычно помогает: закрыть это окно, ОТКРЫТЬ НОВОЕ и запустить скрипт заново
    echo (новые окна видят свежеустановленные программы).
    pause
    exit /b 1
)
:ollama_ok
echo [1/5] Ollama установлена.

rem --- [2/5] Служба Ollama запущена? ---
tasklist /FI "IMAGENAME eq ollama.exe" 2>nul | find /I "ollama.exe" >nul
if errorlevel 1 (
    echo [2/5] Запускаю службу Ollama...
    start "" /MIN cmd /c "ollama serve"
    timeout /t 5 /nobreak >nul
) else (
    echo [2/5] Служба Ollama уже работает.
)

rem --- [3/5] Модель уже зарегистрирована под именем %MODEL%? ---
ollama list 2>nul | find /I "%MODEL%" >nul
if not errorlevel 1 goto model_ok
echo [3/5] Модели %MODEL% ещё нет. Выбери базовую модель для скачивания:
echo.
echo   [1] qwen2.5-coder:32b - ~20 ГБ, умнее, на RTX 5060 Ti 16 ГБ частично
echo       уйдёт на CPU - ответы медленнее (вариант "как раньше")
echo   [2] qwen2.5-coder:14b - ~9 ГБ, целиком в видеокарте - быстро
echo   [3] qwen3-coder:30b   - ~18 ГБ, MoE-архитектура - быстрый компромисс
echo.
set /p CHOICE="Цифра + Enter (просто Enter = вариант 1): "
set "BASE=qwen2.5-coder:32b"
if "%CHOICE%"=="2" set "BASE=qwen2.5-coder:14b"
if "%CHOICE%"=="3" set "BASE=qwen3-coder:30b"
echo.
echo Скачиваю %BASE% - это долго (гигабайты), НЕ закрывай окно.
ollama pull %BASE%
if errorlevel 1 (
    echo ОШИБКА: не удалось скачать модель. Проверь интернет и запусти скрипт ещё раз.
    pause
    exit /b 1
)
rem регистрируем под именем qwen-coder-32k с контекстом 32k
> "%TEMP%\Modelfile_ma.txt" echo FROM %BASE%
>> "%TEMP%\Modelfile_ma.txt" echo PARAMETER num_ctx 32768
ollama create %MODEL% -f "%TEMP%\Modelfile_ma.txt"
del "%TEMP%\Modelfile_ma.txt" >nul 2>&1
:model_ok
echo [4/5] Модель зарегистрирована: %MODEL%

rem --- [5/5] Пробный запрос (первый раз модель грузится в память - до минуты) ---
echo [5/5] Пробный запрос к модели (первый может занять до минуты)...
ollama run %MODEL% "Ответь ровно одним словом: ГОТОВО"
if errorlevel 1 (
    echo ОШИБКА: модель не ответила. Запусти скрипт ещё раз.
    pause
    exit /b 1
)

echo.
echo ============================================================
echo  ГОТОВО! Мозги установлены.
echo    Модель:  %MODEL%  (это имя уже прописано в .env)
echo    Ollama:  http://localhost:11434
echo  Дальше: запусти ЗАПУСК.bat - кнопки КУПИТЬ/ДЕРЖАТЬ/ПРОДАТЬ
echo  в кабине заработают.
echo ============================================================
pause
