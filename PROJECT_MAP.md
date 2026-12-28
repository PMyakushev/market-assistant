# PROJECT_MAP.md - Structure of market-assistant


## ./run.py (17 lines)
Doc: Точка входа market-assistant API: python run.py

## ./app/__init__.py (0 lines)

## ./app/agent.py (222 lines)
Doc: Автопилот: фоновый цикл, который сам сканирует счёт и рынок и пишет советы.
Defs: set_runner, set_auto_executor, set_auto, _append_entry, _run_once, _adaptive_interval, _effective_interval, _loop, start, stop, run_now, schedule, status, history, clear_history

## ./app/analysis.py (207 lines)
Doc: Расширенный анализ для market-assistant: фильтр Калмана + техпоказатели.
Defs: kalman_smooth, kalman_adaptive, bollinger, volatility_daily, drawdown, momentum, volume_anomaly, rsi, atr, analysis_summary

## ./app/backtest.py (139 lines)
Doc: Бэктест стратегий market-assistant (идея эмулятора из tinkoff-invest).
Defs: run_backtest

## ./app/config.py (123 lines)
Doc: Конфигурация market-assistant — чтение .env и значения по умолчанию.
Defs: _env_bool, _env_float, Config

## ./app/database.py (417 lines)
Defs: _tune_connection, create_connection, create_table, create_candle, create_deal, init_db, create_news, store_candles, save_llm_answer, update_outcome, main, add_agent_trade, agent_trades_list, save_forecast, forecasts_list, forecasts_pending, update_forecast_verdicts, agent_trades_summary, save_swing_signal, swings_pending, update_swing_outcome, swings_list

## ./app/depth.py (467 lines)
Doc: Глубокий анализ инструмента: 3 года истории, сезонность, выбросы, горизонт.
Defs: collect_history, _month_key, monthly_seasonality, outliers, yearly_summary, forecast_cone, what_if, depth_analysis, conclusions, narrative_text, llm_narrative_prompt

## ./app/dividends.py (174 lines)
Doc: Дивидендные отсечки для market-assistant.
Defs: _moex_parse, fetch_dividends_moex, get_dividends_tinkoff, upcoming_cutoff, dividends_info, gap_warning_text

## ./app/evaluator.py (156 lines)
Doc: Авто-сверка «прогноз → факт» для журнала llm_answers.
Defs: _parse_decision, _signal_outcome, evaluate_pending, llm_winrate_summary

## ./app/forecast_journal.py (227 lines)
Doc: Журнал прогнозов: прогноз → факт → точность → самокоррекция.
Defs: record_forecast, verify_pending, accuracy, calibration, calibration_for, _clamp, correction_note

## ./app/indicators.py (23 lines)
Defs: calculate_indicators, get_candles_with_indicators

## ./app/llm_client.py (208 lines)
Doc: Клиент Ollama: /api/chat с форматом JSON.
Defs: LLMError, build_messages, _post_chat, _chat_claude, chat, _chat_ollama, extract_json

## ./app/main.py (2155 lines)
Doc: market-assistant API — FastAPI-бэкенд.
Defs: _init_db, _client, _parse_feeds, _fetch_candles, _demo_portfolio_state, _limits, _watchlist, _store_candles, _store_news, _collect_pass, _collector_loop, health, get_settings, SettingsIn, _update_env, save_settings, test_ollama, llm_models, test_tinkoff, portfolio, portfolio_growth, forecast_record, forecast_history, forecast_verify, forecast_stats, search, recommend, _build_recommendation, _advice_for, _agent_cycle, _agent_auto_execute, AgentScheduleIn, agent_status, agent_run, agent_schedule

## ./app/market_regime.py (135 lines)
Doc: Режим рынка («поводырь») для market-assistant.
Defs: trend_from_candles, composite_regime, fetch_imoex_candles, _closes_from_db, market_regime, long_penalty_points

## ./app/news.py (659 lines)
Defs: hot_words_for, hot_words_text, _get_feed, fetch_news, _parse_rss, _parse_date, _clean, match_ticker_detail, match_ticker, news_tone, digest_for_ticker, _iso, _kw_in, is_economic, econ_theme, news_affects, econ_digest, econ_summary_prompt, normalize_direction, match_direction, direction_digest, direction_summary_prompt

## ./app/prices.py (49 lines)
Defs: fetch_moex_candles

## ./app/prompt_builder.py (73 lines)
Doc: Сборка user-промпта по шаблону из prompts/USER_PROMPT_TEMPLATE.md.
Defs: load_template, load_system_prompt, _fmt, build_user_prompt

## ./app/risk_manager.py (220 lines)
Doc: Риск-менеджер для market-assistant — жёсткий код-фильтр.
Defs: RiskLimits, TradingPhase, PortfolioState, _position_value, validate

## ./app/score.py (88 lines)
Doc: Скоринг-карточка инструмента (фишка дашборда из tinkoff-trading-bot).
Defs: instrument_score

