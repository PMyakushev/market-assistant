# MEGA PROJECT: Market Assistant — паспорт проекта и промпты для LLM

> Этот файл — «паспорт» мега-проекта. Дай его любой LLM (Claude, GPT, локальный qwen) —
> и она поймёт ВСЁ: что за система, как устроена, что можно менять, что нельзя.
> Ниже — паспорт + параметры под конкретное железо + деплой с нуля за 10 минут +
> готовые промпты для типовых задач.

---

## ЧАСТЬ 0. ЖЕЛЕЗО ПОЛЬЗОВАТЕЛЯ И ВЫБОР МОДЕЛИ

**Домашний ПК (отчёт NVIDIA, 26.12.2026):**

| Параметр | Значение | Следствие |
|---|---|---|
| CPU | AMD Ryzen 9 9950X3D — 16 ядер | Ollama + бэкенд + фронт легко живут вместе |
| GPU | **NVIDIA GeForce RTX 5060 Ti, 16 ГБ GDDR7**, 4608 ядер CUDA, ~448 ГБ/с | модели ускоряются CUDA — основной путь |
| ОЗУ | 48 ГБ | большие модели тоже ок (CPU-офлод без свопа) |
| Диск | SSD 1.9 ТБ + 223 ГБ | места достаточно |
| ОС | Windows 10 Корпоративная | запуск через bat |

**Модель пользователя: `qwen-coder-32k` — УЖЕ УСТАНОВЛЕНА в Ollama.** Приложение
настроено под неё по умолчанию:

- `.env`: `LLM_MODEL=qwen-coder-32k`, `LLM_NUM_CTX=32768` (контекст 32k —
  влезает и промпт с новостями, и 3-летняя история; в Ollama передаётся как
  `num_ctx`, см. `app/llm_client.py`).
- `prompts/Modelfile_qwen32k` — системный промпт запечён, `num_ctx 32768`;
  СОЗДАТЬ_МОДЕЛЬ.bat выбирает Modelfile по LLM_MODEL (32k / 7b / 32b).
- Запасные варианты для других машин: `qwen2.5-coder:7b` (слабый ноутбук,
  16 ГБ ОЗУ) — `Modelfile_qwen7b`; `qwen-coder:32b` — только 64+ ГБ ОЗУ.
- На RTX 5060 Ti 16 ГБ VRAM полноценно влезают модели до ~14b Q4 (7b/8b —
  с запасом); если `qwen-coder-32k` уходит частично на CPU — это нормально
  для 48 ГБ ОЗУ, но медленнее. Следить за этим: `ollama ps`.

---

## ЧАСТЬ 1. ПАСПОРТ ПРОЕКТА (для контекста LLM)

### Что это

Market Assistant — **локальный биржевой советник**: качает данные Мосбиржи через
T-Invest API (T-Банк), считает тех-анализ, генерирует ревью локальной LLM (Ollama,
по умолчанию qwen-coder-32k на RTX 5060 Ti — см. ЧАСТЬ 0) и прогоняет решение
через жёсткий риск-фильтр. **Система только советует — решение всегда за человеком.
Реальные заявки заблокированы в коде.**

Стек: **FastAPI (:8920) + React/Vite/TS (:5174) + SQLite + Ollama**. Всё локально,
в облако ничего не уходит. ОС пользователя: Windows (запуск через bat) + WSL (разработка).

### Архитектура (поток данных)

```
T-Invest InvestAPI v2 (invest-public-api.tbank.ru, REST-гейтвей gRPC)
        │  токен Bearer из .env (вводится через UI «Настройки»)
        ▼
app/tinkoff_client.py ──(нет токена→DEMO-синтетика; ошибка→MOEX ISS fallback app/prices.py)
        ▼
SQLite market_assistant.db (candles, deals, news, llm_answers)  ←─ фоновый коллектор (каждые 30 мин)
        ▼
app/analysis.py (Калман, Боллинджер, волатильность, просадка, моментум)
app/strategies.py (5 стратегий → ensemble: взвешенный голос BUY/SELL/HOLD)
app/score.py (скоринг 0..100)          app/backtest.py (бэктест vs buy&hold)
        ▼
app/prompt_builder.py (собирает контекст) → app/llm_client.py (Ollama /api/chat, format=json)
        ▼
app/risk_manager.py (жёсткий фильтр: уверенность, стоп, R/R, лимиты)
        ▼
app/gpt_advisor.py (платный GPT через getmerlin.in/Selenium — ТРЕТИЙ ГОЛОС; если
        GPT жив, через него прогоняется всё: сделки автопилота, кабина, подборка)
        ▼
UI (React): дашборд-кабина + вкладки Автотрейдер / GPT / Новости / Настройки
```

