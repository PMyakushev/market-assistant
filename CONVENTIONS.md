# CONVENTIONS.md

## Архитектура (FastAPI + React/Vite/TS + SQLite + Ollama qwen-coder-32k)

Проект `market-assistant` использует следующую архитектурную структуру:

1. **Backend**: FastAPI, который предоставляет RESTful API для взаимодействия с клиентом.
2. **Frontend**: React/Vite/TS, который отображает интерфейс пользователя и взаимодействует с backend через API.
3. **База данных**: SQLite используется для хранения всех необходимых данных, включая котировки, сделки, прогнозы и другие данные.
4. **LLM (Large Language Model)**: Ollama qwen-coder-32k используется для генерации текстовых ответов и анализа данных.

## Справочник всех модулей app/

### Модуль `app/agent.py`
- **Файлы**: agent.py
- **Описание**: Автопилот, который сканирует счёт и рынок для предоставления советов.
- **Функции**:
  - set_runner: Устанавливает фоновый цикл агента.
  - set_auto_executor: Устанавливает автоматический исполнитель.
  - set_auto: Включает или отключает автоматическое выполнение.
  - _append_entry: Добавляет запись в журнал.
  - _run_once: Выполняет одну итерацию цикла агента.
  - _adaptive_interval: Регулирует интервал между запусками.
  - _effective_interval: Возвращает эффективный интервал.
  - _loop: Основной цикл работы агента.
  - start: Запускает агент.
  - stop: Останавливает агент.
  - run_now: Выполняет одну итерацию немедленно.
  - schedule: Устанавливает расписание для выполнения.
  - status: Возвращает статус работы агента.
  - history: Возвращает историю действий агента.
  - clear_history: Очищает историю действий агента.

### Модуль `app/analysis.py`
- **Файлы**: analysis.py
- **Описание**: Расширенный анализ для market-assistant, включая фильтр Калмана и технические показатели.
- **Функции**:
  - kalman_smooth: Фильтрация данных с помощью фильтра Калмана.
  - kalman_adaptive: Адаптивный фильтр Калмана.
  - bollinger: Расчет индикатора Боллинджера.
  - volatility_daily: Ежедневная волатильность.
  - drawdown: Максимальное просадочное соотношение.
  - momentum: Индикатор импульса.
  - volume_anomaly: Аномалии объема торговли.
  - rsi: Индикатор относительной силы (RSI).
  - atr: Средняя истинная диапазонность (ATR).
  - analysis_summary: Общий отчет по анализу.

### Модуль `app/backtest.py`
- **Файлы**: backtest.py
- **Описание**: Бэктестирование стратегий market-assistant.
- **Функции**:
  - run_backtest: Запуск бэктеста для заданной стратегии.

### Модуль `app/config.py`
- **Файлы**: config.py
- **Описание**: Конфигурация проекта, включая чтение переменных окружения.
- **Функции**:
  - _env_bool: Преобразует строку из .env файла в булево значение.
  - _env_float: Преобразует строку из .env файла в число с плавающей точкой.
  - Config: Класс для работы с конфигурацией.

### Модуль `app/database.py`
- **Файлы**: database.py
- **Описание**: Работа с базой данных SQLite, включая создание таблиц и хранение данных.
- **Функции**:
  - _tune_connection: Настройка соединения с базой данных.
  - create_connection: Создает соединение с базой данных.
  - create_table: Создает таблицу в базе данных.
  - create_candle, create_deal, init_db, create_news, store_candles, save_llm_answer, update_outcome, main, add_agent_trade, agent_trades_list, save_forecast, forecasts_list, forecasts_pending, update_forecast_verdicts, agent_trades_summary, save_swing_signal, swings_pending, update_swing_outcome, swings_list.

### Модуль `app/depth.py`
- **Файлы**: depth.py
- **Описание**: Глубокий анализ инструмента.
- **Функции**:
  - collect_history: Сбор истории данных по инструменту.
  - _month_key, monthly_seasonality, outliers, yearly_summary, forecast_cone, what_if, depth_analysis, conclusions, narrative_text, llm_narrative_prompt.

### Модуль `app/dividends.py`
- **Файлы**: dividends.py
- **Описание**: Дивидендные отсечки для market-assistant.
- **Функции**:
  - _moex_parse: Парсер данных с MOEX.
  - fetch_dividends_moex, get_dividends_tinkoff, upcoming_cutoff, dividends_info, gap_warning_text.

### Модуль `app/evaluator.py`
- **Файлы**: evaluator.py
- **Описание**: Авто-сверка «прогноз → факт» для журнала llm_answers.
- **Функции**:
  - _parse_decision, _signal_outcome, evaluate_pending, llm_winrate_summary.