## ./app/strategies.py (280 lines)
Doc: Слой стратегий market-assistant (паттерн из invest-bot-main).
Defs: _as_arrays, Signal, _sig, strategy_sma_cross, strategy_rsi_extremes, strategy_bollinger_bounce, strategy_kalman_trend, strategy_volume_spike, strategy_swing_zscore, strategy_swing_pullback, strategy_swing_breakout, _vote, ensemble, swing_vote

## ./app/swing_journal.py (114 lines)
Doc: Журнал свинг-сигналов: сигнал → факт → винрейт по неделям.
Defs: record_swing, verify_swings, swing_accuracy

## ./app/tinkoff_client.py (706 lines)
Defs: TinkoffError, _quotation_to_float, _ts_now, _demo_figi, _demo_price, demo_candles, demo_portfolio, TinkoffClient, demo_candles_by_figi

## ./frontend/vite.config.ts (16 lines)
TS: export default defineConfig({

## ./frontend/src/App.tsx (64 lines)
TS: const TABS: { id: Tab; label: string; title: string }[] = [ | const THEMES: { id: Theme; label: string; title: string }[] = [ | export default function App() { | const [tab, setTab] = useState<Tab>('dashboard'); | const [theme, setTheme] = useState<Theme>(() =>

## ./frontend/src/api.ts (147 lines)
TS: async function request<T>(path: string, options?: RequestInit): Promise<T> { | const resp = await fetch(path, { | const body = await resp.json(); | export const api = { | export interface Health {

## ./frontend/src/forecast.ts (63 lines)
TS: export interface FPoint { date?: string; center: number; upper: number; lower: number } | export interface ShortFc { | export interface Calib { band_mult: number; drift_scale: number } | export function shortForecast( | const closes = candles.map((c) => c.close); | const k = Math.min(fitDays, closes.length); | const yv = closes.slice(-k);

## ./frontend/src/main.tsx (10 lines)

## ./frontend/src/components/CandleChart.tsx (246 lines)
TS: export interface Candle { | const W = 960;          // логическая ширина (viewBox — растягивается по панели) | const H = 340;          // логическая высота | const PAD_L = 8;        // отступы | const PAD_R = 64;       // справа место под подписи цен | const PAD_T = 10; | const PAD_B = 26;       // снизу место под даты | const VOL_H = 54;       // высота зоны объёмов внизу

## ./frontend/src/components/DepthCharts.tsx (223 lines)
TS: export interface DepthPoint { date: string; close: number; dd: number } | export interface SeasonMonth { month: number; 'avg_%': number | null; years: number } | export interface ForecastPoint { date: string; center: number; upper: number; lower: number } | export interface Forecast { trend: string; points: ForecastPoint[] } | interface Props { | const W = 960; const H = 240; const PAD_R = 56; const PAD_T = 8; const PAD_B = 22; | function fmt(n: number): string { | function PriceChart({ series, rangeLow, rangeHigh, outliers, price, forecast }: Props) {

## ./frontend/src/pages/Dashboard.tsx (1647 lines)
TS: const CLASSES: Record<string, string[]> = { | const TICKER_NAMES: Record<string, string> = {

## ./frontend/src/pages/News.tsx (363 lines)
TS: interface TickerDigest { ticker: string; hours: number; tone: number; digest: string } | interface ImpactWord { word: string; tone: number; title: string; source: string; via?: string } | interface ImpactItem { | interface AdviceItem { | interface DirectionItem { | function affectsLabel(a?: { companies: string[]; sectors: string[]; macro: boolean }): string { | const parts: string[] = [];

## ./frontend/src/pages/Settings.tsx (360 lines)
TS: interface CollectStatus { | interface Stats { | export default function SettingsPage() { | const [settings, setSettings] = useState<Settings | null>(null); | const [collect, setCollect] = useState<CollectStatus | null>(null); | const [stats, setStats] = useState<Stats | null>(null); | const [token, setToken] = useState(''); | const [ollamaUrl, setOllamaUrl] = useState('');

## ./tests/test_indicators.py (18 lines)
Defs: test_calculate_indicators

## ./tests/test_news.py (139 lines)
Defs: test_parse_rss_titles_and_dates, test_parse_rss_atom, test_match_ticker, test_entity_company_first_person, test_entity_sector_mapping, test_entity_macro_mapping, test_entity_weighted_tone_in_digest, test_news_tone, _fresh, test_digest_filters_by_ticker_and_time, test_digest_empty, test_fetch_news_bad_feed_does_not_crash

## ./tests/test_prices.py (29 lines)
Defs: test_fetch_moex_candles

## ./tests/test_risk_manager.py (115 lines)
Doc: Тесты риск-менеджера: жёсткий фильтр между LLM и ордером.
Defs: _decision, test_ok_case, test_hold_always_ok, test_low_confidence, test_low_risk_reward, test_risk_per_trade_exceeded, test_daily_loss_blocks_buy, test_daily_loss_does_not_block_sell, test_issuer_limit, test_market_closed, test_missing_stop_loss, test_wrong_stop_side, test_not_enough_cash

## ./tests/test_super.py (1228 lines)
Doc: Тесты супер-проекта: Калман/анализ, стратегии/ансамбль, бэктест, скоринг, клиент v2.
Defs: _trend_candles, test_kalman_smooth_removes_noise, test_kalman_adaptive_detects_trend, test_analysis_summary_safe_on_short_data, test_bollinger_drawdown_momentum_volume, test_strategies_registry_complete, test_rsi_extremes_oversold_buys, test_ensemble_vote_shape, test_ensemble_up_trend_tends_buy, test_backtest_metrics_and_errors, test_backtest_strategies_all_run, test_instrument_score_cards, test_quotation_to_float, test_intervals_mapping, test_client_demo_mode_and_order_guard, test_real_account_order_guard, test_demo_figi_deterministic, test_math_sanity, test_rsi_flat_series_is_neutral, test_kalman_adaptive_on_tiny_series, test_backtest_pnl_net_of_fee, Signal_dummy, test_stop_order_type_stop_loss_not_take_profit, test_portfolio_currencies_dict_and_list, _rm_ok_decision, _rm_portfolio, test_risk_manager_quantity_lots_required, test_risk_manager_take_profit_side, test_risk_manager_sell_without_position_blocked, test_prompt_builder_braces_in_template, test_database_init_db_none_conn_raises, test_econ_filter_and_themes, test_econ_digest_rule_based, test_depth_analysis_synthetic, test_depth_forecast_and_what_if
---

## Дополнение 28.12 (волны 5–18) — новые модули поверх карты выше

## ./app/gpt_advisor.py (742 lines)
Doc: Платный GPT-советник (getmerlin.in через Selenium/Chrome, профиль data/gpt_chrome_profile).
Многогранный вопрос (build_question), ловушка стрима ответа (ask), парсинг вердикта/стопа/тейка,
журнал advisor_qa (save_qa + эхо-фильтр), ПОСТОЯННАЯ лента событий data/gpt_events.jsonl.
Defs: ask, fetch_answer, build_question, parse_verdict, parse_levels, save_qa, recent_opinions,
events, status, login, confirm_login, stop, available

## ./app/styles.py (231 lines)
Doc: 4 модели торговли (свинг/моментум/позиционная/долгосрочная) — сигнал + бэктест правил.
Defs: style_report, STYLES

## ./app/agent.py (255 lines)
Doc: Автопилот: фоновый цикл, тумблеры в data/agent_state.json (переживают рестарт),
авто-исполнение советов с предохранителями (EV-гейт, чёрный список, cooldown).
Defs: см. блок выше + _STATE_PATH, schedule, set_auto

## ./frontend/src/pages/GptAdvisor.tsx (~250 lines)
Doc: Вкладка «🧠 GPT» (/gpt): статус, живая лента событий (poll 3s), журнал QA (limit=200&full=1),
кнопки Подключить/Я вошёл/Закрыть окно/Проверка связи.

## ./frontend/src/pages/AutoTrader.tsx (~230 lines)
Doc: Вкладка «🤖 Автотрейдер» (/autotreader): пульс, отсчёт до прогона, тумблеры,
журнал прогонов со скип-причинами, журнал сделок. API: /api/agent/history → {items},
/api/agent/trades → {items, summary}.

## ./tests/test_gpt_advisor.py (~300 lines)
Doc: Тесты GPT-советника: build_question, парсинг, бленд 1:1:1, _market_situation_score,
styles_report, стилевая панель (mock Selenium — браузер в тестах не открывается).

Ключевые эндпоинты поверх ранее описанных: /api/advisor/{status,login,confirm,stop,ask,
history,events,fetch-answer}, /api/styles, /api/swing, /api/swing/accuracy,
/api/forecast/{record,history,verify,stats}, /api/model-portfolio{,/gpt-check},
/api/instruments/all, /api/agent/{run,execute,schedule,history,trades}, /api/depth/{ticker}.


## Дополнение 28.12 (волны 19–21)

- `frontend/src/MarketClock.tsx` — часы биржи в шапке: время МСК (Intl, timeZone
  Europe/Moscow), статус сессии (основная 10:00–18:40, вечерняя 19:05–23:50,
  аукцион 09:50, перерыв), выпадающий календарь месяца с расписанием по дням.
  Праздники не учтены (пометка в UI).
- `app/agent.py` — журнал действий: `_log_act/_load_act/activity`,
  `data/agent_activity.jsonl` (300 событий: прогон, резюме счёта, предохранители,
  ожидание, тумблеры). Эндпоинт `GET /api/agent/activity`; панель «📜 Журнал
  действий» в AutoTrader.tsx (опрос 5 с).
- `app/news.py` — самообучение поиска: `load_gpt_keywords` (кэш путь+mtime),
  `add_gpt_keywords` (data/gpt_keywords.json, без дублей), `extract_gpt_keywords`
  (блок «КЛЮЧЕВЫЕ СЛОВА» из ответа GPT), `news_gpt_prompt` (форма промпта).
  Слова GPT участвуют в `match_direction` наравне со словарями.
- Эндпоинты: `POST /api/news/gpt-analyze` (промпт→GPT→advisor_qa→новые слова),
  `GET /api/news/gpt-keywords`, `GET /api/agent/activity`.
- `tests/test_news_gpt.py` — журнал агента и GPT-слова (пути в tmp_path).