ИТОГ РЕШЕНИЯ = среднее ТРЁХ равных голосов (1:1:1, владелец 28.12):
① математический анализ (тех-карта) ② рынок/новости (`_market_situation_score`)
③ платный GPT (видит оба пункта; против сделки → сделка отменяется).
Журнал advisor_qa — «учебник»: прошлые вердикты GPT подмешиваются в следующие
вопросы, локальная модель учится на его обоснованиях.

### Ключевые файлы

| Файл | Ответственность |
|---|---|
| `app/main.py` | ВСЕ роуты `/api/*` + фоновый коллектор. Сюда добавлять эндпоинты |
| `app/config.py` | .env-настройки. Секреты ТОЛЬКО в .env (в git не попадает) |
| `app/tinkoff_client.py` | InvestAPI v2 (POST `/tinkoff.public.invest.api.contract.v1.<Service>/<Method>`), FIGI, Quotation units+nano, `_order_guard` — прод-заявки ЗАПРЕЩЕНЫ. Нет токена → DEMO |
| `app/analysis.py` | `kalman_adaptive`, `bollinger`, `volatility_daily`, `drawdown`, `momentum`, `atr` (стоп 1.5–2 ATR → в промпт), `analysis_summary` |
| `app/strategies.py` | sma_cross, rsi_extremes, bollinger_bounce, kalman_trend, volume_spike + `ensemble()` (активный сигнал без аргументов → HOLD) |
| `app/backtest.py` | `run_backtest`: сигнал на close → исполнение по open след. свечи с проскальзыванием (0.05%), fee 0,3%, годизованная доходность, alpha vs buy&hold и vs безрисковая ставка (LQDT) |
| `app/score.py` | `instrument_score` 0..100 (тренд 35%, RSI 20%, моментум 20%, Боллинджер 15%, просадка 10%) |
| `app/risk_manager.py` | `validate()` — последнее слово перед показом совета |
| `app/database.py` | SQLite: candles, deals, news, llm_answers (журнал ВСЕХ ответов LLM) |
| `app/news.py` | RSS + тональность; **направления**: econ (макро), секторы, любой тикер — `direction_digest()`; сухие выжимки БЕЗ LLM; самообучение поиска: ключевые слова GPT → data/gpt_keywords.json участвуют в `match_direction` |
| `app/depth.py` | Глубокий анализ: ~3 года свечей кусками (`collect_history`), сезонность по месяцам, выбросы \|z\|>3, коридор 3 лет, итоги по годам; нарратив кодом или LLM |
| `app/llm_client.py` | Ollama /api/chat, format=json, `extract_json` (устойчивый разбор) |
| `app/gpt_advisor.py` | Платный GPT-советник (getmerlin.in, Selenium + профиль Chrome). ask/fetch_answer/build_question/parse_levels, журнал advisor_qa (эхо-фильтр), постоянная лента data/gpt_events.jsonl. Голос ⅓ в итоговом решении 1:1:1 |
| `app/styles.py` | 4 модели торговли (свинг/моментум/позиционная/долгосрочная) + бэктест правил каждой |
| `app/agent.py` | Автопилот: фоновый цикл, тумблеры в data/agent_state.json, предохранители (EV-гейт ≥ ~1.1%, чёрный список 7 дней, cooldown, NO_AUTOBUY, GPT-гейт), журнал действий data/agent_activity.jsonl (`GET /api/agent/activity`) |
| `app/forecast_journal.py` / `app/swing_journal.py` | Самокоррекция: прогноз→факт→калибровка (band_mult/drift_scale); свинг WIN/LOSS/FLAT + винрейт по неделям |
| `app/market_regime.py` | IMOEX-поводырь (SNDX/MOEX ISS): штраф лонгов на падающем рынке |
| `prompts/` | SYSTEM_PROMPT.md ({min_confidence} подставляется), USER_PROMPT_TEMPLATE.md, Modelfile_qwen32k (осн., RTX 5060 Ti) / Modelfile_qwen7b (слабые машины) / Modelfile_qwen32b (64+ ГБ ОЗУ) |
| `frontend/src/pages/` | Dashboard (кабина + ручник + стили + подборка + журнал прогнозов), News, Settings, GptAdvisor (/gpt), AutoTrader (/autotreader) |
| `tests/` | pytest, 124 passed (запуск из корня: `pytest`; тесты изолированы от живой БД) |
| `ЗАПУСК.bat` | единая точка: сам ставит при отсутствии, потом бэк+фронт+браузер |
| `АГЕНТ_АВТОЗАПУСК.bat` | Ollama + прогрев + бэкенд + UI + браузер |

### API-эндпоинты