### Модуль `app/forecast_journal.py`
- **Файлы**: forecast_journal.py
- **Описание**: Журнал прогнозов: прогноз → факт → точность → самокоррекция.
- **Функции**:
  - record_forecast, verify_pending, accuracy, calibration, calibration_for, _clamp, correction_note.

### Модуль `app/indicators.py`
- **Файлы**: indicators.py
- **Описание**: Расчет технических индикаторов.
- **Функции**:
  - calculate_indicators, get_candles_with_indicators.

### Модуль `app/llm_client.py`
- **Файлы**: llm_client.py
- **Описание**: Клиент Ollama для взаимодействия с моделью языка.
- **Функции**:
  - LLMError, build_messages, _post_chat, _chat_claude, chat, _chat_ollama, extract_json.

### Модуль `app/main.py`
- **Файлы**: main.py
- **Описание**: Основной файл FastAPI API.
- **Функции**:
  - _init_db: Инициализация базы данных.
  - _client: Создание клиента для взаимодействия с внешними сервисами.
  - _parse_feeds, _fetch_candles, _demo_portfolio_state, _limits, _watchlist, _store_candles, _store_news, _collect_pass, _collector_loop, health, get_settings, SettingsIn, _update_env, save_settings, test_ollama, llm_models, test_tinkoff, portfolio, portfolio_growth, forecast_record, forecast_history, forecast_verify, forecast_stats, search, recommend, _build_recommendation, _advice_for, _agent_cycle, _agent_auto_execute, AgentScheduleIn, agent_status, agent_run, agent_schedule.

### Модуль `app/market_regime.py`
- **Файлы**: market_regime.py
- **Описание**: Определение режима рынка.
- **Функции**:
  - trend_from_candles, composite_regime, fetch_imoex_candles, _closes_from_db, market_regime, long_penalty_points.

### Модуль `app/news.py`
- **Файлы**: news.py
- **Описание**: Обработка новостей и их влияния на рынок.
- **Функции**:
  - hot_words_for, hot_words_text, _get_feed, fetch_news, _parse_rss, _parse_date, _clean, match_ticker_detail, match_ticker, news_tone, digest_for_ticker, _iso, _kw_in, is_economic, econ_theme, news_affects, econ_digest, econ_summary_prompt, normalize_direction, match_direction, direction_digest, direction_summary_prompt.

### Модуль `app/prices.py`
- **Файлы**: prices.py
- **Описание**: Получение данных о ценах с MOEX.
- **Функции**:
  - fetch_moex_candles.

### Модуль `app/prompt_builder.py`
- **Файлы**: prompt_builder.py
- **Описание**: Сборка пользовательского промпта для LLM.
- **Функции**:
  - load_template, load_system_prompt, _fmt, build_user_prompt.

### Модуль `app/risk_manager.py`
- **Файлы**: risk_manager.py
- **Описание**: Риск-менеджер для market-assistant.
- **Функции**:
  - RiskLimits, TradingPhase, PortfolioState, _position_value, validate.

### Модуль `app/score.py`
- **Файлы**: score.py
- **Описание**: Скоринг-карточка инструмента.
- **Функции**:
  - instrument_score.

### Модуль `app/strategies.py`
- **Файлы**: strategies.py
- **Описание**: Реализация стратегий торговли market-assistant.
- **Функции**:
  - _as_arrays, Signal, _sig, strategy_sma_cross, strategy_rsi_extremes, strategy_bollinger_bounce, strategy_kalman_trend, strategy_volume_spike, strategy_swing_zscore, strategy_swing_pullback, strategy_swing_breakout, _vote, ensemble, swing_vote.

### Модуль `app/swing_journal.py`
- **Файлы**: swing_journal.py
- **Описание**: Журнал свинг-сигналов.
- **Функции**:
  - record_swing, verify_swings, swing_accuracy.

### Модуль `app/tinkoff_client.py`
- **Файлы**: tinkoff_client.py
- **Описание**: Клиент для взаимодействия с Tinkoff API.
- **Функции**:
  - TinkoffError, _quotation_to_float, _ts_now, _demo_figi, _demo_price, demo_candles, demo_portfolio, TinkoffClient, demo_candles_by_figi.

## Справочник компонентов frontend/src/

### Компонент `App.tsx`
- **Файлы**: App.tsx
- **Описание**: Основной компонент приложения.
- **Элементы**:
  - TABS: Массив табов для навигации по страницам.
  - THEMES: Массив тем оформления.
  - useState: Хуки состояния для управления текущим табом и темой.

### Компонент `api.ts`
- **Файлы**: api.ts
- **Описание**: Функции для взаимодействия с API backend.
- **Элементы**:
  - request: Общий метод для выполнения HTTP запросов.
  - api: Интерфейс для доступа к различным эндпоинтам.

