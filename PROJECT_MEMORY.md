# PROJECT_MEMORY.md — память проекта market-assistant

Заполняется ассистентом и человеком. Читай ПЕРЕД правками кода. Краткая
карта кода — PROJECT_MAP.md, правила клиента API — CONVENTIONS.md.

## Архитектура в двух словах

- Бэкенд: FastAPI (`app/main.py`, порт 8920). Фронт: React+Vite+TS
  (`frontend/`, порт 5174, прокси /api → 8920). ЛLM: Ollama qwen-coder-32k
  (SYSTEM-промпт бэкенд шлёт сам в каждом /api/chat — спец-модель не нужна).
  Плюс платный GPT-советник (getmerlin.in через Selenium, `app/gpt_advisor.py`)
  — третий голос в решениях (см. факт 14).
- Данные: SQLite `market_assistant.db` (candles, deals, news, agent_trades,
  forecast_journal, swing_journal, llm_answers, advisor_qa). Токен Тинькофа и
  креды Merlin — только в .env (в git НЕ попадает, .env в .gitignore).
- Пайплайн анализа: candles+news → prompt_builder → llm_client → risk_manager
  (жёсткий фильтр) → вердикт. Реальный ордер — только POST /api/agent/execute
  (1 лот + стоп) и автопилот (выключен по умолчанию).

## Ключевые факты и грабли (не наступи снова)

1. `record_forecast(..., base_date=...)` — base_date ПАРАМЕТР функции, не поле
   словаря fc. Внутри точки фильтруются `p["date"] > base_date`.
2. Цены < 10 ₽ (HYDR, CNYRUB) — 4 знака округления, иначе коридор схлопывается.
3. Свинг-журнал: sig_date = реальный today, вход = open следующего торгового
   дня, выход = open через 3 дня. В тестах свечи датируй БУДУЩИМИ днями.
4. InvestAPI v2: имена срезов InstrumentsService — Shares / Etfs / Currencies /
   Futures / Bonds (Единственное "Etf"/"Bond" даёт 404). Цены units+nano →
   делим на 1e9.
5. У тикера несколько листингов; торгуется только основной режим (для акций
   TQBR) — иначе ордер вернёт 30052.
6. Полный справочник торгуемых инструментов — `app/instruments.py`
   (get_universe: BASE + apiTradeAvailableFlag + rub, кэш 24 ч в
   data/universe_cache.json). Подборка /api/recommend?universe=all сканирует
   ~90 тикеров с квотами по классам; кэш скоринга 15 мин (_REC_CACHE).
7. Файлы БД (db/-shm/-wal) и *.log НЕ должны попадать в git — чужой
   db-wal поверх локальной БД портит её (инцидент 27.12: sqlite corrupted,
   чинили пересборкой таблиц). Проверяй .gitignore перед коммитом.
8. bat-файлы — UTF-8 + CRLF обязательно (chcp 65001). Правишь из WSL —
   проверяй `file *.bat`.
9. Тесты: `.venv\Scripts\python.exe -m pytest` (119 passed на 28.12). Запуск
   бэкенда: `.venv\Scripts\python.exe run.py` (порт из .env API_PORT=8920).
10. Правки промптов (prompts/SYSTEM_PROMPT.md) подхватываются БЕЗ пересоздания
    модели Ollama.
11. Тесты НЕ пишут в живую базу (инцидент 28.12: pytest оставил 31 фейковую
    сделку SBER в agent_trades — владелец видел «куплено», а на счёте пусто).
    Любой тест, дёргающий эндпоинты с записью, патчит `m.config.DB_PATH` в
    tmp_path + init_db. То же с agent_state.json (патчить _STATE_PATH).
12. InvestAPI v2: PostOrder `quantity` = ЛОТЫ (эталон orders.md). GetPortfolio
    отдаёт quantity в ШТУКАХ — клиент делит на lot. Не «чинить» обратно.
13. GPT-ловушка (gpt_advisor.ask): ответ ГОТОВ при stable_n≥2 + кнопка отправки
    вернулась — ЛЮБОЙ длины (короткие «связь есть» раньше висели весь таймаут).
    save_qa не сохраняет ответ, совпадающий с вопросом (эхо). Лента событий
    постоянная: data/gpt_events.jsonl (500 последних, в .gitignore).
14. GPT-покрытие решений (владелец 28.12: «если GPT жив — всё через него»):
    автопилот перед КАЖДОЙ сделкой BUY/SELL (против → отмена), кабина,
    подборка (/api/model-portfolio/gpt-check, топ-3), свободные вопросы.
    Итоговая уверенность — среднее трёх равных голосов 1:1:1 (техника +
    рынок/новости + GPT). GPT недоступен → работаем по математике, не блокируемся.
15. Самообучение поиска новостей (волна 21): GPT возвращает блок
    «КЛЮЧЕВЫЕ СЛОВА: …» → `add_gpt_keywords` пишет data/gpt_keywords.json
    (кэш по пути+mtime, СБРОС при записи — mtime может не измениться в ту же
    секунду). Слова участвуют в match_direction наравне со словарями.
16. Журнал действий агента: data/agent_activity.jsonl (300 событий),
    `_log_act` из любого места agent.py, чтение `GET /api/agent/activity`.
    Как и gpt_keywords.json — runtime-данные, в .gitignore.
17. Собранные новости ПИШУТСЯ в БД: таблица news (INSERT OR IGNORE,
    app/database.py:240) наполняет фоновый коллектор каждые 30 мин; RSS —
    только источник. Дайджесты (direction/econ) считаются на лету из БД+лент.

## Что НЕ делать

- Не коммитить .env, токены, *.db*, логи, .checks/.
- Не включать/выключать allow_real_orders самому — только владелец.
- Не ломать сигнатуры API фронтенда (Dashboard.tsx завязан на поля ответов).