`GET /api/health` · `GET /api/candles/{ticker}?days=` · `GET /api/news` ·
`GET /api/news/{ticker}?hours=` · `GET /api/news/econ` (макро-выжимка) ·
`GET /api/news/directions` · `GET /api/news/direction/{name}` (любое направление) ·
`POST /api/news/direction/{name}/summary` (LLM-обзор) ·
`GET /api/depth/{ticker}?days=&narrative=` (история 3 года: сезонность, выбросы) ·
`GET /api/depth/{ticker}/llm` (LLM-нарратив истории) ·
`POST /api/analyze {ticker}` (полный цикл → LLM) ·
`GET /api/deals` · `GET /api/llm/answers?limit&bad_only` (+`/export` CSV) ·
`GET /api/strategies/{ticker}` (ансамбль голосов) · `GET /api/score/{ticker}` (0..100) ·
`GET /api/watchlist-score` (весь ватчлист) · `POST /api/backtest {ticker, days, strategy}` ·
`GET/POST /api/settings` · `POST /api/settings/test-ollama` · `POST /api/settings/test-tinkoff` ·
`GET /api/collect/status` · `POST /api/collect/run` · `GET /api/stats` ·
`POST /api/news/gpt-analyze` · `GET /api/news/gpt-keywords` · `GET /api/agent/activity`

### Справочники по API (лежат рядом)

- `../Т_Invest_API_выжимка/Выжимка_T_Invest_API_2026-12-25.md` — карта API, лимиты, токены
- `../Т_Invest_API_выжимка/investAPI_main_эталон/_repo/src/docs/contracts/*.proto` — точный gRPC-контракт (имена JSON-полей = snake_case proto)
- `../Т_Invest_API_выжимка/Разбор_10_проектов_ZIP_2026-12-25.md` — что заимствовано из открытых проектов
- Bulk-история: `GET https://invest-public-api.tinkoff.ru/history-data?figi=&year=` (30/мин, архивы с 2017)

### ЖЁСТКИЕ ПРАВИЛА (нарушать нельзя)

1. **Реальные заявки на проде запрещены** — `_order_guard` в клиенте. Проект советник.
2. Токены только в `.env` (через UI «Настройки»); **никогда** не печатать токен в логах/ответах.
3. Старый REST v1 `api-invest.tinkoff.ru/openapi` МЁРТВ — не использовать.
4. «Купить/продать» без 3+ аргументов из данных → риск-фильтр бракует; правило продублировано в `strategies.py`.
5. Не ломать DEMO-режим: без токена всё должно работать на синтетике.
6. После изменений — `pytest` (цель: все зелёные) + `npm run build` в frontend/.
7. TLS: нужны сертификаты НУЦ Минцифры (на Windows приходят сами; в WSL — `--cacert` с gu-st.ru).

---

## ЧАСТЬ 2. ГОТОВЫЕ ПРОМПТЫ (копируй в любую LLM)

### Промпт А — «Пойми проект»
```
Прочитай файл mega_project_and_llm_training_prompt.md в корне проекта market-assistant.
Кратко ответь: 1) как устроен поток данных от API до UI; 2) почему заявки на проде
невозможны; 3) что делает ensemble() в app/strategies.py. Не выдумывай: если чего-то
нет в паспорте — прочитай указанный файл в проекте.
```

### Промпт Б — «Ежедневный разбор ватчлиста»
```
Ты — финансовый аналитик. Вот скоринг-карточки ватчлиста (эндпоинт
/api/watchlist-score) и голоса стратегий (/api/strategies/{ticker}):
<вставь JSON>
Правила: советуй только с 3+ аргументами из данных; отдельно перечисли риски
(волатильность, просадка); в конце — что должно произойти, чтобы пересмотреть вывод.
Формат: таблица тикер → состояние → идея → риски.
```

### Промпт В — «Новая фича»
```
В проекте market-assistant (паспорт: mega_project_and_llm_training_prompt.md)
добавь <фича>. Требования: эндпоинт в app/main.py по образцу /api/score/{ticker};
чистая логика в отдельном модуле app/<модуль>.py без IO; тест в tests/ по образцу
test_super.py; обнови карту файлов в ИНСТРУКЦИЯ_ДЛЯ_МОДЕЛИ.md. Не трогай
risk_manager.py, tinkoff_client._order_guard и формат таблиц БД.
```