### Компонент `forecast.ts`
- **Файлы**: forecast.ts
- **Описание**: Функции для работы с прогнозами.
- **Элементы**:
  - FPoint, ShortFc, Calib: Интерфейсы данных.
  - shortForecast: Метод для создания короткого прогноза.

### Компонент `main.tsx`
- **Файлы**: main.tsx
- **Описание**: Основной файл приложения React.

### Компонент `CandleChart.tsx`
- **Файлы**: CandleChart.tsx
- **Описание**: Компонент для отображения графика свечей.
- **Элементы**:
  - Candle: Интерфейс данных о свечах.
  - W, H, PAD_L, PAD_R, PAD_T, PAD_B, VOL_H: Константы размеров и отступов.

### Компонент `DepthCharts.tsx`
- **Файлы**: DepthCharts.tsx
- **Описание**: Компонент для глубокого анализа инструмента.
- **Элементы**:
  - DepthPoint, SeasonMonth, ForecastPoint, Forecast: Интерфейсы данных.

### Страница `Dashboard.tsx`
- **Файлы**: Dashboard.tsx
- **Описание**: Главная страница приложения с обзором портфеля и инструментов.
- **Элементы**:
  - CLASSES, TICKER_NAMES: Константы для классов стилей и названий тикеров.

### Страница `News.tsx`
- **Файлы**: News.tsx
- **Описание**: Страница с новостями.
- **Элементы**:
  - TickerDigest, ImpactWord, ImpactItem, AdviceItem, DirectionItem: Интерфейсы данных.

### Страница `Settings.tsx`
- **Файлы**: Settings.tsx
- **Описание**: Страница настроек приложения.
- **Элементы**:
  - CollectStatus, Stats: Интерфейсы данных для статусов сбора и статистики.

## Жесткие правила безопасности

1. **T-Invest API (SSL verify=False)**: Для работы с T-Invest API используется `verify=False`, что означает отключение проверки SSL-сертификата.
2. **Follbek на MOEX ISS**: Взаимодействие с MOEX ISS должно быть защищено и использовать HTTPS.
3. **Risk-management (учет комиссии, лимитов риска, запрет автосделок без подтверждения)**:
   - Учет комиссий при выполнении сделок.
   - Ограничение максимального риска на одну сделку и за весь день.
   - Запрет автоматического исполнения сделок без предварительного подтверждения пользователя.

Эти правила обеспечивают безопасность данных, корректное функционирование системы и контроль над рисками в торговых операциях.
## Дополнение 28.12 — GPT-советник, стили и журналы самокоррекции

### Модуль `app/gpt_advisor.py` — платный GPT-советник (голос ⅓)
- **Описание**: Selenium-диалог с getmerlin.in (профиль Chrome в data/gpt_chrome_profile,
  в git не попадает). Вопрос многогранный: тех-карта + новости + сезонность +
  прогнозный конус + прошлые вердикты GPT. Ответ строго в форме
  ВЕРДИКТ/УВЕРЕННОСТЬ/СТОП/ТЕЙК/ГОРИЗОНТ/… — парсится в advisor_qa.
- **Функции**: ask (ловушка стрима: ответ готов при стабильности + кнопка отправки),
  fetch_answer, build_question, parse_verdict, parse_levels, save_qa (эхо-фильтр),
  recent_opinions, events (постоянная лента data/gpt_events.jsonl), status/login/confirm_login/stop.

### Модуль `app/styles.py` — модели торговли
- **Описание**: 4 стиля с разными горизонтами (свинг 1–3 дня, моментум 1–2 нед,
  позиционная 1–3 мес, долгосрочная 6–12 мес): текущий сигнал + бэктест именно
  этих правил (стоп/тейк/время-стоп). `style_report(candles)`.

### Итоговое решение (владелец 28.12)
- **1:1:1**: (техника + рынок/новости + GPT) / 3. GPT против сделки → отмена.
- GPT-гейты: автопилот (каждая BUY/SELL), кабина, подборка
  (`POST /api/model-portfolio/gpt-check`), свободные вопросы.
- GPT недоступен → решения по математике, ничего не блокируется.

### Журналы самокоррекции
- `app/forecast_journal.py`: прогноз → факт → калибровка band_mult/drift_scale.
- `app/swing_journal.py`: свинг-сигналы WIN/LOSS/FLAT + винрейт по неделям.
- `agent_trades` (БД): пишется ТОЛЬКО после подтверждения ордера (не REJECTED).

### Правила гигиены (инциденты 28.12)
- Тесты изолированы от живой БД: патчить `m.config.DB_PATH` в tmp_path + init_db,
  а для автопилота — `_STATE_PATH`. Никогда не писать в market_assistant.db из тестов.
- PostOrder `quantity` = ЛОТЫ (не штуки); GetPortfolio quantity — штуки (клиент делит).
- advisor_qa: не сохранять ответ, совпадающий с вопросом (эхо Merlin).