### Промпт Г — «Обучение/настройка локальной модели»
```
У нас есть SYSTEM_PROMPT (prompts/SYSTEM_PROMPT.md) с правилами трейдера и
журнал ответов модели (таблица llm_answers; CSV: GET /api/llm/answers/export).
Дай: 1) список типовых ошибок модели по журналу; 2) патч SYSTEM_PROMPT
(добавь few-shot пример с правильным поведением); 3) как пересоздать модель:
СОЗДАТЬ_МОДЕЛЬ.bat → ollama create market-assistant -f prompts/Modelfile_qwen32k.
Учти железо из ЧАСТИ 0 (RTX 5060 Ti 16 ГБ + 48 ГБ ОЗУ): базовая модель
qwen-coder-32k; если пойдёт медленно (ollama ps показывает CPU) —
предложи замену до 14b в Q4, влезающую в VRAM целиком.
```

### Промпт Д — «Разбор бэктеста»
```
Вот результат POST /api/backtest {ticker, strategy}: <вставь JSON>.
Объясни человеку без финансового образования: total_return vs buy_hold, alpha,
max_drawdown, win_rate. Честно скажи, достаточно ли сделок (мало = выводы
недостоверны) и какая комиссия съедает доходность.
```

---

## ЧАСТЬ 3. БЫСТРЫЙ ДЕПЛОЙ С НУЛЯ (порядок действий, ~15 минут + скачивание)

Выполнять строго по порядку — каждый шаг даёт проверяемый результат.

### Шаг 1. Один раз: установка (автоматически)
```
Двойной клик: УСТАНОВКА.bat
```
Создаёт `.env` (с `LLM_MODEL=qwen-coder-32k` и `LLM_NUM_CTX=32768`), `.venv` +
pip-зависимости, `npm install` для фронта, ставит ярлык в автозагрузку Windows.

### Шаг 2. Ollama + модель
```
1. Ollama уже установлена и модель qwen-coder-32k уже скачана — шаг пропускаем.
2. Проверка:  ollama list   → в списке должна быть qwen-coder-32k
```
Если переезжаете на другую машину: `ollama pull qwen-coder-32k` (или любая
другая — тогда поменяй LLM_MODEL в .env, см. ЧАСТЬ 0).

### Шаг 3. Специализированная модель с запечёнными правилами
```
Двойной клик: СОЗДАТЬ_МОДЕЛЬ.bat
```
Создаёт `market-assistant` (SYSTEM_PROMPT + temperature 0.1 + num_ctx 32768 внутри,
база qwen-coder-32k). Если запущено ДО скачивания базы — само сделает `ollama pull`.

### Шаг 4. Включить её в приложении
В корне проекта файл `.env` (Блокнотом), строка:
```
LLM_MODEL=market-assistant
```
(или через UI: вкладка «Настройки» → поле «Модель»). Сохранить; бэкенд перечитает
.env при следующем старте.

### Шаг 5. Токен T-Invest (read-only достаточно)
```
1. Браузер: tinkoff.ru/invest/settings/ → раздел «Токен для OpenAPI»
2. Выпустить токен (галочки только чтения: портфель, котировки)
3. UI: http://localhost:5174 → вкладка «Настройки» → вставить токен → Сохранить
```
Токен сам запишется в .env. Без токена всё работает в DEMO-режиме на синтетике.

### Шаг 6. Проверка, что всё связано (5 минут)
```
1. Двойной клик ЗАПУСК.bat (или ярлык «Market Assistant» на рабочем столе)
2. Дашборд: свечи SBER отрисованы → источник «tinkoff» (не demo) в шапке;
   карточки «Скоринг ватчлиста» заполнены (клик по карточке меняет тикер)
3. Вкладка «Новости»: смени направление (нефтегаз → банки) — список новостей,
   тон и механика влияния перестроятся; «Сухой обзор от LLM» — короткий обзор
4. Дашборд, кнопка «История за 3 года»: сезонность по месяцам + резюме
5. Кнопка «Проанализировать» → 30–90 сек (RTX) → решение + «риск-фильтр»
6. Настройки → «Проверить Ollama» = OK; «Проверить Tinkoff» = OK
```
Если шаг 5 отвечает «Ollama недоступна» — Ollama не запущена
(`ollama serve` или перезагрузи ПК — ставится в автозапуск сама).

### Если что-то пошло не так
| Симптом | Причина и лечение |
|---|---|
| analyze крутится 3+ минуты | модель не влезает в VRAM и уходит в CPU-офлод — проверь `ollama ps`; возьми модель поменьше (см. ЧАСТЬ 0) |
| «Ollama недоступна» | не запущена: `ollama serve`; на Windows — перезапуск ПК |
| Ответ кривой JSON | используй модель `market-assistant` (формат запечён), не голую базу |
| Свечи «demo» с токеном | токен не применился: Настройки → пересохрани; 40003 = токен истёк |
| Ошибка TLS/сертификатов | на Windows приходит само; WSL — `--cacert` с gu-st.ru |

---
