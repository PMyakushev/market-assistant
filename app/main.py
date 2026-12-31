<<<<<<< Updated upstream
"""market-assistant API — FastAPI-бэкенд.

Запуск: python run.py  (порт по умолчанию 8920, см. config.API_PORT)

Роуты:
  GET  /api/health                — статус (demo-режим, токен, Ollama)
  GET  /api/settings              — настройки (токен не отдаётся)
  POST /api/settings              — сохранить настройки в .env (токен T-Invest и др.)
  POST /api/settings/test-ollama  — проверить связь с Ollama
  POST /api/settings/test-tinkoff — проверить токен T-Invest
  GET  /api/candles/{ticker}      — свечи + индикаторы (SMA/EMA/RSI)
  GET  /api/news                  — свежие RSS-новости
  GET  /api/news/{ticker}         — дайджест по тикеру + тональность
  POST /api/analyze               — полный цикл: данные -> LLM -> риск-фильтр
  GET  /api/deals                 — журнал решений
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

import app.accuracy as accuracy_mod  # noqa: E402  — ежедневный пересчёт точности
from .analysis import analysis_summary
from .depth import (collect_history, depth_analysis, forecast_cone,   # noqa: F401
                    llm_narrative_prompt, monthly_seasonality, narrative_text)
from .backtest import run_backtest
from .config import config
from .database import (add_agent_trade, add_journal_review, agent_trades_list,
                       agent_trades_summary, create_connection, create_deal,
                       create_news, forecasts_list, init_db,
                       last_journal_review, load_market_candles,
                       market_candles_stats, news_gpt_map, news_list_unmarked,
                       news_of_day, save_llm_answer, save_news_gpt,
                       store_candles, upsert_market_candles)
from .forecast_journal import (accuracy as forecast_accuracy,
                               calibration as forecast_calibration,
                               calibration_for, correction_note,
                               record_forecast, verify_pending)
from .swing_journal import (record_swing, swing_accuracy,
                            verify_swings)
from .indicators import calculate_indicators
from .instruments import get_universe, liquidity_order
from . import max_notify  # уведомления о сделках в MAX (max.ru), волна v30.21
from . import max_user  # MAX «от своего имени» (PyMax): сделки + журнал, v30.23
from .llm_client import (AGENT_SIGNAL_SCHEMA, FORECAST_SCHEMA,
                         LLMError, SIGNAL_JSON_SCHEMA, SUMMARY_SCHEMA, chat,
                         extract_json)
from . import lessons as lessons_mod  # блокнот самосовершенствования модели
from .news import (add_gpt_keywords, digest_for_ticker, direction_digest,
                   direction_summary_prompt, extract_gpt_keywords,
                   DIRECTION_KEYWORDS, econ_digest, econ_summary_prompt, fetch_news,
                   hot_words_for, hot_words_text, impact_of, load_gpt_keywords,
                   match_direction, match_ticker_detail, news_gpt_prompt, news_tone,
                   normalize_direction, prune_noise as news_prune_noise,
                   TICKER_KEYWORDS, WEIGHT_COMPANY)
from .prompt_builder import build_user_prompt, load_system_prompt
from .risk_manager import PortfolioState, RiskLimits, TradingPhase, validate
from . import gpt_advisor
from .score import instrument_score
from .market_regime import market_regime as _market_regime
from .evaluator import evaluate_pending, llm_winrate_summary
from .strategies import SWING_STRATEGIES, ensemble, swing_vote
from . import styles  # noqa: E402  — модели торговли (свинг/моментум/тренд)
from .tax import (ndfl_on_gain, ndfl_pct_on_gain, ndfl_rate,   # noqa: F401
                  net_after_tax, tax_summary)
from .tinkoff_client import TinkoffError, TinkoffClient, demo_portfolio

log = logging.getLogger("market-assistant.api")

app = FastAPI(title="Market Assistant API", version="1.0.0")

_MSK = timezone(timedelta(hours=3))


@app.on_event("startup")
def _init_db() -> None:
    """Создаёт таблицы (candles, deals, news) и запускает фоновый сборщик."""
    conn = create_connection(str(config.DB_PATH))
    init_db(conn)
    conn.close()
    log.info("БД готова: %s", config.DB_PATH)
    threading.Thread(target=_collector_loop, daemon=True,
                     name="collector").start()
    log.info("Сборщик запущен: интервал %s мин, список %s",
             config.COLLECT_INTERVAL_MIN, config.WATCHLIST)
    agent.start()  # автопилот: поток спит, пока не включат в UI
    log.info("Автопилот готов (включается в UI)")
    # ДИАГНОСТИКА «ДВУХ БЭКЕНДОВ» (30.12): два старта в журнале подряд без
    # остановки = живёт старый процесс, API бьётся о не ту версию. Журнал
    # едет в гит — разбираем вместе.
    agent._log_act("start", f"▶ Бэкенд запущен: {APP_VERSION} "
                            f"(PID {os.getpid()}, порт 8920)")
    # ТОЧНОСТЬ МОДЕЛИ — пересчёт КАЖДЫЙ ДЕНЬ (v30.11, владелец: «точность
    # модели и журнал прогонов пересчитывай каждый день... или лучше от
    # сделок»): сразу при старте + ежедневно в 09:40 МСК, снапшот один на дату
    try:
        accuracy_mod.recalc(str(config.DB_PATH))
        accuracy_mod.start(lambda: str(config.DB_PATH))
        log.info("Ежедневный пересчёт точности запущен (09:40 МСК)")
    except Exception as exc:  # noqa: BLE001
        log.warning("daily accuracy: %s", exc)
    # АВТО-ПРОГОН НОВОСТЕЙ ЧЕРЕЗ GPT каждые 4 часа (v30.22, владелец 31.12:
    # «все новости, которые копишь, прогоняй через GPT каждые 4 часа помимо
    # ручника»). Интервал — NEWS_GPT_CLASSIFY_HOURS в .env; 0 = выключить.
    if config.NEWS_GPT_CLASSIFY_HOURS > 0:
        threading.Thread(target=_news_gpt_classify_loop, daemon=True,
                         name="news-gpt-classify").start()
        log.info("Авто-прогон новостей через GPT запущен: каждые %s ч",
                 config.NEWS_GPT_CLASSIFY_HOURS)
    # ЖУРНАЛ В MAX «ОТ СВОЕГО ИМЕНИ» раз в MAX_JOURNAL_HOURS ч (v30.23,
    # владелец 31.12: «в своем чате себе писать события сделок и журнал
    # отправлять раз в 3 часа»). Поток сам проверяет включённость и сессию.
    if config.MAX_JOURNAL_HOURS > 0 and max_user.Client is not None:
        threading.Thread(target=max_user.journal_loop, daemon=True,
                         name="max-user-journal").start()
        log.info("Журнал MAX «от своего имени» запущен: каждые %s ч",
                 config.MAX_JOURNAL_HOURS)


# ============================== helpers ==============================

def _client() -> TinkoffClient:
    """Свежий клиент с текущим токеном из config (настройки применились сразу)."""
    return TinkoffClient(token=config.T_INVEST_TOKEN, sandbox=config.SANDBOX)


def _parse_feeds() -> list[tuple[str, str]] | None:
    """RSS-ленты из .env (Формат 'Источник|url,Источник|url') или дефолтные."""
    if not config.RSS_FEEDS:
        return None
    feeds = []
    for part in config.RSS_FEEDS.split(","):
        if "|" in part:
            src, url = part.split("|", 1)
            feeds.append((src.strip(), url.strip()))
    return feeds or None


_CANDLE_TTL_S = 600.0   # дневные свечи живут 10 минут: агент при автоторговле
                        # сканирует весь universe каждые 5 минут и выедал лимиты
                        # T-Invest API — из-за этого висели панели («кружок крутится»)
_CANDLE_CACHE: dict[tuple[str, int], tuple[float, tuple[list[dict], str]]] = {}


def candle_cache_clear() -> None:
    """Сброс кэша свечей (для тестов и после смены токена)."""
    _CANDLE_CACHE.clear()


def _history_ok_for_session(last_d: str, now: datetime | None = None) -> bool:
    """Копилку используем вместо сети, когда рынок закрыт и данные свежие.

    Во время торговой сессии дневная свеча «живёт» (меняется до закрытия) —
    решения принимаем только по данным из API. А вечером/ночью/в выходные
    последняя свеча уже не изменится, и БД — полная замена перекачке истории
    (v30.9, владелец: «всю историю за 3 года по каждому тикеру — и
    анализировать её при прогоне»).
    """
    try:
        now = now or datetime.now(timezone.utc) + timedelta(hours=3)   # МСК
        wd, hm = now.weekday(), now.hour * 100 + now.minute
        if wd < 5 and 950 <= hm < 1905:   # сессия МосБиржи ~10:00–18:50
            return False
        age_days = (now.date() - date.fromisoformat(last_d)).days
        return age_days <= 3
    except (ValueError, TypeError):
        return False


def _db_candles_if_fresh(tk: str, days: int) -> list[dict] | None:
    """История за окно из копилки market_candles, если она свежая и рынок
    закрыт. Иначе None — идём в сеть по обычному пути."""
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is None:
            return None
        try:
            rows = load_market_candles(conn, tk, days)
        finally:
            conn.close()
        if not rows:
            return None
        return rows if _history_ok_for_session(str(rows[-1]["ts"])[:10]) else None
    except Exception as exc:  # noqa: BLE001 — копилка не блокирует торговлю
        log.debug("копилка чтение %s: %s", tk, exc)
        return None


def _fetch_candles(ticker: str, days: int) -> tuple[list[dict], str]:
    """Свечи по тикеру: T-Invest (или DEMO), при ошибке — MOEX ISS.

    Кэш 10 минут (дневные свечи за это время не устаревают): защищает лимиты
    T-Invest API, когда агент сканирует рынок, а пользователь открыл панели.
    Возвращает (list[{ts, open, high, low, close, volume}], источник).
    """
    tk = ticker.upper().strip()
    hit = _CANDLE_CACHE.get((tk, days))
    now = _time.time()
    if hit and now - hit[0] < _CANDLE_TTL_S:
        return hit[1]
    # КОПИЛКА ПЕРВЕЕ СЕТИ (v30.9, владелец: «всю историю за 3 года по каждому
    # тикеру — и анализировать её при прогоне»): пока рынок закрыт, свежая
    # история из market_candles полная замена перекачке из API — экономим
    # лимиты и время прогона. Во время сессии — только живые данные из API.
    db_rows = _db_candles_if_fresh(tk, days)
    if db_rows:
        result = (db_rows, "DB")
        _CANDLE_CACHE[(tk, days)] = (now, result)
        return result
    c = _client()
    try:
        inst = c.get_instrument_by_ticker(ticker)
        figi = inst["figi"]
        to = datetime.now(timezone.utc)
        candles = c.get_candles(figi, to - timedelta(days=days), to, interval="day")
        source = "DEMO" if c.demo else "T-INVEST"
        if candles:
            _store_candles(tk, candles, source)
            result = (candles, source)
            _CANDLE_CACHE[(tk, days)] = (now, result)
            return result
    except TinkoffError as exc:
        log.warning("T-Invest candles %s: %s — пробуем MOEX", ticker, exc)

    # fallback: MOEX ISS (без токена) — пишет в SQLite и возвращает DataFrame
    from .prices import fetch_moex_candles
    try:
        df = fetch_moex_candles(ticker=ticker, interval=24, days=days)
    except Exception as exc:  # noqa: BLE001 — внешний источник может лежать
        raise HTTPException(502, f"Не удалось получить свечи ни от T-Invest, ни с MOEX: {exc}")
    out = []
    for _, row in df.iterrows():
        out.append({"ts": str(row["begin"]), "open": float(row["open"]),
                    "high": float(row["high"]), "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("value", row.get("volume", 0)) or 0)})
    if out:
        _store_candles(tk, out, "MOEX")
        _CANDLE_CACHE[(tk, days)] = (now, (out, "MOEX"))
    return out, "MOEX"


def _demo_portfolio_state() -> PortfolioState:
    """Портфель: реальный из T-Invest либо demo_portfolio().

    Подмена реального портфеля фиктивным — это ПРОБЛЕМА (протухший токен,
    сеть): логируем громко, чтобы пользователь видел, что риск-проверки
    считались от демо-денег, а не своих.
    """
    try:
        pf = _client().get_portfolio()
        return PortfolioState(
            total_rub=float(pf.get("total_rub", 0) or 0),
            available_cash_rub=float(pf.get("available_cash_rub", 0) or 0),
            daily_pnl_rub=0.0,
            positions=pf.get("positions", []),
        )
    except Exception as exc:  # noqa: BLE001 — DEMO-фолбэк
        if not config.demo_mode():
            log.warning("ПОРТФЕЛЬ: T-Invest недоступен (%s) — риск-проверки пойдут "
                        "от ДЕМО-портфеля! Проверьте токен в «Настройках».", exc)
        pf = demo_portfolio()
        return PortfolioState(
            total_rub=float(pf.get("total_rub", 0) or 0),
            available_cash_rub=float(pf.get("available_cash_rub", 0) or 0),
            daily_pnl_rub=0.0,
            positions=pf.get("positions", []),
        )


def _limits() -> RiskLimits:
    """Риск-лимиты из config (.env)."""
    return RiskLimits(
        min_confidence=config.MIN_CONFIDENCE,
        min_risk_reward=config.MIN_RISK_REWARD,
        max_risk_per_trade_rub=config.MAX_RISK_PER_TRADE_RUB,
        max_issuer_percent=config.MAX_ISSUER_PERCENT,
        daily_max_loss_percent=config.DAILY_MAX_LOSS_PERCENT,
        max_sector_percent=config.MAX_SECTOR_EXPOSURE_PCT,
    )


# ============================== накопление данных ==============================

_collector_state = {"last_run": None, "runs": 0, "last_stats": {},
                    "errors": [], "collecting": False}


def _watchlist() -> list[str]:
    return [t.strip().upper() for t in config.WATCHLIST.split(",") if t.strip()]


def _store_candles(ticker: str, candles: list[dict], source: str) -> int:
    """Свечи в БД: таблица candles (как раньше, история ватчлиста) + копилка
    market_candles. 30.12 (вопрос владельца «почему в SQLite только 4
    позиции»): в копилку оседает всё, что агент посмотрел при сканах рынка —
    история для анализа и обучения LLM растёт сама. DEMO-свечи (синтетика)
    в копилку не пишем; ошибка копилки не роняет сбор.
    """
    rows = [dict(c, source=source) for c in candles]
    if rows and source != "DEMO":
        try:
            conn = create_connection(str(config.DB_PATH))
            if conn is not None:
                try:
                    upsert_market_candles(conn, ticker.upper(), rows, source)
                finally:
                    conn.close()
        except Exception as exc:  # noqa: BLE001 — копилка дело вторичное
            log.debug("копилка свечей %s: %s", ticker, exc)
    conn = create_connection(str(config.DB_PATH))
    try:
        return store_candles(conn, ticker.upper(), rows)
    finally:
        conn.close()


def _store_news(items: list[dict]) -> int:
    """Сохраняет новости (дубликаты по ссылке игнорируются). Возвращает новых."""
    conn = create_connection(str(config.DB_PATH))
    new = 0
    try:
        for it in items:
            new += 1 if create_news(conn, it) == 1 else 0
    finally:
        conn.close()
    return new


def _collect_pass() -> dict:
    """Один проход сбора: история свечей по ватчлисту + ПОЗИЦИЯМ СЧЁТА
    (v30.9, владелец: «пусть фоновый сборщик всегда подкачивает свечи-историю
    по всем позициям») + новости. Пишет в SQLite (таблица candles + копилка
    market_candles)."""
    if _collector_state["collecting"]:
        return {"skipped": "предыдущий проход ещё идёт"}  # защита от параллельных проходов
    _collector_state["collecting"] = True
    stats = {"tickers": 0, "candles": 0, "news_new": 0, "errors": 0}
    tickers = _watchlist()
    try:   # позиции счёта анализируем с той же глубиной, что и ватчлист
        tickers += [str(p.get("ticker")).upper()
                    for p in (_client().get_portfolio().get("positions", []))
                    if p.get("ticker")]
    except Exception as exc:  # noqa: BLE001 — счёт не обязателен для сбора
        log.warning("collect portfolio tickers: %s", exc)
    for t in dict.fromkeys(tickers):   # без дублей, порядок сохранён
        try:
            # ИСТОРИЯ, а не хвост 60 дней (v30.9): кусками до 3 лет; повторный
            # проход почти бесплатный — upsert по (тикер, дата), а при закрытом
            # рынке история читается из копилки, сеть не дёргается
            raw, source = collect_history(_fetch_candles, t, days=1095)
            _store_candles(t, raw, source)
            stats["tickers"] += 1
            stats["candles"] += len(raw)
        except Exception as exc:  # noqa: BLE001 — один тикер не должен ронять проход
            # фолбэк на короткое окно: пусть хоть хвост долетит
            try:
                raw, source = _fetch_candles(t, days=60)
                _store_candles(t, raw, source)
                stats["tickers"] += 1
                stats["candles"] += len(raw)
            except Exception:  # noqa: BLE001
                stats["errors"] += 1
                _collector_state["errors"].append(f"{t}: {exc}")
                _collector_state["errors"] = _collector_state["errors"][-10:]
                log.warning("collect %s: %s", t, exc)
    try:
        items = fetch_news(feeds=_parse_feeds())
        stats["news_new"] = _store_news(items)
    except Exception as exc:  # noqa: BLE001
        stats["errors"] += 1
        _collector_state["errors"].append(f"news: {exc}")
        _collector_state["errors"] = _collector_state["errors"][-10:]
        log.warning("collect news: %s", exc)
    # авто-сверка «прогноз → факт»: свежие свечи позволяют разметить старые сигналы
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is not None:
            try:
                stats["llm_evaluated"] = evaluate_pending(conn)
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 — сверка не должна ронять сбор
        log.warning("evaluate pending: %s", exc)
    # сверка журнала прогнозов: пришедшие свечи превращаются в вердикты
    # (попал/не попал в коридор, угадали ли направление) → самокоррекция
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is not None:
            try:
                stats["forecast_verified"] = verify_pending(
                    conn, lambda tk, days: _fetch_candles(tk, days)[0])
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("forecast verify: %s", exc)
    # сверка журнала свинг-сигналов: вход на следующем открытии, выход через 3 дня
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is not None:
            try:
                stats["swing_verified"] = verify_swings(
                    conn, lambda tk, days: _fetch_candles(tk, days)[0])
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("swing verify: %s", exc)
    _collector_state["collecting"] = False
    return stats


def _collector_loop() -> None:
    """Фоновый поток: каждый COLLECT_INTERVAL_MIN минут — проход сбора."""
    interval = max(5, config.COLLECT_INTERVAL_MIN) * 60
    last_prune = 0.0
    while True:
        try:
            stats = _collect_pass()
            # ЧИСТКА ШУМА (владелец 30.12: «всё что не касается — можно чистить
            # через 2 дня»): раз в час выкидываем новости без макро/биржи/
            # триггеров старше 2 суток — пул остаётся только про рынок
            if _time.time() - last_prune > 3600:
                last_prune = _time.time()
                conn = create_connection(str(config.DB_PATH))
                try:
                    stats["pruned"] = news_prune_noise(conn)
                finally:
                    conn.close()
            _collector_state["last_run"] = datetime.now(timezone.utc).isoformat()
            _collector_state["runs"] += 1
            _collector_state["last_stats"] = stats
            log.info("collect #%s: %s", _collector_state["runs"], stats)
        except Exception as exc:  # noqa: BLE001 — поток не должен умирать
            _collector_state["collecting"] = False
            log.warning("collector loop: %s", exc)
        # спим короткими отрезками, чтобы поток мог завершиться вместе с процессом
        for _ in range(interval // 5):
            if threading.main_thread().is_alive() is False:
                return
            _time.sleep(5)


# ============================== status / settings ==============================

# ВЕРСИЯ БЭКЕНДА (30.12): владелец обновил код с гита, а процесс остался старый
# (python-файлы меняются на диске, но в памяти живёт старый код). По health
# видно сразу, перезапущен ли бэкенд после git pull. Версия = волна правок.
APP_VERSION = "v30.30.0 (31.12: семь починок по разбору владельца — 1) GPT снова спрашивают в автопрогоне: тихое переподключение окна после рестарта + вылечен «element not interactable» (Enter событием) + стрим-ловушка больше не забирает первые 1–2 строки длинного ответа (было «разметил 1 из 100 новостей»); 2) скан всего рынка: квоты акций 60→260, фьючерсы/облигации не съедают слоты; 3) «Направление» подхватывает GPT-разметку по ТИКЕРУ, а не только по заголовку; 4) в вопрос классификации дописано «список тикеров — ПРИМЕР, используй весь MOEX»; 5) MAX-вход и тест-отправка с таймаутами — вместо вечного «подключаюсь…» и «0 реакции» честные ошибки через 3 мин/90 с; 6) ложное «код не подошёл» при ожидании SMS убрано; 7) атрибутика прогона)"


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "service": "market-assistant", "version": APP_VERSION,
            "time_msk": datetime.now(_MSK).isoformat(), **config.as_dict()}


@app.get("/api/settings")
def get_settings() -> dict:
    return config.as_dict()


class SettingsIn(BaseModel):
    t_invest_token: str | None = None
    sandbox: bool | None = None
    allow_real_orders: bool | None = None
    ollama_url: str | None = None
    llm_model: str | None = None
    llm_engine: str | None = None
    llm_cpu_percent: float | None = None
    llm_keep_alive_min: float | None = None
    anthropic_api_key: str | None = None
    max_risk_per_trade_rub: float | None = None
    max_issuer_percent: float | None = None
    daily_max_loss_percent: float | None = None
    min_confidence: int | None = None
    min_risk_reward: float | None = None
    # 27.12: креды платного GPT-советника (getmerlin.in) — пишутся только в .env
    merlin_login: str | None = None
    merlin_password: str | None = None
    # 31.12: MAX (max.ru) — уведомления о сделках; токен бота пишется только в .env
    max_bot_token: str | None = None
    max_chat_id: str | None = None
    max_user_id: str | None = None
    max_notify_enabled: bool | None = None
    max_user_phone: str | None = None
    max_2fa_password: str | None = None
    max_self_enabled: bool | None = None
    max_journal_hours: float | None = None
    t_invest_account_id: str | None = None


_ENV_KEYS = {
    "t_invest_token": "T_INVEST_TOKEN",
    "sandbox": "T_INVEST_SANDBOX",
    "allow_real_orders": "ALLOW_REAL_ORDERS",
    "ollama_url": "OLLAMA_URL",
    "llm_model": "LLM_MODEL",
    "llm_engine": "LLM_ENGINE",
    "llm_cpu_percent": "LLM_CPU_PERCENT",
    "llm_keep_alive_min": "LLM_KEEP_ALIVE_MIN",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "merlin_login": "MERLIN_LOGIN",
    "merlin_password": "MERLIN_PASSWORD",
    "max_risk_per_trade_rub": "MAX_RISK_PER_TRADE_RUB",
    "max_issuer_percent": "MAX_ISSUER_PERCENT",
    "daily_max_loss_percent": "DAILY_MAX_LOSS_PERCENT",
    "min_confidence": "MIN_CONFIDENCE",
    "min_risk_reward": "MIN_RISK_REWARD",
    "max_bot_token": "MAX_BOT_TOKEN",
    "max_chat_id": "MAX_CHAT_ID",
    "max_user_id": "MAX_USER_ID",
    "max_notify_enabled": "MAX_NOTIFY_ENABLED",
    "max_user_phone": "MAX_USER_PHONE",
    "max_2fa_password": "MAX_2FA_PASSWORD",
    "max_self_enabled": "MAX_SELF_ENABLED",
    "max_journal_hours": "MAX_JOURNAL_HOURS",
    "t_invest_account_id": "T_INVEST_ACCOUNT_ID",
}


def _update_env(values: dict[str, str]) -> None:
    """Обновляет/добавляет ключи в .env, сохраняя остальные строки."""
    env_path = config.PROJECT_ROOT / ".env"
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    for key, value in values.items():
        tag = f"{key}="
        for i, ln in enumerate(lines):
            if ln.strip().startswith(tag):
                lines[i] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@app.post("/api/settings")
def save_settings(body: SettingsIn) -> dict:
    """Сохраняет настройки в .env (токен T-Invest вводится в веб-интерфейсе)."""
    updates: dict[str, str] = {}
    for field, env_key in _ENV_KEYS.items():
        value = getattr(body, field)
        if value is None:
            continue
        if field == "t_invest_token" and not value.strip():
            continue  # пустой токен не записываем
        if field in ("merlin_login", "merlin_password", "max_bot_token",
                     "max_2fa_password") \
                and not value.strip():
            # пустые креды Merlin / MAX не затираем (write-only поля)
            continue
        updates[env_key] = str(value).strip()
        # сразу применяем к живому конфигу — перезапуск не нужен.
        # ВАЖНО: пишем в атрибуты КЛАССА Config (as_dict и guard'ы читают их
        # через cls.*) — setattr на экземпляре создавал тень, и GET /api/settings
        # возвращал старое значение («галочка сама выключается»).
        cfg = type(config)
        if field in ("sandbox", "allow_real_orders", "max_notify_enabled",
                     "max_self_enabled"):
            setattr(cfg, env_key.upper(), bool(value))
        elif field == "llm_engine":
            engine = value.strip().lower()
            setattr(cfg, "LLM_ENGINE", engine)
            updates[env_key] = engine
        elif field in ("max_risk_per_trade_rub", "max_issuer_percent",
                       "daily_max_loss_percent", "min_risk_reward",
                       "max_journal_hours", "llm_cpu_percent",
                       "llm_keep_alive_min"):
            setattr(cfg, env_key.upper(), float(value))
        elif field == "min_confidence":
            setattr(cfg, "MIN_CONFIDENCE", int(value))
        elif field == "t_invest_token":
            setattr(cfg, "T_INVEST_TOKEN", value.strip())
        else:
            setattr(cfg, env_key, value.strip())
    if updates:
        _update_env(updates)
    return config.as_dict()


@app.post("/api/settings/test-ollama")
def test_ollama() -> dict:
    """Проверка связи с Ollama: GET /api/tags."""
    try:
        with httpx.Client(timeout=10) as http:
            resp = http.get(config.OLLAMA_URL + "/api/tags")
        models = [m.get("name") for m in resp.json().get("models", [])]
        return {"ok": resp.status_code == 200, "models": models[:20]}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"Ollama недоступна: {exc}"}


@app.get("/api/settings/llm-models")
def llm_models() -> dict:
    """Список установленных моделей локальной Ollama (для выбора в интерфейсе)."""
    try:
        with httpx.Client(timeout=10) as http:
            resp = http.get(config.OLLAMA_URL + "/api/tags")
        if resp.status_code != 200:
            return {"ok": False, "models": [],
                    "error": f"Ollama вернула {resp.status_code}"}
        models = [m.get("name") for m in resp.json().get("models", []) if m.get("name")]
        return {"ok": True, "models": models}
    except httpx.HTTPError as exc:
        return {"ok": False, "models": [], "error": f"Ollama недоступна: {exc}"}


@app.post("/api/settings/test-tinkoff")
def test_tinkoff() -> dict:
    """Проверка токена T-Invest: поиск SBER."""
    try:
        inst = _client().get_instrument_by_ticker("SBER")
        return {"ok": True, "demo": bool(inst.get("demo")),
                "instrument": f'{inst.get("ticker")} — {inst.get("name")}'}
    except TinkoffError as exc:
        return {"ok": False, "error": str(exc)}


# ============================== MAX: уведомления о сделках ==============================

class MaxChatsIn(BaseModel):
    wait_s: int = 25


@app.post("/api/settings/test-max")
def test_max() -> dict:
    """Проверка токена бота MAX: GET /me → имя бота."""
    if not config.MAX_BOT_TOKEN:
        return {"ok": False, "error": "Токен бота MAX не задан"}
    try:
        info = max_notify.me()
        return {"ok": True, "bot": info.get("name") or info.get("username") or "?"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@app.post("/api/settings/max-chats")
def max_chats(body: MaxChatsIn | None = None) -> dict:
    """Ловим диалог «владелец ↔ бот»: владелец жмёт кнопку и в течение
    ~25 с пишет боту любое сообщение; chat_id берём из GET /updates."""
    if not config.MAX_BOT_TOKEN:
        return {"ok": False, "error": "Токен бота MAX не задан", "chats": []}
    try:
        chats = max_notify.find_chats((body or MaxChatsIn()).wait_s)
        return {"ok": True, "chats": chats}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "chats": []}


@app.post("/api/settings/max-send-test")
def max_send_test() -> dict:
    """Тестовое сообщение в MAX: если пришло — цепочка работает целиком."""
    if not config.MAX_BOT_TOKEN:
        return {"ok": False, "error": "Токен бота MAX не задан"}
    try:
        max_notify.send(
            "✅ market-assistant подключён к MAX. Буду присылать сюда "
            "сообщение о каждой фактической сделке (покупка/продажа, "
            "сумма, PnL).")
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# --- MAX «от своего имени» (PyMax, волна v30.23) ---

@app.get("/api/settings/max-user-status")
def max_user_status() -> dict:
    """Состояние канала «от своего имени»: библиотека/телефон/сессия/чат."""
    return max_user.status()


@app.post("/api/settings/test-max-user")
def test_max_user() -> dict:
    """Тестовое сообщение СЕБЕ от своего имени (PyMax)."""
    try:
        max_user.send("✅ market-assistant подключён к вашему MAX от вашего "
                      "имени. Сюда придут события сделок и журнал раз в "
                      f"{config.MAX_JOURNAL_HOURS} ч.")
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


class MaxUserLoginIn(BaseModel):
    phone: str | None = None
    code: str | None = None
    password: str | None = None


@app.get("/api/settings/max-user-login")
def max_user_login_status() -> dict:
    """Статус входа в MAX через приложение: idle/connecting/sms/2fa/ok/error."""
    return max_user.login_status()


@app.post("/api/settings/max-user-login/start")
def max_user_login_start(body: MaxUserLoginIn | None = None) -> dict:
    """Вход «от своего имени» без МАКС_ВХОД.bat: телефон → SMS → код здесь же."""
    return max_user.login_start((body or MaxUserLoginIn()).phone or "")


@app.post("/api/settings/max-user-login/code")
def max_user_login_code(body: MaxUserLoginIn | None = None) -> dict:
    """Код из SMS, введённый в Настройках, передаётся ждущему connect()."""
    return max_user.login_submit_code((body or MaxUserLoginIn()).code or "")


@app.post("/api/settings/max-user-login/password")
def max_user_login_password(body: MaxUserLoginIn | None = None) -> dict:
    """Пароль 2FA, введённый в Настройках, передаётся ждущему connect()."""
    return max_user.login_submit_password((body or MaxUserLoginIn()).password or "")


# --- Явный счёт T-Invest (волна v30.23, урок 31.12) ---

@app.get("/api/settings/tinkoff-accounts")
def tinkoff_accounts() -> dict:
    """Список счетов токена: владелец видит, какой счёт сейчас «первый»,
    и может закрепить нужный (касса считалась не с того счёта)."""
    if not config.T_INVEST_TOKEN:
        return {"ok": False, "error": "Токен T-Invest не задан", "accounts": []}
    try:
        accounts = _client().get_accounts()
        return {"ok": True, "accounts": accounts,
                "pinned": config.T_INVEST_ACCOUNT_ID}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "accounts": []}


def _portfolio_with_retry() -> dict:
    """Портфель с одним ретраем. Слабое место (волна 21): разовые сетевые
    сбои T-Invest давали 502 у /api/portfolio и unrealized_pnl=None в итогах
    сделок при живом счёте — мгновенный повтор проходит."""
    try:
        return _client().get_portfolio()
    except TinkoffError:
        _time.sleep(1.0)
        return _client().get_portfolio()


@app.get("/api/portfolio")
def portfolio() -> dict:
    """Счёт T-Invest: позиции + свободные деньги (DEMO — синтетика)."""
    try:
        return _portfolio_with_retry()
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/portfolio/growth")
def portfolio_growth() -> dict:
    """Ориентировочная выручка от роста: прогноз на 3 дня по каждой позиции.

    По каждой бумаге берём 60-дневные свечи, строим прогнозный конус
    (depth.forecast_cone, тот же алгоритм, что на графиках) и считаем,
    сколько рублей добавит счёту, если цена дойдёт до центра прогноза.
    Оценка по инерции рынка, НЕ гарантия.
    """
    try:
        pf = _client().get_portfolio()
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    out: dict[str, dict] = {}
    total_expected = 0.0
    cal_map: dict[str, dict] = {}
    conn = create_connection(str(config.DB_PATH))
    if conn is not None:
        try:
            _cal = forecast_calibration(conn)
            cal_map = _cal.get("tickers") or {}
        except Exception:  # noqa: BLE001
            cal_map = {}
        finally:
            conn.close()
    for pos in pf.get("positions", []):
        tk = pos.get("ticker")
        value = pos.get("value_rub") or 0.0
        if not tk or value <= 0:
            continue
        try:
            candles, _ = _fetch_candles(tk, days=60)
            cal = cal_map.get(tk) or {"band_mult": 1.0, "drift_scale": 1.0}
            fc = forecast_cone(candles, horizon=3, fit_days=60,
                               band_mult=cal.get("band_mult", 1.0),
                               drift_scale=cal.get("drift_scale", 1.0))
            if not fc:
                continue
            price = float(candles[-1]["close"])
            center3 = fc["points"][-1]["center"]
            chg = (center3 / price - 1.0) if price else 0.0
            profit = value * chg
            total_expected += profit
            out[tk] = {"change_3d_%": round(chg * 100.0, 2),
                       "expected_profit_rub": round(profit, 2),
                       "center_3d": center3}
            conn = create_connection(str(config.DB_PATH))
            if conn is not None:
                try:
                    fc["base_price"] = price
                    record_forecast(conn, tk, fc, source="growth",
                                    horizon=3, fit_days=60,
                                    base_date=str(candles[-1]["ts"])[:10])
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001 — нет свечей по бумаге, не роняем панель
            continue
    return {"positions": out, "expected_profit_total": round(total_expected, 2)}


@app.post("/api/forecast/record")
def forecast_record(body: dict) -> dict:
    """Записать прогноз в журнал (фронтенд присылает свечи-призраки с графика)."""
    tk = str(body.get("ticker") or "").upper().strip()
    points = body.get("points") or []
    if not tk or not points:
        raise HTTPException(400, "нужны ticker и points")
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        fid = record_forecast(conn, tk, {
            "points": points,
            "base_price": body.get("base_price") or points[0].get("center"),
            "trend": body.get("trend") or "flat",
            "fit_days": body.get("fit_days") or 60,
        }, source=str(body.get("source") or "dashboard"),
            horizon=int(body.get("horizon_days") or max(1, len(points))),
            fit_days=int(body.get("fit_days") or 60))
        return {"ok": True, "id": fid}
    finally:
        conn.close()


@app.get("/api/forecast/history")
def forecast_history(limit: int = 30) -> dict:
    """Журнал прогнозов: что обещали и что получилось (проверенные — с фактом)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        import json as _json
        rows = forecasts_list(conn, limit=min(200, max(1, limit)))
        for r in rows:
            for k in ("points", "verdicts"):
                try:
                    r[k] = _json.loads(r[k]) if r[k] else None
                except (ValueError, TypeError):
                    r[k] = None
        return {"forecasts": rows}
    finally:
        conn.close()


@app.post("/api/forecast/verify")
def forecast_verify() -> dict:
    """Сверить открытые прогнозы с фактом: пришла свеча — ставим вердикт."""
    checked, closed = 0, 0
    tickers: set[str] = set()
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        pend = verify_pending(conn, lambda tk, days: _fetch_candles(tk, days)[0])
        checked, closed = pend["checked_points"], pend["closed"]
    finally:
        conn.close()
    return {"ok": True, "checked_points": checked, "closed": closed}


@app.get("/api/forecast/accuracy")
def forecast_stats() -> dict:
    """Точность журнала + текущая самокоррекция (множители и пояснение)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        acc = forecast_accuracy(conn)
        cal = forecast_calibration(conn)
        return {**acc, "calibration": cal,
                "correction_note": correction_note(cal["global"])}
    finally:
        conn.close()


@app.get("/api/search")
def search(q: str, limit: int = 20) -> dict:
    """Поиск инструментов по всем классам (акции/фьючерсы/валюты/индексы)."""
    try:
        return {"query": q, "items": _client().find_instruments(q, limit=limit)}
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/instruments/all")
def instruments_all() -> dict:
    """ПОЛНЫЙ справочник торгуемых бумаг биржи по классам активов.

    Для чипов в шапке: все акции, фьючерсы, валюты и индексы (не только
    готовый короткий список) с названиями-описаниями с биржи. Тяжёлый
    справочник тянется с T-Invest один раз и кэшируется в клиенте.
    """
    try:
        return _client().get_all_instruments()
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


# Кандидаты подборки: ватчлист из .env + ликвидный голубой список
CANDIDATE_UNIVERSE = (
    "MGNT,MOEX,PHOR,ALRS,CHMF,SNGS,SIBN,PLZL,IRAO,HYDR,FEES,TRNFP,SMLT,BSPB,VTBR,CNYRUB_TOM,GLDRUB_TOM,TMON,LQDT,TGLD"
)

# Кассовые и валютные бумаги: АВТОТОРГОВЛЯ их не покупает. Это «парковка денег»
# и валютные пары: доходность ниже комиссии, и каждая покупка/продажа = 0.6%
# комиссии за нулевой смысл (churn в минус — урок 28.12: LQDT покупался агентом).
# В подборке для человека они остаются — там решение осознанное.
NO_AUTOBUY_TICKERS = {
    "LQDT", "TMON", "SBMM", "LQOB", "LQOS", "LQIL", "TGLTR",     # фонды денежного рынка
    "CNYRUB_TOM", "GLDRUB_TOM", "USD000UTSTOM", "EUR_RUB", "JPYRUB_TOM",  # валюты
}

# Динамический чёрный список автоторговли: бумага, которую брокер не даёт
# торговать по API (30052 «Instrument forbidden», рынок закрыт и т.п.),
# НЕ спрашивается повторно — 7 дней. Урок 28.12: TGLD (30052) агент
# переспрашивал в каждом прогоне.
_AUTO_BLOCK: dict[str, tuple[float, str]] = {}   # ticker -> (until_epoch, reason)
AUTO_BLOCK_TTL = 7 * 24 * 3600.0

# Математический фильтр сделки: ожидаемая доходность должна превышать
# круглые издержки (комиссия туда-обратно 0.6% + спред/проскальзывание 0.5%).
MIN_EV_PCT = 0.011
# ЗАПАС ЧИСТОЙ ПРИБЫЛИ поверх издержек (31.12, владелец: «горим комиссиями»,
# журнал: ходы 0.71–0.94% против издержек 1.1% — работа на брокера). Требуем
# ход ≥ издержки + 0.4пп → порог ≈1.5% (совет Gemini: «минимум 1.5–2%»).
MIN_EV_EDGE_PCT = 0.004

# Вселенная автопилота (урок 31.12 по журналу): фьючерсы (AAH7/AEH7/AGH7) —
# отказ 30051 «Account margin status is disabled» на счёте без маржиналки;
# облигации (BYM000001818, SBBY, INCB, ABNBF) — стабильно не проходят EV-гейт
# (доходность к погашению 0.7–0.9% < издержек) и сгорали прогоном. В подборку
# берём только акции, фонды и валюты (металлы); справочник /api/instruments/all
# по-прежнему показывает все классы, торгует агент только тем, что в типах ниже.
AUTO_TYPES = ("share", "etf", "currency")


def autopilot_universe(items: list[dict]) -> list[dict]:
    """Отбор инструментов автопилота по классам (фьючерсы/облигации мимо)."""
    return [i for i in items if i.get("type") in AUTO_TYPES]


def _auto_block(ticker: str, reason: str) -> None:
    _AUTO_BLOCK[str(ticker).upper()] = (_time.time() + AUTO_BLOCK_TTL, str(reason)[:160])
    _auto_block_save()


def _auto_blocked(ticker: str) -> str | None:
    hit = _AUTO_BLOCK.get(str(ticker).upper())
    if not hit:
        return None
    until, reason = hit
    if _time.time() > until:
        _AUTO_BLOCK.pop(str(ticker).upper(), None)
        return None
    return reason


# ПЕРСИСТЕНТНЫЙ ЧЁРНЫЙ СПИСОК (просьба владельца 30.12: «аля чёрный список,
# если не даёт купить — туда её, а потом можно убрать по возможности»):
# до этого _AUTO_BLOCK жил только в памяти и умирал с рестартом — после
# перезапуска агент снова тратил ордер на отказ брокера (EVRZ 90002).
_AUTO_BLOCK_PATH = Path(__file__).resolve().parent.parent / "data" / "auto_blacklist.json"


def _auto_block_save() -> None:
    try:
        _AUTO_BLOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        _AUTO_BLOCK_PATH.write_text(json.dumps(
            {t: {"until": u, "reason": r} for t, (u, r) in _AUTO_BLOCK.items()},
            ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass  # чёрный список не должен ронять агента


def _auto_block_load() -> None:
    try:
        if not _AUTO_BLOCK_PATH.exists():
            return
        data = json.loads(_AUTO_BLOCK_PATH.read_text(encoding="utf-8"))
        now = _time.time()
        for t, v in (data or {}).items():
            u, r = float(v.get("until") or 0), str(v.get("reason") or "")
            if u > now:
                _AUTO_BLOCK[str(t).upper()] = (u, r)
    except (json.JSONDecodeError, OSError, ValueError, AttributeError):
        pass  # битый файл — начинаем с пустого списка, это безопасно


_auto_block_load()


def _maybe_block_from_error(ticker: str, message: str) -> None:
    """Ошибка исполнения похожа на «брокер не даст торговать» — в чёрный список."""
    low = str(message).lower()
    # 30.12 (урок EVRZ): «Only for qualified investors» (90002, code 9) тоже
    # значит «брокер не даст торговать никогда» — блок, иначе ПРОХОД 2б того же
    # прогона тут же шлёт второй ордер и получает тот же отказ
    # 30049 «Пользователь не найден» и 30051 «margin disabled» — тоже
    # детерминированные отказы счёта: ретраить бессмысленно (30.12)
    if ("30052" in low or "forbidden" in low or "not available" in low
            or "не торгуе" in low or "90002" in low or "qualified" in low
            or "квалиф" in low
            or "30049" in low or "najden" in low
            or "30051" in low or "margin status" in low
            or ("рынок" in low and "закрыт" in low)):
        _auto_block(ticker, str(message))


# ПЕРЕМОТКА (баг 28.12): агент продал HYDR в 13:44, а в 16:11 он же — в
# кандидатах на покупку. Продажа съела комиссию, покупка съест ещё — бумага
# не покупается обратно 4 часа после автопродажи.
_SOLD_COOLDOWN: dict[str, float] = {}
SOLD_COOLDOWN_S = 4 * 3600.0


def _mark_sold(ticker: str) -> None:
    _SOLD_COOLDOWN[str(ticker).upper()] = _time.time()


def _sold_recently(ticker: str, hours: float | None = None) -> str | None:
    """Анти-перемотка после продажи. hours=None — дефолт 4 ч; 0 — выключена
    (шкала рисков 31.12: справа перемотки нет)."""
    if hours is not None and hours <= 0:
        _SOLD_COOLDOWN.pop(str(ticker).upper(), None)
        return None
    ts = _SOLD_COOLDOWN.get(str(ticker).upper())
    if not ts:
        return None
    elapsed = _time.time() - ts
    ttl = (hours * 3600.0) if hours is not None else SOLD_COOLDOWN_S
    if elapsed >= ttl:
        _SOLD_COOLDOWN.pop(str(ticker).upper(), None)
        return None
    return (f"продана автопилотом {int(elapsed // 60)} мин назад — "
            f"не откупаем сразу (перемотка комиссий)")


# --- ОТКЛАДЫВАНИЕ БУМАГ (30.12, владелец описал цикл: «GPT говорит не очень
# штука для микроколебаний — тогда откладываем, чтобы в GPT и в прогон её
# больше не брать часа на 3-4, и делаем следующий прогон по кругу, по всему
# рынку»). Словарь персистентный: data/snooze.json, рестарт не сбрасывает. ---
_SNOOZE_PATH = Path(__file__).resolve().parent.parent / "data" / "snooze.json"
_SNOOZE: dict[str, dict] = {}
SNOOZE_ROTATION_MIN = 30   # анализирована, но не куплена — пауза ротации
SNOOZE_GPT_MIN = 240       # GPT отклонил («не для микроколебаний») — 4 часа


def _snooze_load() -> None:
    try:
        if _SNOOZE_PATH.exists():
            _SNOOZE.update(json.loads(_SNOOZE_PATH.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError):
        pass  # битый файл — просто без пауз


_snooze_lock = threading.Lock()   # snooze пишут несколько потоков (30.12)


def _snooze_set(ticker: str, minutes: int, reason: str) -> None:
    """Отложить бумагу: не брать в пул кандидатов `minutes` минут."""
    with _snooze_lock:
        _SNOOZE[str(ticker).upper()] = {"until": _time.time() + minutes * 60,
                                        "reason": reason}
        try:
            _SNOOZE_PATH.parent.mkdir(parents=True, exist_ok=True)
            _SNOOZE_PATH.write_text(json.dumps(_SNOOZE, ensure_ascii=False),
                                    encoding="utf-8")
        except OSError:
            pass  # паузы не роняют прогон


def _snoozed(ticker: str) -> str | None:
    """Причина паузы, если бумага отложена (иначе None; истёкшие чистим)."""
    tk = str(ticker).upper()
    with _snooze_lock:
        rec = _SNOOZE.get(tk)
        if not rec:
            return None
        left = float(rec.get("until", 0)) - _time.time()
        if left <= 0:
            _SNOOZE.pop(tk, None)
            try:
                _SNOOZE_PATH.write_text(json.dumps(_SNOOZE, ensure_ascii=False),
                                        encoding="utf-8")
            except OSError:
                pass
            return None
        return (f"{rec.get('reason', 'отложена')} — ещё {max(1, int(left // 60))} мин")


_snooze_load()


def _trace_run(entry: dict) -> None:
    """ТРЕЙС-ЛОГ «всего и вся» (30.12, владелец: «сделай логи всего и вся,
    чтобы понимать, почему приложение работает криво»): один JSON-ряд на
    прогон со ВСЕЙ решающей цепочкой — скан, судьба каждого кандидата,
    советы, GPT, ордера. Файл data/agent_trace.jsonl, держим ~800 строк."""
    try:
        path = Path(__file__).resolve().parent.parent / "data" / "agent_trace.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 2_000_000:
            lines = path.read_text(encoding="utf-8").splitlines()[-800:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — трейс не роняет прогон
        pass


def _expected_value_pct(price, conf, stop, take) -> float | None:
    """Ожидаемая доходность сделки в долях: p×тейк − (1−p)×стоп.

    None — стоп/тейк не заданы (математику проверить нельзя)."""
    try:
        price = float(price)
        stop = float(stop)
        take = float(take)
    except (TypeError, ValueError):
        return None
    if price <= 0 or not (0 < stop < price) or not (take > price):
        return None
    p = min(0.95, max(0.05, (conf or 0) / 100.0))
    return p * (take / price - 1.0) - (1.0 - p) * (1.0 - stop / price)


def _position_share(conf, ev) -> float:
    """Доля свободной кассы на покупку по силе сигнала (0.4–0.9).

    Просьба владельца 28.12: «нашёл крутую позицию — закупился, по одному
    лоту торговать такое себе». Слабый сигнал — скромно (40%), уверенный —
    65%, очень уверенный (80+) или EV вдвое выше порога издержек — почти
    вся свободная касса (90%)."""
    share = 0.40
    if (conf or 0) >= 80:
        share = 0.90
    elif (conf or 0) >= 70:
        share = 0.65
    if ev is not None and ev >= 2 * MIN_EV_PCT and share < 0.90:
        share = 0.90   # математика сильно в плюс — сигнал «крутой»
    return share

_TONE_BONUS = {2: 6, 1: 3, 0: 0, -1: -4, -2: -8}   # сдвиг ранга от новостей


@app.get("/api/recommend")
def recommend(cash: float = 0.0, days: int = 90, universe: str = "watch") -> dict:
    """Подборка «что купить на сумму» без LLM (мгновенно): техскоринг + ансамбль
    стратегий + тональность свежих новостей по бумаге + проверка влезаемости лотов.

    universe=watch — ватчлист + голубой список (быстро);
    universe=all   — вся торгуемая биржа из InstrumentsService (акции/фонды/
    валюты/фьючерсы): первый полный скан занимает до минуты, дальше мгновенно
    из кэша (15 минут).

    Итоговый ранг = техскор (0..100, с рынковым «поводырём») + ансамбль/12 + бонус новостей.
    Возвращает picks (влезает в кассу) и skipped (дороже кассы).
    """
    return _build_recommendation(cash, days=days, universe=universe)


# Кэш скоринга подборки: (universe, days) -> (ts, rows, regime_trend). Сумма
# кассы НЕ влияет на скоринг — она отфильтровывает готовые строки, поэтому кэш общий.
_REC_CACHE: dict[tuple, tuple[float, list[dict], str | None]] = {}
_REC_CACHE_TTL = 900          # 15 минут
# волна 28 (владелец 30.12: «анализируй всё, что есть — акции, валюты, металы,
# историю 3 года, все свечи»), расширено в v30.9 («автоподбор ограниченный»):
# 400 тикеров за прогон; после заливки истории в копилку прогон читает её из
# БД (мгновенно), а не перекачивает из API
_REC_ALL_EXTRA = 400
_REC_DAYS = 1095              # глубина свечей для анализа: 3 года


def _build_recommendation(cash: float, days: int = 90, universe: str = "watch") -> dict:
    """Ядро подборки: используется роутом /api/recommend и автопилотом."""
    cash = max(0.0, cash)
    universe = "all" if universe == "all" else "watch"
    key = (universe, days)
    cached = _REC_CACHE.get(key)
    client = _client()
    if cached and _time.time() - cached[0] < _REC_CACHE_TTL:
        rows, regime_trend = cached[1], cached[2]
    else:
        tickers = [t.strip().upper() for t in config.WATCHLIST.split(",") if t.strip()]
        for t in CANDIDATE_UNIVERSE.split(","):
            if t.strip() and t.strip() not in tickers:
                tickers.append(t.strip())
        if universe == "all":
            try:
                uni = get_universe(client)
                # 31.12: фьючерсы/облигации в автопилот не берём (30051 margin
                # disabled у фьючерсов, у облигаций доходность < издержек)
                uni = autopilot_universe(uni)
                tickers = liquidity_order(uni, extra_limit=_REC_ALL_EXTRA,
                                          first=tickers)
            except Exception as exc:  # noqa: BLE001 — справочник не роняет подборку
                log.warning("universe=all: %s — работаем по ватчлисту", exc)
        try:
            regime_trend = _market_regime(days=90).get("trend")
        except Exception:  # noqa: BLE001 — режим не должен ломать подборку
            regime_trend = None
        try:
            all_news = fetch_news(feeds=_parse_feeds())
        except Exception:  # noqa: BLE001
            all_news = []
        # ТОН ОТ GPT (31.12): разметка классификатора — один запрос на весь
        # скан, потоки получают готовый словарь (в _scan_row из БД не ходим)
        gpt_tone_map = _gpt_tone_map()
        rows = []

        def _scan_row(t: str) -> dict:
            try:
                # ВОЛНА 28: вся вселенная — со свечами за 3 года (по кускам);
                # при сбое кусочного сбора — откат на короткое окно days
                if universe == "all":
                    try:
                        raw, source = collect_history(_fetch_candles, t, days=min(_REC_DAYS, 1100))
                    except Exception:  # noqa: BLE001
                        raw, source = _fetch_candles(t, days)
                else:
                    raw, source = _fetch_candles(t, days)
                card = instrument_score(raw, market_trend=regime_trend)
                ens = ensemble(raw)
                _, tone = digest_for_ticker(all_news, t)
                inst = client.get_instrument_by_ticker(t)
                lot = int(inst.get("lot") or 1)
                price = float(raw[-1]["close"])
                # волатильность и свинг-голос: без них подборка ставит наверх
                # «твёрдые» бумаги с техскор-баллами, но мёртвым размахом —
                # на микроколебаниях на них не заработаешь (жалоба владельца
                # 29.12: «3 часа самостоятельной работы — ничего»)
                try:
                    sm = analysis_summary(raw)
                    atr_pct = float((sm.get("atr_14") or {}).get("atr_%") or 0.0)
                except Exception:  # noqa: BLE001
                    atr_pct = 0.0
                try:
                    sw = swing_vote(raw)
                except Exception:  # noqa: BLE001
                    sw = {}
                return {
                    "ticker": t, "source": source,
                    "score": card.get("score"), "verdict": card.get("verdict"),
                    "ensemble_vote": ens.get("vote"), "ensemble_score": ens.get("score"),
                    "news_tone": tone,
                    "gpt_tone": gpt_tone_map.get(t, 0),
                    "instrument_type": inst.get("instrument_type", "share"),
                    "atr_pct": atr_pct, "swing_vote": sw.get("vote"),
                    "price": round(price, 2), "lot": lot,
                    "lot_cost": round(price * lot, 2),
                }
            except Exception as exc:  # noqa: BLE001 — одна бумага не роняет подборку
                return {"ticker": t, "error": str(exc)}

        # ПАРАЛЛЕЛЬНЫЙ СКАН (30.12, владелец: «задействуй 50-60% всего»):
        # узкое место — сеть (свечи по одной бумаге), а не процессор. 8 потоков
        # качают одновременно, полный скан 440 бумаг — втрое-вчетверо быстрее.
        # httpx.Client потокобезопасен (см. tinkoff_client.py), ошибка одной
        # бумаги ловится в _scan_row.
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(_scan_row, tickers))
        for r in rows:
            if "error" in r:
                continue
            # РАНГ ДЛЯ МИКРОКОЛЕБАНИЙ: бумага с размахом (ATR% до 5) и живым
            # свинг-сигналом поднимается наверх — торговать имеет смысл только
            # то, что реально ходит (EV-гейт всё равно требует размах ≥ ~1.9%)
            swing_bonus = 3.0 if r.get("swing_vote") == "BUY" else (
                -3.0 if r.get("swing_vote") == "SELL" else 0.0)
            r["rank"] = round((r.get("score") or 50)
                              + (r.get("ensemble_score") or 0) / 12.0
                              # тон от GPT-разметки важнее ключевых слов:
                              # если он есть — берём его
                              + _TONE_BONUS.get(r.get("gpt_tone")
                                                or r.get("news_tone") or 0, 0)
                              + min(r.get("atr_pct") or 0.0, 5.0) * 2.0
                              + swing_bonus, 1)
        _REC_CACHE[key] = (_time.time(), rows, regime_trend)
    # НЕЛИКВИД ДЛЯ МИКРОКОЛЕБАНИЙ (волна 23): бумага с размахом меньше 0.8%
    # за день не перекроет комиссию туда-обратно — в кандидаты на покупку её
    # не берём (только для скана всей биржи; ватчлист не трогаем).
    def _is_dead(r: dict) -> bool:
        return (universe == "all" and r.get("atr_pct") is not None
                and float(r["atr_pct"]) < 0.8)

    fit = []
    skipped = []
    for r in rows:
        if "error" in r:
            continue
        if _is_dead(r):
            rr = dict(r)
            rr["skip"] = "неликвид для микроколебаний (ATR% < 0.8) — ход меньше комиссии"
            skipped.append(rr)
        elif r["lot_cost"] <= cash:
            fit.append(dict(r))
        else:
            skipped.append(dict(r))
    for r in fit:
        r["lots_fit"] = max(1, int(cash // r["lot_cost"]))
    fit.sort(key=lambda r: -r["rank"])
    skipped.sort(key=lambda r: r["lot_cost"])
    return {"cash": cash, "market_trend": regime_trend, "universe": universe,
            "picks": fit, "skipped": skipped[:8], "skipped_count": len(skipped),
            "scanned": len(rows)}


@app.get("/api/universe")
def universe_endpoint(refresh: bool = False) -> dict:
    """Полный справочник торгуемых инструментов (акции/фонды/валюты/фьючерсы)."""
    try:
        items = get_universe(_client(), force=refresh)
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    by_class: dict[str, int] = {}
    for i in items:
        by_class[i["type"]] = by_class.get(i["type"], 0) + 1
    return {"total": len(items), "by_class": by_class, "items": items}


# ============================== автопилот ==============================

AGENT_SYSTEM_PROMPT = (
    "Ты торговый ассистент частного инвестора на Московской бирже. "
    "Тебе дают сводку по бумаге: цена, техсостояние, голоса стратегий, тон новостей, "
    "позиция в портфеле и свободные деньги. Ответь СТРОГО JSON без пояснений:\n"
    '{"action": "BUY"|"SELL"|"HOLD", "confidence": 0-100, '
    '"reason": "кратко по-русски, 1-2 предложения", '
    '"stop_loss_price": число|null, "take_profit_price": число|null}\n'
    "Не выдумывай цифры — стоп/тейк считай от текущей цены и ATR из сводки. "
    "Если бумага в портфеле — решай, держать или продавать."
)


def _advice_for(ticker: str, kind: str, regime_trend: str | None,
                all_news: list, cash: float = 0.0,
                position: dict | None = None,
                mode: str | None = None) -> dict:
    """Совет по одной бумаге: LLM, при недоступности — техника (fallback).

    kind: 'buy' (кандидат на покупку) или 'have' (позиция: держать/продать).
    mode: торговый режим (day/week/month) — меняет горизонт, ширину
    стоп/тейков и линию задания в промпте (волна 25).
    """
    mode = mode or agent.current_mode()
    mp = agent.MODES.get(mode, agent.MODES["day"])
    conf_min = int(mp["conf_min"])
    raw, source = _fetch_candles(ticker, days=90)
    card = instrument_score(raw, market_trend=regime_trend)
    ens = ensemble(raw)
    # свинг-голос (режим микроколебаний 1–3 дня — ставка владельца): zscore/
    # pullback/breakout. В ensemble сознательно не входит, для торговли на
    # колебаниях — основной аргумент (владелец 29.12: «играем на
    # микроколебаниях, есть акции которые падают и взлетают»)
    try:
        sw = swing_vote(raw)
    except Exception:  # noqa: BLE001 — свинг не роняет совет
        sw = {}
    _, tone = digest_for_ticker(all_news, ticker)
    # ТОН ОТ GPT (31.12, владелец: «анализ новостей должен быть одинаковым
    # и в ручнике, и при автотрейдинге»): разметка классификатора умнее
    # ключевых слов — если она есть, именно она задаёт тон в совете
    gtone = _gpt_tone_for_ticker(ticker)
    if gtone:
        tone = gtone
    price = float(raw[-1]["close"])
    base: dict = {
        "ticker": ticker, "kind": kind, "price": round(price, 2),
        "score": card.get("score"), "ensemble_vote": ens.get("vote"),
        "ensemble_score": ens.get("score"), "news_tone": tone,
        "gpt_tone": gtone, "source": source,
        "swing_vote": sw.get("vote"), "swing_agree": sw.get("agree"),
    }
    if position:
        base["position"] = {"lots": position.get("lots"),
                            "pnl": round(float(position.get("unrealized_pnl_rub") or 0), 2)}
    try:
        summary = analysis_summary(raw)
        atr14 = (summary.get("atr_14") or {})
        base["atr_stop_recommended"] = atr14.get("stop_long_1_5x")
        # размах в % — для profit_score (ожидаемый ход вверх, волна 23)
        base["atr_pct"] = atr14.get("atr_%")
    except Exception:  # noqa: BLE001
        atr14 = {}
    # микро-тренд: 5-минутные свечи за последние 6 часов (отыгрыш на колебаниях)
    micro_txt = "—"
    m5_list: list[dict] = []
    try:
        cl = _client()
        inst = cl.get_instrument_by_ticker(ticker)
        base["lot_size"] = int(inst.get("lot") or 1)
        figi = inst.get("figi", "")
        if figi:
            now = datetime.now(timezone.utc)
            m5 = cl.get_candles(figi, now - timedelta(hours=6), now, interval="5min")
            m5_list = [c for c in m5 if c.get("close")]
            px = [c["close"] for c in m5_list]
            if len(px) >= 2:
                chg_all = (px[-1] / px[0] - 1) * 100
                chg_1h = (px[-1] / px[-13] - 1) * 100 if len(px) >= 13 else None
                micro_txt = (f"за {len(px) * 5} мин: {chg_all:+.2f}%"
                             + (f", последний час: {chg_1h:+.2f}%" if chg_1h is not None else ""))
                base["micro_chg"] = round(chg_all, 2)   # число — для свинг-решений
                if chg_1h is not None:
                    base["micro_chg_1h"] = round(chg_1h, 2)
    except Exception:  # noqa: BLE001
        pass
    base["micro_trend"] = micro_txt
    # ЦИФРОВОЙ ПРОФИЛЬ (консилиум Gemini 30.12): волатильность Янга-Чжана,
    # Хёрст (отскоки или тренд), VWAP с полосами — «чтобы работа была
    # более прогнозированна». Модель видит характер бумаги, а не только ATR.
    try:
        from .quant import quant_profile, profile_text
        qp = quant_profile(raw, m5_list)
        base["quant"] = qp
        qp_txt = profile_text(qp)
        if qp_txt:
            base["quant_text"] = qp_txt
    except Exception:  # noqa: BLE001 — профиль не роняет совет
        pass
    # «горячие слова»: новостные триггеры, которые реально двигают цену
    hw = hot_words_for(all_news, ticker)
    if hw:
        base["hot_words"] = [h["word"] for h in hw]
        base["hot_score"] = sum(h["tone"] for h in hw)
        base["hot_details"] = [{"word": h["word"], "tone": h["tone"],
                                "title": h["title"], "source": h["source"]}
                               for h in hw]
    tone_word = ("нейтральный" if tone == 0 else
                 ("позитивный" if tone > 0 else "негативный"))
    # САМООБУЧЕНИЕ (владелец 30.12: «чтобы она работала над собой»): в каждый
    # анализ уходят собственные уроки модели из её блокнота сделок.
    # 31.12, УРОК С ЖИВОГО ЖУРНАЛА: блок УБИРАН выше присваивания lines —
    # после первой записи в lessons.json КАЖДЫЙ совет падал с NameError
    # ('lines' is not defined) и автопилот весь день отвечал «КУПИТЬ 0»
    try:
        ls = lessons_mod.lessons_for(ticker, limit=4)
    except Exception:  # noqa: BLE001 — блокнот не роняет совет
        ls = []
    lines = [
        f"Тикер: {ticker}. Текущая цена: {price} руб.",
        f"Свободных денег на счёте: {round(cash, 2)} руб.",
        f"Техскор: {card.get('score')} (вердикт {card.get('verdict')}); "
        f"рынок в целом: {regime_trend or 'не определён'}.",
        f"Стратегии: {ens.get('vote')} (баланс {ens.get('score')}, "
        f"согласие {ens.get('agree')}).",
        f"Свинг-сигналы 1–3 дня (zscore/pullback/breakout): {sw.get('vote') or '—'} "
        f"(согласие {sw.get('agree', 0)}): BUY = бумага у нижней границы колебания "
        f"или начала пробой, SELL = колебание отработало.",
        f"Новости за 24 ч: тон {tone_word} ({tone}).",
        f"Микро-тренд внутридня (5-мин свечи): {micro_txt}.",
        *([qp_txt] if qp_txt else []),   # цифровой профиль (Янг-Чжан/Хёрст/VWAP)
        f"ATR(14): {atr14.get('atr', '—')}; "
        f"технический стоп для лонга (1.5 ATR): {atr14.get('stop_long_1_5x', '—')}.",
        # РЕЖИМ ТОРГОВЛИ (волна 25): горизонт и ширина целей — от режима
        f"Режим торговли: {mp['title']} — {mp['desc']} Горизонт удержания "
        f"позиции не больше {mp['max_holding_hours']} ч, порог уверенности "
        f"для сделки {mp['conf_min']}. Ориентир стоп/тейк для этого режима: "
        f"{mp['stop_atr']}×ATR / {mp['take_atr']}×ATR.",
    ]
    if hw:
        lines.append(f"Горячие слова в свежих новостях: {hot_words_text(hw)}. "
                     f"Свежий сильный позитив с малым отыгрышем цены — аргумент за BUY; "
                     f"сильный негатив (санкции/допэмиссия/отмена дивидендов) — "
                     f"аргумент против покупки.")
    else:
        lines.append("Горячих новостных триггеров за 24 ч нет.")
    if ls:
        lines.append("Твои уроки из блокнота самосовершенствования (перечитай "
                     "перед решением): " + " | ".join(ls))
    if position:
        lines.append(f"В портфеле: {position.get('lots')} лот(ов), "
                     f"PnL {round(float(position.get('unrealized_pnl_rub') or 0), 2)} руб.")
        pos_age = _position_age_hours(ticker)
        if pos_age is not None:
            age_h = round(pos_age)
            left = mp["max_holding_hours"] - pos_age
            lines.append(
                f"Позиция открыта {age_h} ч назад; лимит удержания режима — "
                f"{mp['max_holding_hours']} ч "
                + (f"(до принудительной продажи осталось {round(left)} ч)."
                   if left > 0 else "(ЛИМИТ УДЕРЖАНИЯ ИСЧЕРПАН — режим продаст её принудительно)."))
        lines.append("Вопрос: держать или продавать сейчас?")
    else:
        lines.append("Вопрос: стоит ли покупать на свободные деньги?")
    # симбиоз-обучение: локальная модель видит прошлые вердикты платного GPT
    # по этой бумаге и учится на них (GPT — «60% правды»)
    try:
        conn = create_connection(str(config.DB_PATH))
        ops = gpt_advisor.recent_opinions(conn, ticker, limit=3)
        conn.close()
        if ops:
            lines.append("Прошлые вердикты платного GPT по этой бумаге (учись на них):")
            for o in ops:
                lines.append(f"  {o['ts'][:10]}: {o['verdict'] or '—'} — "
                             f"{(o['answer'] or '').strip()[:180]}")
    except Exception:  # noqa: BLE001 — обучалка не должна ломать совет
        pass
    # ЗАДАНИЕ ОТ GPT (самообучение, владелец 29.12: «её вопрос рождает
    # возможно новый вопрос»): прошлый ответ GPT содержал «ЧТО ПРОВЕРИТЬ» —
    # модель проверяет это, её анализ и следующий вопрос уже другие
    task = _gpt_task_for(ticker)
    if task:
        lines.append(f"Задание от платного GPT (проверь и учти в решении): {task}")
    # НОВОСТНОЙ КОРИДОР от GPT: связь резких движений истории с новостями —
    # модель понимает, ПОЧЕМУ бумага качается, а не только насколько
    corridor = _gpt_corridor_for(ticker)
    if corridor:
        lines.append(f"Новостной коридор от GPT (какие новости двигали бумагу "
                     f"и почему): {corridor}")
    try:
        answer = chat(AGENT_SYSTEM_PROMPT + lessons_mod.memo_block(),
                      "\n".join(lines), fmt=AGENT_SIGNAL_SCHEMA)
        decision = extract_json(answer)
        base["action"] = str(decision.get("action", "HOLD")).upper()
        base["confidence"] = decision.get("confidence")
        base["reason"] = decision.get("reason", "")
        base["stop_loss_price"] = decision.get("stop_loss_price")
        base["take_profit_price"] = decision.get("take_profit_price")
        base["advice_source"] = "llm"
    except LLMError as exc:
        # Технический fallback: считаем сами, агент не должен молчать
        base["reason"] = f"LLM недоступна ({exc}); решение по технике."
        base["advice_source"] = "tech"
        if kind == "have":
            hw_score = base.get("hot_score", 0)
            # МИКРОКОЛЕБАНИЯ (владелец 29.12): свинг-сигнал «колебание
            # отработало» (SELL) плюс внутридневной рост прекратился —
            # фиксируем прибыль, не ждём разворота
            sell = ((card.get("score") or 50) <= 35
                    or ens.get("vote") == "SELL" or tone <= -2
                    or hw_score <= -3
                    or (sw.get("vote") == "SELL"
                        and (base.get("micro_chg", 0) or 0) <= 0.0))
            # АНТИ-ВОЗНЯ (разбор Gemini 30.12, владелец согласился: «на
            # маленьком счёте комиссии съедают всё»): позиция в МАЛЕНЬКОМ
            # минусе (до −1.5%) без плохих новостей — не продаём, даём дойти
            # до стопа или отбиться. Каждый микро-минус с комиссией в обе
            # стороны — гарантированный убыток.
            pos = base.get("position") or {}
            if sell and float(pos.get("pnl") or 0) < 0 and tone > -2:
                try:
                    pos_val = float(price) * float(pos.get("lots") or 1) \
                        * float(base.get("lot_size") or 1)
                    if pos_val > 0 and abs(float(pos["pnl"])) / pos_val < 0.015:
                        sell = False
                        base["reason"] += (" микро-минус без стопа — держим "
                                           "(комиссии съедят выход).")
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            base["action"] = "SELL" if sell else "HOLD"
            base["confidence"] = 60 if sell else 55
            if sell:
                base["reason"] += (f" техскор {card.get('score')}, стратегии "
                                   f"{ens.get('vote')}, свинг {sw.get('vote') or '—'}, "
                                   f"тон новостей {tone}"
                                   + (f", горячие слова {hw_score:+d}" if hw_score else "") + ".")
        else:
            buy = ((card.get("score") or 50) >= 65 and ens.get("vote") != "SELL"
                   and tone >= 0 and base.get("hot_score", 0) > -2)
            # Свинг-ветка: бумага у нижней границы колебания (zscore/pullback)
            # или честный пробой с объёмом — этого достаточно для покупки на
            # микроколебаниях, даже если общий техскор скромный. Дельту гасим:
            # тон новостей не хуже -1 и внутри дня бумага не падает рекой.
            swing_buy = (sw.get("vote") == "BUY" and tone >= -1
                         and (base.get("micro_chg") is None
                              or base["micro_chg"] > -1.5))
            base["action"] = "BUY" if (buy or swing_buy) else "HOLD"
            base["confidence"] = conf_min if (buy or swing_buy) else 50
            if buy or swing_buy:
                base["reason"] += (f" техскор {card.get('score')}, стратегии "
                                   f"{ens.get('vote')}, свинг {sw.get('vote') or '—'}, "
                                   f"тон новостей {tone}.")
    if base["action"] == "BUY" and atr14.get("stop_long_1_5x"):
        base["stop_loss_price"] = atr14.get("stop_long_1_5x")
    # GPT-МОЗГ (алгоритм владельца 30.12: «смотрим, что ИНТЕРЕСНО купить —
    # затем спрашиваем у GPT, покупаем или нет»): вопрос задаётся только по
    # бумагам, которые модель сочла интересными (BUY) или по позициям с
    # сигналом продажи (SELL). По скучным HOLD-кандидатам GPT не дёргаем —
    # вопрос+ответ занимают 1–3 минуты живого GPT, а прогон должен
    # укладываться в пару минут. Если GPT уверен против техники —
    # его вердикт становится решением.
    # 30.12 РЕВИЗИЯ: блок был вложен в except LLMError — GPT спрашивался
    # только когда локальная модель ЛЕЖАЛА. Теперь арбитраж всегда.
    if (base["action"] in ("BUY", "SELL")
            and gpt_advisor.available()
            and gpt_advisor.status().get("logged_in")):
        consult = _gpt_consult(ticker, "BUY" if kind == "buy" else "HAVE",
                               base, regime_trend)
        if consult and not consult.get("error") and consult.get("verdict"):
            verdict = consult["verdict"]
            gconf = consult.get("confidence") or 0
            if kind == "buy" and verdict == "BUY" and gconf >= conf_min:
                base["action"] = "BUY"
                base["confidence"] = gconf
                base["advice_source"] = "gpt"
                # уровни от GPT валиднее ATR-прикидки — берём их
                try:
                    gs, gt = consult.get("stop"), consult.get("take")
                    if gs and 0 < float(gs) < price:
                        base["stop_loss_price"] = float(gs)
                    if gt and float(gt) > price:
                        base["take_profit_price"] = float(gt)
                except (TypeError, ValueError):
                    pass
                base["reason"] = (str(base.get("reason") or "")
                                  + f" GPT решает: BUY {gconf}% — "
                                  + (consult.get("answer") or "")[:200])
            elif kind == "have" and verdict == "SELL" and gconf >= 70:
                base["action"] = "SELL"
                base["confidence"] = gconf
                base["advice_source"] = "gpt"
                base["reason"] = (str(base.get("reason") or "")
                                  + f" GPT решает: SELL {gconf}% — "
                                  + (consult.get("answer") or "")[:200])
            else:
                base["reason"] += (f" GPT: {verdict} {gconf}% — против "
                                   f"агрессивного действия, держим сторону техники.")
                if kind == "buy":
                    # ЦИКЛ ВЛАДЕЛЬЦА (30.12): GPT сказал «не очень штука для
                    # микроколебаний» — откладываем бумагу на 4 часа, чтобы
                    # не долбить её ни в прогоне, ни вопросом GPT
                    _snooze_set(ticker, SNOOZE_GPT_MIN,
                                f"GPT: {verdict} {gconf}% — не для микроколебаний")
    elif (kind == "buy" and base.get("action") == "HOLD"
          and base.get("swing_vote") == "BUY"
          and gpt_advisor.available()
          and gpt_advisor.status().get("logged_in")):
        # СВОЙ ВОПРОС GPT (владелец 30.12: «чтобы сама задавала вопросы GPT»):
        # модель СОМНЕВАЕТСЯ — свинг говорит «у нижней границы колебания»,
        # а её уверенность не дотянула до порога. Она формулирует вопрос сама
        # (её рассуждение уходит в local_reason), GPT решает. Согласен —
        # покупаем; нет — бумага спит 2 часа, чтобы не гонять сомнение по кругу.
        consult = _gpt_consult(ticker, "BUY", base, regime_trend)
        if consult and not consult.get("error") and consult.get("verdict"):
            verdict = consult["verdict"]
            gconf = consult.get("confidence") or 0
            if verdict == "BUY" and gconf >= conf_min:
                base["action"] = "BUY"
                base["confidence"] = gconf
                base["advice_source"] = "gpt"
                try:
                    gs, gt = consult.get("stop"), consult.get("take")
                    if gs and 0 < float(gs) < price:
                        base["stop_loss_price"] = float(gs)
                    if gt and float(gt) > price:
                        base["take_profit_price"] = float(gt)
                except (TypeError, ValueError):
                    pass
                base["reason"] = (f"Сомневалась, спросила GPT сама: BUY {gconf}% — "
                                  + (consult.get("answer") or "")[:200])
            else:
                base["reason"] += (f" Сомнение вынесла GPT: {verdict} {gconf}% — "
                                   "оставляю HOLD.")
                _snooze_set(ticker, 120,
                            f"сомнение: GPT {verdict} {gconf}% — не убедил")
    # ТЕЙК ДЛЯ МАТЕМАТИКИ СДЕЛКИ (баг «автопилот не покупает», 28.12): без
    # take_profit_price EV-гейт возвращает None и покупка требует уверенности
    # 75 — тех-режим даёт ровно 60, агент молча пропускал ВСЁ. Ставим тейк
    # 2×ATR (против стопа 1.5×ATR — риск/награда 1.33): при обычной
    # волатильности ≥1.9% в день окупаемость сходится, гейт пропускает.
    if base.get("action") == "BUY":
        try:
            atr_val = float(atr14.get("atr") or 0)
        except (TypeError, ValueError):
            atr_val = 0.0
        if atr_val > 0:
            if not base.get("stop_loss_price"):
                base["stop_loss_price"] = round(price - mp["stop_atr"] * atr_val, 4)
            if not base.get("take_profit_price"):
                base["take_profit_price"] = round(price + mp["take_atr"] * atr_val, 4)
    return base


# --- ДВУХУРОВНЕВЫЙ ПРОГОН (30.12, владелец: «может каждые 2 часа делать
# долгий прогон с 0, а в промежутках работать с выборкой?»). Да, так лучше:
# долгий скан всей биржи (~440 бумаг) с нуля — раз в 2 часа, результат
# (короткий список до 40 бумаг) сохраняется в data/agent_shortlist.json;
# быстрые прогоны раз в 5 минут работают ПО ВЫБОРКЕ без пересчёта рынка —
# 1–2 минуты вместо получаса. Выборка всегда свежее 2 часов. ---
_SHORTLIST_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_shortlist.json"
SHORTLIST_TTL_MIN = 120

# Кнопка «⚡ Большой прогон» (владелец 31.12: «дал доступ в кабинете Инвестора
# на акцию, убрал из чёрного списка — нужен большой прогон»): флаг заставляет
# _shortlist_load проигнорировать кэш выборки и пересобрать рынок с нуля.
_FORCE_FULL_SCAN = False


def _shortlist_load(cash: float) -> dict:
    """Выборка кандидатов: свежая — из файла, протухшая — полный скан с 0."""
    global _FORCE_FULL_SCAN
    try:
        if _FORCE_FULL_SCAN:
            raise ValueError("форс: большой прогон по кнопке")
        if _SHORTLIST_PATH.exists():
            j = json.loads(_SHORTLIST_PATH.read_text(encoding="utf-8"))
            age = (_time.time() - float(j.get("ts") or 0)) / 60
            # picks МОЖЕТ быть пустым законно (касса 0 — всё вложено): пустой
            # список не повод пересобирать рынок с нуля каждые 5 минут
            if age < SHORTLIST_TTL_MIN and isinstance(j.get("picks"), list):
                return {"picks": j["picks"], "skipped": j.get("skipped") or [],
                        "scanned": j.get("scanned"),
                        "skipped_count": j.get("skipped_count"),
                        "source": f"выборка (свежесть {int(age)} мин)"}
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        pass  # битая выборка — пересоберём
    rec = _build_recommendation(cash, days=90, universe="all")
    _FORCE_FULL_SCAN = False   # форс сработал один раз
    try:
        _SHORTLIST_PATH.write_text(json.dumps(
            {"ts": _time.time(), "scanned": rec.get("scanned"),
             "picks": (rec.get("picks") or [])[:40],
             "skipped": (rec.get("skipped") or [])[:20],
             "skipped_count": rec.get("skipped_count")},
            ensure_ascii=False, default=str), encoding="utf-8")
    except OSError:
        pass  # кэш не роняет прогон
    return {"picks": rec.get("picks") or [], "skipped": rec.get("skipped") or [],
            "scanned": rec.get("scanned"),
            "skipped_count": rec.get("skipped_count"),
            "source": "ПОЛНЫЙ скан всей биржи (пересборка)"}


def _closed_trades_rows(limit: int = 40) -> list[tuple]:
    """Последние закрытые сделки с реализованным PnL — материал уроков."""
    conn = create_connection(str(config.DB_PATH))
    try:
        return conn.execute(
            "SELECT ts, ticker, action, pnl, COALESCE(reason,'') "
            "FROM agent_trades WHERE pnl IS NOT NULL "
            "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()


def _self_improve_bg(rows: list[tuple]) -> None:
    """Самообучение в фоне: сделки → уроки → меморандум правил (lessons.py)."""
    try:
        res = lessons_mod.self_improve(rows)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": str(exc)[:120]}
    if res.get("ok"):
        agent._log_act("gpt", f"📓 Самообучение: +{res.get('lessons')} уроков"
                              + (", меморандум правил обновлён"
                                 if res.get("memo") else ""))
    else:
        agent._log_act("error",
                       f"📓 Самообучение не удалось: {res.get('error')}")


def _agent_cycle() -> dict:
    """Один прогон автопилота: портфель + подборка + совет по каждой бумаге."""
    entry: dict = {"cash": None, "market_trend": None, "advice": [],
                   "mode": agent.current_mode()}   # режим (волна 25)
    # СТАТУС GPT В ПРОГОНЕ (30.12, владелец: «вопросы не уходят — в журнале
    # пусто»): каждая строка прогона честно показывает, сможет ли прогон
    # спросить GPT, а причины молчания пишет _gpt_log_skip.
    if not config.GPT_ADVISOR_ENABLED:
        entry["gpt"] = "выключен в Настройках (GPT_ADVISOR_ENABLED)"
    elif not gpt_advisor.available():
        entry["gpt"] = "недоступен (Selenium не установлен)"
    elif not gpt_advisor.status().get("logged_in"):
        # v30.30 (владелец: «не видит подключённый GPT, хотя тест ушёл»):
        # после рестарта бэкенда сессия в памяти мертва, хотя вход живёт
        # в профиле Chrome — тихо переподключаем окно (не чаще 1 раза
        # в 10 минут), вместо того чтобы молча пропускать вопросы
        if gpt_advisor.ensure_connected():
            entry["gpt"] = "тихо переподключён по ходу прогона — при сделке спросит"
        else:
            entry["gpt"] = "не подключён — вопросы не уйдут (вкладка 🧠 GPT → Подключить)"
    else:
        entry["gpt"] = "подключён — при сделке спросит"
    try:
        pf = _client().get_portfolio()
        entry["cash"] = round(pf.get("available_cash_rub", 0.0), 2)
        entry["positions"] = [
            {"ticker": p.get("ticker"), "pnl": p.get("unrealized_pnl_rub")}
            for p in pf.get("positions", [])]
    except Exception as exc:  # noqa: BLE001 — без счёта прогон бессмыслен
        entry["error"] = f"портфель: {exc}"
        _trace_run({"ts": datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                    "mode": entry.get("mode"), "error": entry["error"]})
        return entry
    try:
        entry["market_trend"] = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001
        pass
    try:
        all_news = fetch_news(feeds=_parse_feeds())
    except Exception:  # noqa: BLE001
        all_news = []
    regime_trend = entry.get("market_trend")
    cash = entry.get("cash") or 0.0
    owned = {p.get("ticker") for p in pf.get("positions", []) if p.get("ticker")}
    try:
        # ВСЯ БИРЖА, а не ватчлист (владелец 29.12: «неужели мало акций?»).
        # ДВУХУРОВНЕВЫЙ ПРОГОН (владелец 30.12): полный скан раз в 2 часа —
        # дальше быстрые прогоны работают по выборке из data/agent_shortlist.json.
        # Дешёвая касса — не приговор: наверх всплывают дешёвые волатильные
        # бумаги за счёт бонуса размаха в ранге.
        rec = _shortlist_load(cash)
        # ПРОЗРАЧНОСТЬ СКАНА (30.12, владелец: «почему всего 3 бумаги?») —
        # скан идёт по ВСЕЙ бирже, но в совет попадают топ-3 кандидата,
        # которые ещё и по карману (лот ≤ свободная касса). Цифры — в прогон.
        entry["scan"] = {"scanned": int(rec.get("scanned") or 0),
                         "fit": len(rec.get("picks") or []),
                         "skipped": int(rec.get("skipped_count")
                                        or len(rec.get("skipped") or [])),
                         "source": str(rec.get("source") or "")}
        # ПОЧЕМУ АКЦИЙ НЕТ В СОВЕТАХ (владелец 30.12: «только золото и валютные
        # пары»): дело не во времени прогона, а в кассе — акция с лот-стоимостью
        # выше кассы физически не купится. Показываем самые дешёвые из «дорогих»,
        # чтобы было видно, сколько нужно денег до первой акции.
        expensive = [r for r in (rec.get("skipped") or [])
                     if not r.get("skip") and float(r.get("lot_cost") or 0) > cash]
        if expensive:
            ex = ", ".join(f"{r['ticker']} (лот ≈{round(float(r['lot_cost']))} ₽)"
                           for r in expensive[:3])
            entry["cost_note"] = (f"акции не влезают в кассу {round(cash)} ₽ — "
                                  f"ближайшие по цене: {ex}")
        # УЖЕ КУПЛЕННЫЕ в кандидаты на покупку не берём: без этого агент
        # каждый прогон пытался докупить бумагу, которая уже в портфеле
        # (30042 «Not enough assets» — деньги-то на неё уже потрачены).
        # Ещё не спрашиваем: кассовые/валютные бумаги (комиссия ради нуля),
        # бумаги из чёрного списка (брокер их не даёт торговать по API) и
        # ОТЛОЖЕННЫЕ (snooze: GPT отклонил / только что анализировались —
        # ротация по всему рынку, владелец 30.12: «по кругу, по всему рынку»).
        candidates = []
        decisions: list[dict] = []   # судьба каждой бумаги — в трейс-лог
        for p in rec["picks"]:
            tk = p["ticker"]
            why = None
            if tk in owned:
                why = "уже в портфеле"
            elif str(tk).upper() in NO_AUTOBUY_TICKERS:
                why = "в запрете автопокупки (кэш/валюта)"
            elif _auto_blocked(tk):
                why = f"чёрный список: {_auto_blocked(tk)}"
            elif _sold_recently(tk):
                why = f"недавно продана: {_sold_recently(tk)}"
            elif _snoozed(tk):
                why = f"отложена: {_snoozed(tk)}"
            elif float(p.get("lot_cost") or 0) > cash > 0:
                # Выборке до 2 часов — цена уехала вверх, лот уже не по карману
                why = f"лот дороже кассы (≈{round(float(p['lot_cost']))} ₽)"
            decisions.append({"ticker": tk, "decision": why or "кандидат"})
            if why:
                continue
            candidates.append(p)
            if len(candidates) >= 8:
                break
        entry["pool"] = {
            "analyzed": [p["ticker"] for p in candidates],
            "snoozed": [d["ticker"] for d in decisions if d["decision"].startswith("отложена")][:10],
        }
        # ПАРАЛЛЕЛЬНЫЙ АНАЛИЗ КАНДИДАТОВ (30.12, «задействуй 50-60% всего»):
        # каждая бумага — свой поток (свечи+новости+LLM независимы). GPT-вопросы
        # внутри советов сериализуются своим замком (_ask_lock), Ollama ставит
        # параллельные запросы в очередь. Ротация — в главном потоке ниже.
        def _adv(p: dict) -> dict:
            try:
                return _advice_for(p["ticker"], "buy", regime_trend, all_news,
                                   cash=cash, mode=entry["mode"])
            except Exception as exc:  # noqa: BLE001 — одна бумага не роняет пул
                return {"ticker": p["ticker"], "kind": "buy", "error": str(exc)}

        if candidates:
            with ThreadPoolExecutor(max_workers=3) as pool:
                entry["advice"].extend(pool.map(_adv, candidates))
            # Короткая пауза ротации — но НЕ поверх длинной: GPT-отказ
            # уже поставил 4 часа, и 30-минутная ротация его ПЕРЕЗАПИСЫВАЛА
            # (бумага возвращалась каждые полчаса, «по кругу одно и то же»)
            for p in candidates:
                if not _snoozed(p["ticker"]):
                    _snooze_set(p["ticker"], SNOOZE_ROTATION_MIN,
                                "анализирована в прогоне — ротация пула")
        entry["decisions"] = decisions[:40]
    except Exception as exc:  # noqa: BLE001
        entry["error"] = entry.get("error") or f"подборка: {exc}"
    # Позиции портфеля — тоже параллельно (свечи+новости+LLM независимы)
    _positions = [p for p in pf.get("positions", []) if p.get("ticker")]

    def _adv_have(pos: dict) -> dict:
        try:
            return _advice_for(pos["ticker"], "have", regime_trend, all_news,
                               cash=cash, position=pos, mode=entry["mode"])
        except Exception as exc:  # noqa: BLE001
            # ФОЛБЭК HOLD (30.12: AEH7/AFRMPERPA «list index out of range» —
            # совет падал целиком, позиция оставалась без вердикта).
            return {"ticker": pos.get("ticker"), "kind": "have",
                    "action": "HOLD", "confidence": 0,
                    "advice_source": "fallback",
                    "reason": f"анализ не удался ({exc}) — держим"}

    if _positions:
        with ThreadPoolExecutor(max_workers=3) as pool:
            entry["advice"].extend(pool.map(_adv_have, _positions))
    # САМООБУЧЕНИЕ (владелец 30.12: «чтобы она работала над собой»): раз в
    # сутки или после ≥5 новых закрытых сделок модель пишет уроки и обновляет
    # свой меморандум правил — в фоне, прогон не ждёт
    try:
        _closed = _closed_trades_rows()
        if lessons_mod.needs_update(len(_closed)):
            threading.Thread(target=_self_improve_bg, args=(_closed,),
                             daemon=True, name="self-improve").start()
    except Exception:  # noqa: BLE001 — самообучение не роняет прогон
        pass
    # ТРЕЙС «ВСЕГО И ВСЯ»: полная решающая цепочка прогона одним JSON-рядом
    # (скан, судьба каждого кандидата, советы, GPT-вердикты — см. _trace_run)
    _trace_run({
        "ts": datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
        "mode": entry.get("mode"), "cash": entry.get("cash"),
        "market_trend": entry.get("market_trend"),
        "scan": entry.get("scan"), "pool": entry.get("pool"),
        "decisions": entry.get("decisions"),
        "advice": [{"ticker": a.get("ticker"), "action": a.get("action"),
                    "confidence": a.get("confidence"),
                    "source": a.get("advice_source"),
                    "error": a.get("error"),
                    "reason": str(a.get("reason") or "")[:160]}
                   for a in entry.get("advice", [])],
        "error": entry.get("error"),
    })
    return entry


from . import agent  # noqa: E402  — после определения _agent_cycle нет цикла
from . import risk_profile  # noqa: E402  — шкала рисков (слайдер 0..100)

agent.set_runner(_agent_cycle)


# ВОПРОСЫ GPT (30.12 утро, владелец: «обязательно всегда задавай промпт и
# спрашивай у GPT платного»; 30.12 вечер правило уточнено: «задаёт один и
# тот же вопрос по одной и той же акции — что за хрень»): вопрос задаётся
# по каждой НОВОЙ бумаге; свежий ответ живёт час (анти-дубль ниже).
# Пауза 15 минут после СБОЯ Merlin: упавшее окно браузера не долбим.
GPT_ERR_COOLDOWN_S = 15 * 60.0
_GPT_ERR_TS: dict[str, float] = {}   # "TICKER|ACTION" -> epoch последней ошибки

# АНТИ-ДУБЛЬ ВОПРОСОВ (30.12, владелец: «задаёт один и тот же вопрос по одной
# и той же акции — что за хрень»): если по паре тикер|действие GPT УЖЕ ответил
# в последний час — заново не спрашиваем, берём сохранённый вердикт. Вопрос+
# ответ в живом GPT занимают 1–3 минуты, а за час цены в дневном режиме меняются
# мало. Кэш персистентный (data/gpt_asked.json) — рестарт бэкенда не сбрасывает.
GPT_ASK_COOLDOWN_S = 60 * 60.0
_GPT_ASKED_PATH = Path(__file__).resolve().parent.parent / "data" / "gpt_asked.json"
_GPT_ASKED: dict[str, dict] = {}


def _gpt_asked_load() -> None:
    try:
        if _GPT_ASKED_PATH.exists():
            _GPT_ASKED.update(json.loads(_GPT_ASKED_PATH.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError):
        pass  # битый кэш — просто спросим заново


def _gpt_asked_save(key: str, rec: dict) -> None:
    """Запомнить свежий ответ GPT (переживает рестарт)."""
    _GPT_ASKED[key] = rec
    try:
        _GPT_ASKED_PATH.parent.mkdir(parents=True, exist_ok=True)
        # держим только последние 200 пар, чтобы файл не рос вечно
        keep = sorted(_GPT_ASKED.items(), key=lambda kv: kv[1].get("ts", 0))[-200:]
        _GPT_ASKED_PATH.write_text(
            json.dumps(dict(keep), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # кэш не роняет сделку


_gpt_asked_load()

_GPT_SKIP_LOG_TS: dict[str, float] = {}   # причина -> epoch последней записи


def _gpt_log_skip(reason: str) -> None:
    """Почему вопрос GPT НЕ отправлен — в ленту GPT (вкладка 🧠) и журнал
    действий агента. Жалоба владельца 30.12: «вопросы не уходят, в журнале
    пусто» — молчаливый скип неотличим от поломки. Троттлинг 10 минут на
    причину: повторные прогоны не топят ленту одинаковыми строками."""
    now = _time.time()
    if now - _GPT_SKIP_LOG_TS.get(reason, 0) < 600:
        return
    _GPT_SKIP_LOG_TS[reason] = now
    gpt_advisor.log_note(reason)
    agent._log_act("gpt", f"🧠 GPT: {reason}")

# САМООБУЧЕНИЕ «вопрос рождает вопрос» (владелец 29.12): каждый ответ GPT
# содержит строку «ЧТО ПРОВЕРИТЬ» — задание локальной модели. Задание читаем
# ПРЯМО ИЗ advisor_qa (последние ответы за сутки) — переживает рестарт.


def _gpt_last_ask_dt(ticker: str) -> datetime | None:
    """Когда последний раз реально отвечал GPT по этому тикеру (из advisor_qa)."""
    try:
        conn = create_connection(str(config.DB_PATH))
        row = conn.execute(
            "SELECT MAX(ts) FROM advisor_qa WHERE ticker = ?",
            (str(ticker).upper(),)).fetchone()
        conn.close()
    except Exception:  # noqa: BLE001 — база не блокирует торговлю
        return None
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(str(row[0]))
    except ValueError:
        return None


def _gpt_task_for(ticker: str) -> str | None:
    """Свежее задание «ЧТО ПРОВЕРИТЬ» из последних ответов GPT (за 24 ч)."""
    try:
        conn = create_connection(str(config.DB_PATH))
        rows = conn.execute(
            "SELECT ts, answer FROM advisor_qa WHERE ticker = ? "
            "ORDER BY ts DESC LIMIT 5", (str(ticker).upper(),)).fetchall()
        conn.close()
    except Exception:  # noqa: BLE001 — обучалка не должна ломать совет
        return None
    now = datetime.now(timezone.utc)
    for ts, ans in rows:
        try:
            if now - datetime.fromisoformat(str(ts)) > timedelta(hours=24):
                break   # строки отсортированы свежими сверху — дальше старьё
        except ValueError:
            continue
        m = re.search(r"ЧТО ПРОВЕРИТЬ:\s*(.+)", ans or "", re.IGNORECASE)
        if m and m.group(1).strip():
            return m.group(1).strip()[:200]
    return None


def _gpt_corridor_for(ticker: str) -> str | None:
    """Свежий «НОВОСТНОЙ КОРИДОР» из ответов GPT (за 24 ч) — связь выбросов
    с новостями (запрос владельца 29.12: «новости+математика+оценка GPT —
    почему так могло сыграть, для журнала и анализа»). Локальная модель
    получает его как контекст: новости объясняют резкие движения истории."""
    try:
        conn = create_connection(str(config.DB_PATH))
        rows = conn.execute(
            "SELECT ts, answer FROM advisor_qa WHERE ticker = ? "
            "ORDER BY ts DESC LIMIT 5", (str(ticker).upper(),)).fetchall()
        conn.close()
    except Exception:  # noqa: BLE001
        return None
    now = datetime.now(timezone.utc)
    for ts, ans in rows:
        try:
            if now - datetime.fromisoformat(str(ts)) > timedelta(hours=24):
                break
        except ValueError:
            continue
        m = re.search(r"НОВОСТНОЙ КОРИДОР:\s*(.+?)(?:\n[A-ZА-ЯЁ]{2,}|\Z)",
                      ans or "", re.IGNORECASE | re.DOTALL)
        if m and m.group(1).strip():
            return re.sub(r"\s+", " ", m.group(1)).strip()[:300]
    return None


# 3-ЛЕТНЯЯ ВЫЖИМКА ДЛЯ ВОПРОСА GPT (волна 27, владелец 30.12: «прокинь 3 года
# в вопрос до покупки») — кэш на тикер, история меняется раз в день
_DEPTH_CTX: dict[str, tuple[float, dict]] = {}
_DEPTH_CTX_TTL = 6 * 3600.0


def _depth_ctx(ticker: str) -> dict:
    """Короткая выжимка 3-летней истории бумаги для вопроса GPT до сделки.

    Возвращает {"season": "...текущий месяц за 3 года...", "depth3y": "...коридор,
    доходность, просадка, по годам..."}; при нехватке истории — пустой dict.
    Кэш 6 часов: свечи дневные, считать каждый прогон незачем.
    """
    key = str(ticker).upper()
    hit = _DEPTH_CTX.get(key)
    if hit and _time.time() - hit[0] < _DEPTH_CTX_TTL:
        return hit[1]
    out: dict = {}
    try:
        candles, _src = collect_history(_fetch_candles, key, days=1095)
        if len(candles) >= 60:
            st = depth_analysis(candles)
            if not st.get("error"):
                cur_month = datetime.now().month
                row = st.get("current_month_stat") or {}
                if row.get("years"):
                    out["season"] = (f"месяц {cur_month:02d} за 3 года: средняя "
                                     f"{row.get('avg_%')}%, винрейт "
                                     f"{row.get('win_rate_%')}% "
                                     f"({row.get('years')} лет наблюдений)")
                rng = st.get("range_3y") or {}
                yrs = st.get("years") or []
                yr_line = ", ".join(
                    f"{y.get('year')}: {y.get('return_%')}%"
                    for y in yrs if y.get("return_%") is not None)
                out["depth3y"] = (
                    f"коридор 3 года {rng.get('low')}–{rng.get('high')} ₽ "
                    f"(текущая цена в {rng.get('position_%')}% диапазона), "
                    f"за 3 года {st.get('total_return_%')}%, макс. просадка "
                    f"{st.get('max_dd_%')}%, волатильность {st.get('vol_annual_%')}%"
                    + (f", по годам: {yr_line}" if yr_line else ""))
    except Exception as exc:  # noqa: BLE001 — история не блокирует сделку
        log.info("depth-контекст %s: %s", key, exc)
    _DEPTH_CTX[key] = (_time.time(), out)
    return out


def _gpt_consult(ticker: str, action: str, adv: dict,
                 regime: str | None, background: bool = False) -> dict | None:
    """Симбиоз перед сделкой автопилота: локальная модель задаёт платному GPT
    ПОЛНЫЙ вопрос (цена, динамика, позиция, новости, картина мира) и ждёт
    вердикт. Ответ GPT («60% правды») сохраняется в advisor_qa — локальная
    модель учится на нём.
    30.12 (владелец: «всегда спрашивай GPT»): боевой вопрос задаётся ЗАНОВО
    на каждом прогоне — кулдауна и кэша нет. Пауза только после СБОЯ Merlin
    (ретрай-кулдаун 15 минут в памяти).
    background=True — консультация для САМООБУЧЕНИЯ (сделка уже исполнена):
    не ждёт своей очереди в окне Merlin — GPT занят боевым вопросом, уйдём
    в следующий прогон.
    None — GPT недоступен (нет браузера/логина): торгуем по локальному решению.
    КАЖДАЯ причина молчания пишется в ленту GPT и журнал агента (30.12:
    «в журнале нет ни запроса, ни ответа — и непонятно почему»): молчаливый
    скип выглядит как поломка. Троттлинг — раз в 10 минут на причину.
    """
    if not config.GPT_ADVISOR_ENABLED:
        _gpt_log_skip("GPT_ADVISOR_ENABLED выключен в Настройках — вопросы GPT "
                      "не отправляются. Включи тумблер на вкладке Настройки.")
        return None
    if not gpt_advisor.available():
        _gpt_log_skip("Selenium не установлен — платный GPT недоступен.")
        return None
    if (not gpt_advisor.status().get("logged_in")
            and not gpt_advisor.ensure_connected()):
        _gpt_log_skip("GPT не подключён (окно Merlin закрыто или вход слетел) — "
                      "вопросы не отправляются. Вкладка 🧠 GPT → «Подключить GPT».")
        return None
    pos = adv.get("position") or {}
    tone_n = adv.get("news_tone") or 0
    market_conf = _market_situation_score(tone_n, regime,
                                          news_count=int(adv.get("news_count") or 0))
    key = f"{str(ticker).upper()}|{action}"
    # 30.12 (владелец: «обязательно всегда задавай промпт и спрашивай у GPT
    # платного»): боевой вопрос задаётся ЗАНОВО на каждом прогоне — никакого
    # 3-часового кулдауна и ответов из кэша. Единственная пауза — 15 минут
    # после СБОЯ Merlin (ретрай-кулдаун), чтобы не долбить упавшее окно.
    err_ts = _GPT_ERR_TS.get(key)
    if err_ts and _time.time() - err_ts < GPT_ERR_COOLDOWN_S:
        _gpt_log_skip(f"Merlin отказал по {ticker} {action} — пауза 15 минут "
                      "до ретрая, вопрос сейчас не отправляется.")
        return None   # Merlin только что отказался — ждём ретрая
    # СВЕЖИЙ ОТВЕТ ЕСТЬ — НЕ СПРАШИВАЕМ ЗАНОВО (анти-дубль, см. блок выше):
    # по этой паре GPT отвечал меньше часа назад, вердикт ещё живой
    prev = _GPT_ASKED.get(key)
    if prev and prev.get("verdict") and _time.time() - float(prev.get("ts", 0)) < GPT_ASK_COOLDOWN_S:
        age = int((_time.time() - float(prev["ts"])) / 60)
        _gpt_log_skip(f"по {ticker} {action} GPT уже отвечал {age} мин назад "
                      f"({prev['verdict']} {prev.get('conf')}%) — использую тот "
                      "вердикт, заново не спрашиваю")
        return {"verdict": prev["verdict"], "confidence": prev.get("conf"),
                "stop": prev.get("stop"), "take": prev.get("take"),
                "answer": prev.get("answer"), "market_conf": market_conf,
                "cached": True}
    pos = adv.get("position") or {}
    ctx = {
        "price": adv.get("price"),
        "rsi": adv.get("rsi"),
        "day_change": adv.get("day_change"),
        "month_change": adv.get("month_change"),
        "volume": adv.get("volume"),
        "ma10": adv.get("ma10"),
        "regime": regime or "не определён",
        # РЕЖИМ ТОРГОВЛИ (волна 25): GPT должен знать горизонт сделки
        "mode": agent.mode_params()["title"],
        "mode_desc": agent.mode_params()["desc"],
        "news_tone": ("нейтральный" if tone_n == 0 else
                      ("позитивный" if tone_n > 0 else "негативный")),
        "position": (f"{pos.get('lots')} лот(ов), плавающий PnL {pos.get('pnl')} ₽"
                     if pos else "позиции в портфеле нет"),
        "news_items": [],
        "local_verdict": action,
        "local_conf": adv.get("confidence"),
        # логика локальной модели — в вопрос: GPT отвечает не на сухие цифры,
        # а на рассуждение модели (вопрос модели рождает новый вопрос)
        "local_reason": adv.get("reason"),
    }
    # НОВОСТИ по бумаге — в вопрос (просьба владельца: «интересуйся новостями,
    # как компания справляется», а не сухой вопрос по цифрам; 30.12: новостей
    # в вопросе стало больше — 6 по бумаге и 8 мировых)
    try:
        items = fetch_news(feeds=_parse_feeds())
        lines, _tone = digest_for_ticker(items, ticker, hours=24)
        ctx["news_items"] = [str(x) for x in lines[:6]]
    except Exception:  # noqa: BLE001 — новости не блокируют сделку
        pass
    # КАРТИНА МИРА (просьба владельца 29.12: «GPT должен сам подумать —
    # проанализировать новости в мире»): макро/мировая лента ЦБ-Ъ-ТАСС-РИА
    try:
        econ = econ_digest(hours=24, max_items=40)
        ctx["world_news"] = [
            f"{it.get('theme', '')}: {it.get('title', '')[:160]}"
            for it in (econ.get("items") or [])[:8]]
    except Exception:  # noqa: BLE001 — макро-лента не блокирует сделку
        pass
    # СЕЗОННОСТЬ (3 ГОДА) + 3-ЛЕТНИЙ КОНТЕКСТ — из _depth_ctx с кэшем 6 ч
    # (волна 27: раньше сезонность считалась по 120 свечам ≈ 4 месяца, а
    # подписывалась «3 года»; теперь честные 3 года ДО сделки, не только после)
    try:
        dctx = _depth_ctx(ticker)
        if dctx.get("season"):
            ctx["season"] = dctx["season"]
        if dctx.get("depth3y"):
            ctx["depth3y"] = dctx["depth3y"]
    except Exception:  # noqa: BLE001 — история не блокирует сделку
        pass
    # ПРОГНОЗНЫЙ КОНУС на 3 дня — короткое окно, калибровка по журналу
    try:
        candles, _src = _fetch_candles(ticker, 120)
        if len(candles) >= 30:
            cal = None
            try:
                _conn2 = create_connection(str(config.DB_PATH))
                cal = calibration_for(_conn2, ticker) if _conn2 else None
                _conn2.close()
            except Exception:  # noqa: BLE001
                cal = None
            cal = cal or {"band_mult": 1.0, "drift_scale": 1.0}
            fc = forecast_cone(candles, horizon=3, fit_days=60,
                               band_mult=cal.get("band_mult", 1.0),
                               drift_scale=cal.get("drift_scale", 1.0))
            if fc and fc.get("points"):
                p = fc["points"][-1]
                ctx["forecast"] = (f"центр {p['center']} ₽, коридор "
                                   f"[{p['lower']} … {p['upper']}] ₽ "
                                   f"(инерция {fc.get('trend', '—')}, "
                                   f"за 3 дня {fc.get('change_5d_%', '—')}%/5д)")
    except Exception:  # noqa: BLE001 — история не блокирует сделку
        pass
    # прошлые мнения GPT — в вопрос (GPT помнит, что сам советовал раньше)
    try:
        conn = create_connection(str(config.DB_PATH))
        ctx["gpt_opinions"] = [
            f"{o['ts'][:10]}: {o['verdict'] or '—'} — {(o['answer'] or '').strip()[:150]}"
            for o in gpt_advisor.recent_opinions(conn, ticker, limit=3)]
        conn.close()
    except Exception:  # noqa: BLE001
        ctx["gpt_opinions"] = []
    try:
        question = gpt_advisor.build_question(ticker, action, ctx)
        answer = None
        # 2 попытки: Merlin бывает занят предыдущим ответом («element not
        # interactable») — пауза и повтор почти всегда спасают
        for attempt in range(2):
            try:
                # один вопрос в окно Merlin за раз: фоновая обучалка
                # (background=True) не встаёт в очередь за боевым вопросом
                answer = gpt_advisor.ask(question, timeout=240,
                                         wait_lock=not background)
                break
            except RuntimeError as exc:
                if "занят" in str(exc):
                    raise   # окно занято другим вопросом — ретрай не поможет
                if attempt == 0:
                    log.warning("GPT consult %s: %s — повтор через 20с", ticker, exc)
                    _time.sleep(20)
                else:
                    raise
        verdict, conf = gpt_advisor.parse_verdict(answer or "")
        stop_l, take_l = gpt_advisor.parse_levels(answer or "")
        # ЗАДАНИЕ ДЛЯ ЛОКАЛЬНОЙ МОДЕЛИ (самообучение): строка «ЧТО ПРОВЕРИТЬ»
        # сохраняется вместе с ответом в advisor_qa — _gpt_task_for достанет
        try:
            conn = create_connection(str(config.DB_PATH))
            gpt_advisor.save_qa(conn, ticker, question, answer or "", verdict, conf)
            conn.close()
        except Exception:  # noqa: BLE001 — журнал не критичен
            pass
        _GPT_ERR_TS.pop(key, None)   # успех — короткий ретрай-кулдаун не нужен
        # запомнить ответ на час (анти-дубль вопросов) — переживает рестарт
        try:
            _gpt_asked_save(key, {"ts": _time.time(), "verdict": verdict,
                                  "conf": conf, "stop": stop_l, "take": take_l,
                                  "answer": answer})
        except Exception:  # noqa: BLE001 — кэш не роняет сделку
            pass
        return {"verdict": verdict, "confidence": conf,
                "stop": stop_l, "take": take_l, "answer": answer,
                "market_conf": market_conf}
    except Exception as exc:  # noqa: BLE001 — GPT капризничает, не блокируем
        # ОШИБКА ≠ УСПЕХ (разбор Gemini 29.12): сбою — короткий ретрай-кулдаун
        # 15 минут, а не 3 часа; после ответа бумага «остынет» по БД сама
        _GPT_ERR_TS[key] = _time.time()
        # 31.12 (владелец: «по журналу посмотри, почему совет не удался»):
        # в ленте был только кулдаун-скип, а САМА причина падения — нигде.
        # Реальный текст исключения — прямо в журнал GPT.
        _gpt_log_skip(f"по {ticker} {action} Merlin упал: {exc}")
        return {"error": str(exc)}


def _market_session_now() -> tuple[bool, str]:
    """Открыта ли сейчас торговая сессия MOEX (по часам МСК).

    ЧАСЫ БИРЖИ (жалоба владельца 29.12: «купили РусГидро, продать не смогли,
    когда выросли — к понедельнику уже упали»): заявка, отправленная вне
    сессии, повиснет до открытия и исполнится по непредсказуемой цене —
    микроколебания так не ловят. Основная сессия: будни 09:50–18:50 МСК
    (аукцион открытия + торги), вечерняя: 19:05–23:50. Праздники не
    распознаём — их поймает get_trading_status в исполнителе ордеров.
    """
    msk = datetime.now(timezone.utc) + timedelta(hours=3)
    wd = msk.weekday()
    hm = msk.hour * 100 + msk.minute
    if wd >= 5:
        return False, "выходной — торги откроются в понедельник 09:50 МСК"
    if 950 <= hm < 1850:
        return True, "основная сессия"
    if 1905 <= hm <= 2350:
        return True, "вечерняя сессия"
    return False, ("рынок закрыт — будни 09:50–18:50 и 19:05–23:50 МСК")


def _late_session_block_for_mode(mode: str, wd: int, hm: int) -> str | None:
    """Правила «когда не покупать» для конкретного режима (волна 25).

    day  — урок HYDR целиком: поздняя пятница и вечер сессии закрыты;
    week — пятница закрыта ВЕСЬ день (купленное в пятницу приедет через
           выходные с гэпом, а горизонт позиции и так 5 дней);
    month — время недели не важно: тейку не надо успевать «сегодня»,
           горизонт месяц, гэп понедельника — шум.
    Возвращает текст причины для скипа BUY или None — покупать можно.
    SELL не блокирует: продавать в позднюю сессию как раз НУЖНО.
    """
    mp = agent.MODES.get(mode, agent.MODES["day"])
    if mp.get("no_friday_buy") and wd == 4:
        return ("режим «недельный свинг»: пятница — день фиксации прибыли, "
                "покупок нет (купленное в пятницу едет через выходные)")
    if not mp.get("late_session_block"):
        return None
    if wd == 4 and hm >= 1700:
        return ("поздняя пятница: до выходных тейк не успеет исполниться — "
                "новые покупки не открываем (урок РусГидро: купили в пятницу "
                "вечером, продать рост не успели, к понедельнику −24%)")
    if hm >= 1800:
        return ("меньше часа до закрытия сессии: тейк может не исполниться "
                "сегодня — новые покупки не открываем (урок РусГидро)")
    return None


def _late_session_block() -> str | None:
    """Урок HYDR (жалоба владельца 29.12): «купили в пятницу вечером, не смогли
    продать, когда было +8, к понедельнику докатилось до −24». В конце недели
    и конце сессии новые покупки не имеет смысла открывать — правила зависят
    от торгового режима (волна 25, см. _late_session_block_for_mode).
    """
    msk = datetime.now(timezone.utc) + timedelta(hours=3)
    return _late_session_block_for_mode(
        agent.current_mode(), msk.weekday(), msk.hour * 100 + msk.minute)


def _position_age_hours(ticker: str) -> float | None:
    """Сколько часов назад открыта позиция — по последней BUY-сделке.

    Для режимного лимита удержания (day ≤ 24 ч, week ≤ 5 дней, month ≤ 31).
    31.12 (нашёл в живом журнале): читали таблицу deals, которую пополняет
    ТОЛЬКО журнал гипотетических решений /api/analyze — реальные сделки
    автопилота и ручника живут в agent_trades, поэтому возраст всегда был
    None и принудительная продажа по лимиту режима не срабатывала никогда.
    Наивное время в agent_trades считаем московским.
    """
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            row = conn.execute(
                "SELECT ts FROM agent_trades WHERE ticker=? AND action='BUY' "
                "ORDER BY id DESC LIMIT 1", (str(ticker),)).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        dt = str(row[0]).strip().replace("T", " ")[:19]
        try:
            ts = datetime.strptime(dt, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            ts = datetime.fromisoformat(str(row[0]).strip().replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone(timedelta(hours=3)))
        return max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 3600.0)
    except Exception:  # noqa: BLE001 — возраст позиции не роняет торговлю
        return None


def _safe_lot(ticker: str) -> int:
    """Размер лота бумаги (для бюджета покупки); сбой справочника = 1."""
    try:
        inst = _client().get_instrument_by_ticker(ticker)
        return int(inst.get("lot") or 1)
    except Exception:  # noqa: BLE001 — справочник не блокирует торговлю
        return 1


def _gpt_gate(ticker: str, act: str, adv: dict, entry: dict,
              learning: list) -> str | None:
    """Симбиоз-гейт GPT перед сделкой (волна 22, разбор Gemini).

    Жалоба владельца 29.12: «одни и те же вопросы GPT по кругу каждые
    5 минут» + «программа не должна тормозить сама себя». Правила:
    (1) GPT зовём только когда сделка реально рассматривается (BUY ≥60 /
    SELL-позиции ≥50); (2) только в ЗОНЕ СОМНЕНИЯ — уверенное решение
    локальной модели (≥75) исполняется сразу, а вопрос GPT уходит ФОНОМ
    после исполнения (самообучение не отключается на главных сделках).
    Возвращает None (GPT не против / консульт не нужен) или «GPT против».
    Уверенность в adv может быть пересчитана (голоса 1:1:1).
    """
    conf = int(adv.get("confidence") or 0)
    # порог BUY берётся из активного режима (волна 25): day=60, week=65, month=70
    conf_min = int(agent.mode_params()["conf_min"])
    actionable = ((act == "BUY" and adv.get("kind") == "buy" and conf >= conf_min)
                  or (act == "SELL" and adv.get("kind") == "have"
                      and conf >= 50))
    if not actionable or adv.get("advice_source") == "gpt":
        return None   # решение, принятое самим GPT (Ollama была недоступна),
    uncertain = conf < 75
    if not uncertain:
        # сделка уверенная — GPT спрошаем фоном, после исполнения
        learning.append((ticker, act, dict(adv)))
        return None
    consult = _gpt_consult(ticker, act, adv, entry.get("market_trend"))
    if consult and consult.get("error"):
        adv["gpt_error"] = consult["error"]
        return None
    if not (consult and consult.get("verdict")):
        return None
    adv["gpt_verdict"] = consult["verdict"]
    adv["gpt_confidence"] = consult["confidence"]
    adv["gpt_opinion"] = consult["answer"][:300]
    # уровни СТОП/ТЕЙК от GPT — в совет: EV-гейт считает по ним
    # (валидность: стоп ниже цены, тейк выше — иначе мусор игнорируем)
    try:
        px = float(adv.get("price") or 0)
        gs, gt = consult.get("stop"), consult.get("take")
        if px > 0 and gs and 0 < float(gs) < px:
            adv["stop_loss_price"] = float(gs)
        if px > 0 and gt and float(gt) > px:
            adv["take_profit_price"] = float(gt)
    except (TypeError, ValueError):
        pass
    if consult["verdict"] != act:
        return "GPT против"
    if consult["confidence"] is not None:
        # итог 1:1:1 (владелец 28.12): математика + рынок/новости + GPT
        mk = int(consult.get("market_conf") or 50)
        conf = int(round((conf + mk + consult["confidence"]) / 3))
        adv["confidence"] = conf
        adv["reason"] = (str(adv.get("reason") or "")
                         + f" [голоса: техника+рынок {mk}, "
                           f"GPT {consult['confidence']}%]")
    return None


def _agent_auto_execute(entry: dict) -> list:
    """Автоторговля: исполняет советы последнего прогона.

    ВОЛНА 23 (аддитивный патч, не ломая волну 22): ЧАСЫ БИРЖИ — вне торговой
    сессии сделок нет вовсе (жалоба владельца: «купили РусГидро, продать не
    смогли, когда выросли» — заявка вне сессии висит до открытия); ДВА
    ПРОХОДА — сначала все SELL (выручка сразу пополняет бюджет прогона),
    затем ВСЁ свободное money распределяется между лучшими BUY по индексу
    ожидаемой выручки (profit_score), а не «1 покупка за прогон».

    Предохранители: BUY только confidence>=60, не больше 5 открытых позиций;
    SELL — уверенные (≥50). ЗАЩИТА ОТ КОМИССИОННОГО ЧЕРНА: кассовые/валютные
    бумаги не покупаются, бумага с ошибкой брокера (30052 и т.п.) уходит в
    чёрный список на 7 дней, сделка с ожидаемой доходностью ниже круглых
    издержек (~1.1%) не открывается вовсе.
    СИМБИОЗ: в зоне сомнения (conf < 75) сделку согласовывает платный GPT
    (_gpt_gate); при conf ≥ 75 сделка не тормозится, а вопрос GPT уходит
    фоном на самообучение (ответ оседает в advisor_qa).
    """
    executions: list = []
    learning: list[tuple[str, str, dict]] = []
    open_positions = len([p for p in entry.get("positions", []) if p.get("ticker")])
    # ТОРГОВЫЙ РЕЖИМ (волна 25): пороги уверенности и правила времени — свои
    # у каждого режима (day/week/month), переключается в UI автоторговля
    mode = agent.current_mode()
    mp = agent.mode_params()
    # ШКАЛА РИСКОВ (слайдер 31.12): сдвиг порога, лимиты позиций/сделок,
    # EV-гейт, GPT-вето, перемотка — из профиля уровня 0..100
    rp = risk_profile.profile(agent.current_risk_level())
    conf_min = max(40, int(mp["conf_min"]) + int(rp["conf_min_shift"]))

    # --- ЧАСЫ БИРЖИ: вне сессии не торгуем ---
    session_open, session_txt = _market_session_now()
    if not session_open:
        for adv in entry.get("advice", []):
            act0 = str(adv.get("action", "")).upper()
            if act0 in ("BUY", "SELL"):
                executions.append({
                    "ticker": str(adv.get("ticker") or ""), "action": act0,
                    "skipped": f"рынок закрыт ({session_txt}) — сделку "
                               f"рассмотрим в ближайшей сессии"})
        return executions

    # бюджет прогона: свободный кэш счёта на старте; продажи его пополняют
    remaining_cash = float(entry.get("cash") or 0.0)

    # --- ПРОХОД 1: SELL — сначала освобождаем деньги ---
    for adv in entry.get("advice", []):
        if len(executions) >= int(rp["max_sells_per_run"]):
            break  # лимит сделок за прогон (шкала рисков)
        act = str(adv.get("action", "")).upper()
        ticker = adv.get("ticker", "")
        if not ticker or act != "SELL" or adv.get("kind") != "have":
            continue
        if (adv.get("confidence") or 0) < 50:
            continue   # неуверенная продажа — тихо держим
        veto = (_gpt_gate(ticker, act, adv, entry, learning)
                if rp["gpt_veto"] else None)
        if veto:
            executions.append({"ticker": ticker, "action": "SELL",
                               "skipped": veto,
                               "gpt_verdict": adv.get("gpt_verdict"),
                               "gpt_opinion": str(adv.get("gpt_opinion") or "")[:200]})
            continue
        block_reason = _auto_blocked(ticker)
        if block_reason:
            executions.append({
                "ticker": ticker, "action": "SELL",
                "skipped": f"в чёрном списке на 7 дней: {block_reason}"})
            continue
        try:
            res = _execute_advice(ticker, "SELL", advice=adv, source="auto")
            executions.append(res)
            # продано успешно — бумаге нужен перерыв (анти-перемотка),
            # а выручка сразу в бюджет покупок этого прогона (волна 23)
            sold_orders = (res.get("orders") or []) if isinstance(res, dict) else []
            # факт продажи = только исполненный market_sell (30.12: неоколненная
            # лимитка/зависшая заявка фактом не считается)
            if any(o.get("type") == "market_sell" for o in sold_orders):
                _mark_sold(ticker)
                # 31.12: выручка = цена ЗА ШТУКУ × лоты × размер лота —
                # без множителя лота (SBER=10) в кассу падала 1/10 суммы
                for o in sold_orders:
                    if o.get("type") == "market_sell" and o.get("price"):
                        remaining_cash += (float(o["price"])
                                           * float(o.get("lots") or 0)
                                           * _safe_lot(ticker)
                                           * (1.0 - FEE_PCT))
        except (TinkoffError, HTTPException) as exc:
            err = str(getattr(exc, "detail", exc))
            _maybe_block_from_error(ticker, err)
            executions.append({"ticker": ticker, "action": "SELL", "error": err})

    # --- ПРОХОД 1б: ЛИМИТ УДЕРЖАНИЯ ПО РЕЖИМУ (волна 25) — позиция, живущая
    # дольше, чем положено режиму, продаётся принудительно, что бы ни говорила
    # модель: day — сделка дня не превращается в «купил и забыл» (урок HYDR:
    # просидели +8 до −24), week — 5 торговых дней, month — месяц.
    hold_limit = float(mp.get("max_holding_hours") or 0)
    if hold_limit > 0 and session_open:
        done_tickers = {str(e.get("ticker") or "") for e in executions}
        for adv in entry.get("advice", []):
            if len(executions) >= int(rp["max_sells_per_run"]):
                break
            act1 = str(adv.get("action", "")).upper()
            hold_t = str(adv.get("ticker") or "")
            if (not hold_t or adv.get("kind") != "have"
                    or act1 in ("SELL", "") or hold_t in done_tickers):
                continue
            age = _position_age_hours(hold_t)
            if age is None or age < hold_limit:
                continue
            try:
                res = _execute_advice(hold_t, "SELL", advice=adv, source="auto")
                if isinstance(res, dict):
                    res["forced_exit"] = (f"лимит удержания режима «{mp['title']}»: "
                                          f"позиция открыта {round(age)} ч назад "
                                          f"(лимит {int(hold_limit)} ч)")
                executions.append(res)
                sold_orders = (res.get("orders") or []) if isinstance(res, dict) else []
                if any(o.get("type") == "market_sell" for o in sold_orders):
                    _mark_sold(hold_t)
                    for o in sold_orders:
                        if o.get("type") == "market_sell" and o.get("price"):
                            remaining_cash += (float(o["price"])
                                               * float(o.get("lots") or 0)
                                               * _safe_lot(hold_t)
                                               * (1.0 - FEE_PCT))
            except (TinkoffError, HTTPException) as exc:
                err = str(getattr(exc, "detail", exc))
                _maybe_block_from_error(hold_t, err)
                executions.append({"ticker": hold_t, "action": "SELL",
                                   "error": err,
                                   "forced_exit": f"возраст {round(age)} ч > лимита"})

    # --- ПРОХОД 2: BUY — распределяем ВЕСЬ remaining_cash по profit_score ---
    approved: list[dict] = []
    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)
    # шкала рисков: справа (≥70) вечерние/пятничные покупки разрешены
    late_txt = (_late_session_block_for_mode(mode, msk_now.weekday(),
                                             msk_now.hour * 100 + msk_now.minute)
                if rp["late_session_block"] else None)
    for adv in entry.get("advice", []):
        if len(executions) >= int(rp["max_buys_per_run"]):
            break
        act = str(adv.get("action", "")).upper()
        ticker = adv.get("ticker", "")
        if not ticker or act != "BUY" or adv.get("kind") != "buy":
            continue
        if late_txt:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": f"{late_txt} — сигнал перенесём на следующий рабочий день",
                "confidence": int(adv.get("confidence") or 0)})
            continue
        conf = int(adv.get("confidence") or 0)
        if conf < conf_min:
            # причина скипа — В ЖУРНАЛ: «не покупает» должно быть объяснимо
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": (f"уверенность {conf} < {conf_min} "
                            f"(режим «{mp['title']}») — сигнал слабый"),
                "confidence": conf})
            continue
        if rp["max_positions"] is not None and open_positions >= int(rp["max_positions"]):
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": f"лимит позиций: максимум {rp['max_positions']} открытых "
                           f"(шкала рисков {rp['level']}/100)"})
            continue
        if str(ticker).upper() in NO_AUTOBUY_TICKERS:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": "кассовая/валютная бумага — автоторговля не покупает "
                           "(комиссия туда-обратно съест весь смысл)"})
            continue
        block_reason = _auto_blocked(ticker)
        if block_reason:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": f"в чёрном списке на 7 дней: {block_reason}"})
            continue
        cooldown = (_sold_recently(ticker, rp["sold_cooldown_hours"])
                    if rp["sold_cooldown_hours"] > 0 else None)
        if cooldown:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": cooldown})
            continue
        # БЮДЖЕТ: нечего спрашивать GPT про сделку, на которую нет денег
        px = float(adv.get("price") or 0)
        lot = _safe_lot(ticker) if px > 0 else 1
        lot_cost = px * lot * (1.0 + FEE_PCT)
        if lot_cost <= 0 or remaining_cash < lot_cost:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": (f"not_enough_cash: свободного кэша "
                            f"{round(remaining_cash, 2)} ₽ не хватает даже на "
                            f"1 лот (≈{round(lot_cost, 2)} ₽)"),
                "confidence": conf})
            continue
        # GPT-вето — один раз, ниже (гейтится шкалой рисков: справа ≥85 его нет)
        # МАТЕМАТИКА СДЕЛКИ: ожидаемая доходность должна окупить комиссию
        # туда-обратно (0.6%) + спред/проскальзывание (~0.5%). Урок 28.12:
        # агент покупал «уверенно» с малым потенциалом — минус за счёт комиссий.
        # ШКАЛА РИСКОВ: порог EV интерполируется (строгий 3% → баланс 1.5%),
        # справа (≥80) гейт снят вовсе; GPT-вето тоже по шкале.
        veto = (_gpt_gate(ticker, act, adv, entry, learning)
                if rp["gpt_veto"] else None)
        if veto:
            executions.append({"ticker": ticker, "action": "BUY",
                               "skipped": veto,
                               "gpt_verdict": adv.get("gpt_verdict"),
                               "gpt_opinion": str(adv.get("gpt_opinion") or "")[:200]})
            continue
        ev = _expected_value_pct(adv.get("price"), conf,
                                 adv.get("stop_loss_price"),
                                 adv.get("take_profit_price"))
        if rp["ev_gate"]:
            if ev is not None and ev < float(rp["ev_min_pct"]):
                executions.append({
                    "ticker": ticker, "action": "BUY",
                    "skipped": f"математика не сходится: ожидаемая доходность "
                               f"{round(ev * 100, 2)}% ниже порога "
                               f"~{round(rp['ev_min_pct'] * 100, 1)}% "
                               f"(издержки ~{round(MIN_EV_PCT * 100, 1)}% + запас "
                               f"на чистую прибыль "
                               f"{round((rp['ev_min_pct'] - MIN_EV_PCT) * 100, 1)}пп, "
                               f"стоп/тейк по совету; шкала рисков "
                               f"{rp['level']}/100)", "confidence": conf})
                continue
            if ev is None and conf < int(rp["ev_conf_floor"]):
                # стоп/тейк не заданы — окупаемость проверить нельзя, требуем
                # повышенную уверенность (по шкале: строгий 85 → баланс 75)
                executions.append({
                    "ticker": ticker, "action": "BUY",
                    "skipped": f"стоп/тейк не заданы, а уверенность < "
                               f"{rp['ev_conf_floor']} — окупаемость сделки "
                               f"проверить нельзя",
                    "confidence": conf})
                continue
        # ИНДЕКС ОЖИДАЕМОЙ ВЫРУЧКИ (волна 23): ожидаемый ход вверх в %
        # (тейк тех-карты; нет тейка — размах ATR%) минус двойная комиссия,
        # взвешенный уверенности. Деньги идут к самым доходным и надёжным.
        try:
            take = float(adv.get("take_profit_price") or 0)
        except (TypeError, ValueError):
            take = 0.0
        if px > 0 and take > px:
            upside = (take / px - 1.0) * 100.0
        else:
            atr = adv.get("atr_pct")
            try:
                upside = float(atr) if atr else 2.0   # консервативно: 2% хода
            except (TypeError, ValueError):
                upside = 2.0
        adv["expected_upside_pct"] = round(upside, 2)
        # Чистая прибыль: ход минус две комиссии минус НДФЛ с прибыли (урок
        # владельца: «учти не только комиссию, но и налог на прибыль»).
        gain_pct = upside - 2 * FEE_PCT * 100
        adv["profit_score"] = round(
            max(gain_pct - ndfl_pct_on_gain(gain_pct), 0.5) * conf / 100.0, 2)
        approved.append(adv)

    executed_tickers: set[str] = set()

    def _buy(adv: dict, lots: int) -> bool:
        """Покупка N лотов; успех пополняет учёт позиций и возвращает True."""
        nonlocal open_positions
        try:
            res = _execute_advice(str(adv["ticker"]), "BUY", advice=adv,
                                  source="auto", lots=lots)
        except (TinkoffError, HTTPException) as exc:
            err = str(getattr(exc, "detail", exc))
            _maybe_block_from_error(str(adv["ticker"]), err)
            executions.append({"ticker": adv["ticker"], "action": "BUY",
                               "error": err})
            return False
        if isinstance(res, dict):
            res.setdefault("lots", lots)
            res.setdefault("profit_score", adv.get("profit_score"))
            res.setdefault("expected_upside_pct", adv.get("expected_upside_pct"))
        executions.append(res)
        if isinstance(res, dict) and not res.get("skipped"):
            executed_tickers.add(str(adv["ticker"]))
            open_positions += 1
            return True
        return False

    if approved:
        total_score = sum(a["profit_score"] for a in approved)
        if total_score <= 0:
            for a in approved:
                a["profit_score"] = 1.0
            total_score = float(len(approved))
        # ПРОХОД 2а: доля кассы пропорционально profit_score (лимит
        # концентрации: одна бумага ≤90%, две ≤55%, три+ ≤40% кэша;
        # шкала рисков интерполирует эти капы: строгий скромнее, справа шире)
        share_cap = {1: float(rp["share_cap_single"]),
                     2: float(rp["share_cap_two"])}.get(
            len(approved), float(rp["share_cap_many"]))
        for adv in sorted(approved, key=lambda a: -a["profit_score"]):
            # отказ брокера в этом же прогоне (30049/30051/90002) — второй ордер
            # не шлём: _maybe_block_from_error уже поставил бумагу в блок,
            # а ПРОХОД 2б шёл бы в тот же отказ (урок 31.12: LEAS дважды)
            if _auto_blocked(str(adv["ticker"])):
                continue
            px = float(adv.get("price") or 0)
            lot = _safe_lot(str(adv["ticker"])) if px > 0 else 1
            lot_cost = px * lot * (1.0 + FEE_PCT)
            if lot_cost <= 0:
                continue
            budget = remaining_cash * min(share_cap,
                                          adv["profit_score"] / total_score)
            lots = int(budget // lot_cost)
            # потолок по риску (как в _execute_advice): стоп валиден — риск
            # лота ограничивает размер, явные лоты минуют авторасчёт
            try:
                stop_f = float(adv.get("stop_loss_price") or 0)
            except (TypeError, ValueError):
                stop_f = 0.0
            if lots >= 1 and 0 < stop_f < px:
                risk_per_lot = (px - stop_f) * lot
                if risk_per_lot > 0:
                    # потолок риска на сделку × множитель шкалы рисков
                    # (строгий 0.6×, баланс 1×, без рамок 3×)
                    lots = min(lots, int(config.MAX_RISK_PER_TRADE_RUB
                                         * float(rp["risk_per_trade_mult"])
                                         // risk_per_lot))
            if lots >= 1 and _buy(adv, lots):
                remaining_cash -= lots * lot_cost
        # ПРОХОД 2б: добивка остатка — кэш, не влезший в дорогие лоты,
        # разбирают по очереди убывания profit_score (в т.ч. докупкой уже
        # купленной бумаги), пока не останется меньше самого дешёвого лота
        # (владелец 29.12: «распределяй весь бюджет на максимальную выручку»)
        for adv in sorted(approved, key=lambda a: -a["profit_score"]):
            if _auto_blocked(str(adv["ticker"])):
                continue
            px = float(adv.get("price") or 0)
            lot = _safe_lot(str(adv["ticker"])) if px > 0 else 1
            lot_cost = px * lot * (1.0 + FEE_PCT)
            if lot_cost <= 0 or remaining_cash < lot_cost:
                continue
            lots2 = int(remaining_cash // lot_cost)
            if lots2 >= 1 and _buy(adv, lots2):
                remaining_cash -= lots2 * lot_cost
        # одобренные, но так и не купленные — денег реально не хватило
        for adv in approved:
            if str(adv["ticker"]) not in executed_tickers and not any(
                    e.get("ticker") == adv["ticker"] and e.get("error")
                    for e in executions):
                px = float(adv.get("price") or 0)
                lot = _safe_lot(str(adv["ticker"])) if px > 0 else 1
                lot_cost = px * lot * (1.0 + FEE_PCT)
                executions.append({
                    "ticker": adv["ticker"], "action": "BUY",
                    "skipped": (f"not_enough_cash: свободного кэша "
                                f"{round(remaining_cash, 2)} ₽ не хватает даже на "
                                f"1 лот (≈{round(lot_cost, 2)} ₽)"),
                    "confidence": adv.get("confidence"),
                    "profit_score": adv.get("profit_score")})

    # ФОНОВОЕ САМООБУЧЕНИЕ (не тормозит цикл): daemon-потоки по 2 самым
    # приоритетным бумагам — мнение GPT и «ЧТО ПРОВЕРИТЬ» лягут в advisor_qa
    # и подхватятся следующими прогонами локальной модели
    for l_ticker, l_act, l_adv in learning[:2]:
        threading.Thread(
            target=_gpt_background_consult,
            args=(l_ticker, l_act, l_adv, entry.get("market_trend")),
            daemon=True, name=f"gpt-learn-{l_ticker}").start()
    # РАЗБОР ИСТОРИИ ПО СДЕЛКЕ (урок владельца 29.12: «нужно понимать
    # новостной коридор — почему так могло сыграть»): по первой исполненной
    # сделке фоном отдаём 3-летнюю историю в GPT — вывод падает в advisor_qa
    executed = [e for e in executions
                if not e.get("skipped") and e.get("action") in ("BUY", "SELL")]
    if executed:
        threading.Thread(
            target=_gpt_history_review,
            args=(executed[0]["ticker"],), daemon=True,
            name=f"gpt-history-{executed[0]['ticker']}").start()
    return executions


def _gpt_history_review(ticker: str) -> None:
    """Фоновый разбор «история 3 года → GPT» для журнала автоторговли.
    Тот же вопрос, что и кнопка на «Аналитике»: коридор, выбросы, сезонность
    + новости → структурированное мнение GPT с «новостным коридором»."""
    try:
        candles, _src = _fetch_candles(ticker, 1095)
        stats = depth_analysis(candles)
        if stats.get("error"):
            return
        stats["ticker"] = ticker
        stats["price"] = stats.get("price")
        news_items: list[str] = []
        try:
            items = fetch_news(feeds=_parse_feeds())
            news_items, _tone = digest_for_ticker(items, ticker, hours=24)
        except Exception:  # noqa: BLE001
            pass
        world_news: list[str] = []
        try:
            econ = econ_digest(hours=24, max_items=40)
            world_news = [f"{it.get('theme', '')}: {it.get('title', '')[:160]}"
                          for it in (econ.get("items") or [])[:5]]
        except Exception:  # noqa: BLE001
            pass
        if not (gpt_advisor.available()
                and gpt_advisor.status().get("logged_in")):
            _gpt_log_skip("фон-разбор истории: GPT не подключён — вопрос "
                          "не отправлен (вкладка 🧠 GPT → «Подключить GPT»).")
            return
        question = gpt_advisor.build_history_question(ticker, stats,
                                                      news_items, world_news)
        answer = gpt_advisor.ask(question, timeout=240)
        verdict, conf = gpt_advisor.parse_verdict(answer or "")
        conn = create_connection(str(config.DB_PATH))
        try:
            gpt_advisor.save_qa(conn, ticker, question, answer or "",
                                verdict, conf)
        finally:
            conn.close()
        log.info("фон-разбор истории %s: вердикт %s (%s)", ticker, verdict, conf)
    except Exception as exc:  # noqa: BLE001 — обучалка не роняет поток
        try:
            log.warning("фон-разбор истории %s: %s", ticker, exc)
        except Exception:  # noqa: BLE001
            pass


def _gpt_background_consult(ticker: str, action: str, adv: dict,
                            regime: str | None) -> None:
    """Консультация GPT для САМООБУЧЕНИЯ по уже исполненной сделке (фон).
    Ошибки только в журнал — торговле они не мешают."""
    try:
        _gpt_consult(ticker, action, adv, regime, background=True)
    except Exception as exc:  # noqa: BLE001 — обучалка не роняет поток
        try:
            log.warning("фон-консультация GPT %s: %s", ticker, exc)
        except Exception:  # noqa: BLE001
            pass


agent.set_auto_executor(_agent_auto_execute)


class AgentScheduleIn(BaseModel):
    enabled: bool
    interval_min: int = 60


@app.get("/api/agent/status")
def agent_status() -> dict:
    """Состояние автопилота: включён, интервал, идёт ли прогон, последний запуск."""
    return agent.status()


@app.post("/api/agent/run")
def agent_run() -> dict:
    """Разовый прогон автопилота прямо сейчас (в фоне)."""
    return agent.run_now()


@app.post("/api/agent/full-scan")
def agent_full_scan() -> dict:
    """⚡ Большой прогон по кнопке (владелец 31.12): полный скан всей биржи
    с нуля, минуя кэш выборки. Для случаев «убрал бумагу из чёрного списка /
    дал доступ — не жду до 2 часов, пересобираем рынок сейчас»."""
    global _FORCE_FULL_SCAN
    _FORCE_FULL_SCAN = True
    agent._log_act("wake", "⚡ БОЛЬШОЙ ПРОГОН по кнопке — полный скан всей биржи")
    res = agent.run_now()
    return {"ok": True, "force": True, "run": res}


@app.post("/api/agent/schedule")
def agent_schedule(body: AgentScheduleIn) -> dict:
    """Включить/выключить таймер автопилота и задать интервал (мин, минимум 5)."""
    return agent.schedule(body.enabled, body.interval_min)


@app.get("/api/agent/history")
def agent_history(limit: int = 20) -> dict:
    """Журнал прогонов автопилота (советы по бумагам, последние — первыми)."""
    return {"items": agent.history(limit=limit)}


@app.get("/api/agent/activity")
def agent_activity(limit: int = 50) -> dict:
    """Лента «что агент делает прямо сейчас»: прогоны, ожидание, сделки."""
    return {"items": agent.activity(limit=limit)}


@app.post("/api/agent/history-clear")
def agent_history_clear() -> dict:
    """Очистить журнал действий агента (сделки в базе остаются)."""
    return agent.clear_history()


# ---------------- ЧЁРНЫЙ СПИСОК (волна 29, 30.12) ----------------
# Логика (владелец 30.12): ПОПАДАЮТ бумаги ТОЛЬКО автоматически — отказ
# брокера («Only for qualified investors» 90002, 30052 forbidden, закрытый
# рынок) через _maybe_block_from_error. УБИРАЕТ владелец ВРУЧНУЮ (например,
# получил статус квал-инвестора — и EVRZ можно снять с ручника).

@app.get("/api/agent/blacklist")
def agent_blacklist() -> dict:
    """Чёрный список автопилота: кто блокирован, за что и до когда."""
    now = _time.time()
    items = [{"ticker": t, "reason": r, "until_ts": u,
              "expires_in_days": round(max(u - now, 0) / 86400, 1)}
             for t, (u, r) in sorted(_AUTO_BLOCK.items()) if u > now]
    return {"items": items}


class BlacklistRemoveIn(BaseModel):
    ticker: str


@app.post("/api/agent/blacklist/remove")
def agent_blacklist_remove(body: BlacklistRemoveIn) -> dict:
    """Ручное удаление бумаги из чёрного списка (единственный способ убрать)."""
    t = str(body.ticker or "").upper().strip()
    _AUTO_BLOCK.pop(t, None)
    _auto_block_save()
    return {"ok": True, "ticker": t}


class AgentAutoIn(BaseModel):
    enabled: bool


@app.post("/api/agent/auto")
def agent_auto(body: AgentAutoIn) -> dict:
    """Кнопка «Автоторговля»: агент сам исполняет свои советы.

    Предохранители: покупка только action=BUY с уверенным советом, максимум
    1 новая покупка за прогон, не больше 5 позиций агента, лимитный ордер +
    обязательный стоп. На прод-контуре требует разрешение реальных ордеров
    (галочка «Разрешить реальные ордера» в Настройках = ALLOW_REAL_ORDERS).
    """
    agent.set_auto(bool(body.enabled))
    return agent.status()


class AgentModeIn(BaseModel):
    mode: str   # day | week | month


@app.post("/api/agent/mode")
def agent_mode(body: AgentModeIn) -> dict:
    """Переключить торговый режим автопилота (волна 25).

    day — микроколебания дня (как раньше), week — недельный свинг,
    month — месячный строй. Меняет частоту прогонов, порог уверенности,
    лимит удержания позиции и ширину стоп/тейков. Переживает рестарт.
    """
    try:
        return agent.set_mode(str(body.mode).lower().strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class AgentRiskIn(BaseModel):
    level: int   # 0..100: 0 — самые жёсткие рамки, 50 — баланс, 100 — без лимитов


@app.post("/api/agent/risk")
def agent_risk(body: AgentRiskIn) -> dict:
    """Сдвинуть шкалу рисков автоторговли (слайдер, 31.12).

    0 = торговля в жёстких рамках (выше порог, меньше позиций, строже EV),
    50 = баланс (как было до шкалы), 100 = без лимитов и ограничений по риску
    (остаются только физические: часы биржи, чёрный список, запрет шорта).
    Переживает рестарт; ответ — полный статус агента с профилем рисков.
    """
    try:
        return agent.set_risk_level(int(body.level))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, f"уровень риска: {exc}") from exc


class AgentExecuteIn(BaseModel):
    ticker: str
    action: str   # BUY | SELL
    lots: int | None = None   # ручник: сколько лотов купить/продать (по умолчанию — авторасчёт)


@app.post("/api/agent/execute")
def agent_execute(body: AgentExecuteIn) -> dict:
    """Кнопка «Исполнить» на карточке совета (полуавтомат) + ручник из кабины.

    BUY: лимитный ордер + стоп из совета (если задан). Без lots — размер
    позиции считает агент (деньги/риск). С lots — покупаем ровно столько
    лотов, сколько ввёл пользователь (потолок — свободные деньги).
    SELL: без lots — рыночная продажа всей позиции; с lots — продажа
    указанного числа лотов (не больше, чем есть на счёте).
    """
    ticker = body.ticker.upper().strip()
    action = body.action.upper().strip()
    if action not in ("BUY", "SELL"):
        raise HTTPException(400, "action должен быть BUY или SELL")
    if body.lots is not None and (body.lots < 1 or body.lots > 100000):
        raise HTTPException(400, "lots должен быть от 1 до 100000")
    return _execute_advice(ticker, action, source="manual", lots=body.lots)


FEE_PCT = 0.003   # оценочная комиссия Т-Инвестиций 0.3% (уточняется в тарифе)

_REJECT_STATUSES = {"REJECTED", "CANCELLED",
                    "EXECUTION_REPORT_STATUS_REJECTED",
                    "EXECUTION_REPORT_STATUS_CANCELLED"}


def _wait_order_confirmed(client: "TinkoffClient", figi: str, order_id: str,
                          wait_s: float = 8.0) -> dict:
    """Ждёт факта по заявке. Возвращает {status, lots_executed, executed_price}:
    status 'REJECTED' — заявка отклонена/отменена (в журнал сделок писать
    НЕЛЬЗЯ: урок 28.12 — 12 незаполненных покупок записались с комиссией
    и нарисовали фиктивный «минус 281 ₽»); иначе — последний статус брокера
    и сколько лотов он реально исполнил на момент опроса (может быть 0:
    лимитка висит — вызывающий обязан отменить её и НЕ писать сделку,
    урок 30.12 «покупок 10, а продаж 7, на счёте ноль»)."""
    empty = {"status": "UNKNOWN", "lots_executed": 0, "executed_price": 0.0}
    if not order_id:
        return empty
    deadline = _time.time() + wait_s
    last, lots, px = "", 0, 0.0
    while True:
        try:
            st = client.get_order_state(order_id)
            last = str(st.get("status") or "")
            lots = int(st.get("lots_executed") or 0)
            px = float(st.get("executed_price") or 0.0)
        except Exception as exc:  # noqa: BLE001 — статус не получили, не блокируем
            log.warning("order state %s: %s", order_id, exc)
            return {"status": last or "UNKNOWN", "lots_executed": lots,
                    "executed_price": px}
        if last and (last in _REJECT_STATUSES
                     or last.endswith("_REJECTED") or last.endswith("_CANCELLED")):
            return {"status": "REJECTED", "lots_executed": lots,
                    "executed_price": px}
        if lots:
            return {"status": last or "FILL", "lots_executed": lots,
                    "executed_price": px}
        if _time.time() >= deadline:
            return {"status": last or "UNKNOWN", "lots_executed": 0,
                    "executed_price": 0.0}
        _time.sleep(1.0)


def _cancel_and_recheck(client: "TinkoffClient", order_id: str) -> tuple[int, float]:
    """Отменяет зависшую заявку и перепроверяет факт (вдруг исполнилась в
    момент отмены). Возвращает (lots_executed, executed_price) после отмены."""
    if not order_id:
        return 0, 0.0
    try:
        client.cancel_order(order_id)
    except Exception as exc:  # noqa: BLE001 — «уже исполнилась/уже отменена» тоже сюда
        log.info("cancel order %s: %s", order_id, exc)
    try:
        st = client.get_order_state(order_id)
        return (int(st.get("lots_executed") or 0),
                float(st.get("executed_price") or 0.0))
    except Exception:  # noqa: BLE001
        return 0, 0.0


def _last_price_fallback(client: TinkoffClient, ticker: str, figi: str) -> float | None:
    """Цена: GetLastPrices, при пустом ответе — закрытие последней свечи."""
    try:
        p = client.get_last_price(figi)
        if p and p > 0:
            return float(p)
    except TinkoffError:
        pass
    try:
        raw, _ = _fetch_candles(ticker, days=5)
        if raw and raw[-1].get("close"):
            return float(raw[-1]["close"])
    except Exception:  # noqa: BLE001
        pass
    return None


def _log_trade(ticker: str, action: str, lots: int, lot_size: int, price: float,
               pnl: float | None, source: str, order_id: str | None,
               reason: str = "") -> None:
    """Фактическая сделка агента — в БД (agent_trades). Ошибка журнала не роняет."""
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            add_agent_trade(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                            ticker, action, lots, lot_size, price,
                            round(price * lots * lot_size * FEE_PCT, 2),
                            None if pnl is None else round(pnl, 2),
                            source, order_id, reason)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("agent_trades journal: %s", exc)
    # MAX (волна v30.21): уведомление о каждой ФАКТИЧЕСКОЙ сделке — из
    # отдельного потока; сбой мессенджера сделку не тормозит и не роняет
    if config.MAX_NOTIFY_ENABLED and config.MAX_BOT_TOKEN and (
            config.MAX_CHAT_ID or config.MAX_USER_ID):
        max_notify.send_trade_async(max_notify.format_trade(
            ticker, action, lots, lot_size, price, pnl, source, reason))
    # волна v30.23: тот же текст — себе в личку от СВОЕГО имени (PyMax)
    if config.MAX_SELF_ENABLED:
        max_user.send_trade_async(max_notify.format_trade(
            ticker, action, lots, lot_size, price, pnl, source, reason))


@app.get("/api/agent/trades")
def agent_trades(limit: int = 100, from_: str | None = None, to: str | None = None) -> dict:
    """Полный расчёт сделок агента: что купили/продали, комиссия, PnL.

    realized_pnl — сумма PnL закрытых продаж (против средней цены покупки);
    unrealized_pnl — текущий PnL открытых позиций счёта; commissions — 0.3%
    от оборота (оценка по тарифу); net_pnl — честный итог автоторговли
    (реализованный минус комиссии); total_result — весь счёт против затрат
    (net_pnl + плавающий PnL позиций).

    Аргументы from_/to — даты «YYYY-MM-DD» (включительно): если заданы, в
    summary добавляется периодная разбивка period_* — реализованный PnL,
    комиссия и число сделок за выбранный календариком диапазон.
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        items = agent_trades_list(conn, limit=limit)
        summary = agent_trades_summary(conn)
        # За день (29.12, владелец): реализованный PnL и комиссия отдельно,
        # из журнала agent_trades.
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl),0), COALESCE(SUM(commission),0) "
            "FROM agent_trades WHERE date(ts) >= date('now', '-0 day')").fetchone()
        summary["day_pnl"] = round(float(row[0] or 0), 2)
        summary["day_commission"] = round(float(row[1] or 0), 2)
        # Произвольный период (владелец: «выбираю подряд дни и смотрю
        # выручку/комиссию») — календарик на фронте задаёт from/to.
        if from_ or to:
            params: list = []
            conds = []
            if from_:
                conds.append("date(ts) >= ?")
                params.append(from_)
            if to:
                conds.append("date(ts) <= ?")
                params.append(to)
            prow = conn.execute(
                "SELECT COALESCE(SUM(pnl),0), COALESCE(SUM(commission),0), COUNT(*) "
                f"FROM agent_trades WHERE {' AND '.join(conds)}", params).fetchone()
            summary["period_pnl"] = round(float(prow[0] or 0), 2)
            summary["period_commission"] = round(float(prow[1] or 0), 2)
            summary["period_trades"] = int(prow[2] or 0)
            summary["period_from"] = from_
            summary["period_to"] = to
    finally:
        conn.close()
    # Честный итог: реализованный PnL МИНУС комиссии. Урок 28.12: владелец
    # видел «плюс» по сделкам, но счёт таял — комиссии не вычитались.
    summary["net_pnl"] = round(float(summary.get("realized_pnl") or 0.0)
                               - float(summary.get("commissions") or 0.0), 2)
    pf: dict | None = None   # если брокер недоступен — сверка ниже это переживёт
    try:
        pf = _portfolio_with_retry()
        # Счётчики позиций по модели (владелец 30.12: «купил тикер — счётчик:
        # сколько планируем, сколько комиссии, сколько дней ждать»): для каждой
        # открытой позиции — дни в позиции, сколько ждать по режиму
        # автопилота, комиссии по тикеру из журнала, плавающий PnL.
        from .agent import MODES, current_mode
        mode = current_mode()
        mp = MODES.get(mode, MODES["day"])
        hold_days = round(mp["max_holding_hours"] / 24)
        plans = []
        from datetime import datetime
        for p in pf.get("positions", []):
            tk = p.get("ticker", "")
            brow = conn2 = None
            try:
                conn2 = create_connection(str(config.DB_PATH))
                brow = conn2.execute(
                    "SELECT MAX(ts), COALESCE(SUM(commission),0) FROM agent_trades "
                    "WHERE ticker=? AND action='BUY'", (tk,)).fetchone()
            finally:
                if conn2:
                    conn2.close()
            last_buy = brow[0] if brow and brow[0] else None
            comm = float(brow[1] or 0) if brow else 0.0
            days_in = 0
            if last_buy:
                try:
                    d = datetime.fromisoformat(last_buy.replace("T", " ")[:19])
                    days_in = max(0, round((datetime.now() - d).total_seconds() / 86400, 1))
                except Exception:  # noqa: BLE001
                    days_in = 0
            plans.append({
                "ticker": tk,
                "days_in": days_in,
                "hold_days": hold_days,
                "days_left": round(max(0, hold_days - days_in), 1),
                "mode": mode,
                "mode_title": mp["title"],
                "commission_by_ticker": round(comm, 2),
                "unrealized": p.get("unrealized_pnl_rub"),
                "qty": p.get("quantity"),
            })
        summary["position_plans"] = plans
        summary["mode"] = mode
        summary["mode_title"] = mp["title"]
        summary["unrealized_pnl"] = round(
            sum(float(p.get("unrealized_pnl_rub") or 0.0)
                for p in pf.get("positions", [])), 2)
        summary["open_positions"] = len(pf.get("positions", []))
        summary["portfolio_value"] = pf.get("total_rub")
        summary["available_cash"] = pf.get("available_cash_rub")
        # Полный итог по счёту: всё, что есть, против нуля стартовых денег
        # автоторговли; плюс/минус счёта в целом.
        summary["total_result"] = round(
            float(summary["unrealized_pnl"] or 0.0) + float(summary["net_pnl"]), 2)
    except Exception:  # noqa: BLE001
        summary["unrealized_pnl"] = None
        summary["open_positions"] = None
        summary["portfolio_value"] = None
        summary["available_cash"] = None
        summary["total_result"] = None
    # СВЕРКА ЖУРНАЛА СО СЧЁТОМ (урок 30.12 «покупок 10, а продаж 7 — где
    # ещё 3?»): по журналу считаем открытые лоты (BUY плюс, SELL минус) и
    # сравниваем с фактом брокера. Журнал держит больше, чем счёт, — значит
    # в журнале следы сделок другого счёта (токен менялся) или фантомов
    # старых заявок; показываем расхождение владельцу честно, а не молча.
    mismatch: list[dict] = []
    try:
        conn3 = create_connection(str(config.DB_PATH))
        try:
            rows = conn3.execute(
                "SELECT ticker, SUM(CASE WHEN action='BUY' THEN lots "
                "ELSE -lots END) AS net FROM agent_trades GROUP BY ticker "
                "HAVING net > 0").fetchall()
        finally:
            conn3.close()
        jpos = {str(r[0]): int(r[1] or 0) for r in rows}
        bpos = {str(p.get("ticker") or ""): int(float(p.get("lots") or 0))
                for p in (pf.get("positions", [])
                          if isinstance(pf, dict) else [])}
        for tk, net in jpos.items():
            bl = bpos.get(tk, 0)
            if bl < net:
                mismatch.append({"ticker": tk, "journal_lots": net,
                                 "broker_lots": bl})
    except Exception:  # noqa: BLE001 — сверка не роняет отчёт
        pass
    summary["journal_mismatch"] = mismatch
    return {"items": items, "summary": summary}


@app.post("/api/agent/trades/close-phantoms")
def agent_trades_close_phantoms() -> dict:
    """Зачистить фантомы сверки «журнал расходится со счётом брокера».

    По каждому расхождению журнал держит лоты, которых на счёте НЕТ: следы
    сделок старого счёта (токен менялся) или заявок, биржа не исполнивших.
    Кнопка добавляет компенсирующую запись SELL с пометкой source="phantom"
    (pnl не пишется — в точность и налоги фантомы не попадают), после чего
    неттинг журнала сходится с брокером. История сделок не удаляется.
    """
    # пересчитать расхождение так же, как это делает /api/agent/trades
    from .agent import _log_act  # журнал действий — в гит, разбираем вместе
    mismatch: list[dict] = []
    conn = create_connection(str(config.DB_PATH))
    try:
        rows = conn.execute(
            "SELECT ticker, SUM(CASE WHEN action='BUY' THEN lots "
            "ELSE -lots END) AS net FROM agent_trades GROUP BY ticker "
            "HAVING net > 0").fetchall()
        jpos = {str(r[0]): int(r[1] or 0) for r in rows}
        pf = None
        try:
            pf = _portfolio_with_retry()
        except Exception as exc:  # noqa: BLE001 — сверка переживает недоступность
            _log_act("error", f"🧹 фантомы: брокер недоступен ({exc}) — повтори позже")
            return {"ok": False, "closed": 0,
                    "message": "брокер недоступен — зачистку повтори позже"}
        bpos = {str(p.get("ticker") or ""): int(float(p.get("lots") or 0))
                for p in (pf.get("positions", []) if isinstance(pf, dict) else [])}
        for tk, net in jpos.items():
            bl = bpos.get(tk, 0)
            if bl < net:
                mismatch.append({"ticker": tk, "excess": net - bl})
    finally:
        conn.close()
    if not mismatch:
        # Журнал не расходится в ПЛЮС, но расходиться может и в МИНУС:
        # фантомных SELL больше, чем факта (жали кнопку дважды или журнал
        # из старого счёта). Это не чинится компенсирующим SELL — честно
        # объясняем в журнал.
        conn2 = create_connection(str(config.DB_PATH))
        try:
            rows2 = conn2.execute(
                "SELECT ticker, SUM(CASE WHEN action='BUY' THEN lots "
                "ELSE -lots END) AS net FROM agent_trades GROUP BY ticker "
                "HAVING net < 0").fetchall()
            neg = ", ".join(f"{r[0]} (−{abs(int(r[1] or 0))})" for r in rows2[:6])
        finally:
            conn2.close()
        msg = "расхождений в плюс нет — зачищать нечего"
        if neg:
            msg += (f"; но есть избыток SELL (журнал меньше счёта): {neg} — "
                    "это следы другого счёта, компенсировать нечем")
        _log_act("skip", f"🧹 фантомы: {msg}")
        return {"ok": True, "closed": 0, "message": msg}
    conn = create_connection(str(config.DB_PATH))
    closed = 0
    closed_tks: list[str] = []
    try:
        now = datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S")
        for m in mismatch:
            add_agent_trade(conn, now, str(m["ticker"]), "SELL",
                            int(m["excess"]), 1, 0.0, 0.0, None, "phantom",
                            None, "фантом закрыт вручную: следы старого счёта/"
                            "неисполненной заявки — сверка журнала с брокером")
            closed += int(m["excess"])
            closed_tks.append(f"{m['ticker']} −{m['excess']}")
    finally:
        conn.close()
    _log_act("exec", f"🧹 фантомы закрыты ({closed} лот): "
                     f"{', '.join(closed_tks)} — сверка журнала с брокером сойдётся")
    return {"ok": True, "closed": closed,
            "message": f"закрыто фантомных лотов: {closed} — сверка сходится"}


def _journal_review_journals(src: str) -> dict:
    """Разбор ПРОГОНОВ или ДЕЙСТВИЙ моделью Ollama (кнопка во вкладке
    Автотрейдер). Модель читает человеческий журнал и отвечает текстом:
    что агент делал, почему не покупал, что поправить. Без Ollama —
    техническая сводка (source=tech)."""
    if src == "runs":
        entries = agent.history(limit=30)
        lines = ["Журнал ПРОГОНОВ автопилота (свежие сверху), последний месяц."]
        for e in entries:
            advs = e.get("advice") or []
            acts: dict[str, int] = {}
            for a in advs:
                k = str(a.get("action") or ("error" if a.get("error") else "?"))
                acts[k] = acts.get(k, 0) + 1
            ex_txt = "; ".join(
                f"{x.get('ticker')} {x.get('action')}: "
                f"{'скип ' + str(x.get('skipped')) if x.get('skipped') else ''}"
                f"{'ошибка ' + str(x.get('error')) if x.get('error') else ''}"
                f"{str(len(x.get('orders') or [])) + ' ордер(ов)' if x.get('orders') else ''}"
                for x in (e.get("executions") or [])[:5])
            scan = e.get("scan") or {}
            lines.append(
                f"{e.get('ts')} ver={e.get('ver')} касса={e.get('cash')} "
                f"режим={e.get('mode')} "
                f"скан={'биржа ' + str(scan.get('scanned')) + ' бумаг, по кассе ' + str(scan.get('fit')) if scan else 'нет'} "
                f"советы={acts or '{}'} "
                f"исполнение={ex_txt or '—'}"
                + (f" ОШИБКА: {e.get('error')}" if e.get("error") else ""))
        title = "журнал прогонов автопилота"
        prompt = ("Ты наставник частного инвестора на Московской бирже. Тебе дают "
                  "журнал ПРОГОНОВ торгового агента: что он сканировал, какие давал "
                  "советы и почему ничего не купил/не продал. Разбери: 1) почему "
                  "сделок нет или так мало — какие предохранители срабатывают чаще "
                  "всего; 2) какие тикеры повторяются и стоят ли они того; "
                  "3) что конкретно поправить в правилах (касса, порог уверенности, "
                  "режим, EV-гейт). Ответь кратко по-русски: 3-5 пунктов с цифрами "
                  "из журнала.")
    else:
        acts_list = agent.activity(limit=120)
        lines = ["Журнал ДЕЙСТВИЙ автопилота (свежие сверху)."]
        for a in acts_list:
            lines.append(f"{a.get('ts')} [{a.get('kind')}] {a.get('text')}")
        title = "журнал действий автопилота"
        prompt = ("Ты наставник частного инвестора на Московской бирже. Тебе дают "
                  "ленту ДЕЙСТВИЙ торгового агента (что он делал по шагам: сканы, "
                  "идеи, отказы, паузы, вопросы GPT). Разбери: 1) где агент топтался "
                  "на месте и тратил время; 2) какие идеи были отвергнуты и справедливо "
                  "ли; 3) что поправить в его поведении, чтобы торговать продуктивнее. "
                  "Ответь кратко по-русски: 3-5 пунктов с конкретикой.")
    user_text = "\n".join(lines[:140])
    try:
        answer = chat(prompt, user_text, fmt=None)
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   f"llm:{src}", answer, None)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — сохранение не роняет разбор
            log.warning("journal_reviews save (%s): %s", src, exc)
        return {"text": answer, "source": f"llm:{src}"}
    except LLMError as exc:
        n = max(0, len(user_text.splitlines()) - 1)
        text = (f"Разбор «{title}»: записей {n}. Ollama недоступна ({exc}) — "
                "это техническая сводка без выводов; установите Ollama, "
                "чтобы получать разбор от модели.")
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   f"tech:{src}", text, None)
            finally:
                conn.close()
        except Exception as exc2:  # noqa: BLE001
            log.warning("journal_reviews save (tech:%s): %s", src, exc2)
        return {"text": text, "source": f"tech:{src}"}


@app.post("/api/agent/journal-review")
def agent_journal_review(body: dict | None = None) -> dict:
    """Разбор журнала моделью: что хорошо, что плохо, что поправить.

    body={"source": ...} выбирает журнал (30.12, владелец: «сделай кнопку
    попросить модель или GPT разобрать журнал действий и журнал прогонов»):
    - "trades" (по умолчанию) — журнал СДЕЛОК из БД: как торгует агент;
    - "runs" — журнал ПРОГОНОВ (agent_log.json): почему не купил, что мешает;
    - "activity" — лента ДЕЙСТВИЙ (agent_activity.jsonl): что агент делал
      и чего в этом не хватает.
    Без Ollama — честная техническая сводка (source=tech).
    """
    src = str((body or {}).get("source") or "trades")
    if src not in ("trades", "runs", "activity"):
        src = "trades"
    if src in ("runs", "activity"):
        return _journal_review_journals(src)
    conn = create_connection(str(config.DB_PATH))
    try:
        items = agent_trades_list(conn, limit=50)
        summary = agent_trades_summary(conn)
    finally:
        conn.close()
    try:
        regime_trend = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001
        regime_trend = None

    lines = [
        f"Сводка журнала: сделок {summary['trades']} "
        f"(куплено {summary['buys']}, продано {summary['sells']}), "
        f"комиссии ≈{summary['commissions']} руб, "
        f"реализованный PnL {summary['realized_pnl']} руб. "
        f"Рынок в целом: {regime_trend or 'не определён'}.",
        "Сделки (свежие сверху):",
    ]
    for t in items[:50]:
        pnl_txt = "позиция открыта" if t["pnl"] is None else f"PnL {t['pnl']} руб"
        lines.append(f"{t['ts']} {t['ticker']} {t['action']} {t['lots']} лот "
                     f"по {t['price']} руб, комиссия {t['commission']} руб, {pnl_txt} "
                     f"({t['source']}); причина: {t.get('reason', '')[:120]}")
    if summary["trades"] == 0:
        lines.append("(журнал пуст — сделок ещё не было)")

    user_text = "\n".join(lines)
    try:
        answer = chat(
            "Ты наставник частного инвестора на Московской бирже. Тебе дают журнал "
            "сделок торгового агента. Проанализируй его: как торгует агент (частота, "
            "размер позиций, результативность), какие тикеры удачные/неудачные, что "
            "поправить в правилах (стопы, отбор, риск на сделку). Ответь кратко "
            "по-русски: 3-5 пунктов с конкретикой по цифрам журнала.",
            user_text, fmt=None)   # свободный текст, без JSON-схемы
        # разбор сохраняем: раньше он жил только на экране и пропадал
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   "llm", answer, None)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — сохранение не роняет разбор
            log.warning("journal_reviews save: %s", exc)
        return {"text": answer, "source": "llm", "summary": summary}
    except LLMError as exc:
        # техническая сводка кодом: чтобы блок не молчал без Ollama
        pnls = [float(t["pnl"]) for t in items if t.get("pnl") is not None]
        best = worst = None
        for t in items:
            if t.get("pnl") is None:
                continue
            if best is None or float(t["pnl"]) > float(best["pnl"]):
                best = t
            if worst is None or float(t["pnl"]) < float(worst["pnl"]):
                worst = t
        win = len([p for p in pnls if p > 0])
        stats = [
            f"Сделок в журнале: {summary['trades']} (куплено {summary['buys']}, "
            f"продано {summary['sells']}).",
            f"Реализованный PnL: {summary['realized_pnl']} руб, "
            f"комиссии ≈{summary['commissions']} руб (0.3% оборота).",
            (f"Закрытых продаж: {len(pnls)}, из них прибыльных {win} "
             f"({round(100 * win / len(pnls)) if pnls else 0}%)."),
        ]
        if best:
            stats.append(f"Лучшая сделка: {best['ticker']} {best['action']} "
                         f"{best['ts']} — PnL {best['pnl']} руб.")
        if worst and (best is None or worst["ticker"] != best["ticker"]):
            stats.append(f"Худшая сделка: {worst['ticker']} {worst['action']} "
                         f"{worst['ts']} — PnL {worst['pnl']} руб.")
        stats.append(f"Ollama недоступна ({exc}) — это техническая сводка; "
                     "установите Ollama, чтобы получать разбор от модели.")
        text = "\n".join(stats)
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   "tech", text, None)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("journal_reviews save (tech): %s", exc)
        return {"text": text, "source": "tech", "summary": summary}


@app.get("/api/agent/journal-review")
def agent_journal_review_last() -> dict:
    """Последний сохранённый разбор журнала (переживает перезагрузку страницы)."""
    conn = create_connection(str(config.DB_PATH))
    try:
        last = last_journal_review(conn)
    finally:
        conn.close()
    if last and last.get("summary"):
        try:
            last["summary"] = json.loads(last["summary"])
        except Exception:  # noqa: BLE001
            last["summary"] = None
    return {"review": last}


def _execute_advice(ticker: str, action: str, advice: dict | None = None,
                    source: str = "manual", lots: int | None = None) -> dict:
    """Исполнение совета: ордер + стоп + запись сделки в журнал agent_trades."""
    client = _client()
    inst = client.get_instrument_by_ticker(ticker)
    figi = inst.get("figi", "")
    lot = int(inst.get("lot") or 1)
    if not figi:
        raise HTTPException(404, f"Инструмент {ticker} не найден")
    reason = str((advice or {}).get("reason", ""))[:200]
    manual_lots = int(lots) if lots else 0   # ручник: пользователь сам ввёл размер
    out: dict = {"ticker": ticker, "action": action, "orders": []}
    if action == "BUY":
        # случайный повторный клик «Исполнить» удваивает позицию молча —
        # в авторежиме докупать бумагу, которая уже в портфеле, запрещаем явно.
        # РУЧНИК (пользователь ввёл число лотов) — исключение: осознанное
        # усреднение разрешаем, подтверждающий диалог это проговаривает.
        pf_now = client.get_portfolio()
        dup = next((p for p in pf_now.get("positions", []) if p.get("ticker") == ticker), None)
        if dup is not None and not manual_lots:
            raise HTTPException(400, f"{ticker} уже в портфеле ({dup.get('lots')} лот(ов)). "
                                     f"Повторная покупка заблокирована — усреднение делайте осознанно "
                                     f"через ручник (введите число лотов) или приложение Т-Банка.")
        price = _last_price_fallback(client, ticker, figi) or 0.0
        if price <= 0:
            raise HTTPException(502, f"Не удалось получить цену {ticker}")
        # рынок может быть закрыт (вечер/выходные/клиринг) — иначе T-Invest
        # отвечает непонятным «Instrument forbidden for trading by API» (30052)
        try:
            st = client.get_trading_status(figi)
            status_now = st.get("trading_status", "")
            # торги могут идти в нескольких фазах (NORMAL_TRADING, DEALER_NORMAL_TRADING…);
            # блокируем только явное «торги недоступны» — иначе биржа сама ответит
            if not st.get("demo") and status_now == "SECURITY_TRADING_STATUS_NOT_AVAILABLE_FOR_TRADING":
                raise HTTPException(400, f"Рынок по {ticker} сейчас закрыт — заявка не отправлена. "
                                         f"Агент повторит попытку на следующем прогоне "
                                         f"(суббота: сессия 09:50–19:00 МСК; будни: 10:00–18:50, вечер 19:05–23:50).")
        except TinkoffError:
            pass  # статус не получили — отправляем как раньше, биржа ответит сама
        # РАЗМЕР ПОЗИЦИИ: по убеждению, а не по 1 лоту (просьба владельца 28.12:
        # «нашёл крутую позицию — закупился, по одной торговать такое себе»).
        # 1) потолок по деньгам: сколько целых лотов хватает с запасом на
        #    комиссию (0.3% + буфер, иначе брокер ответит 30042);
        # 2) ДОЛЯ КАССЫ ПО УВЕЖДЕНИЮ: слабый сигнал — 40% свободных денег,
        #    70+ уверенности — 65%, 80+ — 90%; если EV вдвое выше порога
        #    (математика сделки сильно в плюс) — доля поднимается до 90%;
        # 3) потолок по риску: риск лота = (цена − стоп) × размер лота,
        #    MAX_RISK_PER_TRADE_RUB — сколько лотов вписывается в лимит.
        cash = float(pf_now.get("available_cash_rub") or 0.0)
        usable = cash / (1.0 + FEE_PCT) - 1.0      # запас на комиссию и копейки
        lots_cash = int(usable // (price * lot)) if price * lot > 0 else 0
        if lots_cash < 1:
            raise HTTPException(
                400, f"Не хватает денег даже на 1 лот {ticker} "
                     f"(лот ≈ {round(price * lot, 2)} ₽, свободно {round(cash, 2)} ₽). "
                     f"Заявка не отправлена.")
        stop = (advice or {}).get("stop_loss_price")
        try:
            stop_f = float(stop) if stop else 0.0
        except (TypeError, ValueError):
            stop_f = 0.0
        lots = lots_cash
        if manual_lots > 0:
            # РУЧНИК: размер позиции выбрал пользователь — авторасчёт по риску
            # не применяем (его осознанное решение), но потолок по деньгам
            # остаётся: больше, чем хватает свободных денег, не отправим
            if manual_lots > lots_cash:
                raise HTTPException(
                    400, f"Не хватает денег на {manual_lots} лот(ов) {ticker} "
                         f"(1 лот ≈ {round(price * lot, 2)} ₽, свободно "
                         f"{round(cash, 2)} ₽ — влезает максимум {lots_cash}). "
                         f"Заявка не отправлена.")
            lots = manual_lots
        else:
            # АВТОПИЛОТ: доля кассы по убеждению сигнала
            conf_auto = float((advice or {}).get("confidence") or 0)
            ev_auto = _expected_value_pct(price, conf_auto, stop_f,
                                          (advice or {}).get("take_profit_price"))
            lots_budget = int(usable * _position_share(conf_auto, ev_auto)
                              // (price * lot)) if price * lot > 0 else 0
            lots = max(1, min(lots_cash, lots_budget))
            # потолок по риску: стоп валиден — риск лота ограничивает размер
            if 0 < stop_f < price:
                risk_per_lot = (price - stop_f) * lot
                if risk_per_lot > 0:
                    lots_risk = max(1, int(config.MAX_RISK_PER_TRADE_RUB // risk_per_lot))
                    lots = min(lots, lots_risk)
            else:
                # стопа нет — лимит риска считаем по позиции ЦЕЛИКОМ
                # (худший случай): не больше MAX_RISK_PER_TRADE_RUB в бумагу
                lots = min(lots, max(1, int(config.MAX_RISK_PER_TRADE_RUB // (price * lot)))
                           if price * lot > 0 else lots)
        # postOnly (из Т-Invest выжимки): вход в позицию — только maker-заявка.
        # Если расчётная цена задела стакан (цена ушла вверх, пока считали),
        # брокер отклонит заявку вместо taker-исполнения дороже расчёта —
        # экономика сделки сохраняется, комиссия maker ниже taker.
        order = client.post_limit_order(figi, lots, "Buy", price, post_only=True)
        confirm = _wait_order_confirmed(client, figi, str(order.get("orderId", "")))
        c_status = str(confirm.get("status", ""))
        if c_status == "REJECTED":
            # заявка отклонена брокером — сделки не было, в журнал не пишем
            out["orders"].append({"type": "limit_buy_rejected", "lots": lots,
                                  "price": round(price, 2), "status": c_status,
                                  "note": "postOnly: цена задела стакан — "
                                          "вход только по расчётной цене"})
            return out
        exec_lots = int(confirm.get("lots_executed") or 0)
        exec_price = float(confirm.get("executed_price") or 0.0) or price
        if exec_lots <= 0:
            # Урок 30.12 («покупок 10, а продаж 7, на счёте ноль»): лимитка
            # за 8 секунд не исполнилась — она ещё висит. Отменяем (иначе
            # купит «сама» позже, а журнал про это не узнает) и в журнал
            # сделок НЕ пишем: сделки не было, комиссии не было.
            exec_lots, exec_price = _cancel_and_recheck(
                client, str(order.get("orderId", "")))
            if exec_lots <= 0:
                out["orders"].append({
                    "type": "limit_buy_unfilled", "lots": lots,
                    "price": round(price, 2), "status": c_status,
                    "note": "не исполнилась за 8 с — отменена, в журнал "
                            "сделок не пишем (сделки не было)"})
                return out
        out["orders"].append({"type": "limit_buy", "lots": exec_lots,
                              "price": round(exec_price, 2),
                              "status": c_status, **order})
        _log_trade(ticker, "BUY", exec_lots, lot, exec_price, None, source,
                   str(order.get("orderId", "")), reason)
        if stop_f and stop_f < price:
            so = client.post_stop_order(figi, exec_lots, stop_f)
            out["orders"].append({"type": "stop_loss", "lots": exec_lots,
                                  "stop": round(stop_f, 2), **so})
    else:  # SELL — рыночная продажа всей позиции
        pf = client.get_portfolio()
        pos = next((p for p in pf.get("positions", []) if p.get("ticker") == ticker), None)
        if not pos or int(pos.get("lots") or 0) <= 0:
            raise HTTPException(400, f"Позиции {ticker} на счёте нет — продавать нечего")
        pos_lots = int(pos["lots"])
        # РУЧНИК: можно продать часть позиции — но не больше, чем есть на счёте
        lots = min(int(lots), pos_lots) if lots else pos_lots
        order = client.post_market_order(figi, lots, "Sell")
        confirm = _wait_order_confirmed(client, figi, str(order.get("orderId", "")))
        c_status = str(confirm.get("status", ""))
        if c_status == "REJECTED":
            out["orders"].append({"type": "market_sell_rejected", "lots": lots,
                                  "status": c_status})
            return out
        exec_lots = int(confirm.get("lots_executed") or 0)
        if exec_lots <= 0:
            # честный журнал (30.12): рыночная продажа тоже может не успеть —
            # отменяем зависшую заявку и не пишем сделку без факта
            exec_lots, _px = _cancel_and_recheck(
                client, str(order.get("orderId", "")))
            if exec_lots <= 0:
                out["orders"].append({
                    "type": "market_sell_unfilled", "lots": lots,
                    "status": c_status,
                    "note": "не исполнилась за 8 с — отменена, в журнал "
                            "сделок не пишем"})
                return out
        # PnL продажи: фактическая цена против средней цены покупки из портфеля
        avg = float(pos.get("average_price") or 0.0)
        last = (float(confirm.get("executed_price") or 0.0)
                or _last_price_fallback(client, ticker, figi) or avg)
        pnl = (last - avg) * exec_lots * lot if avg > 0 else None
        out["orders"].append({"type": "market_sell", "lots": exec_lots,
                              "price": round(last, 2), "status": c_status, **order})
        _log_trade(ticker, "SELL", exec_lots, lot, last, pnl, source,
                   str(order.get("orderId", "")), reason)
    return out


# ---------------- модельный портфель (правая панель) ----------------

@app.get("/api/model-portfolio")
def model_portfolio(months: int = 2, top: int = 6) -> dict:
    """«Портфель от модели»: раскладка свободных денег по итогам анализа рынка.

    Анализ ~2 месяца по пулу ликвидных бумаг, отбор топ-N по рангу, веса
    пропорциональны рангу (потолок 35% на бумагу — тот же секторальный лимит),
    лоты считаются от свободных денег счёта.
    """
    try:
        pf = _client().get_portfolio()
        cash = max(0.0, float(pf.get("available_cash_rub") or 0.0))
    except Exception:  # noqa: BLE001
        cash = 0.0
    rec = _build_recommendation(cash, days=max(30, int(months) * 30))
    picks = [p for p in rec["picks"] if p.get("rank") is not None][:max(1, int(top))]
    if not picks:
        return {"total_cash": cash, "items": [], "cash_left": cash,
                "market_trend": rec.get("market_trend")}
    ranks = [max(1.0, p["rank"]) for p in picks]
    s = sum(ranks)
    items = []
    used = 0.0
    for p, r in zip(picks, ranks):
        weight = min(0.35, r / s)          # потолок на бумагу
        amount = cash * weight
        lots = int(amount // p["lot_cost"]) if p["lot_cost"] > 0 else 0
        used += lots * p["lot_cost"]
        items.append({"ticker": p["ticker"], "rank": p["rank"], "score": p.get("score"),
                      "ensemble_vote": p.get("ensemble_vote"),
                      "news_tone": p.get("news_tone"),
                      "weight_pct": round(weight * 100, 1),
                      "amount_rub": round(amount, 0),
                      "price": p.get("price"), "lot_cost": p["lot_cost"],
                      "lots": lots})
    # перенормировка: недобор из-за потолка 35% отдаём в кэш
    return {"total_cash": round(cash, 2), "items": items,
            "cash_left": round(cash - used, 2),
            "market_trend": rec.get("market_trend")}


class PortfolioGptCheckIn(BaseModel):
    tickers: list[str] = []


@app.post("/api/model-portfolio/gpt-check")
def model_portfolio_gpt_check(body: PortfolioGptCheckIn) -> dict:
    """GPT-согласование подборки (просьба владельца 28.12: «подборку тоже
    с GPT согласовываешь?»). Прогоняет ТОП-3 бумаги через тот же _gpt_consult,
    что и автопилот: полный вопрос (тех-карта + новости + сезонность + прогноз)
    → вердикт/уверенность GPT. Ответы оседают в advisor_qa — «учебник»
    локальной модели пополняется.
    """
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    if not (gpt_advisor.available() and gpt_advisor.status().get("logged_in")):
        raise HTTPException(400, "GPT не подключён — вкладка «🧠 GPT» → «Подключить GPT»")
    tickers = [t.upper().strip() for t in body.tickers if t.strip()][:6]
    if not tickers:
        raise HTTPException(400, "Пустой список тикеров")
    try:
        regime = _market_regime(days=90).get("trend") or "не определён"
    except Exception:  # noqa: BLE001 — режим не блокирует согласование
        regime = "не определён"
    items: list[dict] = []
    for t in tickers:
        # мини тех-карта для вопроса (как в advisor_ask, но компактно)
        adv: dict = {"ticker": t, "kind": "buy", "confidence": 60}
        try:
            raw, _src = _fetch_candles(t, 30)
            df = calculate_indicators(pd.DataFrame(raw))
            if not df.empty:
                last = df.iloc[-1]
                px = round(float(last["close"]), 2)
                adv["price"] = px
                if not pd.isna(last.get("rsi_14")):
                    adv["rsi"] = round(float(last["rsi_14"]), 1)
                if not pd.isna(last.get("sma_10")):
                    adv["ma10"] = round(float(last["sma_10"]), 2)
                if len(df) >= 2 and float(df.iloc[-2]["close"]):
                    adv["day_change"] = round(
                        (px - float(df.iloc[-2]["close"])) / float(df.iloc[-2]["close"]) * 100, 2)
                if "volume" in df.columns and not pd.isna(last.get("volume")):
                    adv["volume"] = int(float(last["volume"]))
        except Exception:  # noqa: BLE001 — без цен вопрос всё равно уйдёт
            pass
        try:
            items_raw = fetch_news(feeds=_parse_feeds())
            news_lines, tone = digest_for_ticker(items_raw, t, hours=24)
            adv["news_items"] = [str(x) for x in news_lines[:3]]
            adv["news_tone"] = tone
            adv["news_count"] = news_lines.count("\n") + (1 if news_lines.strip() else 0)
        except Exception:  # noqa: BLE001
            pass
        consult = _gpt_consult(t, "BUY", adv, regime)
        if consult is None:
            items.append({"ticker": t, "error": "GPT недоступен"})
            continue
        items.append({"ticker": t, "verdict": consult.get("verdict"),
                      "confidence": consult.get("confidence"),
                      "stop": consult.get("stop"), "take": consult.get("take"),
                      "answer": (consult.get("answer") or "")[:300],
                      "market_conf": consult.get("market_conf"),
                      "error": consult.get("error")})
    return {"items": items, "regime": regime}


# ---------------- прогноз на 5 / 15 дней ----------------

FORECAST_SYSTEM_PROMPT = (
    "Ты аналитик Московской биржи. Тебе дают сводки по нескольким бумагам: "
    "цена, моментум, техскор, голоса стратегий, тон новостей, состояние рынка. "
    "Спрогнозируй ожидаемое изменение цены каждой бумаги через 5 и 15 торговых дней. "
    "Ответь СТРОГО JSON без пояснений: {\"items\": [{\"ticker\": str, "
    "\"change_pct_5d\": число, \"change_pct_15d\": число, \"comment\": \"кратко по-русски\"}]}. "
    "change_pct — проценты (может быть отрицательным). Не выдумывай тикеров — "
    "используй только перечисленные."
)


# ПРОГНОЗЫ ОБНОВЛЯЮТСЯ РАЗ В ЧАС (30.12, владелец: «все прогнозы старайся
# раз в час обновлять, кроме автоторговли»): /api/forecast (5 и 15 дней)
# тяжёлый — свечи, новости и батч-промпт LLM на топ-N бумаг. Кэшируем ответ
# на час: обновлять прогнозы чаще бессмысленно (дневные данные не меняются),
# автоторговлю это не касается — у неё свой цикл по 5-минутным прогонам.
_FORECAST_TTL_S = 3600.0
_FORECAST_CACHE: dict[str, tuple[float, dict]] = {}

# ГЛУБИНА/ВЫБРОСЫ — тоже раз в час (30.12, владелец: «проклятые выбросы
# крутятся как загрузка»): сбор 3 лет истории тянет свечи с биржи, считает
# сезонность/выбросы/коридор и перестраивает 30-дневный конус — на каждый
# клик это 10–40 с и повторная запись прогноза в журнал. Кэшируем на час:
# повторный клик отдаётся мгновенно, прогноз в журнале не дублируется.
_DEPTH_TTL_S = 3600.0
_DEPTH_CACHE: dict[str, tuple[float, dict]] = {}

# СВИНГ 1–3 ДНЯ — тоже прогнозная панель, кэш на час (30.12: включённая
# автоторговля грузила CPU/API, /api/swing висел и «Микроколебания» показывали
# «Считаю…» бесконечно). Голос дня в журнал пишется при первом расчёте за час —
# дедуп «тикер+дата+голос» и так защищает от дублей.
_SWING_TTL_S = 3600.0
_SWING_CACHE: dict[str, tuple[float, dict]] = {}


def _tech_forecast(raw: list, rank: float, regime_trend: str | None,
                   tone: int) -> dict:
    """Экстраполяция без LLM: моментум с затуханием + поправки рынка/новостей."""
    try:
        summary = analysis_summary(raw)
        mom = summary.get("momentum_%", {}) or {}
        chg5 = float(mom.get("chg_5") or 0.0)
        chg20 = float(mom.get("chg_20") or 0.0)
    except Exception:  # noqa: BLE001
        chg5, chg20 = 0.0, 0.0
    f5 = chg5 * 0.5          # недельный моментум затухает примерно вдвое
    f15 = chg20 * 0.4        # месячный — примерно на 60%
    if regime_trend == "down":
        f5, f15 = f5 - 1.0, f15 - 2.0
    elif regime_trend == "up":
        f5, f15 = f5 + 0.5, f15 + 1.0
    f5 += tone * 0.7
    f15 += tone * 1.2
    return {"change_pct_5d": round(max(-15.0, min(15.0, f5)), 1),
            "change_pct_15d": round(max(-25.0, min(25.0, f15)), 1),
            "comment": f"экстраполяция моментума (ранг {rank}, рынок {regime_trend or '?'}, "
                       f"новости {'+' if tone > 0 else ''}{tone})"}


@app.get("/api/forecast")
def forecast(top: int = 5) -> dict:
    """Прогноз «что вырастет через 5 и 15 дней»: LLM по топ-N бумагам пула.

    LLM смотрит сводки (техника + стратегии + новости + рынок) и даёт ожидаемое
    изменение в %. Без LLM — честная экстраполяция моментума (advice_source=tech).

    Ответ кэшируется на _FORECAST_TTL_S (час): обновлять 5/15-дневный прогноз
    чаще бессмысленно, а пересчёт без кэша дёргал LLM и новости на каждый клик.
    """
    cache_key = f"top{max(1, int(top))}"
    cached = _FORECAST_CACHE.get(cache_key)
    if cached and _time.time() - cached[0] < _FORECAST_TTL_S:
        return cached[1]
    # подборка с огромным cash — берём весь ранжированный пул без фильтра лотов
    rec = _build_recommendation(1_000_000_000.0, days=60)
    picks = [p for p in rec["picks"] if p.get("rank") is not None][:max(1, int(top))]
    regime_trend = rec.get("market_trend")
    try:
        all_news = fetch_news(feeds=_parse_feeds())
    except Exception:  # noqa: BLE001
        all_news = []
    out = []
    for p in picks:
        try:
            raw, source = _fetch_candles(p["ticker"], days=60)
            _, tone = digest_for_ticker(all_news, p["ticker"])
            out.append({"ticker": p["ticker"], "rank": p["rank"], "price": p.get("price"),
                        "score": p.get("score"), "news_tone": tone, "source": source,
                        **_tech_forecast(raw, p["rank"], regime_trend, tone)})
        except Exception as exc:  # noqa: BLE001
            out.append({"ticker": p["ticker"], "error": str(exc)})
    # LLM-слой поверх техники: один батч-промпт по всем топ-N
    if out:
        lines = [f"Рынок в целом: {regime_trend or 'не определён'}."]
        for r in out:
            if "error" in r:
                continue
            lines.append(
                f"{r['ticker']}: цена {r.get('price')} руб, техскор {r.get('score')}, "
                f"тон новостей {r.get('news_tone')}, "
                f"экстраполяция: 5д {r['change_pct_5d']}%, 15д {r['change_pct_15d']}%")
        try:
            answer = chat(FORECAST_SYSTEM_PROMPT, "\n".join(lines), fmt=FORECAST_SCHEMA)
            data = extract_json(answer)
            by_ticker = {str(d.get("ticker", "")).upper(): d
                         for d in data.get("items", []) if isinstance(d, dict)}
            for r in out:
                d = by_ticker.get(r.get("ticker", ""))
                if d:
                    r["change_pct_5d"] = d.get("change_pct_5d", r["change_pct_5d"])
                    r["change_pct_15d"] = d.get("change_pct_15d", r["change_pct_15d"])
                    r["comment"] = d.get("comment", r["comment"])
                    r["advice_source"] = "llm"
        except LLMError:
            for r in out:
                r["advice_source"] = "tech"
    else:
        pass
    result = {"market_trend": regime_trend, "items": out}
    _FORECAST_CACHE[cache_key] = (_time.time(), result)
    return result


# ============================== market data ==============================

@app.get("/api/candles/{ticker}")
def candles(ticker: str, days: int = 30) -> dict:
    """Свечи + индикаторы (SMA10, EMA10, RSI14) по тикеру. Свечи сохраняются в БД.

    days ограничен 1150: больше дневных свечей всё равно нет, а неограниченный
    параметр превращает любую кривую ссылку в долгий запрос (зависание UI)."""
    days = max(5, min(int(days), 1150))
    raw, source = _fetch_candles(ticker, days)
    try:
        _store_candles(ticker, raw, source)
    except Exception as exc:  # noqa: BLE001 — сохранение не должно ломать выдачу
        log.warning("store candles %s: %s", ticker, exc)
    df = calculate_indicators(pd.DataFrame(raw))
    rows = df.tail(days * 3).to_dict(orient="records")
    last = df.iloc[-1] if not df.empty else None
    return {
        "ticker": ticker.upper(), "source": source, "demo": source == "DEMO",
        "count": len(rows), "candles": rows,
        "last": None if last is None else {
            "ts": str(last.get("ts", "")), "close": float(last["close"]),
            "sma_10": None if pd.isna(last.get("sma_10")) else float(last["sma_10"]),
            "ema_10": None if pd.isna(last.get("ema_10")) else float(last["ema_10"]),
            "rsi_14": None if pd.isna(last.get("rsi_14")) else float(last["rsi_14"]),
        },
    }


@app.get("/api/news")
def news(limit: int = 40, include_empty: bool = False,
         gpt_only: bool = False) -> dict:
    """Свежие RSS-новости (РБК, Интерфакс, Ведомости, Ъ — или из .env RSS_FEEDS).

    Каждая новость помечается привязками к бумагам: поле tickers — список
    {ticker, tone}, где tone = news_tone заголовка (−2..+2, минус — падение).
    Привязка — только прямое упоминание компании (вес company из словаря
    сущностей: «сберманк», «греф», сам тикер и т.п.); отрасль/макро НЕ
    проставляем, иначе стрелки будут у каждой второй новости.

    Вердикт GPT (волна v30.21, кнопка «Прогнать все новости через GPT»):
    gpt_tickers / gpt_sentiment (pos/neg/neutral/empty) / gpt_note — если
    разметка уже была. Пустые (empty) по умолчанию СПРЯТАНЫ: владелец —
    «если GPT говорит что новость пустая — уберём её»; вернуть можно
    ?include_empty=1. gpt_only=1 (главная вкладка, владелец 31.12: «новости
    на главной должны быть уже прогнаны через GPT, мусора там не должно
    быть») — показываем ТОЛЬКО размеченное GPT: неразмеченные и мусор
    скрыты, список по мере прогонов GPT замещается чистой разметкой.
    """
    items = fetch_news(feeds=_parse_feeds(), limit_per_feed=limit)
    # вселенная тикеров: словарь сущностей + позиции портфеля (что реально держим)
    universe = list(TICKER_KEYWORDS.keys())
    try:
        pf = _client().get_portfolio()
        for p in pf.get("positions", []):
            t = (p.get("ticker") or "").upper()
            if t and t not in universe:
                universe.append(t)
    except Exception:  # noqa: BLE001 — без портфеля тегаем только словарь
        pass
    for it in items:
        title = it.get("title", "")
        # ВЕС НОВОСТИ (владелец 30.12: «хочу понимать, влияет ли на рынок»):
        # impact 0–10 + класс (macro/exchange/company/noise) на каждую новость
        imp, bucket = impact_of(title)
        it["impact"] = imp
        it["impact_kind"] = bucket
        tags = []
        for tk in universe:
            ok, _how, w = match_ticker_detail(title, tk)
            if ok and w >= WEIGHT_COMPANY:
                tags.append({"ticker": tk, "tone": news_tone(title)})
        it["tickers"] = tags
    # вердикты GPT из БД (если разметка уже проводилась)
    gpt_map: dict[str, dict] = {}
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            gpt_map = news_gpt_map(
                conn, [str(it.get("link") or "") for it in items])
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без БД просто без разметки
        pass
    for it in items:
        g = gpt_map.get(str(it.get("link") or ""))
        if g:
            it.update(g)
    if gpt_only:
        # главная вкладка: только прогнанное через GPT (мусор и неразмеченное — мимо)
        items = [it for it in items
                 if it.get("gpt_sentiment") in ("pos", "neg", "neutral")]
    elif not include_empty:
        items = [it for it in items
                 if it.get("gpt_sentiment") != "empty"]
    # v30.29 (владелец: «должна быть чёткая структура по дате и времени»):
    # строгий хронологический порядок — свежие сверху (весimpact остаётся
    # бейджем ⚡ на каждой новости, но не перемешивает список)
    items.sort(key=lambda x: str(x.get("ts") or x.get("published") or ""),
               reverse=True)
    return {"count": len(items), "news": items}


# ===== НОВОСТИ → GPT: экспертное мнение «на что влияет» (владелец 31.12) =====

def _news_gpt_question(items: list[dict]) -> str:
    """Компактная передача новостей (только данные, БЕЗ подсказок — владелец
    31.12: «вопрос масштабный и расширенный, никаких указаний, на что смотреть;
    ты просто спрашиваешь его») + открытый вопрос."""
    lines = []
    for i, it in enumerate(items, 1):
        ts = str(it.get("ts") or it.get("published") or it.get("dt") or "")[:16]
        src = str(it.get("source") or it.get("feed") or "").strip()
        title = " ".join(str(it.get("title") or "").split())[:160]
        lines.append(f"{i}. {ts} {src}: {title}")
    return (
        "Привет! Ниже — все свежие новости за сегодня, собранные нашими лентами "
        "(время, источник, заголовок). Посмотри на них целиком, как эксперт по "
        "рынку, и скажи развёрнуто всё, что видишь: что из этого важно, что на "
        "что влияет и чего стоит ждать дальше. Отвечай свободно, как считаешь "
        "нужным.\n\n"
        "НОВОСТИ:\n" + "\n".join(lines)
    )


def _news_gpt_followup_question() -> str:
    """Второй ход диалога (владелец 31.12: «ответ должен родить ещё минимум
    1 вопрос») — GPT сам ставит уточняющий вопрос и сам на него отвечает."""
    return (
        "Твой анализ принял. Теперь дальше: из того, что ты только что сказал, "
        "сформулируй 1–2 самых важных уточняющих вопроса, которые реально "
        "рождаются из твоего вывода, и сразу же дай на каждый развёрнутый "
        "ответ. Формат свободный: «Вопрос: …» — «Ответ: …»."
    )


@app.post("/api/news/gpt-impact")
def news_gpt_impact() -> dict:
    """Кнопка «🧠 Спросить GPT: на что влияют новости» на вкладке Новости.

    ДВА ХОДА ДИАЛОГА (владелец 31.12: вопрос масштабный, без подсказок; ответ
    должен породить минимум один вопрос): (1) отдаём GPT все свежие деловые
    новости (вес ≥3, до 25 штук) компактным списком и задаем ОТКРЫТЫЙ вопрос —
    что он видит и на что это влияет; (2) на его ответ просим поставить 1–2
    собственных уточняющих вопроса и тут же ответить на них. Возвращаем оба
    текста — вкладка Новости рисует их друг под другом.
    """
    items = fetch_news(feeds=_parse_feeds(), limit_per_feed=40)
    scored = []
    for it in items:
        imp, bucket = impact_of(str(it.get("title") or ""))
        it["impact"], it["impact_kind"] = imp, bucket
        if imp >= 3:
            scored.append(it)
    scored.sort(key=lambda x: -int(x["impact"]))
    scored = scored[:25]
    if not scored:
        return {"ok": False, "error": "деловых новостей за окно нет (вес ≥3)"}
    try:
        answer = gpt_advisor.ask(_news_gpt_question(scored), timeout=360)
    except Exception as exc:  # noqa: BLE001 — GPT может лежать, это не 500
        return {"ok": False, "error": f"GPT недоступен: {exc}",
                "count": len(scored)}
    followup = ""
    try:
        followup = gpt_advisor.ask(_news_gpt_followup_question(), timeout=360)
    except Exception as exc:  # noqa: BLE001 — второй ход не роняет первый
        followup = f"(уточняющий вопрос не удался: {exc})"
    agent._log_act("gpt", f"новости→GPT: {len(scored)} новостей, "
                          f"ответ {len(answer)} зн. + уточнение {len(followup)} зн.")
    return {"ok": True, "count": len(scored), "answer": answer,
            "followup": followup}


# ===== ПРОГОН ВСЕХ НОВОСТЕЙ ЧЕРЕЗ GPT (владелец 31.12): каждой новости —
# тикер(ы) и настроение (+/−/0), пустые помечаем и убираем из ленты =====

def _news_gpt_classify_question(items: list[dict]) -> str:
    """Список новостей + жёсткий построчный формат ответа (тут подсказки
    ОПРАВДАНЫ: нам нужна разметка, которую можно распарсить)."""
    lines = []
    for i, it in enumerate(items, 1):
        ts = str(it.get("ts") or it.get("published") or it.get("dt") or "")[:16]
        src = str(it.get("source") or it.get("feed") or "").strip()
        title = " ".join(str(it.get("title") or "").split())[:160]
        lines.append(f"{i}. {ts} {src}: {title}")
    return (
        "Ты — опытный трейдер-аналитик Московской биржи (и финансист тоже). "
        "Ниже свежие новости с наших лент. Пройди по ним по одной и для "
        "КАЖДОЙ ответь на вопрос: НА КАКОЙ ТИКЕР (или тикеры) влияет эта "
        "новость? Ты САМ определяешь тикер: если в новости названа компания, "
        "бренд, банк или фамилия первого лица — переведи её в тикер MOEX "
        "(Сбербанк → SBER, Газпром → GAZP, Лукойл → LKOH, Яндекс → YDEX, "
        "МТС → MTSS, Татнефть → TATN, Северсталь → CHMF, Норникель → GMKN, "
        "аэрофлот → AFLT и т.д.). ВАЖНО: этот список — только ПРИМЕРЫ, "
        "НЕ ограничивайся им: используй любой реальный тикер MOEX (их "
        "несколько сотен — Сургутнефтегаз → SNGS, Полюс → PLZL, Яндекс — "
        "YDEX, Озон → OZON, ВкусВилл → VSKT, РусГидро → HYDR, Интер РАО "
        "→ IRAO, Мосбиржа → MOEX и любые другие). Отраслевые новости — "
        "тикеры главных представителей отрасли; рынок целиком — IMOEX; "
        "рубль/ставка — RUB. "
        "Для КАЖДОЙ новости выдай ровно одну строку в формате:\n"
        "N | ТИКЕРЫ | ЗНАК | СУТЬ\n"
        "ТИКЕРЫ — тикеры бумаг MOEX, на которые новость влияет (пример: "
        "SBER, GAZP), через запятую; рынок целиком — IMOEX, рубль — RUB; "
        "«-» только если новость вовсе не касается ни одной бумаги.\n"
        "ЗНАК: «+» — положительно (цена вверх), «-» — отрицательно (вниз), "
        "«0» — нейтрально или неясно, «ПУСТО» — новость пустая (рынок не "
        "касается: реклама, пиар, шоу-бизнес, происшествия без рыночных "
        "последствий) — такие уйдут в мусорку.\n"
        "СУТЬ — своими словами до 60 знаков, почему такой знак.\n"
        "Ничего не пропускай и ничего не добавляй: строк ровно столько же, "
        "сколько новостей.\n\n"
        "НОВОСТИ:\n" + "\n".join(lines)
    )


def _parse_news_gpt_classify(answer: str) -> dict[int, dict]:
    """Разбор строк «N | ТИКЕРЫ | ЗНАК | СУТЬ» → {N: {tickers, sentiment, note}}."""
    out: dict[int, dict] = {}
    for raw in str(answer).splitlines():
        m = re.match(
            r"^\s*(\d{1,3})\s*[|｜]\s*([^|]*?)\s*[|｜]\s*([^|]*?)\s*[|｜]\s*(.+?)\s*$",
            raw)
        if not m:
            continue
        try:
            n = int(m.group(1))
        except ValueError:
            continue
        tick = m.group(2).strip().upper().replace("Ё", "Е")
        sign = m.group(3).strip().upper()
        note = m.group(4).strip()
        if sign in ("ПУСТО", "ПУСТАЯ", "EMPTY", "ПУСТАЯ НОВОСТЬ"):
            sent = "empty"
        elif sign.startswith("+"):
            sent = "pos"
        elif sign.startswith(("−", "-")):
            sent = "neg"
        else:
            sent = "neutral"
        out[n] = {
            "tickers": "" if tick in ("-", "—", "–", "") else tick,
            "sentiment": sent,
            "note": note,
        }
    return out


_CLASSIFY_BATCH = 100


def _run_news_gpt_classify() -> dict:
    """Общий механизм прогона новостей через GPT (ручник + авто-каждые 3 ч).

    Пул — ВСЕ новости, которые копит сборщик в БД и у которых ещё нет
    вердикта (news_list_unmarked, до 100 за заход; следующий прогон
    доберёт остальные). Каждой GPT назначает тикер(ы) MOEX и знак:
    «+»/«−»/«0» или «ПУСТО». Привязанные — в ленту и выборку направлений,
    непривязанные («ПУСТО») удаляются НАВСЕГДА из ленты И из БД
    (владелец 31.12: «новости, которые не влияют, авто удаляются из ленты
    и памяти»).
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        items = news_list_unmarked(conn, limit=_CLASSIFY_BATCH)
    finally:
        conn.close()
    if not items:
        return {"ok": True, "total": 0, "classified": 0, "empty": 0,
                "purged": 0, "answer": "",
                "note": "все новости в копилке уже размечены"}
    try:
        answer = gpt_advisor.ask(_news_gpt_classify_question(items),
                                 timeout=600)
    except Exception as exc:  # noqa: BLE001 — GPT может лежать, это не 500
        return {"ok": False, "error": f"GPT недоступен: {exc}",
                "count": len(items)}
    parsed = _parse_news_gpt_classify(answer)
    saved = 0
    conn = create_connection(str(config.DB_PATH))
    try:
        for i, it in enumerate(items, 1):
            v = parsed.get(i)
            if not v:
                continue
            save_news_gpt(conn, it["link"], v["tickers"],
                          v["sentiment"], v["note"])
            saved += 1
        # v30.28: мусор («ПУСТО») — не спрятать, а СТЕРЕТЬ из памяти (БД):
        # пул самоочищается, разметка остаётся чистой выборкой для LLM
        cur = conn.execute("DELETE FROM news WHERE gpt_sentiment = 'empty'")
        purged = cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    empty = sum(1 for v in parsed.values() if v["sentiment"] == "empty")
    agent._log_act("gpt", f"прогон новостей: {len(items)} шт, разметил {saved} "
                          f"(в мусор {empty}, стёрто из БД {purged})")
    return {"ok": True, "total": len(items), "classified": saved,
            "empty": empty, "purged": purged, "answer": answer}


@app.post("/api/news/gpt-classify")
def news_gpt_classify() -> dict:
    """Кнопка «🧹 Прогнать все новости через GPT» на вкладке Новости."""
    return _run_news_gpt_classify()


def _news_gpt_classify_loop() -> None:
    """Каждые NEWS_GPT_CLASSIFY_HOURS (по умолчанию 3) часов прогоняем ВСЕ
    накопленные новости через GPT (владелец 31.12: «каждые 3 часа мы
    прогоняем все новости, которые собрал, через GPT; непривязанные авто
    удаляются из ленты и памяти»). Первый прогон — через 5 минут после
    старта; GPT-окно одно, _ask_lock разруливает наложение с ручными
    вопросами. Сбой цикла не роняет поток."""
    hours = max(1, int(config.NEWS_GPT_CLASSIFY_HOURS))
    _time.sleep(300)   # даём бэкенду и GPT-окну спокойно подняться
    while True:
        try:
            res = _run_news_gpt_classify()
            if res.get("ok") and res.get("total"):
                agent._log_act(
                    "gpt",
                    f"⟳ авто-прогон новостей (каждые {hours} ч): разметил "
                    f"{res.get('classified')}/{res.get('total')}, в мусор "
                    f"{res.get('empty')}")
        except Exception as exc:  # noqa: BLE001 — живём дальше
            log.warning("auto news classify: %s", exc)
        _time.sleep(hours * 3600)


def _news_gpt_day_question(items: list[dict]) -> str:
    """«Итог дня»: весь список новостей за день + открытый вопрос — обзор
    и мнение GPT по всему дню (владелец 31.12: «GPT отдал информацию и
    своё мнение по всему дню»)."""
    lines = []
    for i, it in enumerate(items, 1):
        ts = str(it.get("ts") or "")[11:16]
        src = str(it.get("source") or "").strip()
        title = " ".join(str(it.get("title") or "").split())[:160]
        lines.append(f"{i}. {ts} {src}: {title}")
    return (
        "Привет! Ниже — ВСЕ новости за сегодня, которые накопили наши ленты "
        "(время, источник, заголовок). Дай итог всего дня, как эксперт по "
        "рынку: 1) что сегодня произошло по фактам; 2) что из этого "
        "главное и на что это влияет (акции, сектора, рубль); 3) твоё "
        "мнение — чего ждать завтра и на что смотреть. Отвечай свободно и "
        "развёрнуто, как считаешь нужным.\n\n"
        f"НОВОСТИ ЗА ДЕНЬ ({len(items)} шт.):\n" + "\n".join(lines)
    )


@app.post("/api/news/gpt-day")
def news_gpt_day() -> dict:
    """Кнопка «📅 Итог дня через GPT» на вкладке Новости.

    Собираем ВСЕ новости, накопленные сборщиком за сегодня (пустые уже
    выброшены), отдаём GPT одним списком и просим обзор всего дня +
    личное мнение. Печатает несколько минут — GPT пишет в своём окне.
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        items = news_of_day(conn, limit=150)
    finally:
        conn.close()
    if not items:
        return {"ok": False, "error": "новостей за день в копилке нет"}
    try:
        answer = gpt_advisor.ask(_news_gpt_day_question(items), timeout=600)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"GPT недоступен: {exc}",
                "count": len(items)}
    agent._log_act("gpt", f"итог дня: {len(items)} новостей, "
                          f"ответ {len(answer)} зн.")
    return {"ok": True, "count": len(items), "answer": answer}


# ===== ВСЕ НОВОСТИ → ВЛИЯНИЕ НА ТИКЕРЫ (владелец 31.12): «прям кнопка,
# отправить все новости в GPT… проанализируй новости и дай их как влияние
# на тикеры, красные вниз, зелёные вверх»; «важно, чтобы одни и те же
# новости не выводились в GPT — один прогон кусок, новый прогон — новый
# кусок»; «а потом их уже разбираешь сам с помощью ЛЛМ» =====

def _split_gpt_tickers(raw: str) -> set[str]:
    """Строку «SBER, GAZP» из разметки GPT → множество тикеров."""
    return {t.strip().upper() for t in str(raw or "").split(",")
            if t.strip()}


def _gpt_tone_map(hours: int = 24) -> dict[str, int]:
    """{тикер: −1|0|+1} из GPT-разметки новостей за окно — ОДИН запрос
    на весь скан (в _scan_row ходит 8 потоков, им разметку отдаём готовой).

    Это тот самый «одинаковый анализ новостей» (владелец 31.12): разметка,
    которую расставил классификатор GPT (кнопка «Все новости → тикеры» и
    авто-прогон), теперь влияет и на подборку, и на советы автопилота,
    а не только на ленту вкладки Новости."""
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            rows = conn.execute(
                "SELECT gpt_tickers, gpt_sentiment FROM news "
                "WHERE ts >= datetime('now', 'localtime', ?) "
                "AND gpt_tickers IS NOT NULL AND gpt_tickers != '' "
                "AND gpt_sentiment IN ('pos','neg')",
                (f"-{int(hours)} hours",)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без разметки просто без тона
        return {}
    score: dict[str, int] = {}
    for tick, sent in rows:
        w = 1 if sent == "pos" else -1
        for t in _split_gpt_tickers(tick):
            if re.fullmatch(r"[A-Z0-9_]{2,12}", t):
                score[t] = score.get(t, 0) + w
    return {t: (1 if s > 0 else -1 if s < 0 else 0) for t, s in score.items()}


def _gpt_tone_for_ticker(ticker: str, hours: int = 24) -> int:
    """Тон GPT-разметки по одной бумаге (для советов _advice_for)."""
    return _gpt_tone_map(hours).get(str(ticker).upper(), 0)


def _gpt_ticker_rows(hours: int = 24) -> list[dict]:
    """Красно-зелёная таблица «новости → тикеры» из РАЗМЕТКИ в БД.

    Собирается на стороне приложения из всех отмеченных новостей за окно:
    по каждой бумаге — сколько «+» и «−» новостей, итоговое направление
    (dir: up/down/flat) и сила 1–5 (сеть перевешивает одиночку). Один и
    тот же кусок новостей в GPT НЕ уходит повторно — таблица растёт из
    копилки разметки (владелец 31.12)."""
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            rows = conn.execute(
                "SELECT gpt_tickers, gpt_sentiment, gpt_note FROM news "
                "WHERE ts >= datetime('now', 'localtime', ?) "
                "AND gpt_tickers IS NOT NULL AND gpt_tickers != '' "
                "AND gpt_sentiment IN ('pos','neg','neutral') "
                "ORDER BY id DESC", (f"-{int(hours)} hours",)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без БД просто пустая таблица
        return []
    agg: dict[str, dict] = {}
    for tick, sent, note in rows:
        s = {"pos": "pos", "neg": "neg"}.get(str(sent or ""), "neutral")
        for t in _split_gpt_tickers(tick):
            if not re.fullmatch(r"[A-Z0-9_]{2,12}", t):
                continue
            a = agg.setdefault(t, {"pos": 0, "neg": 0, "neutral": 0,
                                   "news": 0, "notes": []})
            a[s] += 1
            a["news"] += 1
            if note and note not in a["notes"] and len(a["notes"]) < 3:
                a["notes"].append(str(note))
    out = []
    for t, a in agg.items():
        net = a["pos"] - a["neg"]
        out.append({
            "ticker": t,
            "dir": "up" if net > 0 else ("down" if net < 0 else "flat"),
            "strength": min(5, max(1, abs(net) + (1 if a["news"] >= 3 else 0))),
            "pos": a["pos"], "neg": a["neg"], "news": a["news"],
            "note": " • ".join(a["notes"]),
        })
    # сверху — самые сильные движения (в любую сторону), затем остальные
    out.sort(key=lambda r: (-int(r["strength"]), r["ticker"]))
    return out


def _only_gpt_marked(items: list[dict]) -> list[dict]:
    """Оставить только новости, размеченные GPT (есть вердикт pos/neg/neutral
    с тикерами). Единый фильтр выборки направлений — тестируется отдельно."""
    return [i for i in items
            if i.get("gpt_sentiment") in ("pos", "neg", "neutral")]


@app.post("/api/news/gpt-tickers")
def news_gpt_tickers() -> dict:
    """ЕДИНСТВЕННАЯ GPT-кнопка вкладки Новости — «Разобрать свежие новости».

    Полный конвейер (владелец 31.12: «каждые 3 часа мы прогоняем все
    новости, которые собрал, через GPT; новости, которые не влияют, авто
    удаляются из ленты и памяти»): (1) в GPT уходит ТОЛЬКО новый кусок —
    новости копилки ещё без вердикта (без повторов!); (2) GPT сам
    определяет по каждой тикер(ы) MOEX и знак; (3) привязанные — в БД
    (питают таблицу, подборку направлений и автопилот), «ПУСТО» —
    стираются из ленты И из БД; (4) красно-зелёная таблица — из ВСЕЙ
    разметки за 24 ч (_gpt_tone_map)."""
    conn = create_connection(str(config.DB_PATH))
    try:
        items = news_list_unmarked(conn, limit=_CLASSIFY_BATCH)
    finally:
        conn.close()
    sent_n, classified_n, empty_n, purged_n = 0, 0, 0, 0
    if items:
        res = _run_news_gpt_classify()
        if not res.get("ok"):
            return {**res, "rows": _gpt_ticker_rows()}
        sent_n = int(res.get("total") or 0)
        classified_n = int(res.get("classified") or 0)
        empty_n = int(res.get("empty") or 0)
        purged_n = int(res.get("purged") or 0)
    rows = _gpt_ticker_rows()
    agent._log_act("gpt", f"разбор свежих новостей: в GPT ушло {sent_n} новых, "
                          f"размечено {classified_n}, мусор {empty_n} "
                          f"(стёрто {purged_n}); таблица по 24 ч: {len(rows)} бумаг")
    return {"ok": True, "sent": sent_n, "classified": classified_n,
            "empty": empty_n, "purged": purged_n, "rows": rows}


# ============================== экономика → курс рубля ==============================
# ВАЖНО: эти роуты объявлены ДО /api/news/{ticker}, иначе FastAPI съедает
# "directions"/"econ"/"direction" как имя тикера.

# Парсер макро-новостей (ЦБ РФ, РБК-Экономика, Ведомости-Финансы, Ъ-Финансы):
# сухие выжимки по темам с механикой влияния. Работает без LLM; нарратив — опционально.

@app.get("/api/news/econ")
def news_econ(hours: int = 24) -> dict:
    """Сухая выжимка экономических новостей за часы: тема + влияние на рубль."""
    return econ_digest(hours=hours)


@app.get("/api/news/directions")
def news_directions() -> dict:
    """Список готовых направлений для фильтра новостей (любой тикер тоже подходит)."""
    return {"directions": sorted(DIRECTION_KEYWORDS.keys())}


@app.get("/api/news/direction/{name}")
def news_direction(name: str, hours: int = 24) -> dict:
    """Сухая выжимка новостей ПО ЛЮБОМУ НАПРАВЛЕНИЮ: сектор (нефтегаз, банки,
    металлы, тех, ритейл, валюта, облигации), макро (econ) или любой тикер.
    Выбираете направление — новости и механика влияния перестраиваются под него.

    Вердикты GPT (v30.28): в выборку направления идут ТОЛЬКО новости,
    размеченные GPT (с тикером(ами) и знаком) — «сюда ты заливаешь все,
    что тебе разметил GPT, для своего анализа от LLM». Неразмеченные ещё
    появятся после ближайшего прогона (авто каждые 3 ч или кнопка
    «Разобрать свежие новости»); мусор («ПУСТО») стирается из БД сразу.
    """
    name = name.strip()
    digest = (econ_digest(hours=hours) if normalize_direction(name) == "econ"
              else direction_digest(name, hours=hours))
    items = digest.get("items") or []
    # v30.29 (владелец: «тут все новости, уже прошедшие через GPT с метками
    # тикеров»): дополняем свежий срез RSS копилкой GPT-разметки из БД за 48 ч
    # — размеченная новость видна в направлении, даже если ушла из лент RSS.
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            # 31.12 (владелец: «накопительная история»): окно копилки — по
            # параметру hours (не жёсткие 48 ч): 24 → сутки, 72 → 3 дня,
            # 168 → неделя. Часы клэмпим (SQL-инъекция через hours невозможна —
            # int, но и разумные пределы держим).
            hh = max(1, min(int(hours or 24), 24 * 30))
            rows = conn.execute(
                "SELECT ts, source, title, link, gpt_tickers, gpt_sentiment, "
                "gpt_note FROM news "
                "WHERE gpt_sentiment IN ('pos','neg','neutral') "
                f"AND ts >= datetime('now', 'localtime', '-{hh} hours') "
                "ORDER BY id DESC LIMIT 600").fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без БД только свежий срез
        rows = []
    seen = {str(i.get("link") or "") for i in items}
    dir_key = str(name).strip().upper()
    for ts, source, title, link, tick, sent, note in rows:
        if str(link or "") in seen:
            continue
        # v30.30 (владелец: «все новости, прогнанные через GPT, не
        # подставляются в Направление»): раньше матчили только заголовок —
        # новость «Сбербанк повысил ставки» с разметкой «SBER» не попадала
        # в направление SBER. Теперь достаточно и совпадения ТИКЕРА из
        # разметки GPT — ради этих меток копилка и существует.
        gpt_hits = dir_key and dir_key in _split_gpt_tickers(tick)
        if gpt_hits or match_direction(str(title or ""), name):
            items.append({
                "ts": ts, "source": source, "title": title, "link": link,
                "theme": "GPT-копилка", "impact": 0,
                "tone": 1 if sent == "pos" else -1 if sent == "neg" else 0,
                "gpt_tickers": tick or "", "gpt_sentiment": sent,
                "gpt_note": note or "",
            })
    items.sort(key=lambda i: str(i.get("ts") or ""), reverse=True)
    if items:
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                gmap = news_gpt_map(conn, [str(i.get("link") or "")
                                           for i in items])
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — без БД без разметки
            gmap = {}
        for it in items:
            g = gmap.get(str(it.get("link") or ""))
            if g:
                it.update(g)
        digest["items"] = _only_gpt_marked(items)
        digest["count"] = len(digest["items"])
    return digest


@app.post("/api/news/direction/{name}/summary")
def news_direction_summary(name: str, hours: int = 24) -> dict:
    """LLM-обзор новостей по направлению (перестраивает картину под выбор)."""
    name = name.strip()
    digest = (econ_digest(hours=hours) if normalize_direction(name) == "econ"
              else direction_digest(name, hours=hours))
    if not digest.get('items',''):
        return {"summary": "За окно времени новостей по направлению не найдено.",
                "count": 0, "direction": digest.get("direction", name)}
    system = (
        "Ты — финансовый аналитик. По заголовкам новостей составь сухой обзор "
        "для частного инвестора ПО ВЫБРАННОМУ НАПРАВЛЕНИЮ: что происходит, "
        "какие факторы сейчас главные и как они обычно влияют на этот актив/сектор. "
        "Без советов покупать/продавать. 5-8 предложений по-русски."
    )
    digest.setdefault('direction', name); user = direction_summary_prompt(digest)
    try:
        raw = chat(system, user)
        from .llm_client import extract_json
        data = extract_json(raw)
        summary = str(data.get("summary") or data.get("text") or "").strip()
        if not summary:
            summary = "Модель не вернула текст обзора — см. сырые выжимки."
    except LLMError as exc:
        raise HTTPException(502, str(exc))
    return {"summary": summary, "count": digest.get('count',''), "tone": digest.get('tone',''),
            "direction": digest.get("direction", name)}


class NewsGptIn(BaseModel):
    direction: str = ""
    question: str = ""


@app.post("/api/news/gpt-analyze")
def news_gpt_analyze(body: NewsGptIn) -> dict:
    """Полноценный промпт (форма запроса) в платный GPT: новости направления +
    вопрос владельца. Ответ сохраняется в журнал advisor_qa (GPT учит модель),
    подсвеченные им ключевые слова автоматически вливаются в поиск новостей."""
    if not (gpt_advisor.available() and gpt_advisor.status().get("logged_in")):
        raise HTTPException(
            400, "GPT не подключён — открой вкладку «🧠 GPT» и нажми «Подключить GPT»")
    name = body.direction.strip() or "econ"
    digest = (econ_digest() if normalize_direction(name) == "econ"
              else direction_digest(name))
    if not digest.get("items"):
        return {"answer": "Свежих новостей по направлению нет — анализировать нечего. "
                          "Выбери другое направление или зайди позже.",
                "count": 0, "tone": 0, "direction": name,
                "keywords_added": [], "keywords_all": []}
    user = news_gpt_prompt(digest, body.question.strip())
    try:
        answer = gpt_advisor.ask(user, timeout=300)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"GPT не ответил: {exc}")
    # ответ → в обучающий журнал (локальная модель читает прошлые мнения GPT)
    conn = create_connection(str(config.DB_PATH))
    if conn is not None:
        try:
            gpt_advisor.save_qa(conn, name.upper(), user, answer, None, None)
        finally:
            conn.close()
    # самонастройка поиска: «КЛЮЧЕВЫЕ СЛОВА» из ответа → в фильтр новостей
    kws = extract_gpt_keywords(answer)
    merged = add_gpt_keywords(name, kws) if kws else []
    return {"answer": answer, "count": digest.get("count", 0),
            "tone": digest.get("tone", 0), "direction": digest.get("direction", name),
            "keywords_added": kws, "keywords_all": merged}


@app.get("/api/news/gpt-keywords")
def news_gpt_keywords() -> dict:
    """Накопленные ключевые слова от GPT: что уже добавлено в поиск по направлениям."""
    return {"keywords": load_gpt_keywords()}


@app.post("/api/news/econ/summary")
def news_econ_summary(hours: int = 24) -> dict:
    """LLM-обзор выжимки экономических новостей (сухой нарратив, JSON)."""
    digest = econ_digest(hours=hours)
    if not digest.get('items',''):
        return {"summary": "За окно времени экономических новостей не найдено.",
                "count": 0}
    system = (
        "Ты — финансовый аналитик. По заголовкам экономических новостей составь "
        "сухой обзор для частного инвестора: какие факторы сейчас двигают рубль "
        "и рынок (ставка ЦБ, нефть, санкции, мировые ЦБ). Без советов покупать/"
        "продавать. 5-8 предложений по-русски."
    )
    user = econ_summary_prompt(digest)
    try:
        raw = chat(system, user)
        from .llm_client import extract_json
        data = extract_json(raw)
        summary = str(data.get("summary") or data.get("text") or "").strip()
        if not summary:
            summary = "Модель не вернула текст обзора — см. сырые выжимки."
    except LLMError as exc:
        raise HTTPException(502, str(exc))
    return {"summary": summary, "count": digest.get('count',''), "tone": digest.get('tone',''),
            "themes": digest.get('themes','')}


@app.get("/api/news/{ticker}")
def news_by_ticker(ticker: str, hours: int = 24) -> dict:
    """Дайджест новостей по тикеру + суммарная тональность (-2..+2)."""
    items = fetch_news(feeds=_parse_feeds())
    digest, tone = digest_for_ticker(items, ticker.upper(), hours=hours)
    return {"ticker": ticker.upper(), "hours": hours, "tone": tone, "digest": digest}


# ============================== глубокий анализ (история 3 года) ==============================
# Фишка «зашёл — хочу купить доллар — смотрю историю пары за 3 года»: сезонность,
# выбросы, коридор. Ответ даёт код (числа) + опционально LLM (проговаривание).

@app.post("/api/depth/{ticker}/gpt-history")
def depth_gpt_history(ticker: str) -> dict:
    """Мнение платного GPT по 3-летней истории бумаги (кнопка на «Аналитике»).

    Собирает: карточку depth_analysis (коридор, сезонность, выбросы, годы,
    what-if, конус) + новости по бумаге + макро-ленту. Вопрос структурирован
    (build_history_question), ответ GPT строго фиксированной формы — падает
    в advisor_qa, локальная модель учится на полях КАРТИНА/ВЫБРОСЫ/ЗАДАНИЕ.
    """
    ticker = ticker.upper().strip()
    candles, src = _fetch_candles(ticker, 1095)
    stats = depth_analysis(candles)
    if stats.get("error"):
        raise HTTPException(400, f"История коротка для разбора: {stats['error']}")
    stats["ticker"] = ticker
    stats["price"] = stats.get("price")
    news_items: list[str] = []
    try:
        items = fetch_news(feeds=_parse_feeds())
        news_items, _tone = digest_for_ticker(items, ticker, hours=24)
    except Exception:  # noqa: BLE001 — новости не блокируют вопрос
        pass
    world_news: list[str] = []
    try:
        econ = econ_digest(hours=24, max_items=40)
        world_news = [f"{it.get('theme', '')}: {it.get('title', '')[:160]}"
                      for it in (econ.get("items") or [])[:5]]
    except Exception:  # noqa: BLE001
        pass
    if not (gpt_advisor.available() and gpt_advisor.status().get("logged_in")):
        raise HTTPException(400, "GPT не подключён: открой вкладку «Настройки» "
                                 "→ «Подключить GPT» и войди в Merlin.")
    question = gpt_advisor.build_history_question(ticker, stats,
                                                  news_items, world_news)
    answer = None
    for attempt in range(2):   # как в _gpt_consult: Merlin бывает занят
        try:
            answer = gpt_advisor.ask(question, timeout=240)
            break
        except RuntimeError as exc:
            if "занят" in str(exc) or attempt:
                raise HTTPException(504, f"GPT занят другим вопросом: {exc}")
            _time.sleep(20)
    if not answer:
        raise HTTPException(504, "GPT не ответил (Merlin занят или таймаут) — "
                                 "попробуй ещё раз через пару минут.")
    verdict, conf = gpt_advisor.parse_verdict(answer)
    saved = False
    try:
        conn = create_connection(str(config.DB_PATH))
        gpt_advisor.save_qa(conn, ticker, question, answer, verdict, conf)
        conn.close()
        saved = True
    except Exception as exc:  # noqa: BLE001 — журнал не роняет кнопку
        log.warning("advisor_qa (gpt-history): %s", exc)
    return {"answer": answer, "verdict": verdict, "confidence": conf,
            "saved": saved, "stats": {k: stats.get(k) for k in
                                      ("range_3y", "total_return_%", "outliers")}}


@app.get("/api/depth/{ticker}")
def depth(ticker: str, days: int = 1095, narrative: bool = True) -> dict:
    """Глубокий анализ истории: сезонность по месяцам, выбросы, коридор 3 лет.

    narrative=true — добавляет сухое текстовое резюме (код, без LLM, всегда быстро).

    Результат кэшируется на _DEPTH_TTL_S (час): повторный клик по «выбросам»
    отдаётся мгновенно, свечи и конус не пересчитываются, прогноз не дублируется.
    """
    ticker = ticker.upper().strip()
    cached = _DEPTH_CACHE.get(ticker)
    if cached and _time.time() - cached[0] < _DEPTH_TTL_S:
        stats = dict(cached[1])
    else:
        candles, source = collect_history(_fetch_candles, ticker, days=min(days, 1100))
        stats = depth_analysis(candles)
        stats["ticker"] = ticker
        stats["source"] = source
        if not stats.get("error"):
            # самокоррекция по журналу прогнозов + запись нового прогноза в журнал
            try:
                conn = create_connection(str(config.DB_PATH))
                if conn is not None:
                    try:
                        cal = calibration_for(conn, ticker)
                        if stats.get("forecast"):
                            pts = stats["forecast"].get("points") or []
                            if pts:
                                stats["forecast"]["base_price"] = float(candles[-1]["close"])
                                # переточек конуса с калибровкой (дрейф/ширина)
                                fc = forecast_cone(candles, horizon=30, fit_days=120,
                                                   band_mult=cal.get("band_mult", 1.0),
                                                   drift_scale=cal.get("drift_scale", 1.0))
                                if fc:
                                    stats["forecast"] = fc
                                record_forecast(conn, ticker, stats["forecast"],
                                                source="depth", horizon=30,
                                                fit_days=120,
                                                base_date=str(candles[-1]["ts"])[:10])
                        note = correction_note(cal)
                        if note:
                            stats["forecast_correction"] = note
                    finally:
                        conn.close()
            except Exception as exc:  # noqa: BLE001 — журнал не роняет анализ
                log.warning("forecast journal (depth %s): %s", ticker, exc)
        _DEPTH_CACHE[ticker] = (_time.time(), dict(stats))
    if narrative and not stats.get("error"):
        stats["narrative"] = narrative_text(stats)
    return stats


@app.get("/api/depth/{ticker}/llm")
def depth_llm(ticker: str, days: int = 1095) -> dict:
    """LLM-нарратив по глубокому анализу (объяснение истории человеческим языком)."""
    ticker = ticker.upper().strip()
    candles, source = collect_history(_fetch_candles, ticker, days=min(days, 1100))
    stats = depth_analysis(candles)
    stats["ticker"] = ticker
    if stats.get("error"):
        return {"narrative": stats["error"], "stats": stats}
    try:
        raw = chat(
            "Ты — финансовый аналитик. Отвечай СТРОГО JSON без текста вокруг: "
            '{"summary": "объяснение по-русски, 6-10 предложений"}. '
            "Опирайся только на данные пользователя, без советов покупать/продавать.",
            llm_narrative_prompt(stats), fmt=SUMMARY_SCHEMA)
        try:
            data = extract_json(raw)
            narrative = str(data.get("summary") or data.get("text") or "").strip()
        except LLMError:
            narrative = ""
        if not narrative:
            narrative = raw.strip() or narrative_text(stats)
    except LLMError as exc:
        raise HTTPException(502, f"Ollama недоступна, используй обычный "
                                 f"/api/depth/{ticker} (текст из кода): {exc}")
    return {"narrative": narrative, "stats": stats}


@app.get("/api/dividends/{ticker}")
def dividends_endpoint(ticker: str, ahead_days: int = 45) -> dict:
    """Дивиденды и ближайшая отсечка реестра («дивидендный гэп»).

    Двойной контур: T-Invest GetDividends (если есть токен) → открытый
    MOEX ISS → source="none". Токен не обязателен: MOEX отдаёт бесплатно.
    """
    ticker = ticker.upper().strip()
    from .dividends import dividends_info
    client = None
    if not config.demo_mode():
        try:
            client = _client()
        except Exception as exc:  # noqa: BLE001 — есть фолбэк на MOEX
            log.warning("dividends: tinkoff client недоступен: %s", exc)
    return dividends_info(ticker, client=client, ahead_days=ahead_days)


# ============================== стратегии, скоринг, бэктест ==============================
# Супер-проект (25.12): лучшее из открытых проектов Т-Инвестиций —
# слой стратегий (invest-bot), Калман (NeuroInvest), скоринг-карточки (ttb),
# бэктест-эмулятор (tinkoff-invest). Всё работает без LLM — мгновенно.

@app.get("/api/strategies/{ticker}")
def strategies_endpoint(ticker: str, days: int = 60) -> dict:
    """Голоса всех стратегий по тикеру + итоговый ансамбль-совет."""
    ticker = ticker.upper().strip()
    raw, source = _fetch_candles(ticker, days)
    ens = ensemble(raw)
    return {"ticker": ticker, "source": source, "bars": len(raw),
            "vote": ens["vote"], "score": ens["score"], "agree": ens["agree"],
            "signals": ens.get("signals", [])}


@app.get("/api/score/{ticker}")
def score_endpoint(ticker: str, days: int = 90) -> dict:
    """Скоринг-карточка инструмента (0..100) с компонентами + режим рынка."""
    ticker = ticker.upper().strip()
    raw, source = _fetch_candles(ticker, days)
    regime = _market_regime(days=90)
    card = instrument_score(raw, market_trend=regime.get("trend"))
    card.update({"ticker": ticker, "source": source, "market_regime_source": regime.get("source")})
    return card


@app.get("/api/watchlist-score")
def watchlist_score(days: int = 90) -> dict:
    """Скоринг-карточки всех тикеров ватчлиста (для дашборда одним запросом)."""
    tickers = [t.strip().upper() for t in config.WATCHLIST.split(",") if t.strip()]
    # режим рынка один на весь ватчлист: сначала IMOEX, фолбэк — композит по кэшу
    try:
        regime_trend = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001 — режим не должен ломать скоринг
        regime_trend = None
    out = []
    for t in tickers:
        try:
            raw, source = _fetch_candles(t, days)
            card = instrument_score(raw, market_trend=regime_trend)
            out.append({"ticker": t, "source": source, **card})
        except HTTPException as exc:
            out.append({"ticker": t, "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001 — один тикер не роняет ватчлист
            out.append({"ticker": t, "error": str(exc)})
    out.sort(key=lambda c: (c.get("score") is None, -(c.get("score") or 0)))
    return {"count": len(out), "scores": out}


class BacktestIn(BaseModel):
    ticker: str
    days: int = 180
    strategy: str = "sma_cross"
    fee: float = 0.003                 # комиссия за сделку (0.0005 — активный тариф)
    slippage: float = 0.0005           # проскальзывание на сделку (доля)
    risk_free_annual_pct: float = 0.0  # безрисковая ставка, % годовых (напр. LQDT)
    max_hold_bars: int | None = None   # свинг: time-stop, баров
    stop_pct: float | None = None      # свинг: стоп-лосс от входа
    take_pct: float | None = None      # свинг: тейк-профит от входа


@app.post("/api/backtest")
def backtest(body: BacktestIn) -> dict:
    """Бэктест: fee + проскальзывание, эталоны buy&hold и безрисковая ставка."""
    ticker = body.ticker.upper().strip()
    raw, source = _fetch_candles(ticker, body.days)
    result = run_backtest(raw, strategy=body.strategy,
                          fee=body.fee,
                          slippage=body.slippage,
                          risk_free_annual_pct=body.risk_free_annual_pct,
                          max_hold_bars=body.max_hold_bars,
                          stop_pct=body.stop_pct,
                          take_pct=body.take_pct)
    return {"ticker": ticker, "source": source, "bars": len(raw), **result}


@app.get("/api/styles")
def styles_summary(ticker: str, fee: float = 0.0005) -> dict:
    """Модели торговли (стили) по бумаге: свинг/моментум/позиционная/
    долгосрочная — сигнал каждой сейчас + бэктест именно её правил."""
    tk = ticker.upper().strip()
    if not tk:
        raise HTTPException(400, "Пустой тикер")
    candles, _src = _fetch_candles(tk, days=400)
    if len(candles) < 60:
        raise HTTPException(502, f"мало истории по {tk} ({len(candles)} свечей)")
    return styles.style_report(candles, fee=fee)


@app.get("/api/swing")
def swing_summary(ticker: str, days: int = 180, fee: float = 0.0005,
                  max_hold_bars: int = 3, stop_pct: float = 0.02,
                  take_pct: float = 0.03) -> dict:
    """Свинг-сводка 1–3 дня: сигналы трёх свинг-стратегий + общий вердикт +
    мини-бэктест каждой (time-stop/стоп/тейк, активный тариф 0.05% по умолчанию).

    Это отдельный режим от общего ансамбля: mean reversion на растущем рынке
    честно говорит «жди отката», а не «продавай позицию».
    Кэш 1 час — как все прогнозные панели (правило 30.12: прогнозы раз в час,
    кроме прогонов автоторговли).
    """
    tk = ticker.upper().strip()
    cache_key = f"{tk}|{days}|{fee}|{max_hold_bars}|{stop_pct}|{take_pct}"
    hit = _SWING_CACHE.get(cache_key)
    now = _time.time()
    if hit and now - hit[0] < _SWING_TTL_S:
        return hit[1]
    raw, source = _fetch_candles(tk, days)
    vote = swing_vote(raw)
    # голос дня пишется в журнал свинг-сигналов (дедуп: тикер+дата+голос)
    if vote.get("vote") in ("BUY", "SELL") and raw:
        try:
            conn = create_connection(str(config.DB_PATH))
            if conn is not None:
                try:
                    record_swing(conn, tk, vote["vote"], vote["score"],
                                 vote["signals"], float(raw[-1]["close"]))
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001 — журнал не должен ломать выдачу
            pass
    backtests = []
    for name in SWING_STRATEGIES:
        r = run_backtest(raw, strategy=name, fee=fee,
                         max_hold_bars=max_hold_bars, stop_pct=stop_pct,
                         take_pct=take_pct, risk_free_annual_pct=16.0)
        backtests.append({
            "strategy": name,
            "total_return_%": r.get("total_return_%"),
            "alpha_vs_risk_free_%": r.get("alpha_vs_risk_free_%"),
            "trades": r.get("trades"),
            "win_rate_%": r.get("win_rate_%"),
            "max_drawdown_%": r.get("max_drawdown_%"),
            "avg_hold_bars": r.get("avg_hold_bars"),
            "exit_reasons": r.get("exit_reasons"),
        })
    result = {"ticker": tk, "source": source, "bars": len(raw),
              "fee_%": round(fee * 100, 3),
              "params": {"max_hold_bars": max_hold_bars, "stop_pct": stop_pct,
                         "take_pct": take_pct},
              **vote, "backtests": backtests}
    _SWING_CACHE[cache_key] = (now, result)
    return result


@app.get("/api/swing/accuracy")
def swing_accuracy_ep() -> dict:
    """Винрейт свинг-сигналов: всего и по неделям (закрытые сигналы)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        return swing_accuracy(conn)
    finally:
        conn.close()


@app.post("/api/swing/verify")
def swing_verify_ep() -> dict:
    """Сверить открытые свинг-сигналы с фактом (вход на след. открытии, выход через 3 торговых дня)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        return verify_swings(conn, lambda tk, days: _fetch_candles(tk, days)[0])
    finally:
        conn.close()


# ============================== analyze ==============================

class AnalyzeIn(BaseModel):
    ticker: str


@app.post("/api/analyze")
def analyze(body: AnalyzeIn) -> dict:
    """Полный цикл анализа: свечи + индикаторы + новости -> LLM -> риск-фильтр.

    LLM только советует: решение проходит validate() из risk_manager.py.
    Возвращает решение, вердикт риск-фильтра и список причин запрета.
    """
    ticker = body.ticker.upper().strip()
    if not ticker:
        raise HTTPException(400, "Пустой тикер")

    # 1. данные
    raw, source = _fetch_candles(ticker, days=30)
    df = calculate_indicators(pd.DataFrame(raw))
    if df.empty or len(df) < 15:
        raise HTTPException(502, f"Слишком мало свечей по {ticker} ({len(df)}), анализ невозможен")
    last = df.iloc[-1]
    price = float(last["close"])
    prev_close = float(df.iloc[-2]["close"])
    change_24h = (price / prev_close - 1) * 100 if prev_close else 0.0

    # 2. новости
    items = fetch_news(feeds=_parse_feeds())
    news_lines, tone = digest_for_ticker(items, ticker, hours=24)
    # «горячие слова»: новостные триггеры (дивиденды, санкции, допэмиссия…)
    hw = hot_words_for(items, ticker, hours=24)

    # 3. портфель и лимиты
    portfolio = _demo_portfolio_state()
    limits = _limits()

    # 4. промпт
    name = ticker
    # режим рынка («поводырь»): IMOEX → композит по кэшу → None
    regime_trend = None
    regime_source = "none"
    try:
        _reg = _market_regime(days=90)
        regime_trend = _reg.get("trend")
        regime_source = _reg.get("source", "none")
    except Exception as exc:  # noqa: BLE001 — режим не должен ломать анализ
        log.warning("market regime %s: %s", ticker, exc)
    lot = 1
    try:
        _ins = _client().get_instrument_by_ticker(ticker)
        name = _ins.get("name", ticker)
        lot = int(_ins.get("lot") or 1)
    except TinkoffError:
        pass
    context = {
        "current_datetime": datetime.now(_MSK).strftime("%Y-%m-%d %H:%M МСК"),
        "ticker": ticker, "instrument_name": name,
        "current_price": round(price, 2),
        "lot_size": lot,
        "lot_cost": round(price * lot, 2),
        "price_change_24h": round(change_24h, 2),
        "sma_10": None if pd.isna(last.get("sma_10")) else round(float(last["sma_10"]), 2),
        "ema_10": None if pd.isna(last.get("ema_10")) else round(float(last["ema_10"]), 2),
        "rsi_14": None if pd.isna(last.get("rsi_14")) else round(float(last["rsi_14"]), 2),
        "period_high": round(float(df["high"].tail(30).max()), 2),
        "period_low": round(float(df["low"].tail(30).min()), 2),
        "available_cash_rub": round(portfolio.available_cash_rub, 2),
        "max_risk_per_trade_rub": limits.max_risk_per_trade_rub,
        "max_allocation_percent": limits.max_issuer_percent,
        "min_confidence": limits.min_confidence,
        "parsed_news_list": news_lines,
        "news_tone": ("нейтральный" if tone == 0 else
                      ("позитивный" if tone > 0 else "негативный")) + f" ({tone})",
        "hot_words": hot_words_text(hw) if hw else "нет за 24 ч",
        "hot_words_score": sum(h["tone"] for h in hw) if hw else 0,
    }
    # Расширенная тех-сводка: Калман-тренд, волатильность, просадка, моментум,
    # Боллинджер + голоса стратегий (ансамбль). LLM получает готовую математику.
    try:
        summary = analysis_summary(raw)
        context["tech_summary"] = summary
        # плоские плейсхолдеры для USER_PROMPT_TEMPLATE.md
        kal = summary.get("kalman", {})
        context["kalman_trend"] = kal.get("trend", "—")
        context["kalman_strength"] = kal.get("trend_strength", "—")
        context["kalman_forecast"] = kal.get("predicted_next", "—")
        context["vol_annual"] = summary.get("volatility_annual_%", "—")
        dd = summary.get("drawdown_%", {})
        context["drawdown_current"] = dd.get("current_dd", "—")
        mom = summary.get("momentum_%", {})
        context["momentum_1d"] = mom.get("chg_1", "—")
        context["momentum_5d"] = mom.get("chg_5", "—")
        context["momentum_20d"] = mom.get("chg_20", "—")
        context["volume_ratio"] = (summary.get("volume_vs_avg") or {}).get("ratio", "—")
        context["market_regime"] = (
            f"{regime_trend} (источник: {regime_source})" if regime_trend
            else "не определён")
        atr14 = summary.get("atr_14") or {}
        context["atr_14"] = atr14.get("atr", "—")
        # рекомендуемый технический стоп по ATR: модель не должна ставить стоп «на глаз»
        s15, s2 = atr14.get("stop_long_1_5x"), atr14.get("stop_long_2x")
        context["atr_stop_recommended"] = (
            f"стоп-лосс для лонга 1.5–2 ATR: {s15}–{s2} руб (ATR(14)={atr14.get('atr')})"
            if s15 and s2 else "—")
        ens = ensemble(raw)
        context["strategies_vote"] = {k: v for k, v in ens.items() if k != "signals"}
        context["strategies_detail"] = [
            {k: s[k] for k in ("strategy", "action", "confidence", "reasons")}
            for s in ens.get("signals", [])]
        # текстовые строки для промпта: "sma_cross: BUY 62 — ..."
        context["strategies_lines"] = "\n".join(
            f"- {s['strategy']}: {s['action']} (уверенность {s['confidence']}) — "
            f"{'; '.join(s['reasons'])}" for s in ens.get("signals", []))
        context["strategies_vote_text"] = (
            f"{ens.get('vote', '—')} (баланс {ens.get('score', '—')}, "
            f"согласие {ens.get('agree', '—')})")
    except Exception as exc:  # noqa: BLE001 — сводка не должна ломать анализ
        log.warning("tech_summary %s: %s", ticker, exc)
    # Обучение локальной модели: последние мнения платного GPT по тикеру
    # (advisor_qa) подмешиваем в промпт — модель видит сильные чужие вердикты.
    try:
        conn = create_connection(str(config.DB_PATH))
        ops = gpt_advisor.recent_opinions(conn, ticker, limit=3)
        conn.close()
        if ops:
            context["gpt_opinions"] = "\n".join(
                f"- {o['ts'][:16]} GPT: {o['verdict'] or '—'} "
                f"(уверенность {o['confidence'] if o['confidence'] is not None else '—'}%) — "
                f"{(o['answer'] or '').strip()[:200]}" for o in ops)
    except Exception as exc:  # noqa: BLE001 — обучение не должно ломать анализ
        log.warning("gpt_opinions: %s", exc)
    try:
        answer = chat(load_system_prompt({"min_confidence": limits.min_confidence}),
                      build_user_prompt(context), fmt=SIGNAL_JSON_SCHEMA)
        decision = extract_json(answer)
    except LLMError as exc:
        raise HTTPException(502, str(exc))

    # 5. подстраховка слабой модели: пересчитываем Risk/Reward.
    # ВАЖНО: тикер перезаписываем ВСЕГДА — галлюцинированный тикер LLM иначе
    # ломает проверку концентрации (позиция ищется по несуществующему тикеру).
    # Базой R/R берём лимитную цену, если задана (та же логика в risk_manager).
    decision["ticker"] = ticker
    decision["_current_price"] = price
    # 31.12: размер лота — в риск-менеджер (там цена за штуку, а quantity —
    # лоты; без него риск/стоимость занижались в lot_size раз)
    decision["lot_size"] = lot
    try:
        stop, target = decision.get("stop_loss_price"), decision.get("take_profit_price")
        if stop and target:
            base = float(decision.get("limit_price") or price)
            decision["risk_reward_ratio"] = round(
                abs(float(target) - base) / abs(base - float(stop)), 2)
    except (TypeError, ValueError, ZeroDivisionError):
        pass

    # 6. жёсткий риск-фильтр
    phase_name = "TRADING"
    try:
        status = _client().get_trading_status(_client().get_instrument_by_ticker(ticker)["figi"])
        phase_name = str(status.get("trading_status", "TRADING"))
    except Exception:  # noqa: BLE001 — статус торгов не критичен
        pass
    trading_phase = TradingPhase(is_trading=phase_name == "TRADING", name=phase_name)
    risk_ok, reasons = validate(decision, portfolio, trading_phase, limits)
    decision.pop("_current_price", None)  # служебное поле — не в журнал и не в UI
    decision.pop("lot_size", None)       # тоже служебное

    # 7. журналы: llm_answers (все ответы модели + скоринг для будущей
    #    разбивки винрейта по корзинам) + deals (пропущенные фильтром)
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            signal_score = instrument_score(raw, market_trend=regime_trend).get("score")
        except Exception:  # noqa: BLE001 — скоринг не обязателен для журнала
            signal_score = None
        save_llm_answer(conn, ticker, price, answer, decision, risk_ok, reasons,
                        signal_score=signal_score)
        conn.close()
    except Exception as exc:  # noqa: BLE001 — журнал не должен ломать анализ
        log.warning("llm_answers journal: %s", exc)
    if risk_ok and str(decision.get("action", "")).upper() not in ("HOLD", "NONE", ""):
        try:
            conn = create_connection(str(config.DB_PATH))
            create_deal(conn, (ticker, datetime.now(timezone.utc).isoformat(),
                               str(decision.get("action")),
                               float(decision.get("limit_price") or price),
                               int(decision.get("quantity_lots") or 0),
                               str(decision.get("reason", ""))[:2000]))
            conn.close()
        except Exception as exc:  # noqa: BLE001 — журнал не должен ломать анализ
            log.warning("deal journal: %s", exc)

    return {
        "ticker": ticker, "source": source, "price": price,
        "context": context,
        "decision": decision,
        "risk_ok": risk_ok, "risk_reasons": reasons,
        "phase": phase_name,
        "hot_words": [{"word": h["word"], "tone": h["tone"], "title": h["title"],
                       "source": h["source"]} for h in hw],
        "sandbox": config.SANDBOX, "demo_mode": config.demo_mode(),
    }


@app.get("/api/news-impact")
def news_impact(hours: int = 24) -> dict:
    """Как свежие новости влияют на каждую открытую позицию портфеля.

    По каждой позиции: тон новостей за N часов, найденные «горячие слова»
    (с заголовками) и короткий вердикт влияния. Самые тревожные — сверху.
    """
    try:
        pf = _client().get_portfolio()
    except (TinkoffError, HTTPException) as exc:
        raise HTTPException(502, f"Портфель недоступен: {getattr(exc, 'detail', exc)}")
    positions = [p for p in pf.get("positions", []) if p.get("ticker")]
    if not positions:
        return {"hours": hours, "positions": []}
    try:
        items = fetch_news(feeds=_parse_feeds())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Новости недоступны: {exc}")
    out: list[dict] = []
    for p in positions:
        ticker = p["ticker"]
        hw = hot_words_for(items, ticker, hours=hours)
        try:
            _, tone = digest_for_ticker(items, ticker, hours=hours)
        except Exception:  # noqa: BLE001
            tone = 0
        score = sum(h["tone"] for h in hw)
        if score <= -3:
            impact = "⚠️ Негативные новости давят на позицию — риск, стоп должен быть на месте"
        elif score >= 2:
            impact = "✅ Новости поддерживают позицию — повод держать"
        elif tone < 0:
            impact = "Лёгкий негативный фон — следи за стопом"
        elif tone > 0 or score > 0:
            impact = "Позитивный фон"
        else:
            impact = "Нейтрально — значимых новостей за период нет"
        out.append({
            "ticker": ticker, "name": p.get("name", ""),
            "lots": p.get("lots"), "pnl": p.get("unrealized_pnl_rub"),
            "tone": tone, "hot_score": score, "impact": impact,
            "hot_words": [{"word": h["word"], "tone": h["tone"],
                           "title": h["title"], "source": h["source"],
                           "via": h.get("via", "")} for h in hw],
        })
    out.sort(key=lambda r: (r["hot_score"], r["tone"]))   # тревожные сверху
    return {"hours": hours, "positions": out}


# ====================== платный GPT-советник (getmerlin.in) ======================
# ИТОГ = ТРИ РАВНЫХ ГОЛОСА (владелец 28.12: вес GPT «плюс-минус», а не решает
# единолично — итог 1:1:1):  1) математика (тех-анализ/локальная модель),
# 2) ситуация на рынке + новости,  3) совет GPT (он видит оба пункта выше).
# Каждый вопрос-ответ пишется в advisor_qa и подмешивается в промпт локальной
# модели — так локальная учится на чужих сильных вердиктах.


def _market_situation_score(news_tone: int | None, regime: str | None,
                            news_count: int = 0) -> int:
    """Голос №2 «ситуация на рынке и новости» (0..100).

    50 = нейтрально. Волна 26 — голос стал чувствительнее:
    - тон новостей учитывается СИЛОЙ (tone −2..+2, а не только знак) и
      объёмом: 1 негативный заголовок весит меньше, чем 5 (до ±11 за единицу
      тона при полном наборе новостей);
    - тренд индекса учитывается СИЛОЙ (trend_strength Калмана из кэша
      market_regime): уверенный downtrend отнимает до 16 пунктов, слабый — 8.
    Математика может говорить «покупай», но негативный фон должен тянуть
    итог вниз — это самостоятельный голос, а не примесь к технике."""
    s = 50.0
    if news_tone:
        # digest_for_ticker даёт ≤5 заголовков: чем их больше, тем надёжнее тон
        volume_boost = min(max(news_count, 0), 5) / 5.0
        s += news_tone * (7.0 + 4.0 * volume_boost)
    r = (regime or "").lower()
    if r and "не определён" not in r:
        try:
            info = _market_regime(days=90) or {}
            strength = min(max(float(info.get("strength") or 0.0), 0.0), 1.0)
        except Exception:  # noqa: BLE001 — режим не блокирует голос
            strength = 0.0
        if "up" in r or "рост" in r:
            s += 8.0 + 8.0 * strength
        elif "down" in r or "паден" in r:
            s -= 8.0 + 8.0 * strength
    return int(max(0, min(100, s)))

class AdvisorAskIn(BaseModel):
    ticker: str
    action: str = "HOLD"
    question: str | None = None   # свой вопрос: ЛЛМ/человек спрашивает GPT о чём угодно


@app.get("/api/advisor/status")
def advisor_status() -> dict:
    """Состояние GPT-советника: открыт ли браузер, залогинен ли, ошибки."""
    return gpt_advisor.status()


@app.post("/api/advisor/login")
def advisor_login() -> dict:
    """Открыть браузер с getmerlin.in и войти (авто из .env, иначе руками).

    Запуск в ФОНЕ: навигация + проверка Cloudflare занимают до минуты, и
    запрос-передача «Подключить GPT» не должен ждать (урок 28.12 — «в модели
    всё висит»: start держал блокировку, «Я вошёл» стоял в очереди).
    Статус открытия — /api/advisor/status."""
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    if not gpt_advisor.available():
        raise HTTPException(400, "Selenium не установлен: pip install selenium")
    threading.Thread(target=gpt_advisor.start, kwargs={"manual_ok": True},
                     daemon=True, name="gpt-advisor-start").start()
    st = gpt_advisor.status()
    st["opening"] = True
    return st


@app.post("/api/advisor/confirm")
def advisor_confirm() -> dict:
    """Владелец говорит «я вошёл» — проверяем окно и помечаем GPT готовым.

    Никаких таймеров: момент входа регулирует человек (анонимный
    «ограниченный» чат Merlin выглядит как обычный — по времени не отличить).
    """
    if not gpt_advisor.available():
        raise HTTPException(400, "Selenium не установлен: pip install selenium")
    return gpt_advisor.confirm_login()


@app.post("/api/advisor/stop")
def advisor_stop() -> dict:
    """Закрыть окно браузера советника."""
    return gpt_advisor.stop()


@app.get("/api/advisor/history")
def advisor_history(ticker: str = "", limit: int = 20, full: int = 0) -> dict:
    """Последние вопросы-ответы платного GPT (обучение локальной модели).

    full=1 — вернуть ответ ЦЕЛИКОМ (вкладка «🧠 GPT»), иначе — первые 400 символов.
    """
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        cut = (lambda a: a) if full else (lambda a: (a or "")[:400])
        if ticker.strip():
            rows = gpt_advisor.recent_opinions(conn, ticker.strip(), limit=limit)
        else:
            cur = conn.execute(
                "SELECT ts, ticker, question, answer, verdict, confidence "
                "FROM advisor_qa ORDER BY id DESC LIMIT ?", (int(limit),))
            rows = [{"ts": r[0], "ticker": r[1], "question": r[2],
                     "answer": cut(r[3]), "verdict": r[4],
                     "confidence": r[5]} for r in (cur.fetchall() or [])]
        return {"items": rows}
    finally:
        conn.close()


@app.get("/api/advisor/events")
def advisor_events() -> dict:
    """Живая лента советника: вопрос отправлен → ответ забран → разобран.

    Вкладка «🧠 GPT» показывает её в реальном времени — видно, что ответы
    действительно забираются из окна и анализируются."""
    return {"items": gpt_advisor.events()}


@app.post("/api/advisor/ask")
def advisor_ask(body: AdvisorAskIn) -> dict:
    """Спросить платный GPT о сделке и смешать его вердикт с локальным.

    Итоговая уверенность = 0.4*локальная + 0.6*GPT (владелец: GPT — «60% правды»).
    """
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    ticker = body.ticker.upper().strip()
    if not ticker:
        raise HTTPException(400, "Пустой тикер")
    action = body.action.upper().strip()
    if action not in ("BUY", "SELL", "HOLD"):
        raise HTTPException(400, "action: BUY / SELL / HOLD")

    st = gpt_advisor.status()
    if not st.get("logged_in"):
        raise HTTPException(400, "GPT не подключён — нажми «Подключить GPT», "
                                 "войди в окне и подтверди «Я вошёл»")

    free_q = (body.question or "").strip()
    if free_q:
        # СВОБОДНЫЙ вопрос: ЛЛМ/человек спрашивает GPT о чём угодно —
        # ответ всё равно падает в обучалку (advisor_qa → промпты локальной
        # модели), так копится «общая картина» от хорошего эксперта.
        try:
            answer = gpt_advisor.ask(free_q, timeout=180)
        except RuntimeError as exc:
            raise HTTPException(502, str(exc))
        gpt_verdict, gpt_conf = gpt_advisor.parse_verdict(answer)
        try:
            conn = create_connection(str(config.DB_PATH))
            gpt_advisor.save_qa(conn, ticker, free_q, answer, gpt_verdict, gpt_conf)
            conn.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("advisor_qa journal: %s", exc)
        return {"ticker": ticker, "action": action, "price": None,
                "local": {"verdict": None, "confidence": None},
                "gpt": {"verdict": gpt_verdict, "confidence": gpt_conf},
                "final": {"verdict": gpt_verdict, "confidence": gpt_conf,
                          "agreement": None},
                "question": free_q, "answer": answer, "source": "free"}

    # локальный контекст: цена/RSI/ансамбль стратегий/тон новостей/режим рынка
    raw, source = _fetch_candles(ticker, days=30)
    df = calculate_indicators(pd.DataFrame(raw))
    if df.empty or len(df) < 15:
        raise HTTPException(502, f"Слишком мало свечей по {ticker} ({len(df)})")
    last = df.iloc[-1]
    price = round(float(last["close"]), 2)
    rsi = None if pd.isna(last.get("rsi_14")) else round(float(last["rsi_14"]), 1)
    ma10 = (None if pd.isna(last.get("sma_10"))
            else round(float(last["sma_10"]), 2))
    day_change = month_change = volume = None
    if len(df) >= 2:
        prev = float(df.iloc[-2]["close"])
        if prev:
            day_change = round((price - prev) / prev * 100, 2)
    if len(df) >= 21:
        m = float(df.iloc[-21]["close"])
        if m:
            month_change = round((price - m) / m * 100, 2)
    if "volume" in df.columns and not pd.isna(last.get("volume")):
        volume = int(float(last["volume"]))
    try:
        ens = ensemble(raw)
        local_verdict = str(ens.get("vote", "HOLD")).upper()
        local_conf = int(ens.get("agree") or 50)
    except Exception:  # noqa: BLE001 — ансамбль не обязателен
        local_verdict, local_conf = "HOLD", 50
    news_items: list[str] = []
    tone = 0
    try:
        items = fetch_news(feeds=_parse_feeds())
        lines, tone = digest_for_ticker(items, ticker, hours=24)
        news_items = [str(x) for x in lines[:3]]
        tone_txt = ("нейтральный" if tone == 0 else
                    ("позитивный" if tone > 0 else "негативный"))
    except Exception:  # noqa: BLE001
        tone_txt = "неизвестно"
    try:
        regime = _market_regime(days=90).get("trend") or "не определён"
    except Exception:  # noqa: BLE001
        regime = "не определён"
    # позиция по этой бумаге из журнала сделок (сколько куплено и по какой)
    position_txt = "позиции в портфеле нет"
    try:
        conn = create_connection(str(config.DB_PATH))
        rows = agent_trades_list(conn, limit=200)
        conn.close()
        mine = [t for t in rows if t["ticker"] == ticker]
        lots = sum((t["lots"] if t["action"] == "BUY" else -t["lots"])
                   for t in mine)
        if lots > 0:
            buys = [(t["lots"], t["price"], int(t.get("lot_size") or 1))
                    for t in mine if t["action"] == "BUY"]
            wsum = sum(l * p for l, p, _ in buys)
            avg = round(wsum / max(sum(l for l, _, _ in buys), 1), 2)
            # 31.12: цена — за штуку, PnL = ×лоты×размер_лота (как в исполнителе)
            lot = max((ls for _, _, ls in buys), default=1)
            pnl = round((price - avg) * lots * lot, 2)
            position_txt = (f"{lots} лот(а) (лот {lot} шт.), средняя цена {avg} ₽, "
                            f"плавающий PnL {pnl:+} ₽")
        elif lots < 0:
            position_txt = f"шорт {abs(lots)} лот(а)"
    except Exception:  # noqa: BLE001 — журнал не должен ломать вопрос
        pass
    # прошлые мнения GPT по бумаге — в вопрос (GPT помнит контекст) и в ответ
    gpt_ops: list[str] = []
    try:
        conn = create_connection(str(config.DB_PATH))
        for o in gpt_advisor.recent_opinions(conn, ticker, limit=3):
            gpt_ops.append(f"{o['ts'][:10]}: {o['verdict'] or '—'} "
                           f"({o['confidence'] if o['confidence'] is not None else '—'}%) "
                           f"— {(o['answer'] or '').strip()[:150]}")
        conn.close()
    except Exception:  # noqa: BLE001
        pass

    local_ctx = {
        "price": price, "rsi": rsi if rsi is not None else "—",
        "day_change": day_change if day_change is not None else "—",
        "month_change": month_change if month_change is not None else "—",
        "volume": (f"{volume:,}".replace(",", " ") if volume else "—"),
        "ma10": ma10 if ma10 is not None else "—",
        "regime": regime, "news_tone": tone_txt, "news_items": news_items,
        "position": position_txt,
        "local_verdict": local_verdict, "local_conf": local_conf,
        "gpt_opinions": gpt_ops,
    }
    # сезонность + прогнозный конус — в вопрос тоже (каждая цифра подкреплена
    # методом: monthly_seasonality 3 года + регрессия с калибровкой журнала)
    try:
        cur_month = datetime.now().month
        row = next((r for r in (monthly_seasonality(raw).get("months") or [])
                    if r.get("month") == cur_month and r.get("years")), None)
        if row:
            local_ctx["season"] = (f"месяц {cur_month:02d}: средняя доходность "
                                   f"{row.get('avg_%')}%, таких лет {row.get('years')} "
                                   f"(винрейт {row.get('win_rate_%')}%)")
        cal = None
        try:
            _conn3 = create_connection(str(config.DB_PATH))
            cal = calibration_for(_conn3, ticker) if _conn3 else None
            _conn3.close()
        except Exception:  # noqa: BLE001
            pass
        cal = cal or {"band_mult": 1.0, "drift_scale": 1.0}
        fc = forecast_cone(raw, horizon=3, fit_days=60,
                           band_mult=cal.get("band_mult", 1.0),
                           drift_scale=cal.get("drift_scale", 1.0))
        if fc and fc.get("points"):
            p = fc["points"][-1]
            local_ctx["forecast"] = (f"центр {p['center']} ₽, коридор "
                                     f"[{p['lower']} … {p['upper']}] ₽ "
                                     f"(инерция {fc.get('trend', '—')})")
    except Exception:  # noqa: BLE001 — история не должна ломать вопрос
        pass
    question = gpt_advisor.build_question(ticker, action, local_ctx)
    try:
        answer = gpt_advisor.ask(question, timeout=150)
    except RuntimeError as exc:
        raise HTTPException(502, str(exc))
    gpt_verdict, gpt_conf = gpt_advisor.parse_verdict(answer)

    try:
        conn = create_connection(str(config.DB_PATH))
        gpt_advisor.save_qa(conn, ticker, question, answer, gpt_verdict, gpt_conf)
        conn.close()
    except Exception as exc:  # noqa: BLE001 — журнал не должен ломать ответ
        log.warning("advisor_qa journal: %s", exc)

    # ИТОГ 1:1:1 (владелец 28.12): математика + рынок/новости + GPT —
    # три равных голоса, GPT не решает единолично
    base_conf = local_conf if 0 <= local_conf <= 100 else 50
    market_conf = _market_situation_score(tone, regime)
    gpt_c = gpt_conf if gpt_conf is not None else 50
    final_conf = round((base_conf + market_conf + gpt_c) / 3)
    final_verdict = gpt_verdict or local_verdict
    agree = bool(gpt_verdict) and (
        gpt_verdict == local_verdict or
        {gpt_verdict, local_verdict} <= {"HOLD"} or
        (action == "BUY" and "SELL" not in {gpt_verdict, local_verdict}) or
        (action == "SELL" and "BUY" not in {gpt_verdict, local_verdict}))
    return {
        "ticker": ticker, "action": action, "price": price,
        "local": {"verdict": local_verdict, "confidence": local_conf},
        "market": {"confidence": market_conf,
                   "news_tone": tone, "regime": regime},
        "gpt": {"verdict": gpt_verdict, "confidence": gpt_conf},
        "final": {"verdict": final_verdict, "confidence": final_conf,
                  "agreement": agree},
        "question": question, "answer": answer, "source": source,
    }


class AdvisorFetchIn(BaseModel):
    ticker: str = ""
    question: str | None = None   # если не передан — берём последний заданный


@app.post("/api/advisor/fetch-answer")
def advisor_fetch_answer(body: AdvisorFetchIn | None = None) -> dict:
    """Кнопка «📥 Забрать ответ»: прочитать последнюю реплику из окна GPT.

    Если авто-ловушка ответа капризнула (GPT думал дольше таймаута, вкладка
    перезагрузилась) — владелец забирает ответ руками, и он ВСЁ РАВНО оседает
    в журнале advisor_qa: история мнений не теряется.
    """
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    try:
        answer = gpt_advisor.fetch_answer()
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))
    question = (body.question if body and body.question else None) \
        or gpt_advisor.last_question()
    ticker = (body.ticker if body else "ОБЩИЙ").upper().strip() or "ОБЩИЙ"
    verdict, conf = gpt_advisor.parse_verdict(answer)
    saved = False
    if question and verdict:
        try:
            conn = create_connection(str(config.DB_PATH))
            gpt_advisor.save_qa(conn, ticker, question, answer, verdict, conf)
            conn.close()
            saved = True
        except Exception as exc:  # noqa: BLE001 — журнал не должен ронять кнопку
            log.warning("advisor_qa journal (fetch): %s", exc)
    return {"answer": answer, "verdict": verdict, "confidence": conf,
            "question": question, "saved": saved}


@app.get("/api/tax")
def tax_overview() -> dict:
    """Вкладка «Налоги»: НДФЛ с реализованной прибыли по журналам сделок.

    Разбивка по годам + итог. Прибыль берётся из закрытых продаж
    (agent_trades, поле pnl против средней цены покупки). Налог — оценка
    по прогрессивной шкале; удерживает сам брокер.
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        trades = agent_trades_list(conn, limit=100000)
    finally:
        conn.close()
    out = tax_summary(trades)
    out["current_rate"] = ndfl_rate(0.0)
    return out


@app.post("/api/tax/estimate")
def tax_estimate(body: dict | None = None) -> dict:
    """Калькулятор: сколько останется с прибыли gain_rub после НДФЛ.

    annual_base — уже заработанное в этом году (для прогрессии), по умолчанию
    берётся реализованная прибыль текущего года из журналов.
    """
    body = body or {}
    try:
        gain = float(body.get("gain_rub") or 0.0)
    except (TypeError, ValueError):
        raise HTTPException(400, "gain_rub должен быть числом (руб)")
    annual_base = body.get("annual_base")
    if annual_base is None:
        conn = create_connection(str(config.DB_PATH))
        try:
            trades = agent_trades_list(conn, limit=100000)
        finally:
            conn.close()
        cur_year = datetime.now(_MSK).strftime("%Y")
        annual_base = sum(
            float(t.get("pnl") or 0.0) for t in trades
            if str(t.get("action")).upper() == "SELL"
            and str(t.get("ts") or "").startswith(cur_year))
    base = float(annual_base or 0.0)
    tax = ndfl_on_gain(gain, base)
    return {"gain_rub": round(gain, 2), "annual_base": round(base, 2),
            "rate": ndfl_rate(base + max(gain, 0.0)),
            "tax": tax, "net_after_tax": net_after_tax(gain, base)}


# ============================== Git-синк ==============================
# Сценарий владельца: журналы автоторговли едут через GitHub — он пушит их
# с одного ПК, агент/приложение на другом ПК делает пул, анализирует и
# отправляет разбор назад. Журналы: data/agent_log.json, agent_state.json,
# agent_activity.jsonl, gpt_events.jsonl, gpt_keywords.json.

REPO_DIR = Path(__file__).resolve().parents[1]
# Файлы-журналы для синка (gpt_chrome_profile — куки Merlin — НИКОГДА).
SYNC_FILES = ["data/agent_log.json", "data/agent_state.json",
              "data/agent_log_archive.jsonl",
              "data/agent_activity.jsonl", "data/gpt_events.jsonl",
              "data/gpt_keywords.json"]


def _git_exe() -> str:
    """git.exe: env GIT_EXE → PATH → типовые пути установки Git for Windows."""
    cand = os.environ.get("GIT_EXE") or shutil.which("git")
    if cand:
        return cand
    for p in (r"C:\Users\pmyakishev\AppData\Local\Programs\Git\cmd\git.exe",
              r"C:\Program Files\Git\cmd\git.exe",
              "/usr/bin/git", "/bin/git"):
        if os.path.exists(p):
            return p
    raise RuntimeError("git не найден: установите Git for Windows или "
                       "пропишите путь в переменной GIT_EXE (.env)")


def _git(args: list[str], timeout: float = 120.0) -> tuple[int, str]:
    """Запуск git в папке репозитория; возвращает (код, вывод+ошибки)."""
    kw: dict = {}
    if os.name == "nt":
        # Windows: без этого флага каждый вызов git.exe мигает ЧЁРНОЙ
        # консолью (жалоба владельца 29.12: «2 чёрных окна вылетают» —
        # статус/пул/пуш дёргают git по несколько раз)
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run([_git_exe(), "-C", str(REPO_DIR), *args],
                           capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", **kw)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return -1, "git не найден"
    except subprocess.TimeoutExpired:
        return -1, f"git timeout: {args}"


def _git_or_400(args: list[str]) -> str:
    code, out = _git(args)
    if code != 0:
        raise HTTPException(400, f"git {' '.join(args)}: {out}")
    return out


def _git_journals_add() -> None:
    """Стейджит только журналы-файлы, которые реально есть на диске."""
    existing = [f for f in SYNC_FILES if (REPO_DIR / f).exists()]
    if existing:
        _git(["add", "--", *existing])


@app.get("/api/git/status")
def git_status() -> dict:
    """Статус синка: ветка, отставание/опережение от GitHub, грязные файлы."""
    out: dict = {"repo_dir": str(REPO_DIR), "ok": False}
    try:
        branch = _git_or_400(["rev-parse", "--abbrev-ref", "HEAD"]).strip()
        code_ab, ab = _git(["rev-list", "--left-right", "--count",
                            "HEAD...@{upstream}"])
        ahead = behind = None
        if code_ab == 0:
            parts = ab.split()
            if len(parts) == 2:
                ahead, behind = int(parts[0]), int(parts[1])
        _, last_commit = _git(["log", "-1", "--format=%h %ad %s",
                               "--date=format:%d.%m %H:%M"])
        _, dirty = _git(["status", "--porcelain"])
        out.update(ok=True, branch=branch, ahead=ahead, behind=behind,
                   last_commit=last_commit,
                   dirty=[d[3:] for d in dirty.splitlines() if d.strip()],
                   git=_git_exe())
    except HTTPException as exc:
        out["error"] = str(exc.detail)
    except Exception as exc:  # noqa: BLE001 — статус не должен ронять UI
        out["error"] = str(exc)
    return out


@app.post("/api/git/pull")
def git_pull() -> dict:
    """Пул с GitHub: забрать журналы/разборы.

    Ошибка владельца 29.12: «local changes would be overwritten by merge» —
    git НЕ ДОЛЖЕН мерджить поверх грязных журналов, и -X theirs тут не
    спасает (он решает только конфликты, а не незастейдженные правки).
    Решение: локальные журналы СНАЧАЛА коммитим (как это делает пуш),
    потом тянем. При конфликте берём удалённую версию (theirs) — на гите
    всегда самый свежий разбор владельца. Свой коммит журналов после
    успешного пула уезжает обратно на гит (best effort), чтобы связка
    локал ↔ GitHub не расходилась.
    """
    parts: list[str] = []
    _git_journals_add()
    _, staged = _git(["diff", "--cached", "--name-only"])
    if staged.strip():
        msg = f"Журналы автоторговли {datetime.now(_MSK).strftime('%d.%m %H:%M')}"
        parts.append(_git_or_400(["commit", "-m", msg]))
    parts.append(_git_or_400(["pull", "--no-rebase", "--autostash", "-X", "theirs"]))
    if staged.strip():
        code, push_out = _git(["push"])
        if code == 0 and push_out and "up-to-date" not in push_out.lower():
            parts.append(push_out)
    return {"ok": True, "log": "\n".join(p for p in parts if p)}


@app.post("/api/git/push")
def git_push() -> dict:
    """Пуш на GitHub: коммит журналов + push. Если гит просит сначала
    затянуть чужие коммиты — делает pull (своё держим: ours) и повторяет."""
    _git_journals_add()
    _, staged = _git(["diff", "--cached", "--name-only"])
    if not staged.strip():
        _, log_txt = _git(["push"])
        return {"ok": True, "log": "Журналы без изменений. Push: "
                                   + (log_txt or "нечего отправлять")}
    msg = f"Журналы автоторговли {datetime.now(_MSK).strftime('%d.%m %H:%M')}"
    commit_out = _git_or_400(["commit", "-m", msg])
    code, push_out = _git(["push"])
    if code != 0:
        # Удалённый убежал вперёд — затягиваем (своё держим), повторяем пуш
        pull_out = _git_or_400(["pull", "--no-rebase", "-X", "ours"])
        push_out = _git_or_400(["push"]) + "\n" + pull_out
    return {"ok": True, "log": f"{commit_out}\n{push_out}"}


@app.post("/api/shutdown")
def shutdown_app() -> dict:
    """Кнопка «Стоп» в шапке: аккуратно завершить процесс приложения.

    Таймер на 0.6с — чтобы успеть отдать ответ фронту до os._exit.
    Запуск обратно — ЗАПУСК.bat (или ОЛЛАМА.bat, если нужен только бэкенд).
    """
    def _bye() -> None:
        log.warning("Остановка приложения по кнопке «Стоп» (веб-интерфейс)")
        os._exit(0)
    threading.Timer(0.6, _bye).start()
    return {"ok": True, "message": "Приложение останавливается"}


@app.post("/api/git/pull-restart")
def git_pull_restart() -> dict:
    """Кнопка «⤓ Обновить» в шапке (30.12, владелец: «баты не нужны, в ярлыке
    всё должно работать»): git pull ЖУРНАЛОВ И КОДА + самоперезапуск бэкенда.

    Раньше после git pull процесс продолжал жить со старым кодом в памяти
    («я всё обновил, всё равно крутится») — приходилось дёргать батник.
    Теперь бэкенд сам: тянем гит (свои журналы коммитим, как в /api/git/pull),
    затем отложенно (2 с) поднимаем новый pythonw run.py detached-командой и
    выходим. Порт 8920 к моменту старта нового процесса уже свободен.
    Фронтенд vite перечитает код сам (hot reload), страница переподключится.
    """
    _git_journals_add()
    _, staged = _git(["diff", "--cached", "--name-only"])
    parts: list[str] = []
    msg = f"Журналы автоторговли {datetime.now(_MSK).strftime('%d.%m %H:%M')}"
    if staged.strip():
        parts.append(_git_or_400(["commit", "-m", msg]))
    # ГОНКА С ЖУРНАЛОМ (30.12, у владельца «Обновить» молча не доезжала):
    # сборщик дописывает data/*.jsonl МЕЖДУ коммитом и pull — merge падает
    # («Please commit your changes») и обновление не происходит. Повторяем:
    # докоммитить подросшие журналы и потянуть снова; с третьей попытки —
    # stash журналов (пара строк не стоит срыва обновления).
    pull_code, pull_out = _git(["pull", "--no-rebase", "-X", "ours"])
    if pull_code != 0:
        parts.append(f"ретрай pull: {pull_out}")
        _git_journals_add()
        _git(["commit", "-m", msg])
        pull_code, pull_out = _git(["pull", "--no-rebase", "-X", "ours"])
    if pull_code != 0:
        parts.append(f"pull не удался ({pull_out}) — stash журналов и обновление кода")
        _git(["stash", "push", "-m", "auto-upgrade", "--", "data"])
        pull_code, pull_out = _git(["pull", "--no-rebase", "-X", "ours"])
        if pull_code != 0:
            raise HTTPException(400, f"git pull не удался даже после stash: {pull_out}")
        _git(["stash", "pop"])   # вернём журналы — процесс всё равно перезапускается
    parts.append(pull_out)
    if staged.strip():
        code, push_out = _git(["push"])
        if code == 0 and push_out and "up-to-date" not in push_out.lower():
            parts.append(push_out)
    new_pyw = REPO_DIR / ".venv" / "scripts" / "pythonw.exe"
    if not new_pyw.exists():
        raise HTTPException(
            500, "Код обновлен, но перезапустить бэкенд не удалось: не найден "
                 f"{new_pyw}. Запусти ЗАПУСК.bat вручную.")
    # 31.12 (владелец: «сбрасывала старый бекенд и работало только в новом»):
    # после серии ручных запусков жили ДВА бэкенда — дрались за одну базу
    # SQLite («database is locked» советам) и писали вперемешку в журналы.
    # Перед подъёмом нового прибиваем ВСЕ прочие процессы run.py (кроме
    # себя — он ещё отвечает на этот запрос). Best-effort: не убилось — не беда.
    kill_me = os.getpid()
    kill_cmd = (
        "Get-CimInstance Win32_Process "
        "| Where-Object { $_.CommandLine -match 'run\\.py' "
        f"-and $_.ProcessId -ne {kill_me} }} "
        "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
        "-ErrorAction SilentlyContinue }")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", kill_cmd],
            timeout=15, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        parts.append("старые процессы бэкенда остановлены")
    except Exception as exc:  # noqa: BLE001 — не убились, обновление всё равно идёт
        parts.append(f"не удалось прибить старые процессы ({exc}) — "
                     f"проверь диспетчер задач")
    # 31.12 (владелец: «Windows не удалось найти \\…», HTTP 500): раньше новый
    # бэкенд поднимала cmd /c start с ОТНОСИТЕЛЬНЫМ путём — на кириллице в пути
    # проекта («Трекер_manrep») cmd его не находил, старый процесс уже гас, а
    # новый не поднимался. Теперь pythonw стартует НАПРЯМУЮ с абсолютными
    # путями (без cmd/start — ломаться нечему): через 2 с (порт освободится)
    # он поднимет run.py рядом с собой.
    flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
             | getattr(subprocess, "DETACHED_PROCESS", 0)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    run_py = str(REPO_DIR / "run.py")
    wrapper = (
        "import subprocess, sys, time\n"
        "time.sleep(2)\n"
        f"subprocess.Popen([sys.executable, {run_py!r}], cwd={str(REPO_DIR)!r})\n"
    )
    try:
        subprocess.Popen([str(new_pyw), "-c", wrapper],
                         cwd=str(REPO_DIR), creationflags=flags, close_fds=True)
    except OSError as exc:
        raise HTTPException(
            500, f"Код обновлён, но pythonw не запустился: {exc}. "
                 f"Запусти ЗАПУСК.bat вручную — он поднимет всё заново.")
    def _bye() -> None:
        log.warning("Самоперезапуск после git pull (кнопка «Обновить»)")
        os._exit(0)
    threading.Timer(0.8, _bye).start()
    return {"ok": True,
            "message": "Обновлено с гита, бэкенд перезапускается (~5 с). "
                       "Страница переподключится сама; если бейдж версии не "
                       "поменялся — Ctrl+F5.",
            "log": "\n".join(parts)}


@app.post("/api/positions-review")
def positions_review() -> dict:
    """Полный разбор всех открытых позиций моделью: держать или продавать.

    По каждой позиции — тот же совет, что получает автопилот (LLM, при
    недоступности техника): действие, уверенность, стоп/тейк, причины,
    горячие слова. Не больше 8 позиций за раз (LLM считает по очереди).
    """
    try:
        pf = _client().get_portfolio()
    except (TinkoffError, HTTPException) as exc:
        raise HTTPException(502, f"Портфель недоступен: {getattr(exc, 'detail', exc)}")
    positions = [p for p in pf.get("positions", []) if p.get("ticker")][:8]
    if not positions:
        return {"review": []}
    try:
        regime = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001
        regime = None
    try:
        all_news = fetch_news(feeds=_parse_feeds())
    except Exception:  # noqa: BLE001
        all_news = []
    cash = float(pf.get("available_cash_rub") or 0.0)
    review = []
    for p in positions:
        try:
            adv = _advice_for(p["ticker"], "have", regime, all_news,
                              cash=cash, position=p)
        except Exception as exc:  # noqa: BLE001 — одна бумага не роняет разбор
            adv = {"ticker": p["ticker"], "kind": "have", "error": str(exc)}
        review.append(adv)
    return {"review": review}


@app.get("/api/deals")
def deals(limit: int = 100) -> dict:
    """Журнал решений (таблица deals в SQLite)."""
    import sqlite3
    conn = create_connection(str(config.DB_PATH))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, ticker, datetime, action, price, quantity, reason "
            "FROM deals ORDER BY id DESC LIMIT ?", (limit,))
        rows = [{"id": r[0], "ticker": r[1], "datetime": r[2], "action": r[3],
                 "price": r[4], "quantity": r[5], "reason": r[6]} for r in cur.fetchall()]
        return {"count": len(rows), "deals": rows}
    except sqlite3.Error as exc:
        raise HTTPException(500, f"Ошибка БД: {exc}")
    finally:
        conn.close()


# ============================== журнал ответов модели ==============================

@app.get("/api/llm/answers")
def llm_answers(limit: int = 50, bad_only: bool = False) -> dict:
    """Журнал ВСЕХ ответов модели (llm_answers в SQLite): сырость + решение
    + вердикт риск-фильтра. bad_only=true — только забракованные фильтром.

    Зачем: разбор ошибок слабой модели -> правка SYSTEM_PROMPT.md -> снова тест.
    """
    import json
    import sqlite3
    conn = None
    try:
        conn = create_connection(str(config.DB_PATH))
        cur = conn.cursor()
        where = "WHERE risk_ok=0" if bad_only else ""
        cur.execute(
            f"SELECT id, ticker, ts, price, raw, decision, risk_ok, risk_reasons "
            f"FROM llm_answers {where} ORDER BY id DESC LIMIT ?", (limit,))
        rows = [{"id": r[0], "ticker": r[1], "ts": r[2], "price": r[3], "raw": r[4],
                 "decision": json.loads(r[5]) if r[5] else None,
                 "risk_ok": bool(r[6]), "risk_reasons": r[7]} for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*), SUM(risk_ok) FROM llm_answers")
        total, ok = cur.fetchone()
        return {"count": len(rows), "total": total or 0,
                "ok": ok or 0, "answers": rows}
    except (sqlite3.Error, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Ошибка БД: {exc}")
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/llm/answers/export")
def llm_answers_export() -> dict:
    """Выгрузка журнала ответов модели в CSV (для Excel/обучающих датасетов)."""
    import csv
    import io
    import sqlite3
    from fastapi import Response
    conn = None
    try:
        conn = create_connection(str(config.DB_PATH))
        cur = conn.cursor()
        cur.execute("SELECT id, ticker, ts, price, decision, risk_ok, risk_reasons "
                    "FROM llm_answers ORDER BY id")
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["id", "ticker", "ts_utc", "price", "decision_json",
                    "risk_ok", "risk_reasons"])
        w.writerows(cur.fetchall())
        return Response(
            content="﻿" + buf.getvalue(),  # BOM: Excel читает UTF-8
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     "attachment; filename=llm_answers.csv"})
    except sqlite3.Error as exc:
        raise HTTPException(500, f"Ошибка БД: {exc}")
    finally:
        if conn is not None:
            conn.close()


# ============================== накопленное ==============================

# ---------------- заливка истории 3 года по всей бирже (v30.9) ----------------
# Просьба владельца: «Давай все таки всю историю скачаем за 3 года по каждому
# тикеру и будем её всё анализировать при прогоне». Объём ~1.9 млн строк
# (150–200 МБ) — в 2 ГБ влезает с запасом.
from . import candles_backfill  # noqa: E402


def _backfill_get_tickers() -> list[str]:
    """Весь рынок для заливки: ватчлист и голубой список первыми, далее все
    классы (акции → фонды → валюты → фьючерсы → облигации), БЕЗ квот."""
    head: list[str] = []
    for t in _watchlist() + [s.strip().upper() for s in CANDIDATE_UNIVERSE.split(",")
                             if s.strip()]:
        if t and t not in head:
            head.append(t)
    try:
        uni = get_universe(_client())
    except Exception as exc:  # noqa: BLE001 — справочник мог не ответить
        log.warning("backfill universe: %s — зальём то, что есть", exc)
        return head
    rank = {"share": 0, "etf": 1, "currency": 2, "future": 3, "bond": 4}
    rest = sorted((i for i in uni if i["ticker"] not in head),
                  key=lambda i: (rank.get(i["type"], 9), i["ticker"]))
    return head + [i["ticker"] for i in rest]


def _backfill_one(ticker: str) -> dict:
    """Залить один тикер: 3 года кусками через collect_history -> в копилку."""
    raw, source = collect_history(_fetch_candles, ticker, days=1095)
    _store_candles(ticker, raw, source)
    return {"ticker": ticker, "candles": len(raw), "source": source}


@app.post("/api/candles/backfill/start")
def candles_backfill_start() -> dict:
    """Запустить заливку истории (фон, вежливый темп, резюм после рестарта)."""
    return candles_backfill.start(_backfill_get_tickers, _backfill_one)


@app.get("/api/candles/backfill")
def candles_backfill_status() -> dict:
    """Прогресс заливки: сколько тикеров готово/осталось, текущий, ошибки."""
    return candles_backfill.status()


@app.post("/api/candles/backfill/stop")
def candles_backfill_stop() -> dict:
    """Остановить заливку (прогресс сохранён, продолжится с места)."""
    return candles_backfill.stop()


@app.get("/api/accuracy")
def accuracy_daily() -> dict:
    """Точность модели по дням (v30.11): снапшот один на дату.

    deals — реальные закрытые сделки (главная метрика, честный winrate с
    комиссиями); advice — гипотетический винрейт советов LLM; forecast —
    точность прогнозных панелей 5/15 дней.
    """
    hist = accuracy_mod.history()
    return {"latest": hist[-1] if hist else None, "history": hist}


@app.get("/api/collect/status")
def collect_status() -> dict:
    """Статус накопления: график сбора, сколько данных уже в БД."""
    conn = create_connection(str(config.DB_PATH))
    cur = conn.cursor()

    def count(table: str) -> int:
        try:
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            return int(cur.fetchone()[0])
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть
            conn.rollback()
            return 0

    per_ticker = []
    try:
        cur.execute(
            "SELECT ticker, COUNT(*), MIN(datetime), MAX(datetime) "
            "FROM candles GROUP BY ticker ORDER BY ticker")
        per_ticker = [
            {"ticker": r[0], "candles": r[1], "from": r[2], "to": r[3]}
            for r in cur.fetchall()]
    except Exception:  # noqa: BLE001
        conn.rollback()
    db_counts = {"candles": count("candles"), "news": count("news"),
                 "deals": count("deals")}
    try:
        market = market_candles_stats(conn)
    except Exception:  # noqa: BLE001 — таблицы может ещё не быть
        market = {"tickers": 0, "rows": 0, "last_date": ""}
    conn.close()
    return {
        "interval_min": config.COLLECT_INTERVAL_MIN,
        "watchlist": _watchlist(),
        "collecting_now": _collector_state["collecting"],
        "last_run": _collector_state["last_run"],
        "runs": _collector_state["runs"],
        "last_stats": _collector_state["last_stats"],
        "recent_errors": _collector_state["errors"][-5:],
        "market_candles": market,
        "db": db_counts,
        "candles_per_ticker": per_ticker,
    }


@app.post("/api/collect/run")
def collect_run() -> dict:
    """Ручной проход сбора (не дожидаясь таймера)."""
    stats = _collect_pass()
    _collector_state["last_run"] = datetime.now(timezone.utc).isoformat()
    _collector_state["runs"] += 1
    _collector_state["last_stats"] = stats
    return stats


def _latest_closes(conn) -> dict[str, float]:
    """Последняя цена закрытия по каждому тикеру из накопленных свечей.

    30.12: помимо старой таблицы candles (MOEX-фолбэк) смотрим копилку
    market_candles — туда оседает всё, что агент посмотрел при сканах рынка.
    """
    cur = conn.cursor()
    out: dict[str, float] = {}
    for table, col in (("candles", "datetime"), ("market_candles", "d")):
        try:
            cur.execute(f"SELECT ticker, close FROM {table} ORDER BY {col} DESC")
            for t, c in cur.fetchall():
                if t not in out and c is not None:
                    out[t] = float(c)
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть
            conn.rollback()
    return out


@app.get("/api/glossary")
def glossary_endpoint() -> dict:
    """Шпаргалка «для чайника»: что значит каждая цифра в анализе."""
    from .quant import RU_EXPLAIN
    return {"items": RU_EXPLAIN}


@app.get("/api/stats")
def stats() -> dict:
    """Анализ накопленного: как «сработали» бы решения из журнала.

    Для каждого решения сравниваем цену на момент решения с последней
    накопленной ценой закрытия: гипотетический PnL (BUY: рост цены = прибыль,
    SELL: падение = прибыль). Плюс сводка по накопленным данным.
    """
    conn = create_connection(str(config.DB_PATH))
    cur = conn.cursor()
    closes = _latest_closes(conn)
    try:
        cur.execute("SELECT ticker, datetime, action, price FROM deals ORDER BY id")
        rows = cur.fetchall()
    except Exception:  # noqa: BLE001
        conn.rollback()
        rows = []
    items = []
    wins = losses = 0
    pnls = []
    for t, dt, action, price in rows:
        action = str(action).upper()
        if t not in closes or not price or action not in ("BUY", "SELL"):
            continue
        price = float(price)
        move = (closes[t] - price) / price * 100.0
        pnl = move if action == "BUY" else -move
        wins += 1 if pnl > 0 else 0
        losses += 1 if pnl <= 0 else 0
        pnls.append(pnl)
        items.append({"ticker": t, "datetime": dt, "action": action,
                      "price": price, "current_price": closes[t],
                      "pnl_percent": round(pnl, 2)})
    conn.close()
    # винрейт самой LLM: разметка WIN/LOSS/EXPIRED по журналу llm_answers
    # (фоновая авто-сверка + разбивка по корзинам скоринга)
    llm_summary: dict = {}
    try:
        conn2 = create_connection(str(config.DB_PATH))
        if conn2 is not None:
            try:
                llm_summary = llm_winrate_summary(conn2)
            finally:
                conn2.close()
    except Exception as exc:  # noqa: BLE001 — сводка LLM не должна ломать stats
        log.warning("llm winrate summary: %s", exc)
    candles_market: dict = {"tickers": 0, "rows": 0, "last_date": ""}
    try:
        conn3 = create_connection(str(config.DB_PATH))
        if conn3 is not None:
            try:
                candles_market = market_candles_stats(conn3)
            finally:
                conn3.close()
    except Exception:  # noqa: BLE001 — копилка не должна ломать stats
        pass
    return {
        "decisions": len(rows), "evaluated": len(items),
        "wins": wins, "losses": losses,
        "win_rate": round(wins / (wins + losses) * 100, 1) if wins + losses else None,
        "avg_pnl_percent": round(sum(pnls) / len(pnls), 2) if pnls else None,
        "best": max(items, key=lambda x: x["pnl_percent"])["pnl_percent"] if items else None,
        "worst": min(items, key=lambda x: x["pnl_percent"])["pnl_percent"] if items else None,
        "llm": llm_summary,
        "candles_market": candles_market,
        "latest_closes": closes,
        "details": items,
    }
=======
"""market-assistant API — FastAPI-бэкенд.

Запуск: python run.py  (порт по умолчанию 8920, см. config.API_PORT)

Роуты:
  GET  /api/health                — статус (demo-режим, токен, Ollama)
  GET  /api/settings              — настройки (токен не отдаётся)
  POST /api/settings              — сохранить настройки в .env (токен T-Invest и др.)
  POST /api/settings/test-ollama  — проверить связь с Ollama
  POST /api/settings/test-tinkoff — проверить токен T-Invest
  GET  /api/candles/{ticker}      — свечи + индикаторы (SMA/EMA/RSI)
  GET  /api/news                  — свежие RSS-новости
  GET  /api/news/{ticker}         — дайджест по тикеру + тональность
  POST /api/analyze               — полный цикл: данные -> LLM -> риск-фильтр
  GET  /api/deals                 — журнал решений
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

import app.accuracy as accuracy_mod  # noqa: E402  — ежедневный пересчёт точности
from .analysis import analysis_summary
from .depth import (collect_history, depth_analysis, forecast_cone,   # noqa: F401
                    llm_narrative_prompt, monthly_seasonality, narrative_text)
from .backtest import run_backtest
from .config import config
from .database import (add_agent_trade, add_journal_review, agent_trades_list,
                       agent_trades_summary, create_connection, create_deal,
                       create_news, forecasts_list, init_db,
                       last_journal_review, load_market_candles,
                       market_candles_stats, news_gpt_map, news_list_unmarked,
                       news_of_day, save_llm_answer, save_news_gpt,
                       store_candles, upsert_market_candles)
from .forecast_journal import (accuracy as forecast_accuracy,
                               calibration as forecast_calibration,
                               calibration_for, correction_note,
                               record_forecast, verify_pending)
from .swing_journal import (record_swing, swing_accuracy,
                            verify_swings)
from .indicators import calculate_indicators
from .instruments import get_universe, liquidity_order
from . import max_notify  # уведомления о сделках в MAX (max.ru), волна v30.21
from . import max_user  # MAX «от своего имени» (PyMax): сделки + журнал, v30.23
from .llm_client import (AGENT_SIGNAL_SCHEMA, FORECAST_SCHEMA,
                         LLMError, SIGNAL_JSON_SCHEMA, SUMMARY_SCHEMA, chat,
                         extract_json)
from . import lessons as lessons_mod  # блокнот самосовершенствования модели
from .news import (add_gpt_keywords, digest_for_ticker, direction_digest,
                   direction_summary_prompt, extract_gpt_keywords,
                   DIRECTION_KEYWORDS, econ_digest, econ_summary_prompt, fetch_news,
                   hot_words_for, hot_words_text, impact_of, load_gpt_keywords,
                   match_direction, match_ticker_detail, news_gpt_prompt, news_tone,
                   normalize_direction, prune_noise as news_prune_noise,
                   TICKER_KEYWORDS, WEIGHT_COMPANY)
from .prompt_builder import build_user_prompt, load_system_prompt
from .risk_manager import PortfolioState, RiskLimits, TradingPhase, validate
from . import gpt_advisor
from .score import instrument_score
from .market_regime import market_regime as _market_regime
from .evaluator import evaluate_pending, llm_winrate_summary
from .strategies import SWING_STRATEGIES, ensemble, swing_vote
from . import styles  # noqa: E402  — модели торговли (свинг/моментум/тренд)
from .tax import (ndfl_on_gain, ndfl_pct_on_gain, ndfl_rate,   # noqa: F401
                  net_after_tax, tax_summary)
from .tinkoff_client import TinkoffError, TinkoffClient, demo_portfolio

log = logging.getLogger("market-assistant.api")

app = FastAPI(title="Market Assistant API", version="1.0.0")

_MSK = timezone(timedelta(hours=3))


@app.on_event("startup")
def _init_db() -> None:
    """Создаёт таблицы (candles, deals, news) и запускает фоновый сборщик."""
    conn = create_connection(str(config.DB_PATH))
    init_db(conn)
    conn.close()
    log.info("БД готова: %s", config.DB_PATH)
    threading.Thread(target=_collector_loop, daemon=True,
                     name="collector").start()
    log.info("Сборщик запущен: интервал %s мин, список %s",
             config.COLLECT_INTERVAL_MIN, config.WATCHLIST)
    agent.start()  # автопилот: поток спит, пока не включат в UI
    log.info("Автопилот готов (включается в UI)")
    # ДИАГНОСТИКА «ДВУХ БЭКЕНДОВ» (30.12): два старта в журнале подряд без
    # остановки = живёт старый процесс, API бьётся о не ту версию. Журнал
    # едет в гит — разбираем вместе.
    agent._log_act("start", f"▶ Бэкенд запущен: {APP_VERSION} "
                            f"(PID {os.getpid()}, порт 8920)")
    # ТОЧНОСТЬ МОДЕЛИ — пересчёт КАЖДЫЙ ДЕНЬ (v30.11, владелец: «точность
    # модели и журнал прогонов пересчитывай каждый день... или лучше от
    # сделок»): сразу при старте + ежедневно в 09:40 МСК, снапшот один на дату
    try:
        accuracy_mod.recalc(str(config.DB_PATH))
        accuracy_mod.start(lambda: str(config.DB_PATH))
        log.info("Ежедневный пересчёт точности запущен (09:40 МСК)")
    except Exception as exc:  # noqa: BLE001
        log.warning("daily accuracy: %s", exc)
    # АВТО-ПРОГОН НОВОСТЕЙ ЧЕРЕЗ GPT каждые 4 часа (v30.22, владелец 31.12:
    # «все новости, которые копишь, прогоняй через GPT каждые 4 часа помимо
    # ручника»). Интервал — NEWS_GPT_CLASSIFY_HOURS в .env; 0 = выключить.
    if config.NEWS_GPT_CLASSIFY_HOURS > 0:
        threading.Thread(target=_news_gpt_classify_loop, daemon=True,
                         name="news-gpt-classify").start()
        log.info("Авто-прогон новостей через GPT запущен: каждые %s ч",
                 config.NEWS_GPT_CLASSIFY_HOURS)
    # ЖУРНАЛ В MAX «ОТ СВОЕГО ИМЕНИ» раз в MAX_JOURNAL_HOURS ч (v30.23,
    # владелец 31.12: «в своем чате себе писать события сделок и журнал
    # отправлять раз в 3 часа»). Поток сам проверяет включённость и сессию.
    if config.MAX_JOURNAL_HOURS > 0 and max_user.Client is not None:
        threading.Thread(target=max_user.journal_loop, daemon=True,
                         name="max-user-journal").start()
        log.info("Журнал MAX «от своего имени» запущен: каждые %s ч",
                 config.MAX_JOURNAL_HOURS)


# ============================== helpers ==============================

def _client() -> TinkoffClient:
    """Свежий клиент с текущим токеном из config (настройки применились сразу)."""
    return TinkoffClient(token=config.T_INVEST_TOKEN, sandbox=config.SANDBOX)


def _parse_feeds() -> list[tuple[str, str]] | None:
    """RSS-ленты из .env (Формат 'Источник|url,Источник|url') или дефолтные."""
    if not config.RSS_FEEDS:
        return None
    feeds = []
    for part in config.RSS_FEEDS.split(","):
        if "|" in part:
            src, url = part.split("|", 1)
            feeds.append((src.strip(), url.strip()))
    return feeds or None


_CANDLE_TTL_S = 600.0   # дневные свечи живут 10 минут: агент при автоторговле
                        # сканирует весь universe каждые 5 минут и выедал лимиты
                        # T-Invest API — из-за этого висели панели («кружок крутится»)
_CANDLE_CACHE: dict[tuple[str, int], tuple[float, tuple[list[dict], str]]] = {}


def candle_cache_clear() -> None:
    """Сброс кэша свечей (для тестов и после смены токена)."""
    _CANDLE_CACHE.clear()


def _history_ok_for_session(last_d: str, now: datetime | None = None) -> bool:
    """Копилку используем вместо сети, когда рынок закрыт и данные свежие.

    Во время торговой сессии дневная свеча «живёт» (меняется до закрытия) —
    решения принимаем только по данным из API. А вечером/ночью/в выходные
    последняя свеча уже не изменится, и БД — полная замена перекачке истории
    (v30.9, владелец: «всю историю за 3 года по каждому тикеру — и
    анализировать её при прогоне»).
    """
    try:
        now = now or datetime.now(timezone.utc) + timedelta(hours=3)   # МСК
        wd, hm = now.weekday(), now.hour * 100 + now.minute
        if wd < 5 and 950 <= hm < 1905:   # сессия МосБиржи ~10:00–18:50
            return False
        age_days = (now.date() - date.fromisoformat(last_d)).days
        return age_days <= 3
    except (ValueError, TypeError):
        return False


def _db_candles_if_fresh(tk: str, days: int) -> list[dict] | None:
    """История за окно из копилки market_candles, если она свежая и рынок
    закрыт. Иначе None — идём в сеть по обычному пути."""
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is None:
            return None
        try:
            rows = load_market_candles(conn, tk, days)
        finally:
            conn.close()
        if not rows:
            return None
        return rows if _history_ok_for_session(str(rows[-1]["ts"])[:10]) else None
    except Exception as exc:  # noqa: BLE001 — копилка не блокирует торговлю
        log.debug("копилка чтение %s: %s", tk, exc)
        return None


def _fetch_candles(ticker: str, days: int) -> tuple[list[dict], str]:
    """Свечи по тикеру: T-Invest (или DEMO), при ошибке — MOEX ISS.

    Кэш 10 минут (дневные свечи за это время не устаревают): защищает лимиты
    T-Invest API, когда агент сканирует рынок, а пользователь открыл панели.
    Возвращает (list[{ts, open, high, low, close, volume}], источник).
    """
    tk = ticker.upper().strip()
    hit = _CANDLE_CACHE.get((tk, days))
    now = _time.time()
    if hit and now - hit[0] < _CANDLE_TTL_S:
        return hit[1]
    # КОПИЛКА ПЕРВЕЕ СЕТИ (v30.9, владелец: «всю историю за 3 года по каждому
    # тикеру — и анализировать её при прогоне»): пока рынок закрыт, свежая
    # история из market_candles полная замена перекачке из API — экономим
    # лимиты и время прогона. Во время сессии — только живые данные из API.
    db_rows = _db_candles_if_fresh(tk, days)
    if db_rows:
        result = (db_rows, "DB")
        _CANDLE_CACHE[(tk, days)] = (now, result)
        return result
    c = _client()
    try:
        inst = c.get_instrument_by_ticker(ticker)
        figi = inst["figi"]
        to = datetime.now(timezone.utc)
        candles = c.get_candles(figi, to - timedelta(days=days), to, interval="day")
        source = "DEMO" if c.demo else "T-INVEST"
        if candles:
            _store_candles(tk, candles, source)
            result = (candles, source)
            _CANDLE_CACHE[(tk, days)] = (now, result)
            return result
    except TinkoffError as exc:
        log.warning("T-Invest candles %s: %s — пробуем MOEX", ticker, exc)

    # fallback: MOEX ISS (без токена) — пишет в SQLite и возвращает DataFrame
    from .prices import fetch_moex_candles
    try:
        df = fetch_moex_candles(ticker=ticker, interval=24, days=days)
    except Exception as exc:  # noqa: BLE001 — внешний источник может лежать
        raise HTTPException(502, f"Не удалось получить свечи ни от T-Invest, ни с MOEX: {exc}")
    out = []
    for _, row in df.iterrows():
        out.append({"ts": str(row["begin"]), "open": float(row["open"]),
                    "high": float(row["high"]), "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("value", row.get("volume", 0)) or 0)})
    if out:
        _store_candles(tk, out, "MOEX")
        _CANDLE_CACHE[(tk, days)] = (now, (out, "MOEX"))
    return out, "MOEX"


def _demo_portfolio_state() -> PortfolioState:
    """Портфель: реальный из T-Invest либо demo_portfolio().

    Подмена реального портфеля фиктивным — это ПРОБЛЕМА (протухший токен,
    сеть): логируем громко, чтобы пользователь видел, что риск-проверки
    считались от демо-денег, а не своих.
    """
    try:
        pf = _client().get_portfolio()
        return PortfolioState(
            total_rub=float(pf.get("total_rub", 0) or 0),
            available_cash_rub=float(pf.get("available_cash_rub", 0) or 0),
            daily_pnl_rub=0.0,
            positions=pf.get("positions", []),
        )
    except Exception as exc:  # noqa: BLE001 — DEMO-фолбэк
        if not config.demo_mode():
            log.warning("ПОРТФЕЛЬ: T-Invest недоступен (%s) — риск-проверки пойдут "
                        "от ДЕМО-портфеля! Проверьте токен в «Настройках».", exc)
        pf = demo_portfolio()
        return PortfolioState(
            total_rub=float(pf.get("total_rub", 0) or 0),
            available_cash_rub=float(pf.get("available_cash_rub", 0) or 0),
            daily_pnl_rub=0.0,
            positions=pf.get("positions", []),
        )


def _limits() -> RiskLimits:
    """Риск-лимиты из config (.env)."""
    return RiskLimits(
        min_confidence=config.MIN_CONFIDENCE,
        min_risk_reward=config.MIN_RISK_REWARD,
        max_risk_per_trade_rub=config.MAX_RISK_PER_TRADE_RUB,
        max_issuer_percent=config.MAX_ISSUER_PERCENT,
        daily_max_loss_percent=config.DAILY_MAX_LOSS_PERCENT,
        max_sector_percent=config.MAX_SECTOR_EXPOSURE_PCT,
    )


# ============================== накопление данных ==============================

_collector_state = {"last_run": None, "runs": 0, "last_stats": {},
                    "errors": [], "collecting": False}


def _watchlist() -> list[str]:
    return [t.strip().upper() for t in config.WATCHLIST.split(",") if t.strip()]


def _store_candles(ticker: str, candles: list[dict], source: str) -> int:
    """Свечи в БД: таблица candles (как раньше, история ватчлиста) + копилка
    market_candles. 30.12 (вопрос владельца «почему в SQLite только 4
    позиции»): в копилку оседает всё, что агент посмотрел при сканах рынка —
    история для анализа и обучения LLM растёт сама. DEMO-свечи (синтетика)
    в копилку не пишем; ошибка копилки не роняет сбор.
    """
    rows = [dict(c, source=source) for c in candles]
    if rows and source != "DEMO":
        try:
            conn = create_connection(str(config.DB_PATH))
            if conn is not None:
                try:
                    upsert_market_candles(conn, ticker.upper(), rows, source)
                finally:
                    conn.close()
        except Exception as exc:  # noqa: BLE001 — копилка дело вторичное
            log.debug("копилка свечей %s: %s", ticker, exc)
    conn = create_connection(str(config.DB_PATH))
    try:
        return store_candles(conn, ticker.upper(), rows)
    finally:
        conn.close()


def _store_news(items: list[dict]) -> int:
    """Сохраняет новости (дубликаты по ссылке игнорируются). Возвращает новых."""
    conn = create_connection(str(config.DB_PATH))
    new = 0
    try:
        for it in items:
            new += 1 if create_news(conn, it) == 1 else 0
    finally:
        conn.close()
    return new


def _collect_pass() -> dict:
    """Один проход сбора: история свечей по ватчлисту + ПОЗИЦИЯМ СЧЁТА
    (v30.9, владелец: «пусть фоновый сборщик всегда подкачивает свечи-историю
    по всем позициям») + новости. Пишет в SQLite (таблица candles + копилка
    market_candles)."""
    if _collector_state["collecting"]:
        return {"skipped": "предыдущий проход ещё идёт"}  # защита от параллельных проходов
    _collector_state["collecting"] = True
    stats = {"tickers": 0, "candles": 0, "news_new": 0, "errors": 0}
    tickers = _watchlist()
    try:   # позиции счёта анализируем с той же глубиной, что и ватчлист
        tickers += [str(p.get("ticker")).upper()
                    for p in (_client().get_portfolio().get("positions", []))
                    if p.get("ticker")]
    except Exception as exc:  # noqa: BLE001 — счёт не обязателен для сбора
        log.warning("collect portfolio tickers: %s", exc)
    for t in dict.fromkeys(tickers):   # без дублей, порядок сохранён
        try:
            # ИСТОРИЯ, а не хвост 60 дней (v30.9): кусками до 3 лет; повторный
            # проход почти бесплатный — upsert по (тикер, дата), а при закрытом
            # рынке история читается из копилки, сеть не дёргается
            raw, source = collect_history(_fetch_candles, t, days=1095)
            _store_candles(t, raw, source)
            stats["tickers"] += 1
            stats["candles"] += len(raw)
        except Exception as exc:  # noqa: BLE001 — один тикер не должен ронять проход
            # фолбэк на короткое окно: пусть хоть хвост долетит
            try:
                raw, source = _fetch_candles(t, days=60)
                _store_candles(t, raw, source)
                stats["tickers"] += 1
                stats["candles"] += len(raw)
            except Exception:  # noqa: BLE001
                stats["errors"] += 1
                _collector_state["errors"].append(f"{t}: {exc}")
                _collector_state["errors"] = _collector_state["errors"][-10:]
                log.warning("collect %s: %s", t, exc)
    try:
        items = fetch_news(feeds=_parse_feeds())
        stats["news_new"] = _store_news(items)
    except Exception as exc:  # noqa: BLE001
        stats["errors"] += 1
        _collector_state["errors"].append(f"news: {exc}")
        _collector_state["errors"] = _collector_state["errors"][-10:]
        log.warning("collect news: %s", exc)
    # авто-сверка «прогноз → факт»: свежие свечи позволяют разметить старые сигналы
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is not None:
            try:
                stats["llm_evaluated"] = evaluate_pending(conn)
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 — сверка не должна ронять сбор
        log.warning("evaluate pending: %s", exc)
    # сверка журнала прогнозов: пришедшие свечи превращаются в вердикты
    # (попал/не попал в коридор, угадали ли направление) → самокоррекция
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is not None:
            try:
                stats["forecast_verified"] = verify_pending(
                    conn, lambda tk, days: _fetch_candles(tk, days)[0])
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("forecast verify: %s", exc)
    # сверка журнала свинг-сигналов: вход на следующем открытии, выход через 3 дня
    try:
        conn = create_connection(str(config.DB_PATH))
        if conn is not None:
            try:
                stats["swing_verified"] = verify_swings(
                    conn, lambda tk, days: _fetch_candles(tk, days)[0])
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("swing verify: %s", exc)
    _collector_state["collecting"] = False
    return stats


def _collector_loop() -> None:
    """Фоновый поток: каждый COLLECT_INTERVAL_MIN минут — проход сбора."""
    interval = max(5, config.COLLECT_INTERVAL_MIN) * 60
    last_prune = 0.0
    while True:
        try:
            stats = _collect_pass()
            # ЧИСТКА ШУМА (владелец 30.12: «всё что не касается — можно чистить
            # через 2 дня»): раз в час выкидываем новости без макро/биржи/
            # триггеров старше 2 суток — пул остаётся только про рынок
            if _time.time() - last_prune > 3600:
                last_prune = _time.time()
                conn = create_connection(str(config.DB_PATH))
                try:
                    stats["pruned"] = news_prune_noise(conn)
                finally:
                    conn.close()
            _collector_state["last_run"] = datetime.now(timezone.utc).isoformat()
            _collector_state["runs"] += 1
            _collector_state["last_stats"] = stats
            log.info("collect #%s: %s", _collector_state["runs"], stats)
        except Exception as exc:  # noqa: BLE001 — поток не должен умирать
            _collector_state["collecting"] = False
            log.warning("collector loop: %s", exc)
        # спим короткими отрезками, чтобы поток мог завершиться вместе с процессом
        for _ in range(interval // 5):
            if threading.main_thread().is_alive() is False:
                return
            _time.sleep(5)


# ============================== status / settings ==============================

# ВЕРСИЯ БЭКЕНДА (30.12): владелец обновил код с гита, а процесс остался старый
# (python-файлы меняются на диске, но в памяти живёт старый код). По health
# видно сразу, перезапущен ли бэкенд после git pull. Версия = волна правок.
APP_VERSION = "v30.30.0 (31.12: семь починок по разбору владельца — 1) GPT снова спрашивают в автопрогоне: тихое переподключение окна после рестарта + вылечен «element not interactable» (Enter событием) + стрим-ловушка больше не забирает первые 1–2 строки длинного ответа (было «разметил 1 из 100 новостей»); 2) скан всего рынка: квоты акций 60→260, фьючерсы/облигации не съедают слоты; 3) «Направление» подхватывает GPT-разметку по ТИКЕРУ, а не только по заголовку; 4) в вопрос классификации дописано «список тикеров — ПРИМЕР, используй весь MOEX»; 5) MAX-вход и тест-отправка с таймаутами — вместо вечного «подключаюсь…» и «0 реакции» честные ошибки через 3 мин/90 с; 6) ложное «код не подошёл» при ожидании SMS убрано; 7) атрибутика прогона)"


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "service": "market-assistant", "version": APP_VERSION,
            "time_msk": datetime.now(_MSK).isoformat(), **config.as_dict()}


@app.get("/api/settings")
def get_settings() -> dict:
    return config.as_dict()


class SettingsIn(BaseModel):
    t_invest_token: str | None = None
    sandbox: bool | None = None
    allow_real_orders: bool | None = None
    ollama_url: str | None = None
    llm_model: str | None = None
    llm_engine: str | None = None
    llm_cpu_percent: float | None = None
    llm_keep_alive_min: float | None = None
    anthropic_api_key: str | None = None
    max_risk_per_trade_rub: float | None = None
    max_issuer_percent: float | None = None
    daily_max_loss_percent: float | None = None
    min_confidence: int | None = None
    min_risk_reward: float | None = None
    # 27.12: креды платного GPT-советника (getmerlin.in) — пишутся только в .env
    merlin_login: str | None = None
    merlin_password: str | None = None
    # 31.12: MAX (max.ru) — уведомления о сделках; токен бота пишется только в .env
    max_bot_token: str | None = None
    max_chat_id: str | None = None
    max_user_id: str | None = None
    max_notify_enabled: bool | None = None
    max_user_phone: str | None = None
    max_2fa_password: str | None = None
    max_self_enabled: bool | None = None
    max_journal_hours: float | None = None
    t_invest_account_id: str | None = None


_ENV_KEYS = {
    "t_invest_token": "T_INVEST_TOKEN",
    "sandbox": "T_INVEST_SANDBOX",
    "allow_real_orders": "ALLOW_REAL_ORDERS",
    "ollama_url": "OLLAMA_URL",
    "llm_model": "LLM_MODEL",
    "llm_engine": "LLM_ENGINE",
    "llm_cpu_percent": "LLM_CPU_PERCENT",
    "llm_keep_alive_min": "LLM_KEEP_ALIVE_MIN",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "merlin_login": "MERLIN_LOGIN",
    "merlin_password": "MERLIN_PASSWORD",
    "max_risk_per_trade_rub": "MAX_RISK_PER_TRADE_RUB",
    "max_issuer_percent": "MAX_ISSUER_PERCENT",
    "daily_max_loss_percent": "DAILY_MAX_LOSS_PERCENT",
    "min_confidence": "MIN_CONFIDENCE",
    "min_risk_reward": "MIN_RISK_REWARD",
    "max_bot_token": "MAX_BOT_TOKEN",
    "max_chat_id": "MAX_CHAT_ID",
    "max_user_id": "MAX_USER_ID",
    "max_notify_enabled": "MAX_NOTIFY_ENABLED",
    "max_user_phone": "MAX_USER_PHONE",
    "max_2fa_password": "MAX_2FA_PASSWORD",
    "max_self_enabled": "MAX_SELF_ENABLED",
    "max_journal_hours": "MAX_JOURNAL_HOURS",
    "t_invest_account_id": "T_INVEST_ACCOUNT_ID",
}


def _update_env(values: dict[str, str]) -> None:
    """Обновляет/добавляет ключи в .env, сохраняя остальные строки."""
    env_path = config.PROJECT_ROOT / ".env"
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    for key, value in values.items():
        tag = f"{key}="
        for i, ln in enumerate(lines):
            if ln.strip().startswith(tag):
                lines[i] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@app.post("/api/settings")
def save_settings(body: SettingsIn) -> dict:
    """Сохраняет настройки в .env (токен T-Invest вводится в веб-интерфейсе)."""
    updates: dict[str, str] = {}
    for field, env_key in _ENV_KEYS.items():
        value = getattr(body, field)
        if value is None:
            continue
        if field == "t_invest_token" and not value.strip():
            continue  # пустой токен не записываем
        if field in ("merlin_login", "merlin_password", "max_bot_token",
                     "max_2fa_password") \
                and not value.strip():
            # пустые креды Merlin / MAX не затираем (write-only поля)
            continue
        updates[env_key] = str(value).strip()
        # сразу применяем к живому конфигу — перезапуск не нужен.
        # ВАЖНО: пишем в атрибуты КЛАССА Config (as_dict и guard'ы читают их
        # через cls.*) — setattr на экземпляре создавал тень, и GET /api/settings
        # возвращал старое значение («галочка сама выключается»).
        cfg = type(config)
        if field in ("sandbox", "allow_real_orders", "max_notify_enabled",
                     "max_self_enabled"):
            setattr(cfg, env_key.upper(), bool(value))
        elif field == "llm_engine":
            engine = value.strip().lower()
            setattr(cfg, "LLM_ENGINE", engine)
            updates[env_key] = engine
        elif field in ("max_risk_per_trade_rub", "max_issuer_percent",
                       "daily_max_loss_percent", "min_risk_reward",
                       "max_journal_hours", "llm_cpu_percent",
                       "llm_keep_alive_min"):
            setattr(cfg, env_key.upper(), float(value))
        elif field == "min_confidence":
            setattr(cfg, "MIN_CONFIDENCE", int(value))
        elif field == "t_invest_token":
            setattr(cfg, "T_INVEST_TOKEN", value.strip())
        else:
            setattr(cfg, env_key, value.strip())
    if updates:
        _update_env(updates)
    return config.as_dict()


@app.post("/api/settings/test-ollama")
def test_ollama() -> dict:
    """Проверка связи с Ollama: GET /api/tags."""
    try:
        with httpx.Client(timeout=10) as http:
            resp = http.get(config.OLLAMA_URL + "/api/tags")
        models = [m.get("name") for m in resp.json().get("models", [])]
        return {"ok": resp.status_code == 200, "models": models[:20]}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"Ollama недоступна: {exc}"}


@app.get("/api/settings/llm-models")
def llm_models() -> dict:
    """Список установленных моделей локальной Ollama (для выбора в интерфейсе)."""
    try:
        with httpx.Client(timeout=10) as http:
            resp = http.get(config.OLLAMA_URL + "/api/tags")
        if resp.status_code != 200:
            return {"ok": False, "models": [],
                    "error": f"Ollama вернула {resp.status_code}"}
        models = [m.get("name") for m in resp.json().get("models", []) if m.get("name")]
        return {"ok": True, "models": models}
    except httpx.HTTPError as exc:
        return {"ok": False, "models": [], "error": f"Ollama недоступна: {exc}"}


@app.post("/api/settings/test-tinkoff")
def test_tinkoff() -> dict:
    """Проверка токена T-Invest: поиск SBER."""
    try:
        inst = _client().get_instrument_by_ticker("SBER")
        return {"ok": True, "demo": bool(inst.get("demo")),
                "instrument": f'{inst.get("ticker")} — {inst.get("name")}'}
    except TinkoffError as exc:
        return {"ok": False, "error": str(exc)}


# ============================== MAX: уведомления о сделках ==============================

class MaxChatsIn(BaseModel):
    wait_s: int = 25


@app.post("/api/settings/test-max")
def test_max() -> dict:
    """Проверка токена бота MAX: GET /me → имя бота."""
    if not config.MAX_BOT_TOKEN:
        return {"ok": False, "error": "Токен бота MAX не задан"}
    try:
        info = max_notify.me()
        return {"ok": True, "bot": info.get("name") or info.get("username") or "?"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@app.post("/api/settings/max-chats")
def max_chats(body: MaxChatsIn | None = None) -> dict:
    """Ловим диалог «владелец ↔ бот»: владелец жмёт кнопку и в течение
    ~25 с пишет боту любое сообщение; chat_id берём из GET /updates."""
    if not config.MAX_BOT_TOKEN:
        return {"ok": False, "error": "Токен бота MAX не задан", "chats": []}
    try:
        chats = max_notify.find_chats((body or MaxChatsIn()).wait_s)
        return {"ok": True, "chats": chats}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "chats": []}


@app.post("/api/settings/max-send-test")
def max_send_test() -> dict:
    """Тестовое сообщение в MAX: если пришло — цепочка работает целиком."""
    if not config.MAX_BOT_TOKEN:
        return {"ok": False, "error": "Токен бота MAX не задан"}
    try:
        max_notify.send(
            "✅ market-assistant подключён к MAX. Буду присылать сюда "
            "сообщение о каждой фактической сделке (покупка/продажа, "
            "сумма, PnL).")
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# --- MAX «от своего имени» (PyMax, волна v30.23) ---

@app.get("/api/settings/max-user-status")
def max_user_status() -> dict:
    """Состояние канала «от своего имени»: библиотека/телефон/сессия/чат."""
    return max_user.status()


@app.post("/api/settings/test-max-user")
def test_max_user() -> dict:
    """Тестовое сообщение СЕБЕ от своего имени (PyMax)."""
    try:
        max_user.send("✅ market-assistant подключён к вашему MAX от вашего "
                      "имени. Сюда придут события сделок и журнал раз в "
                      f"{config.MAX_JOURNAL_HOURS} ч.")
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


class MaxUserLoginIn(BaseModel):
    phone: str | None = None
    code: str | None = None


@app.get("/api/settings/max-user-login")
def max_user_login_status() -> dict:
    """Статус входа в MAX через приложение: idle/connecting/sms/ok/error."""
    return max_user.login_status()


@app.post("/api/settings/max-user-login/start")
def max_user_login_start(body: MaxUserLoginIn | None = None) -> dict:
    """Вход «от своего имени» без МАКС_ВХОД.bat: телефон → SMS → код здесь же."""
    return max_user.login_start((body or MaxUserLoginIn()).phone or "")


@app.post("/api/settings/max-user-login/code")
def max_user_login_code(body: MaxUserLoginIn | None = None) -> dict:
    """Код из SMS, введённый в Настройках, передаётся ждущему connect()."""
    return max_user.login_submit_code((body or MaxUserLoginIn()).code or "")


# --- Явный счёт T-Invest (волна v30.23, урок 31.12) ---

@app.get("/api/settings/tinkoff-accounts")
def tinkoff_accounts() -> dict:
    """Список счетов токена: владелец видит, какой счёт сейчас «первый»,
    и может закрепить нужный (касса считалась не с того счёта)."""
    if not config.T_INVEST_TOKEN:
        return {"ok": False, "error": "Токен T-Invest не задан", "accounts": []}
    try:
        accounts = _client().get_accounts()
        return {"ok": True, "accounts": accounts,
                "pinned": config.T_INVEST_ACCOUNT_ID}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "accounts": []}


def _portfolio_with_retry() -> dict:
    """Портфель с одним ретраем. Слабое место (волна 21): разовые сетевые
    сбои T-Invest давали 502 у /api/portfolio и unrealized_pnl=None в итогах
    сделок при живом счёте — мгновенный повтор проходит."""
    try:
        return _client().get_portfolio()
    except TinkoffError:
        _time.sleep(1.0)
        return _client().get_portfolio()


@app.get("/api/portfolio")
def portfolio() -> dict:
    """Счёт T-Invest: позиции + свободные деньги (DEMO — синтетика)."""
    try:
        return _portfolio_with_retry()
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/portfolio/growth")
def portfolio_growth() -> dict:
    """Ориентировочная выручка от роста: прогноз на 3 дня по каждой позиции.

    По каждой бумаге берём 60-дневные свечи, строим прогнозный конус
    (depth.forecast_cone, тот же алгоритм, что на графиках) и считаем,
    сколько рублей добавит счёту, если цена дойдёт до центра прогноза.
    Оценка по инерции рынка, НЕ гарантия.
    """
    try:
        pf = _client().get_portfolio()
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    out: dict[str, dict] = {}
    total_expected = 0.0
    cal_map: dict[str, dict] = {}
    conn = create_connection(str(config.DB_PATH))
    if conn is not None:
        try:
            _cal = forecast_calibration(conn)
            cal_map = _cal.get("tickers") or {}
        except Exception:  # noqa: BLE001
            cal_map = {}
        finally:
            conn.close()
    for pos in pf.get("positions", []):
        tk = pos.get("ticker")
        value = pos.get("value_rub") or 0.0
        if not tk or value <= 0:
            continue
        try:
            candles, _ = _fetch_candles(tk, days=60)
            cal = cal_map.get(tk) or {"band_mult": 1.0, "drift_scale": 1.0}
            fc = forecast_cone(candles, horizon=3, fit_days=60,
                               band_mult=cal.get("band_mult", 1.0),
                               drift_scale=cal.get("drift_scale", 1.0))
            if not fc:
                continue
            price = float(candles[-1]["close"])
            center3 = fc["points"][-1]["center"]
            chg = (center3 / price - 1.0) if price else 0.0
            profit = value * chg
            total_expected += profit
            out[tk] = {"change_3d_%": round(chg * 100.0, 2),
                       "expected_profit_rub": round(profit, 2),
                       "center_3d": center3}
            conn = create_connection(str(config.DB_PATH))
            if conn is not None:
                try:
                    fc["base_price"] = price
                    record_forecast(conn, tk, fc, source="growth",
                                    horizon=3, fit_days=60,
                                    base_date=str(candles[-1]["ts"])[:10])
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001 — нет свечей по бумаге, не роняем панель
            continue
    return {"positions": out, "expected_profit_total": round(total_expected, 2)}


@app.post("/api/forecast/record")
def forecast_record(body: dict) -> dict:
    """Записать прогноз в журнал (фронтенд присылает свечи-призраки с графика)."""
    tk = str(body.get("ticker") or "").upper().strip()
    points = body.get("points") or []
    if not tk or not points:
        raise HTTPException(400, "нужны ticker и points")
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        fid = record_forecast(conn, tk, {
            "points": points,
            "base_price": body.get("base_price") or points[0].get("center"),
            "trend": body.get("trend") or "flat",
            "fit_days": body.get("fit_days") or 60,
        }, source=str(body.get("source") or "dashboard"),
            horizon=int(body.get("horizon_days") or max(1, len(points))),
            fit_days=int(body.get("fit_days") or 60))
        return {"ok": True, "id": fid}
    finally:
        conn.close()


@app.get("/api/forecast/history")
def forecast_history(limit: int = 30) -> dict:
    """Журнал прогнозов: что обещали и что получилось (проверенные — с фактом)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        import json as _json
        rows = forecasts_list(conn, limit=min(200, max(1, limit)))
        for r in rows:
            for k in ("points", "verdicts"):
                try:
                    r[k] = _json.loads(r[k]) if r[k] else None
                except (ValueError, TypeError):
                    r[k] = None
        return {"forecasts": rows}
    finally:
        conn.close()


@app.post("/api/forecast/verify")
def forecast_verify() -> dict:
    """Сверить открытые прогнозы с фактом: пришла свеча — ставим вердикт."""
    checked, closed = 0, 0
    tickers: set[str] = set()
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        pend = verify_pending(conn, lambda tk, days: _fetch_candles(tk, days)[0])
        checked, closed = pend["checked_points"], pend["closed"]
    finally:
        conn.close()
    return {"ok": True, "checked_points": checked, "closed": closed}


@app.get("/api/forecast/accuracy")
def forecast_stats() -> dict:
    """Точность журнала + текущая самокоррекция (множители и пояснение)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        acc = forecast_accuracy(conn)
        cal = forecast_calibration(conn)
        return {**acc, "calibration": cal,
                "correction_note": correction_note(cal["global"])}
    finally:
        conn.close()


@app.get("/api/search")
def search(q: str, limit: int = 20) -> dict:
    """Поиск инструментов по всем классам (акции/фьючерсы/валюты/индексы)."""
    try:
        return {"query": q, "items": _client().find_instruments(q, limit=limit)}
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/instruments/all")
def instruments_all() -> dict:
    """ПОЛНЫЙ справочник торгуемых бумаг биржи по классам активов.

    Для чипов в шапке: все акции, фьючерсы, валюты и индексы (не только
    готовый короткий список) с названиями-описаниями с биржи. Тяжёлый
    справочник тянется с T-Invest один раз и кэшируется в клиенте.
    """
    try:
        return _client().get_all_instruments()
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


# Кандидаты подборки: ватчлист из .env + ликвидный голубой список
CANDIDATE_UNIVERSE = (
    "MGNT,MOEX,PHOR,ALRS,CHMF,SNGS,SIBN,PLZL,IRAO,HYDR,FEES,TRNFP,SMLT,BSPB,VTBR,CNYRUB_TOM,GLDRUB_TOM,TMON,LQDT,TGLD"
)

# Кассовые и валютные бумаги: АВТОТОРГОВЛЯ их не покупает. Это «парковка денег»
# и валютные пары: доходность ниже комиссии, и каждая покупка/продажа = 0.6%
# комиссии за нулевой смысл (churn в минус — урок 28.12: LQDT покупался агентом).
# В подборке для человека они остаются — там решение осознанное.
NO_AUTOBUY_TICKERS = {
    "LQDT", "TMON", "SBMM", "LQOB", "LQOS", "LQIL", "TGLTR",     # фонды денежного рынка
    "CNYRUB_TOM", "GLDRUB_TOM", "USD000UTSTOM", "EUR_RUB", "JPYRUB_TOM",  # валюты
}

# Динамический чёрный список автоторговли: бумага, которую брокер не даёт
# торговать по API (30052 «Instrument forbidden», рынок закрыт и т.п.),
# НЕ спрашивается повторно — 7 дней. Урок 28.12: TGLD (30052) агент
# переспрашивал в каждом прогоне.
_AUTO_BLOCK: dict[str, tuple[float, str]] = {}   # ticker -> (until_epoch, reason)
AUTO_BLOCK_TTL = 7 * 24 * 3600.0

# Математический фильтр сделки: ожидаемая доходность должна превышать
# круглые издержки (комиссия туда-обратно 0.6% + спред/проскальзывание 0.5%).
MIN_EV_PCT = 0.011
# ЗАПАС ЧИСТОЙ ПРИБЫЛИ поверх издержек (31.12, владелец: «горим комиссиями»,
# журнал: ходы 0.71–0.94% против издержек 1.1% — работа на брокера). Требуем
# ход ≥ издержки + 0.4пп → порог ≈1.5% (совет Gemini: «минимум 1.5–2%»).
MIN_EV_EDGE_PCT = 0.004

# Вселенная автопилота (урок 31.12 по журналу): фьючерсы (AAH7/AEH7/AGH7) —
# отказ 30051 «Account margin status is disabled» на счёте без маржиналки;
# облигации (BYM000001818, SBBY, INCB, ABNBF) — стабильно не проходят EV-гейт
# (доходность к погашению 0.7–0.9% < издержек) и сгорали прогоном. В подборку
# берём только акции, фонды и валюты (металлы); справочник /api/instruments/all
# по-прежнему показывает все классы, торгует агент только тем, что в типах ниже.
AUTO_TYPES = ("share", "etf", "currency")


def autopilot_universe(items: list[dict]) -> list[dict]:
    """Отбор инструментов автопилота по классам (фьючерсы/облигации мимо)."""
    return [i for i in items if i.get("type") in AUTO_TYPES]


def _auto_block(ticker: str, reason: str) -> None:
    _AUTO_BLOCK[str(ticker).upper()] = (_time.time() + AUTO_BLOCK_TTL, str(reason)[:160])
    _auto_block_save()


def _auto_blocked(ticker: str) -> str | None:
    hit = _AUTO_BLOCK.get(str(ticker).upper())
    if not hit:
        return None
    until, reason = hit
    if _time.time() > until:
        _AUTO_BLOCK.pop(str(ticker).upper(), None)
        return None
    return reason


# ПЕРСИСТЕНТНЫЙ ЧЁРНЫЙ СПИСОК (просьба владельца 30.12: «аля чёрный список,
# если не даёт купить — туда её, а потом можно убрать по возможности»):
# до этого _AUTO_BLOCK жил только в памяти и умирал с рестартом — после
# перезапуска агент снова тратил ордер на отказ брокера (EVRZ 90002).
_AUTO_BLOCK_PATH = Path(__file__).resolve().parent.parent / "data" / "auto_blacklist.json"


def _auto_block_save() -> None:
    try:
        _AUTO_BLOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        _AUTO_BLOCK_PATH.write_text(json.dumps(
            {t: {"until": u, "reason": r} for t, (u, r) in _AUTO_BLOCK.items()},
            ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass  # чёрный список не должен ронять агента


def _auto_block_load() -> None:
    try:
        if not _AUTO_BLOCK_PATH.exists():
            return
        data = json.loads(_AUTO_BLOCK_PATH.read_text(encoding="utf-8"))
        now = _time.time()
        for t, v in (data or {}).items():
            u, r = float(v.get("until") or 0), str(v.get("reason") or "")
            if u > now:
                _AUTO_BLOCK[str(t).upper()] = (u, r)
    except (json.JSONDecodeError, OSError, ValueError, AttributeError):
        pass  # битый файл — начинаем с пустого списка, это безопасно


_auto_block_load()


def _maybe_block_from_error(ticker: str, message: str) -> None:
    """Ошибка исполнения похожа на «брокер не даст торговать» — в чёрный список."""
    low = str(message).lower()
    # 30.12 (урок EVRZ): «Only for qualified investors» (90002, code 9) тоже
    # значит «брокер не даст торговать никогда» — блок, иначе ПРОХОД 2б того же
    # прогона тут же шлёт второй ордер и получает тот же отказ
    # 30049 «Пользователь не найден» и 30051 «margin disabled» — тоже
    # детерминированные отказы счёта: ретраить бессмысленно (30.12)
    if ("30052" in low or "forbidden" in low or "not available" in low
            or "не торгуе" in low or "90002" in low or "qualified" in low
            or "квалиф" in low
            or "30049" in low or "najden" in low
            or "30051" in low or "margin status" in low
            or ("рынок" in low and "закрыт" in low)):
        _auto_block(ticker, str(message))


# ПЕРЕМОТКА (баг 28.12): агент продал HYDR в 13:44, а в 16:11 он же — в
# кандидатах на покупку. Продажа съела комиссию, покупка съест ещё — бумага
# не покупается обратно 4 часа после автопродажи.
_SOLD_COOLDOWN: dict[str, float] = {}
SOLD_COOLDOWN_S = 4 * 3600.0


def _mark_sold(ticker: str) -> None:
    _SOLD_COOLDOWN[str(ticker).upper()] = _time.time()


def _sold_recently(ticker: str) -> str | None:
    ts = _SOLD_COOLDOWN.get(str(ticker).upper())
    if not ts:
        return None
    elapsed = _time.time() - ts
    if elapsed >= SOLD_COOLDOWN_S:
        _SOLD_COOLDOWN.pop(str(ticker).upper(), None)
        return None
    return (f"продана автопилотом {int(elapsed // 60)} мин назад — "
            f"не откупаем сразу (перемотка комиссий)")


# --- ОТКЛАДЫВАНИЕ БУМАГ (30.12, владелец описал цикл: «GPT говорит не очень
# штука для микроколебаний — тогда откладываем, чтобы в GPT и в прогон её
# больше не брать часа на 3-4, и делаем следующий прогон по кругу, по всему
# рынку»). Словарь персистентный: data/snooze.json, рестарт не сбрасывает. ---
_SNOOZE_PATH = Path(__file__).resolve().parent.parent / "data" / "snooze.json"
_SNOOZE: dict[str, dict] = {}
SNOOZE_ROTATION_MIN = 30   # анализирована, но не куплена — пауза ротации
SNOOZE_GPT_MIN = 240       # GPT отклонил («не для микроколебаний») — 4 часа


def _snooze_load() -> None:
    try:
        if _SNOOZE_PATH.exists():
            _SNOOZE.update(json.loads(_SNOOZE_PATH.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError):
        pass  # битый файл — просто без пауз


_snooze_lock = threading.Lock()   # snooze пишут несколько потоков (30.12)


def _snooze_set(ticker: str, minutes: int, reason: str) -> None:
    """Отложить бумагу: не брать в пул кандидатов `minutes` минут."""
    with _snooze_lock:
        _SNOOZE[str(ticker).upper()] = {"until": _time.time() + minutes * 60,
                                        "reason": reason}
        try:
            _SNOOZE_PATH.parent.mkdir(parents=True, exist_ok=True)
            _SNOOZE_PATH.write_text(json.dumps(_SNOOZE, ensure_ascii=False),
                                    encoding="utf-8")
        except OSError:
            pass  # паузы не роняют прогон


def _snoozed(ticker: str) -> str | None:
    """Причина паузы, если бумага отложена (иначе None; истёкшие чистим)."""
    tk = str(ticker).upper()
    with _snooze_lock:
        rec = _SNOOZE.get(tk)
        if not rec:
            return None
        left = float(rec.get("until", 0)) - _time.time()
        if left <= 0:
            _SNOOZE.pop(tk, None)
            try:
                _SNOOZE_PATH.write_text(json.dumps(_SNOOZE, ensure_ascii=False),
                                        encoding="utf-8")
            except OSError:
                pass
            return None
        return (f"{rec.get('reason', 'отложена')} — ещё {max(1, int(left // 60))} мин")


_snooze_load()


def _trace_run(entry: dict) -> None:
    """ТРЕЙС-ЛОГ «всего и вся» (30.12, владелец: «сделай логи всего и вся,
    чтобы понимать, почему приложение работает криво»): один JSON-ряд на
    прогон со ВСЕЙ решающей цепочкой — скан, судьба каждого кандидата,
    советы, GPT, ордера. Файл data/agent_trace.jsonl, держим ~800 строк."""
    try:
        path = Path(__file__).resolve().parent.parent / "data" / "agent_trace.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 2_000_000:
            lines = path.read_text(encoding="utf-8").splitlines()[-800:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — трейс не роняет прогон
        pass


def _expected_value_pct(price, conf, stop, take) -> float | None:
    """Ожидаемая доходность сделки в долях: p×тейк − (1−p)×стоп.

    None — стоп/тейк не заданы (математику проверить нельзя)."""
    try:
        price = float(price)
        stop = float(stop)
        take = float(take)
    except (TypeError, ValueError):
        return None
    if price <= 0 or not (0 < stop < price) or not (take > price):
        return None
    p = min(0.95, max(0.05, (conf or 0) / 100.0))
    return p * (take / price - 1.0) - (1.0 - p) * (1.0 - stop / price)


def _position_share(conf, ev) -> float:
    """Доля свободной кассы на покупку по силе сигнала (0.4–0.9).

    Просьба владельца 28.12: «нашёл крутую позицию — закупился, по одному
    лоту торговать такое себе». Слабый сигнал — скромно (40%), уверенный —
    65%, очень уверенный (80+) или EV вдвое выше порога издержек — почти
    вся свободная касса (90%)."""
    share = 0.40
    if (conf or 0) >= 80:
        share = 0.90
    elif (conf or 0) >= 70:
        share = 0.65
    if ev is not None and ev >= 2 * MIN_EV_PCT and share < 0.90:
        share = 0.90   # математика сильно в плюс — сигнал «крутой»
    return share

_TONE_BONUS = {2: 6, 1: 3, 0: 0, -1: -4, -2: -8}   # сдвиг ранга от новостей


@app.get("/api/recommend")
def recommend(cash: float = 0.0, days: int = 90, universe: str = "watch") -> dict:
    """Подборка «что купить на сумму» без LLM (мгновенно): техскоринг + ансамбль
    стратегий + тональность свежих новостей по бумаге + проверка влезаемости лотов.

    universe=watch — ватчлист + голубой список (быстро);
    universe=all   — вся торгуемая биржа из InstrumentsService (акции/фонды/
    валюты/фьючерсы): первый полный скан занимает до минуты, дальше мгновенно
    из кэша (15 минут).

    Итоговый ранг = техскор (0..100, с рынковым «поводырём») + ансамбль/12 + бонус новостей.
    Возвращает picks (влезает в кассу) и skipped (дороже кассы).
    """
    return _build_recommendation(cash, days=days, universe=universe)


# Кэш скоринга подборки: (universe, days) -> (ts, rows, regime_trend). Сумма
# кассы НЕ влияет на скоринг — она отфильтровывает готовые строки, поэтому кэш общий.
_REC_CACHE: dict[tuple, tuple[float, list[dict], str | None]] = {}
_REC_CACHE_TTL = 900          # 15 минут
# волна 28 (владелец 30.12: «анализируй всё, что есть — акции, валюты, металы,
# историю 3 года, все свечи»), расширено в v30.9 («автоподбор ограниченный»):
# 400 тикеров за прогон; после заливки истории в копилку прогон читает её из
# БД (мгновенно), а не перекачивает из API
_REC_ALL_EXTRA = 400
_REC_DAYS = 1095              # глубина свечей для анализа: 3 года


def _build_recommendation(cash: float, days: int = 90, universe: str = "watch") -> dict:
    """Ядро подборки: используется роутом /api/recommend и автопилотом."""
    cash = max(0.0, cash)
    universe = "all" if universe == "all" else "watch"
    key = (universe, days)
    cached = _REC_CACHE.get(key)
    client = _client()
    if cached and _time.time() - cached[0] < _REC_CACHE_TTL:
        rows, regime_trend = cached[1], cached[2]
    else:
        tickers = [t.strip().upper() for t in config.WATCHLIST.split(",") if t.strip()]
        for t in CANDIDATE_UNIVERSE.split(","):
            if t.strip() and t.strip() not in tickers:
                tickers.append(t.strip())
        if universe == "all":
            try:
                uni = get_universe(client)
                # 31.12: фьючерсы/облигации в автопилот не берём (30051 margin
                # disabled у фьючерсов, у облигаций доходность < издержек)
                uni = autopilot_universe(uni)
                tickers = liquidity_order(uni, extra_limit=_REC_ALL_EXTRA,
                                          first=tickers)
            except Exception as exc:  # noqa: BLE001 — справочник не роняет подборку
                log.warning("universe=all: %s — работаем по ватчлисту", exc)
        try:
            regime_trend = _market_regime(days=90).get("trend")
        except Exception:  # noqa: BLE001 — режим не должен ломать подборку
            regime_trend = None
        try:
            all_news = fetch_news(feeds=_parse_feeds())
        except Exception:  # noqa: BLE001
            all_news = []
        # ТОН ОТ GPT (31.12): разметка классификатора — один запрос на весь
        # скан, потоки получают готовый словарь (в _scan_row из БД не ходим)
        gpt_tone_map = _gpt_tone_map()
        rows = []

        def _scan_row(t: str) -> dict:
            try:
                # ВОЛНА 28: вся вселенная — со свечами за 3 года (по кускам);
                # при сбое кусочного сбора — откат на короткое окно days
                if universe == "all":
                    try:
                        raw, source = collect_history(_fetch_candles, t, days=min(_REC_DAYS, 1100))
                    except Exception:  # noqa: BLE001
                        raw, source = _fetch_candles(t, days)
                else:
                    raw, source = _fetch_candles(t, days)
                card = instrument_score(raw, market_trend=regime_trend)
                ens = ensemble(raw)
                _, tone = digest_for_ticker(all_news, t)
                inst = client.get_instrument_by_ticker(t)
                lot = int(inst.get("lot") or 1)
                price = float(raw[-1]["close"])
                # волатильность и свинг-голос: без них подборка ставит наверх
                # «твёрдые» бумаги с техскор-баллами, но мёртвым размахом —
                # на микроколебаниях на них не заработаешь (жалоба владельца
                # 29.12: «3 часа самостоятельной работы — ничего»)
                try:
                    sm = analysis_summary(raw)
                    atr_pct = float((sm.get("atr_14") or {}).get("atr_%") or 0.0)
                except Exception:  # noqa: BLE001
                    atr_pct = 0.0
                try:
                    sw = swing_vote(raw)
                except Exception:  # noqa: BLE001
                    sw = {}
                return {
                    "ticker": t, "source": source,
                    "score": card.get("score"), "verdict": card.get("verdict"),
                    "ensemble_vote": ens.get("vote"), "ensemble_score": ens.get("score"),
                    "news_tone": tone,
                    "gpt_tone": gpt_tone_map.get(t, 0),
                    "instrument_type": inst.get("instrument_type", "share"),
                    "atr_pct": atr_pct, "swing_vote": sw.get("vote"),
                    "price": round(price, 2), "lot": lot,
                    "lot_cost": round(price * lot, 2),
                }
            except Exception as exc:  # noqa: BLE001 — одна бумага не роняет подборку
                return {"ticker": t, "error": str(exc)}

        # ПАРАЛЛЕЛЬНЫЙ СКАН (30.12, владелец: «задействуй 50-60% всего»):
        # узкое место — сеть (свечи по одной бумаге), а не процессор. 8 потоков
        # качают одновременно, полный скан 440 бумаг — втрое-вчетверо быстрее.
        # httpx.Client потокобезопасен (см. tinkoff_client.py), ошибка одной
        # бумаги ловится в _scan_row.
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(_scan_row, tickers))
        for r in rows:
            if "error" in r:
                continue
            # РАНГ ДЛЯ МИКРОКОЛЕБАНИЙ: бумага с размахом (ATR% до 5) и живым
            # свинг-сигналом поднимается наверх — торговать имеет смысл только
            # то, что реально ходит (EV-гейт всё равно требует размах ≥ ~1.9%)
            swing_bonus = 3.0 if r.get("swing_vote") == "BUY" else (
                -3.0 if r.get("swing_vote") == "SELL" else 0.0)
            r["rank"] = round((r.get("score") or 50)
                              + (r.get("ensemble_score") or 0) / 12.0
                              # тон от GPT-разметки важнее ключевых слов:
                              # если он есть — берём его
                              + _TONE_BONUS.get(r.get("gpt_tone")
                                                or r.get("news_tone") or 0, 0)
                              + min(r.get("atr_pct") or 0.0, 5.0) * 2.0
                              + swing_bonus, 1)
        _REC_CACHE[key] = (_time.time(), rows, regime_trend)
    # НЕЛИКВИД ДЛЯ МИКРОКОЛЕБАНИЙ (волна 23): бумага с размахом меньше 0.8%
    # за день не перекроет комиссию туда-обратно — в кандидаты на покупку её
    # не берём (только для скана всей биржи; ватчлист не трогаем).
    def _is_dead(r: dict) -> bool:
        return (universe == "all" and r.get("atr_pct") is not None
                and float(r["atr_pct"]) < 0.8)

    fit = []
    skipped = []
    for r in rows:
        if "error" in r:
            continue
        if _is_dead(r):
            rr = dict(r)
            rr["skip"] = "неликвид для микроколебаний (ATR% < 0.8) — ход меньше комиссии"
            skipped.append(rr)
        elif r["lot_cost"] <= cash:
            fit.append(dict(r))
        else:
            skipped.append(dict(r))
    for r in fit:
        r["lots_fit"] = max(1, int(cash // r["lot_cost"]))
    fit.sort(key=lambda r: -r["rank"])
    skipped.sort(key=lambda r: r["lot_cost"])
    return {"cash": cash, "market_trend": regime_trend, "universe": universe,
            "picks": fit, "skipped": skipped[:8], "skipped_count": len(skipped),
            "scanned": len(rows)}


@app.get("/api/universe")
def universe_endpoint(refresh: bool = False) -> dict:
    """Полный справочник торгуемых инструментов (акции/фонды/валюты/фьючерсы)."""
    try:
        items = get_universe(_client(), force=refresh)
    except TinkoffError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    by_class: dict[str, int] = {}
    for i in items:
        by_class[i["type"]] = by_class.get(i["type"], 0) + 1
    return {"total": len(items), "by_class": by_class, "items": items}


# ============================== автопилот ==============================

AGENT_SYSTEM_PROMPT = (
    "Ты торговый ассистент частного инвестора на Московской бирже. "
    "Тебе дают сводку по бумаге: цена, техсостояние, голоса стратегий, тон новостей, "
    "позиция в портфеле и свободные деньги. Ответь СТРОГО JSON без пояснений:\n"
    '{"action": "BUY"|"SELL"|"HOLD", "confidence": 0-100, '
    '"reason": "кратко по-русски, 1-2 предложения", '
    '"stop_loss_price": число|null, "take_profit_price": число|null}\n'
    "Не выдумывай цифры — стоп/тейк считай от текущей цены и ATR из сводки. "
    "Если бумага в портфеле — решай, держать или продавать."
)


def _advice_for(ticker: str, kind: str, regime_trend: str | None,
                all_news: list, cash: float = 0.0,
                position: dict | None = None,
                mode: str | None = None) -> dict:
    """Совет по одной бумаге: LLM, при недоступности — техника (fallback).

    kind: 'buy' (кандидат на покупку) или 'have' (позиция: держать/продать).
    mode: торговый режим (day/week/month) — меняет горизонт, ширину
    стоп/тейков и линию задания в промпте (волна 25).
    """
    mode = mode or agent.current_mode()
    mp = agent.MODES.get(mode, agent.MODES["day"])
    conf_min = int(mp["conf_min"])
    raw, source = _fetch_candles(ticker, days=90)
    card = instrument_score(raw, market_trend=regime_trend)
    ens = ensemble(raw)
    # свинг-голос (режим микроколебаний 1–3 дня — ставка владельца): zscore/
    # pullback/breakout. В ensemble сознательно не входит, для торговли на
    # колебаниях — основной аргумент (владелец 29.12: «играем на
    # микроколебаниях, есть акции которые падают и взлетают»)
    try:
        sw = swing_vote(raw)
    except Exception:  # noqa: BLE001 — свинг не роняет совет
        sw = {}
    _, tone = digest_for_ticker(all_news, ticker)
    # ТОН ОТ GPT (31.12, владелец: «анализ новостей должен быть одинаковым
    # и в ручнике, и при автотрейдинге»): разметка классификатора умнее
    # ключевых слов — если она есть, именно она задаёт тон в совете
    gtone = _gpt_tone_for_ticker(ticker)
    if gtone:
        tone = gtone
    price = float(raw[-1]["close"])
    base: dict = {
        "ticker": ticker, "kind": kind, "price": round(price, 2),
        "score": card.get("score"), "ensemble_vote": ens.get("vote"),
        "ensemble_score": ens.get("score"), "news_tone": tone,
        "gpt_tone": gtone, "source": source,
        "swing_vote": sw.get("vote"), "swing_agree": sw.get("agree"),
    }
    if position:
        base["position"] = {"lots": position.get("lots"),
                            "pnl": round(float(position.get("unrealized_pnl_rub") or 0), 2)}
    try:
        summary = analysis_summary(raw)
        atr14 = (summary.get("atr_14") or {})
        base["atr_stop_recommended"] = atr14.get("stop_long_1_5x")
        # размах в % — для profit_score (ожидаемый ход вверх, волна 23)
        base["atr_pct"] = atr14.get("atr_%")
    except Exception:  # noqa: BLE001
        atr14 = {}
    # микро-тренд: 5-минутные свечи за последние 6 часов (отыгрыш на колебаниях)
    micro_txt = "—"
    m5_list: list[dict] = []
    try:
        cl = _client()
        inst = cl.get_instrument_by_ticker(ticker)
        base["lot_size"] = int(inst.get("lot") or 1)
        figi = inst.get("figi", "")
        if figi:
            now = datetime.now(timezone.utc)
            m5 = cl.get_candles(figi, now - timedelta(hours=6), now, interval="5min")
            m5_list = [c for c in m5 if c.get("close")]
            px = [c["close"] for c in m5_list]
            if len(px) >= 2:
                chg_all = (px[-1] / px[0] - 1) * 100
                chg_1h = (px[-1] / px[-13] - 1) * 100 if len(px) >= 13 else None
                micro_txt = (f"за {len(px) * 5} мин: {chg_all:+.2f}%"
                             + (f", последний час: {chg_1h:+.2f}%" if chg_1h is not None else ""))
                base["micro_chg"] = round(chg_all, 2)   # число — для свинг-решений
                if chg_1h is not None:
                    base["micro_chg_1h"] = round(chg_1h, 2)
    except Exception:  # noqa: BLE001
        pass
    base["micro_trend"] = micro_txt
    # ЦИФРОВОЙ ПРОФИЛЬ (консилиум Gemini 30.12): волатильность Янга-Чжана,
    # Хёрст (отскоки или тренд), VWAP с полосами — «чтобы работа была
    # более прогнозированна». Модель видит характер бумаги, а не только ATR.
    try:
        from .quant import quant_profile, profile_text
        qp = quant_profile(raw, m5_list)
        base["quant"] = qp
        qp_txt = profile_text(qp)
        if qp_txt:
            base["quant_text"] = qp_txt
    except Exception:  # noqa: BLE001 — профиль не роняет совет
        pass
    # «горячие слова»: новостные триггеры, которые реально двигают цену
    hw = hot_words_for(all_news, ticker)
    if hw:
        base["hot_words"] = [h["word"] for h in hw]
        base["hot_score"] = sum(h["tone"] for h in hw)
        base["hot_details"] = [{"word": h["word"], "tone": h["tone"],
                                "title": h["title"], "source": h["source"]}
                               for h in hw]
    tone_word = ("нейтральный" if tone == 0 else
                 ("позитивный" if tone > 0 else "негативный"))
    # САМООБУЧЕНИЕ (владелец 30.12: «чтобы она работала над собой»): в каждый
    # анализ уходят собственные уроки модели из её блокнота сделок.
    # 31.12, УРОК С ЖИВОГО ЖУРНАЛА: блок УБИРАН выше присваивания lines —
    # после первой записи в lessons.json КАЖДЫЙ совет падал с NameError
    # ('lines' is not defined) и автопилот весь день отвечал «КУПИТЬ 0»
    try:
        ls = lessons_mod.lessons_for(ticker, limit=4)
    except Exception:  # noqa: BLE001 — блокнот не роняет совет
        ls = []
    lines = [
        f"Тикер: {ticker}. Текущая цена: {price} руб.",
        f"Свободных денег на счёте: {round(cash, 2)} руб.",
        f"Техскор: {card.get('score')} (вердикт {card.get('verdict')}); "
        f"рынок в целом: {regime_trend or 'не определён'}.",
        f"Стратегии: {ens.get('vote')} (баланс {ens.get('score')}, "
        f"согласие {ens.get('agree')}).",
        f"Свинг-сигналы 1–3 дня (zscore/pullback/breakout): {sw.get('vote') or '—'} "
        f"(согласие {sw.get('agree', 0)}): BUY = бумага у нижней границы колебания "
        f"или начала пробой, SELL = колебание отработало.",
        f"Новости за 24 ч: тон {tone_word} ({tone}).",
        f"Микро-тренд внутридня (5-мин свечи): {micro_txt}.",
        *([qp_txt] if qp_txt else []),   # цифровой профиль (Янг-Чжан/Хёрст/VWAP)
        f"ATR(14): {atr14.get('atr', '—')}; "
        f"технический стоп для лонга (1.5 ATR): {atr14.get('stop_long_1_5x', '—')}.",
        # РЕЖИМ ТОРГОВЛИ (волна 25): горизонт и ширина целей — от режима
        f"Режим торговли: {mp['title']} — {mp['desc']} Горизонт удержания "
        f"позиции не больше {mp['max_holding_hours']} ч, порог уверенности "
        f"для сделки {mp['conf_min']}. Ориентир стоп/тейк для этого режима: "
        f"{mp['stop_atr']}×ATR / {mp['take_atr']}×ATR.",
    ]
    if hw:
        lines.append(f"Горячие слова в свежих новостях: {hot_words_text(hw)}. "
                     f"Свежий сильный позитив с малым отыгрышем цены — аргумент за BUY; "
                     f"сильный негатив (санкции/допэмиссия/отмена дивидендов) — "
                     f"аргумент против покупки.")
    else:
        lines.append("Горячих новостных триггеров за 24 ч нет.")
    if ls:
        lines.append("Твои уроки из блокнота самосовершенствования (перечитай "
                     "перед решением): " + " | ".join(ls))
    if position:
        lines.append(f"В портфеле: {position.get('lots')} лот(ов), "
                     f"PnL {round(float(position.get('unrealized_pnl_rub') or 0), 2)} руб.")
        pos_age = _position_age_hours(ticker)
        if pos_age is not None:
            age_h = round(pos_age)
            left = mp["max_holding_hours"] - pos_age
            lines.append(
                f"Позиция открыта {age_h} ч назад; лимит удержания режима — "
                f"{mp['max_holding_hours']} ч "
                + (f"(до принудительной продажи осталось {round(left)} ч)."
                   if left > 0 else "(ЛИМИТ УДЕРЖАНИЯ ИСЧЕРПАН — режим продаст её принудительно)."))
        lines.append("Вопрос: держать или продавать сейчас?")
    else:
        lines.append("Вопрос: стоит ли покупать на свободные деньги?")
    # симбиоз-обучение: локальная модель видит прошлые вердикты платного GPT
    # по этой бумаге и учится на них (GPT — «60% правды»)
    try:
        conn = create_connection(str(config.DB_PATH))
        ops = gpt_advisor.recent_opinions(conn, ticker, limit=3)
        conn.close()
        if ops:
            lines.append("Прошлые вердикты платного GPT по этой бумаге (учись на них):")
            for o in ops:
                lines.append(f"  {o['ts'][:10]}: {o['verdict'] or '—'} — "
                             f"{(o['answer'] or '').strip()[:180]}")
    except Exception:  # noqa: BLE001 — обучалка не должна ломать совет
        pass
    # ЗАДАНИЕ ОТ GPT (самообучение, владелец 29.12: «её вопрос рождает
    # возможно новый вопрос»): прошлый ответ GPT содержал «ЧТО ПРОВЕРИТЬ» —
    # модель проверяет это, её анализ и следующий вопрос уже другие
    task = _gpt_task_for(ticker)
    if task:
        lines.append(f"Задание от платного GPT (проверь и учти в решении): {task}")
    # НОВОСТНОЙ КОРИДОР от GPT: связь резких движений истории с новостями —
    # модель понимает, ПОЧЕМУ бумага качается, а не только насколько
    corridor = _gpt_corridor_for(ticker)
    if corridor:
        lines.append(f"Новостной коридор от GPT (какие новости двигали бумагу "
                     f"и почему): {corridor}")
    try:
        answer = chat(AGENT_SYSTEM_PROMPT + lessons_mod.memo_block(),
                      "\n".join(lines), fmt=AGENT_SIGNAL_SCHEMA)
        decision = extract_json(answer)
        base["action"] = str(decision.get("action", "HOLD")).upper()
        base["confidence"] = decision.get("confidence")
        base["reason"] = decision.get("reason", "")
        base["stop_loss_price"] = decision.get("stop_loss_price")
        base["take_profit_price"] = decision.get("take_profit_price")
        base["advice_source"] = "llm"
    except LLMError as exc:
        # Технический fallback: считаем сами, агент не должен молчать
        base["reason"] = f"LLM недоступна ({exc}); решение по технике."
        base["advice_source"] = "tech"
        if kind == "have":
            hw_score = base.get("hot_score", 0)
            # МИКРОКОЛЕБАНИЯ (владелец 29.12): свинг-сигнал «колебание
            # отработало» (SELL) плюс внутридневной рост прекратился —
            # фиксируем прибыль, не ждём разворота
            sell = ((card.get("score") or 50) <= 35
                    or ens.get("vote") == "SELL" or tone <= -2
                    or hw_score <= -3
                    or (sw.get("vote") == "SELL"
                        and (base.get("micro_chg", 0) or 0) <= 0.0))
            # АНТИ-ВОЗНЯ (разбор Gemini 30.12, владелец согласился: «на
            # маленьком счёте комиссии съедают всё»): позиция в МАЛЕНЬКОМ
            # минусе (до −1.5%) без плохих новостей — не продаём, даём дойти
            # до стопа или отбиться. Каждый микро-минус с комиссией в обе
            # стороны — гарантированный убыток.
            pos = base.get("position") or {}
            if sell and float(pos.get("pnl") or 0) < 0 and tone > -2:
                try:
                    pos_val = float(price) * float(pos.get("lots") or 1) \
                        * float(base.get("lot_size") or 1)
                    if pos_val > 0 and abs(float(pos["pnl"])) / pos_val < 0.015:
                        sell = False
                        base["reason"] += (" микро-минус без стопа — держим "
                                           "(комиссии съедят выход).")
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            base["action"] = "SELL" if sell else "HOLD"
            base["confidence"] = 60 if sell else 55
            if sell:
                base["reason"] += (f" техскор {card.get('score')}, стратегии "
                                   f"{ens.get('vote')}, свинг {sw.get('vote') or '—'}, "
                                   f"тон новостей {tone}"
                                   + (f", горячие слова {hw_score:+d}" if hw_score else "") + ".")
        else:
            buy = ((card.get("score") or 50) >= 65 and ens.get("vote") != "SELL"
                   and tone >= 0 and base.get("hot_score", 0) > -2)
            # Свинг-ветка: бумага у нижней границы колебания (zscore/pullback)
            # или честный пробой с объёмом — этого достаточно для покупки на
            # микроколебаниях, даже если общий техскор скромный. Дельту гасим:
            # тон новостей не хуже -1 и внутри дня бумага не падает рекой.
            swing_buy = (sw.get("vote") == "BUY" and tone >= -1
                         and (base.get("micro_chg") is None
                              or base["micro_chg"] > -1.5))
            base["action"] = "BUY" if (buy or swing_buy) else "HOLD"
            base["confidence"] = conf_min if (buy or swing_buy) else 50
            if buy or swing_buy:
                base["reason"] += (f" техскор {card.get('score')}, стратегии "
                                   f"{ens.get('vote')}, свинг {sw.get('vote') or '—'}, "
                                   f"тон новостей {tone}.")
    if base["action"] == "BUY" and atr14.get("stop_long_1_5x"):
        base["stop_loss_price"] = atr14.get("stop_long_1_5x")
    # GPT-МОЗГ (алгоритм владельца 30.12: «смотрим, что ИНТЕРЕСНО купить —
    # затем спрашиваем у GPT, покупаем или нет»): вопрос задаётся только по
    # бумагам, которые модель сочла интересными (BUY) или по позициям с
    # сигналом продажи (SELL). По скучным HOLD-кандидатам GPT не дёргаем —
    # вопрос+ответ занимают 1–3 минуты живого GPT, а прогон должен
    # укладываться в пару минут. Если GPT уверен против техники —
    # его вердикт становится решением.
    # 30.12 РЕВИЗИЯ: блок был вложен в except LLMError — GPT спрашивался
    # только когда локальная модель ЛЕЖАЛА. Теперь арбитраж всегда.
    if (base["action"] in ("BUY", "SELL")
            and gpt_advisor.available()
            and gpt_advisor.status().get("logged_in")):
        consult = _gpt_consult(ticker, "BUY" if kind == "buy" else "HAVE",
                               base, regime_trend)
        if consult and not consult.get("error") and consult.get("verdict"):
            verdict = consult["verdict"]
            gconf = consult.get("confidence") or 0
            if kind == "buy" and verdict == "BUY" and gconf >= conf_min:
                base["action"] = "BUY"
                base["confidence"] = gconf
                base["advice_source"] = "gpt"
                # уровни от GPT валиднее ATR-прикидки — берём их
                try:
                    gs, gt = consult.get("stop"), consult.get("take")
                    if gs and 0 < float(gs) < price:
                        base["stop_loss_price"] = float(gs)
                    if gt and float(gt) > price:
                        base["take_profit_price"] = float(gt)
                except (TypeError, ValueError):
                    pass
                base["reason"] = (str(base.get("reason") or "")
                                  + f" GPT решает: BUY {gconf}% — "
                                  + (consult.get("answer") or "")[:200])
            elif kind == "have" and verdict == "SELL" and gconf >= 70:
                base["action"] = "SELL"
                base["confidence"] = gconf
                base["advice_source"] = "gpt"
                base["reason"] = (str(base.get("reason") or "")
                                  + f" GPT решает: SELL {gconf}% — "
                                  + (consult.get("answer") or "")[:200])
            else:
                base["reason"] += (f" GPT: {verdict} {gconf}% — против "
                                   f"агрессивного действия, держим сторону техники.")
                if kind == "buy":
                    # ЦИКЛ ВЛАДЕЛЬЦА (30.12): GPT сказал «не очень штука для
                    # микроколебаний» — откладываем бумагу на 4 часа, чтобы
                    # не долбить её ни в прогоне, ни вопросом GPT
                    _snooze_set(ticker, SNOOZE_GPT_MIN,
                                f"GPT: {verdict} {gconf}% — не для микроколебаний")
    elif (kind == "buy" and base.get("action") == "HOLD"
          and base.get("swing_vote") == "BUY"
          and gpt_advisor.available()
          and gpt_advisor.status().get("logged_in")):
        # СВОЙ ВОПРОС GPT (владелец 30.12: «чтобы сама задавала вопросы GPT»):
        # модель СОМНЕВАЕТСЯ — свинг говорит «у нижней границы колебания»,
        # а её уверенность не дотянула до порога. Она формулирует вопрос сама
        # (её рассуждение уходит в local_reason), GPT решает. Согласен —
        # покупаем; нет — бумага спит 2 часа, чтобы не гонять сомнение по кругу.
        consult = _gpt_consult(ticker, "BUY", base, regime_trend)
        if consult and not consult.get("error") and consult.get("verdict"):
            verdict = consult["verdict"]
            gconf = consult.get("confidence") or 0
            if verdict == "BUY" and gconf >= conf_min:
                base["action"] = "BUY"
                base["confidence"] = gconf
                base["advice_source"] = "gpt"
                try:
                    gs, gt = consult.get("stop"), consult.get("take")
                    if gs and 0 < float(gs) < price:
                        base["stop_loss_price"] = float(gs)
                    if gt and float(gt) > price:
                        base["take_profit_price"] = float(gt)
                except (TypeError, ValueError):
                    pass
                base["reason"] = (f"Сомневалась, спросила GPT сама: BUY {gconf}% — "
                                  + (consult.get("answer") or "")[:200])
            else:
                base["reason"] += (f" Сомнение вынесла GPT: {verdict} {gconf}% — "
                                   "оставляю HOLD.")
                _snooze_set(ticker, 120,
                            f"сомнение: GPT {verdict} {gconf}% — не убедил")
    # ТЕЙК ДЛЯ МАТЕМАТИКИ СДЕЛКИ (баг «автопилот не покупает», 28.12): без
    # take_profit_price EV-гейт возвращает None и покупка требует уверенности
    # 75 — тех-режим даёт ровно 60, агент молча пропускал ВСЁ. Ставим тейк
    # 2×ATR (против стопа 1.5×ATR — риск/награда 1.33): при обычной
    # волатильности ≥1.9% в день окупаемость сходится, гейт пропускает.
    if base.get("action") == "BUY":
        try:
            atr_val = float(atr14.get("atr") or 0)
        except (TypeError, ValueError):
            atr_val = 0.0
        if atr_val > 0:
            if not base.get("stop_loss_price"):
                base["stop_loss_price"] = round(price - mp["stop_atr"] * atr_val, 4)
            if not base.get("take_profit_price"):
                base["take_profit_price"] = round(price + mp["take_atr"] * atr_val, 4)
    return base


# --- ДВУХУРОВНЕВЫЙ ПРОГОН (30.12, владелец: «может каждые 2 часа делать
# долгий прогон с 0, а в промежутках работать с выборкой?»). Да, так лучше:
# долгий скан всей биржи (~440 бумаг) с нуля — раз в 2 часа, результат
# (короткий список до 40 бумаг) сохраняется в data/agent_shortlist.json;
# быстрые прогоны раз в 5 минут работают ПО ВЫБОРКЕ без пересчёта рынка —
# 1–2 минуты вместо получаса. Выборка всегда свежее 2 часов. ---
_SHORTLIST_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_shortlist.json"
SHORTLIST_TTL_MIN = 120

# Кнопка «⚡ Большой прогон» (владелец 31.12: «дал доступ в кабинете Инвестора
# на акцию, убрал из чёрного списка — нужен большой прогон»): флаг заставляет
# _shortlist_load проигнорировать кэш выборки и пересобрать рынок с нуля.
_FORCE_FULL_SCAN = False


def _shortlist_load(cash: float) -> dict:
    """Выборка кандидатов: свежая — из файла, протухшая — полный скан с 0."""
    global _FORCE_FULL_SCAN
    try:
        if _FORCE_FULL_SCAN:
            raise ValueError("форс: большой прогон по кнопке")
        if _SHORTLIST_PATH.exists():
            j = json.loads(_SHORTLIST_PATH.read_text(encoding="utf-8"))
            age = (_time.time() - float(j.get("ts") or 0)) / 60
            # picks МОЖЕТ быть пустым законно (касса 0 — всё вложено): пустой
            # список не повод пересобирать рынок с нуля каждые 5 минут
            if age < SHORTLIST_TTL_MIN and isinstance(j.get("picks"), list):
                return {"picks": j["picks"], "skipped": j.get("skipped") or [],
                        "scanned": j.get("scanned"),
                        "skipped_count": j.get("skipped_count"),
                        "source": f"выборка (свежесть {int(age)} мин)"}
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        pass  # битая выборка — пересоберём
    rec = _build_recommendation(cash, days=90, universe="all")
    _FORCE_FULL_SCAN = False   # форс сработал один раз
    try:
        _SHORTLIST_PATH.write_text(json.dumps(
            {"ts": _time.time(), "scanned": rec.get("scanned"),
             "picks": (rec.get("picks") or [])[:40],
             "skipped": (rec.get("skipped") or [])[:20],
             "skipped_count": rec.get("skipped_count")},
            ensure_ascii=False, default=str), encoding="utf-8")
    except OSError:
        pass  # кэш не роняет прогон
    return {"picks": rec.get("picks") or [], "skipped": rec.get("skipped") or [],
            "scanned": rec.get("scanned"),
            "skipped_count": rec.get("skipped_count"),
            "source": "ПОЛНЫЙ скан всей биржи (пересборка)"}


def _closed_trades_rows(limit: int = 40) -> list[tuple]:
    """Последние закрытые сделки с реализованным PnL — материал уроков."""
    conn = create_connection(str(config.DB_PATH))
    try:
        return conn.execute(
            "SELECT ts, ticker, action, pnl, COALESCE(reason,'') "
            "FROM agent_trades WHERE pnl IS NOT NULL "
            "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()


def _self_improve_bg(rows: list[tuple]) -> None:
    """Самообучение в фоне: сделки → уроки → меморандум правил (lessons.py)."""
    try:
        res = lessons_mod.self_improve(rows)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": str(exc)[:120]}
    if res.get("ok"):
        agent._log_act("gpt", f"📓 Самообучение: +{res.get('lessons')} уроков"
                              + (", меморандум правил обновлён"
                                 if res.get("memo") else ""))
    else:
        agent._log_act("error",
                       f"📓 Самообучение не удалось: {res.get('error')}")


def _agent_cycle() -> dict:
    """Один прогон автопилота: портфель + подборка + совет по каждой бумаге."""
    entry: dict = {"cash": None, "market_trend": None, "advice": [],
                   "mode": agent.current_mode()}   # режим (волна 25)
    # СТАТУС GPT В ПРОГОНЕ (30.12, владелец: «вопросы не уходят — в журнале
    # пусто»): каждая строка прогона честно показывает, сможет ли прогон
    # спросить GPT, а причины молчания пишет _gpt_log_skip.
    if not config.GPT_ADVISOR_ENABLED:
        entry["gpt"] = "выключен в Настройках (GPT_ADVISOR_ENABLED)"
    elif not gpt_advisor.available():
        entry["gpt"] = "недоступен (Selenium не установлен)"
    elif not gpt_advisor.status().get("logged_in"):
        # v30.30 (владелец: «не видит подключённый GPT, хотя тест ушёл»):
        # после рестарта бэкенда сессия в памяти мертва, хотя вход живёт
        # в профиле Chrome — тихо переподключаем окно (не чаще 1 раза
        # в 10 минут), вместо того чтобы молча пропускать вопросы
        if gpt_advisor.ensure_connected():
            entry["gpt"] = "тихо переподключён по ходу прогона — при сделке спросит"
        else:
            entry["gpt"] = "не подключён — вопросы не уйдут (вкладка 🧠 GPT → Подключить)"
    else:
        entry["gpt"] = "подключён — при сделке спросит"
    try:
        pf = _client().get_portfolio()
        entry["cash"] = round(pf.get("available_cash_rub", 0.0), 2)
        entry["positions"] = [
            {"ticker": p.get("ticker"), "pnl": p.get("unrealized_pnl_rub")}
            for p in pf.get("positions", [])]
    except Exception as exc:  # noqa: BLE001 — без счёта прогон бессмыслен
        entry["error"] = f"портфель: {exc}"
        _trace_run({"ts": datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                    "mode": entry.get("mode"), "error": entry["error"]})
        return entry
    try:
        entry["market_trend"] = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001
        pass
    try:
        all_news = fetch_news(feeds=_parse_feeds())
    except Exception:  # noqa: BLE001
        all_news = []
    regime_trend = entry.get("market_trend")
    cash = entry.get("cash") or 0.0
    owned = {p.get("ticker") for p in pf.get("positions", []) if p.get("ticker")}
    try:
        # ВСЯ БИРЖА, а не ватчлист (владелец 29.12: «неужели мало акций?»).
        # ДВУХУРОВНЕВЫЙ ПРОГОН (владелец 30.12): полный скан раз в 2 часа —
        # дальше быстрые прогоны работают по выборке из data/agent_shortlist.json.
        # Дешёвая касса — не приговор: наверх всплывают дешёвые волатильные
        # бумаги за счёт бонуса размаха в ранге.
        rec = _shortlist_load(cash)
        # ПРОЗРАЧНОСТЬ СКАНА (30.12, владелец: «почему всего 3 бумаги?») —
        # скан идёт по ВСЕЙ бирже, но в совет попадают топ-3 кандидата,
        # которые ещё и по карману (лот ≤ свободная касса). Цифры — в прогон.
        entry["scan"] = {"scanned": int(rec.get("scanned") or 0),
                         "fit": len(rec.get("picks") or []),
                         "skipped": int(rec.get("skipped_count")
                                        or len(rec.get("skipped") or [])),
                         "source": str(rec.get("source") or "")}
        # ПОЧЕМУ АКЦИЙ НЕТ В СОВЕТАХ (владелец 30.12: «только золото и валютные
        # пары»): дело не во времени прогона, а в кассе — акция с лот-стоимостью
        # выше кассы физически не купится. Показываем самые дешёвые из «дорогих»,
        # чтобы было видно, сколько нужно денег до первой акции.
        expensive = [r for r in (rec.get("skipped") or [])
                     if not r.get("skip") and float(r.get("lot_cost") or 0) > cash]
        if expensive:
            ex = ", ".join(f"{r['ticker']} (лот ≈{round(float(r['lot_cost']))} ₽)"
                           for r in expensive[:3])
            entry["cost_note"] = (f"акции не влезают в кассу {round(cash)} ₽ — "
                                  f"ближайшие по цене: {ex}")
        # УЖЕ КУПЛЕННЫЕ в кандидаты на покупку не берём: без этого агент
        # каждый прогон пытался докупить бумагу, которая уже в портфеле
        # (30042 «Not enough assets» — деньги-то на неё уже потрачены).
        # Ещё не спрашиваем: кассовые/валютные бумаги (комиссия ради нуля),
        # бумаги из чёрного списка (брокер их не даёт торговать по API) и
        # ОТЛОЖЕННЫЕ (snooze: GPT отклонил / только что анализировались —
        # ротация по всему рынку, владелец 30.12: «по кругу, по всему рынку»).
        candidates = []
        decisions: list[dict] = []   # судьба каждой бумаги — в трейс-лог
        for p in rec["picks"]:
            tk = p["ticker"]
            why = None
            if tk in owned:
                why = "уже в портфеле"
            elif str(tk).upper() in NO_AUTOBUY_TICKERS:
                why = "в запрете автопокупки (кэш/валюта)"
            elif _auto_blocked(tk):
                why = f"чёрный список: {_auto_blocked(tk)}"
            elif _sold_recently(tk):
                why = f"недавно продана: {_sold_recently(tk)}"
            elif _snoozed(tk):
                why = f"отложена: {_snoozed(tk)}"
            elif float(p.get("lot_cost") or 0) > cash > 0:
                # Выборке до 2 часов — цена уехала вверх, лот уже не по карману
                why = f"лот дороже кассы (≈{round(float(p['lot_cost']))} ₽)"
            decisions.append({"ticker": tk, "decision": why or "кандидат"})
            if why:
                continue
            candidates.append(p)
            if len(candidates) >= 8:
                break
        entry["pool"] = {
            "analyzed": [p["ticker"] for p in candidates],
            "snoozed": [d["ticker"] for d in decisions if d["decision"].startswith("отложена")][:10],
        }
        # ПАРАЛЛЕЛЬНЫЙ АНАЛИЗ КАНДИДАТОВ (30.12, «задействуй 50-60% всего»):
        # каждая бумага — свой поток (свечи+новости+LLM независимы). GPT-вопросы
        # внутри советов сериализуются своим замком (_ask_lock), Ollama ставит
        # параллельные запросы в очередь. Ротация — в главном потоке ниже.
        def _adv(p: dict) -> dict:
            try:
                return _advice_for(p["ticker"], "buy", regime_trend, all_news,
                                   cash=cash, mode=entry["mode"])
            except Exception as exc:  # noqa: BLE001 — одна бумага не роняет пул
                return {"ticker": p["ticker"], "kind": "buy", "error": str(exc)}

        if candidates:
            with ThreadPoolExecutor(max_workers=3) as pool:
                entry["advice"].extend(pool.map(_adv, candidates))
            # Короткая пауза ротации — но НЕ поверх длинной: GPT-отказ
            # уже поставил 4 часа, и 30-минутная ротация его ПЕРЕЗАПИСЫВАЛА
            # (бумага возвращалась каждые полчаса, «по кругу одно и то же»)
            for p in candidates:
                if not _snoozed(p["ticker"]):
                    _snooze_set(p["ticker"], SNOOZE_ROTATION_MIN,
                                "анализирована в прогоне — ротация пула")
        entry["decisions"] = decisions[:40]
    except Exception as exc:  # noqa: BLE001
        entry["error"] = entry.get("error") or f"подборка: {exc}"
    # Позиции портфеля — тоже параллельно (свечи+новости+LLM независимы)
    _positions = [p for p in pf.get("positions", []) if p.get("ticker")]

    def _adv_have(pos: dict) -> dict:
        try:
            return _advice_for(pos["ticker"], "have", regime_trend, all_news,
                               cash=cash, position=pos, mode=entry["mode"])
        except Exception as exc:  # noqa: BLE001
            # ФОЛБЭК HOLD (30.12: AEH7/AFRMPERPA «list index out of range» —
            # совет падал целиком, позиция оставалась без вердикта).
            return {"ticker": pos.get("ticker"), "kind": "have",
                    "action": "HOLD", "confidence": 0,
                    "advice_source": "fallback",
                    "reason": f"анализ не удался ({exc}) — держим"}

    if _positions:
        with ThreadPoolExecutor(max_workers=3) as pool:
            entry["advice"].extend(pool.map(_adv_have, _positions))
    # САМООБУЧЕНИЕ (владелец 30.12: «чтобы она работала над собой»): раз в
    # сутки или после ≥5 новых закрытых сделок модель пишет уроки и обновляет
    # свой меморандум правил — в фоне, прогон не ждёт
    try:
        _closed = _closed_trades_rows()
        if lessons_mod.needs_update(len(_closed)):
            threading.Thread(target=_self_improve_bg, args=(_closed,),
                             daemon=True, name="self-improve").start()
    except Exception:  # noqa: BLE001 — самообучение не роняет прогон
        pass
    # ТРЕЙС «ВСЕГО И ВСЯ»: полная решающая цепочка прогона одним JSON-рядом
    # (скан, судьба каждого кандидата, советы, GPT-вердикты — см. _trace_run)
    _trace_run({
        "ts": datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
        "mode": entry.get("mode"), "cash": entry.get("cash"),
        "market_trend": entry.get("market_trend"),
        "scan": entry.get("scan"), "pool": entry.get("pool"),
        "decisions": entry.get("decisions"),
        "advice": [{"ticker": a.get("ticker"), "action": a.get("action"),
                    "confidence": a.get("confidence"),
                    "source": a.get("advice_source"),
                    "error": a.get("error"),
                    "reason": str(a.get("reason") or "")[:160]}
                   for a in entry.get("advice", [])],
        "error": entry.get("error"),
    })
    return entry


from . import agent  # noqa: E402  — после определения _agent_cycle нет цикла

agent.set_runner(_agent_cycle)


# ВОПРОСЫ GPT (30.12 утро, владелец: «обязательно всегда задавай промпт и
# спрашивай у GPT платного»; 30.12 вечер правило уточнено: «задаёт один и
# тот же вопрос по одной и той же акции — что за хрень»): вопрос задаётся
# по каждой НОВОЙ бумаге; свежий ответ живёт час (анти-дубль ниже).
# Пауза 15 минут после СБОЯ Merlin: упавшее окно браузера не долбим.
GPT_ERR_COOLDOWN_S = 15 * 60.0
_GPT_ERR_TS: dict[str, float] = {}   # "TICKER|ACTION" -> epoch последней ошибки

# АНТИ-ДУБЛЬ ВОПРОСОВ (30.12, владелец: «задаёт один и тот же вопрос по одной
# и той же акции — что за хрень»): если по паре тикер|действие GPT УЖЕ ответил
# в последний час — заново не спрашиваем, берём сохранённый вердикт. Вопрос+
# ответ в живом GPT занимают 1–3 минуты, а за час цены в дневном режиме меняются
# мало. Кэш персистентный (data/gpt_asked.json) — рестарт бэкенда не сбрасывает.
GPT_ASK_COOLDOWN_S = 60 * 60.0
_GPT_ASKED_PATH = Path(__file__).resolve().parent.parent / "data" / "gpt_asked.json"
_GPT_ASKED: dict[str, dict] = {}


def _gpt_asked_load() -> None:
    try:
        if _GPT_ASKED_PATH.exists():
            _GPT_ASKED.update(json.loads(_GPT_ASKED_PATH.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError):
        pass  # битый кэш — просто спросим заново


def _gpt_asked_save(key: str, rec: dict) -> None:
    """Запомнить свежий ответ GPT (переживает рестарт)."""
    _GPT_ASKED[key] = rec
    try:
        _GPT_ASKED_PATH.parent.mkdir(parents=True, exist_ok=True)
        # держим только последние 200 пар, чтобы файл не рос вечно
        keep = sorted(_GPT_ASKED.items(), key=lambda kv: kv[1].get("ts", 0))[-200:]
        _GPT_ASKED_PATH.write_text(
            json.dumps(dict(keep), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # кэш не роняет сделку


_gpt_asked_load()

_GPT_SKIP_LOG_TS: dict[str, float] = {}   # причина -> epoch последней записи


def _gpt_log_skip(reason: str) -> None:
    """Почему вопрос GPT НЕ отправлен — в ленту GPT (вкладка 🧠) и журнал
    действий агента. Жалоба владельца 30.12: «вопросы не уходят, в журнале
    пусто» — молчаливый скип неотличим от поломки. Троттлинг 10 минут на
    причину: повторные прогоны не топят ленту одинаковыми строками."""
    now = _time.time()
    if now - _GPT_SKIP_LOG_TS.get(reason, 0) < 600:
        return
    _GPT_SKIP_LOG_TS[reason] = now
    gpt_advisor.log_note(reason)
    agent._log_act("gpt", f"🧠 GPT: {reason}")

# САМООБУЧЕНИЕ «вопрос рождает вопрос» (владелец 29.12): каждый ответ GPT
# содержит строку «ЧТО ПРОВЕРИТЬ» — задание локальной модели. Задание читаем
# ПРЯМО ИЗ advisor_qa (последние ответы за сутки) — переживает рестарт.


def _gpt_last_ask_dt(ticker: str) -> datetime | None:
    """Когда последний раз реально отвечал GPT по этому тикеру (из advisor_qa)."""
    try:
        conn = create_connection(str(config.DB_PATH))
        row = conn.execute(
            "SELECT MAX(ts) FROM advisor_qa WHERE ticker = ?",
            (str(ticker).upper(),)).fetchone()
        conn.close()
    except Exception:  # noqa: BLE001 — база не блокирует торговлю
        return None
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(str(row[0]))
    except ValueError:
        return None


def _gpt_task_for(ticker: str) -> str | None:
    """Свежее задание «ЧТО ПРОВЕРИТЬ» из последних ответов GPT (за 24 ч)."""
    try:
        conn = create_connection(str(config.DB_PATH))
        rows = conn.execute(
            "SELECT ts, answer FROM advisor_qa WHERE ticker = ? "
            "ORDER BY ts DESC LIMIT 5", (str(ticker).upper(),)).fetchall()
        conn.close()
    except Exception:  # noqa: BLE001 — обучалка не должна ломать совет
        return None
    now = datetime.now(timezone.utc)
    for ts, ans in rows:
        try:
            if now - datetime.fromisoformat(str(ts)) > timedelta(hours=24):
                break   # строки отсортированы свежими сверху — дальше старьё
        except ValueError:
            continue
        m = re.search(r"ЧТО ПРОВЕРИТЬ:\s*(.+)", ans or "", re.IGNORECASE)
        if m and m.group(1).strip():
            return m.group(1).strip()[:200]
    return None


def _gpt_corridor_for(ticker: str) -> str | None:
    """Свежий «НОВОСТНОЙ КОРИДОР» из ответов GPT (за 24 ч) — связь выбросов
    с новостями (запрос владельца 29.12: «новости+математика+оценка GPT —
    почему так могло сыграть, для журнала и анализа»). Локальная модель
    получает его как контекст: новости объясняют резкие движения истории."""
    try:
        conn = create_connection(str(config.DB_PATH))
        rows = conn.execute(
            "SELECT ts, answer FROM advisor_qa WHERE ticker = ? "
            "ORDER BY ts DESC LIMIT 5", (str(ticker).upper(),)).fetchall()
        conn.close()
    except Exception:  # noqa: BLE001
        return None
    now = datetime.now(timezone.utc)
    for ts, ans in rows:
        try:
            if now - datetime.fromisoformat(str(ts)) > timedelta(hours=24):
                break
        except ValueError:
            continue
        m = re.search(r"НОВОСТНОЙ КОРИДОР:\s*(.+?)(?:\n[A-ZА-ЯЁ]{2,}|\Z)",
                      ans or "", re.IGNORECASE | re.DOTALL)
        if m and m.group(1).strip():
            return re.sub(r"\s+", " ", m.group(1)).strip()[:300]
    return None


# 3-ЛЕТНЯЯ ВЫЖИМКА ДЛЯ ВОПРОСА GPT (волна 27, владелец 30.12: «прокинь 3 года
# в вопрос до покупки») — кэш на тикер, история меняется раз в день
_DEPTH_CTX: dict[str, tuple[float, dict]] = {}
_DEPTH_CTX_TTL = 6 * 3600.0


def _depth_ctx(ticker: str) -> dict:
    """Короткая выжимка 3-летней истории бумаги для вопроса GPT до сделки.

    Возвращает {"season": "...текущий месяц за 3 года...", "depth3y": "...коридор,
    доходность, просадка, по годам..."}; при нехватке истории — пустой dict.
    Кэш 6 часов: свечи дневные, считать каждый прогон незачем.
    """
    key = str(ticker).upper()
    hit = _DEPTH_CTX.get(key)
    if hit and _time.time() - hit[0] < _DEPTH_CTX_TTL:
        return hit[1]
    out: dict = {}
    try:
        candles, _src = collect_history(_fetch_candles, key, days=1095)
        if len(candles) >= 60:
            st = depth_analysis(candles)
            if not st.get("error"):
                cur_month = datetime.now().month
                row = st.get("current_month_stat") or {}
                if row.get("years"):
                    out["season"] = (f"месяц {cur_month:02d} за 3 года: средняя "
                                     f"{row.get('avg_%')}%, винрейт "
                                     f"{row.get('win_rate_%')}% "
                                     f"({row.get('years')} лет наблюдений)")
                rng = st.get("range_3y") or {}
                yrs = st.get("years") or []
                yr_line = ", ".join(
                    f"{y.get('year')}: {y.get('return_%')}%"
                    for y in yrs if y.get("return_%") is not None)
                out["depth3y"] = (
                    f"коридор 3 года {rng.get('low')}–{rng.get('high')} ₽ "
                    f"(текущая цена в {rng.get('position_%')}% диапазона), "
                    f"за 3 года {st.get('total_return_%')}%, макс. просадка "
                    f"{st.get('max_dd_%')}%, волатильность {st.get('vol_annual_%')}%"
                    + (f", по годам: {yr_line}" if yr_line else ""))
    except Exception as exc:  # noqa: BLE001 — история не блокирует сделку
        log.info("depth-контекст %s: %s", key, exc)
    _DEPTH_CTX[key] = (_time.time(), out)
    return out


def _gpt_consult(ticker: str, action: str, adv: dict,
                 regime: str | None, background: bool = False) -> dict | None:
    """Симбиоз перед сделкой автопилота: локальная модель задаёт платному GPT
    ПОЛНЫЙ вопрос (цена, динамика, позиция, новости, картина мира) и ждёт
    вердикт. Ответ GPT («60% правды») сохраняется в advisor_qa — локальная
    модель учится на нём.
    30.12 (владелец: «всегда спрашивай GPT»): боевой вопрос задаётся ЗАНОВО
    на каждом прогоне — кулдауна и кэша нет. Пауза только после СБОЯ Merlin
    (ретрай-кулдаун 15 минут в памяти).
    background=True — консультация для САМООБУЧЕНИЯ (сделка уже исполнена):
    не ждёт своей очереди в окне Merlin — GPT занят боевым вопросом, уйдём
    в следующий прогон.
    None — GPT недоступен (нет браузера/логина): торгуем по локальному решению.
    КАЖДАЯ причина молчания пишется в ленту GPT и журнал агента (30.12:
    «в журнале нет ни запроса, ни ответа — и непонятно почему»): молчаливый
    скип выглядит как поломка. Троттлинг — раз в 10 минут на причину.
    """
    if not config.GPT_ADVISOR_ENABLED:
        _gpt_log_skip("GPT_ADVISOR_ENABLED выключен в Настройках — вопросы GPT "
                      "не отправляются. Включи тумблер на вкладке Настройки.")
        return None
    if not gpt_advisor.available():
        _gpt_log_skip("Selenium не установлен — платный GPT недоступен.")
        return None
    if (not gpt_advisor.status().get("logged_in")
            and not gpt_advisor.ensure_connected()):
        _gpt_log_skip("GPT не подключён (окно Merlin закрыто или вход слетел) — "
                      "вопросы не отправляются. Вкладка 🧠 GPT → «Подключить GPT».")
        return None
    pos = adv.get("position") or {}
    tone_n = adv.get("news_tone") or 0
    market_conf = _market_situation_score(tone_n, regime,
                                          news_count=int(adv.get("news_count") or 0))
    key = f"{str(ticker).upper()}|{action}"
    # 30.12 (владелец: «обязательно всегда задавай промпт и спрашивай у GPT
    # платного»): боевой вопрос задаётся ЗАНОВО на каждом прогоне — никакого
    # 3-часового кулдауна и ответов из кэша. Единственная пауза — 15 минут
    # после СБОЯ Merlin (ретрай-кулдаун), чтобы не долбить упавшее окно.
    err_ts = _GPT_ERR_TS.get(key)
    if err_ts and _time.time() - err_ts < GPT_ERR_COOLDOWN_S:
        _gpt_log_skip(f"Merlin отказал по {ticker} {action} — пауза 15 минут "
                      "до ретрая, вопрос сейчас не отправляется.")
        return None   # Merlin только что отказался — ждём ретрая
    # СВЕЖИЙ ОТВЕТ ЕСТЬ — НЕ СПРАШИВАЕМ ЗАНОВО (анти-дубль, см. блок выше):
    # по этой паре GPT отвечал меньше часа назад, вердикт ещё живой
    prev = _GPT_ASKED.get(key)
    if prev and prev.get("verdict") and _time.time() - float(prev.get("ts", 0)) < GPT_ASK_COOLDOWN_S:
        age = int((_time.time() - float(prev["ts"])) / 60)
        _gpt_log_skip(f"по {ticker} {action} GPT уже отвечал {age} мин назад "
                      f"({prev['verdict']} {prev.get('conf')}%) — использую тот "
                      "вердикт, заново не спрашиваю")
        return {"verdict": prev["verdict"], "confidence": prev.get("conf"),
                "stop": prev.get("stop"), "take": prev.get("take"),
                "answer": prev.get("answer"), "market_conf": market_conf,
                "cached": True}
    pos = adv.get("position") or {}
    ctx = {
        "price": adv.get("price"),
        "rsi": adv.get("rsi"),
        "day_change": adv.get("day_change"),
        "month_change": adv.get("month_change"),
        "volume": adv.get("volume"),
        "ma10": adv.get("ma10"),
        "regime": regime or "не определён",
        # РЕЖИМ ТОРГОВЛИ (волна 25): GPT должен знать горизонт сделки
        "mode": agent.mode_params()["title"],
        "mode_desc": agent.mode_params()["desc"],
        "news_tone": ("нейтральный" if tone_n == 0 else
                      ("позитивный" if tone_n > 0 else "негативный")),
        "position": (f"{pos.get('lots')} лот(ов), плавающий PnL {pos.get('pnl')} ₽"
                     if pos else "позиции в портфеле нет"),
        "news_items": [],
        "local_verdict": action,
        "local_conf": adv.get("confidence"),
        # логика локальной модели — в вопрос: GPT отвечает не на сухие цифры,
        # а на рассуждение модели (вопрос модели рождает новый вопрос)
        "local_reason": adv.get("reason"),
    }
    # НОВОСТИ по бумаге — в вопрос (просьба владельца: «интересуйся новостями,
    # как компания справляется», а не сухой вопрос по цифрам; 30.12: новостей
    # в вопросе стало больше — 6 по бумаге и 8 мировых)
    try:
        items = fetch_news(feeds=_parse_feeds())
        lines, _tone = digest_for_ticker(items, ticker, hours=24)
        ctx["news_items"] = [str(x) for x in lines[:6]]
    except Exception:  # noqa: BLE001 — новости не блокируют сделку
        pass
    # КАРТИНА МИРА (просьба владельца 29.12: «GPT должен сам подумать —
    # проанализировать новости в мире»): макро/мировая лента ЦБ-Ъ-ТАСС-РИА
    try:
        econ = econ_digest(hours=24, max_items=40)
        ctx["world_news"] = [
            f"{it.get('theme', '')}: {it.get('title', '')[:160]}"
            for it in (econ.get("items") or [])[:8]]
    except Exception:  # noqa: BLE001 — макро-лента не блокирует сделку
        pass
    # СЕЗОННОСТЬ (3 ГОДА) + 3-ЛЕТНИЙ КОНТЕКСТ — из _depth_ctx с кэшем 6 ч
    # (волна 27: раньше сезонность считалась по 120 свечам ≈ 4 месяца, а
    # подписывалась «3 года»; теперь честные 3 года ДО сделки, не только после)
    try:
        dctx = _depth_ctx(ticker)
        if dctx.get("season"):
            ctx["season"] = dctx["season"]
        if dctx.get("depth3y"):
            ctx["depth3y"] = dctx["depth3y"]
    except Exception:  # noqa: BLE001 — история не блокирует сделку
        pass
    # ПРОГНОЗНЫЙ КОНУС на 3 дня — короткое окно, калибровка по журналу
    try:
        candles, _src = _fetch_candles(ticker, 120)
        if len(candles) >= 30:
            cal = None
            try:
                _conn2 = create_connection(str(config.DB_PATH))
                cal = calibration_for(_conn2, ticker) if _conn2 else None
                _conn2.close()
            except Exception:  # noqa: BLE001
                cal = None
            cal = cal or {"band_mult": 1.0, "drift_scale": 1.0}
            fc = forecast_cone(candles, horizon=3, fit_days=60,
                               band_mult=cal.get("band_mult", 1.0),
                               drift_scale=cal.get("drift_scale", 1.0))
            if fc and fc.get("points"):
                p = fc["points"][-1]
                ctx["forecast"] = (f"центр {p['center']} ₽, коридор "
                                   f"[{p['lower']} … {p['upper']}] ₽ "
                                   f"(инерция {fc.get('trend', '—')}, "
                                   f"за 3 дня {fc.get('change_5d_%', '—')}%/5д)")
    except Exception:  # noqa: BLE001 — история не блокирует сделку
        pass
    # прошлые мнения GPT — в вопрос (GPT помнит, что сам советовал раньше)
    try:
        conn = create_connection(str(config.DB_PATH))
        ctx["gpt_opinions"] = [
            f"{o['ts'][:10]}: {o['verdict'] or '—'} — {(o['answer'] or '').strip()[:150]}"
            for o in gpt_advisor.recent_opinions(conn, ticker, limit=3)]
        conn.close()
    except Exception:  # noqa: BLE001
        ctx["gpt_opinions"] = []
    try:
        question = gpt_advisor.build_question(ticker, action, ctx)
        answer = None
        # 2 попытки: Merlin бывает занят предыдущим ответом («element not
        # interactable») — пауза и повтор почти всегда спасают
        for attempt in range(2):
            try:
                # один вопрос в окно Merlin за раз: фоновая обучалка
                # (background=True) не встаёт в очередь за боевым вопросом
                answer = gpt_advisor.ask(question, timeout=240,
                                         wait_lock=not background)
                break
            except RuntimeError as exc:
                if "занят" in str(exc):
                    raise   # окно занято другим вопросом — ретрай не поможет
                if attempt == 0:
                    log.warning("GPT consult %s: %s — повтор через 20с", ticker, exc)
                    _time.sleep(20)
                else:
                    raise
        verdict, conf = gpt_advisor.parse_verdict(answer or "")
        stop_l, take_l = gpt_advisor.parse_levels(answer or "")
        # ЗАДАНИЕ ДЛЯ ЛОКАЛЬНОЙ МОДЕЛИ (самообучение): строка «ЧТО ПРОВЕРИТЬ»
        # сохраняется вместе с ответом в advisor_qa — _gpt_task_for достанет
        try:
            conn = create_connection(str(config.DB_PATH))
            gpt_advisor.save_qa(conn, ticker, question, answer or "", verdict, conf)
            conn.close()
        except Exception:  # noqa: BLE001 — журнал не критичен
            pass
        _GPT_ERR_TS.pop(key, None)   # успех — короткий ретрай-кулдаун не нужен
        # запомнить ответ на час (анти-дубль вопросов) — переживает рестарт
        try:
            _gpt_asked_save(key, {"ts": _time.time(), "verdict": verdict,
                                  "conf": conf, "stop": stop_l, "take": take_l,
                                  "answer": answer})
        except Exception:  # noqa: BLE001 — кэш не роняет сделку
            pass
        return {"verdict": verdict, "confidence": conf,
                "stop": stop_l, "take": take_l, "answer": answer,
                "market_conf": market_conf}
    except Exception as exc:  # noqa: BLE001 — GPT капризничает, не блокируем
        # ОШИБКА ≠ УСПЕХ (разбор Gemini 29.12): сбою — короткий ретрай-кулдаун
        # 15 минут, а не 3 часа; после ответа бумага «остынет» по БД сама
        _GPT_ERR_TS[key] = _time.time()
        # 31.12 (владелец: «по журналу посмотри, почему совет не удался»):
        # в ленте был только кулдаун-скип, а САМА причина падения — нигде.
        # Реальный текст исключения — прямо в журнал GPT.
        _gpt_log_skip(f"по {ticker} {action} Merlin упал: {exc}")
        return {"error": str(exc)}


def _market_session_now() -> tuple[bool, str]:
    """Открыта ли сейчас торговая сессия MOEX (по часам МСК).

    ЧАСЫ БИРЖИ (жалоба владельца 29.12: «купили РусГидро, продать не смогли,
    когда выросли — к понедельнику уже упали»): заявка, отправленная вне
    сессии, повиснет до открытия и исполнится по непредсказуемой цене —
    микроколебания так не ловят. Основная сессия: будни 09:50–18:50 МСК
    (аукцион открытия + торги), вечерняя: 19:05–23:50. Праздники не
    распознаём — их поймает get_trading_status в исполнителе ордеров.
    """
    msk = datetime.now(timezone.utc) + timedelta(hours=3)
    wd = msk.weekday()
    hm = msk.hour * 100 + msk.minute
    if wd >= 5:
        return False, "выходной — торги откроются в понедельник 09:50 МСК"
    if 950 <= hm < 1850:
        return True, "основная сессия"
    if 1905 <= hm <= 2350:
        return True, "вечерняя сессия"
    return False, ("рынок закрыт — будни 09:50–18:50 и 19:05–23:50 МСК")


def _late_session_block_for_mode(mode: str, wd: int, hm: int) -> str | None:
    """Правила «когда не покупать» для конкретного режима (волна 25).

    day  — урок HYDR целиком: поздняя пятница и вечер сессии закрыты;
    week — пятница закрыта ВЕСЬ день (купленное в пятницу приедет через
           выходные с гэпом, а горизонт позиции и так 5 дней);
    month — время недели не важно: тейку не надо успевать «сегодня»,
           горизонт месяц, гэп понедельника — шум.
    Возвращает текст причины для скипа BUY или None — покупать можно.
    SELL не блокирует: продавать в позднюю сессию как раз НУЖНО.
    """
    mp = agent.MODES.get(mode, agent.MODES["day"])
    if mp.get("no_friday_buy") and wd == 4:
        return ("режим «недельный свинг»: пятница — день фиксации прибыли, "
                "покупок нет (купленное в пятницу едет через выходные)")
    if not mp.get("late_session_block"):
        return None
    if wd == 4 and hm >= 1700:
        return ("поздняя пятница: до выходных тейк не успеет исполниться — "
                "новые покупки не открываем (урок РусГидро: купили в пятницу "
                "вечером, продать рост не успели, к понедельнику −24%)")
    if hm >= 1800:
        return ("меньше часа до закрытия сессии: тейк может не исполниться "
                "сегодня — новые покупки не открываем (урок РусГидро)")
    return None


def _late_session_block() -> str | None:
    """Урок HYDR (жалоба владельца 29.12): «купили в пятницу вечером, не смогли
    продать, когда было +8, к понедельнику докатилось до −24». В конце недели
    и конце сессии новые покупки не имеет смысла открывать — правила зависят
    от торгового режима (волна 25, см. _late_session_block_for_mode).
    """
    msk = datetime.now(timezone.utc) + timedelta(hours=3)
    return _late_session_block_for_mode(
        agent.current_mode(), msk.weekday(), msk.hour * 100 + msk.minute)


def _position_age_hours(ticker: str) -> float | None:
    """Сколько часов назад открыта позиция — по последней BUY-сделке.

    Для режимного лимита удержания (day ≤ 24 ч, week ≤ 5 дней, month ≤ 31).
    31.12 (нашёл в живом журнале): читали таблицу deals, которую пополняет
    ТОЛЬКО журнал гипотетических решений /api/analyze — реальные сделки
    автопилота и ручника живут в agent_trades, поэтому возраст всегда был
    None и принудительная продажа по лимиту режима не срабатывала никогда.
    Наивное время в agent_trades считаем московским.
    """
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            row = conn.execute(
                "SELECT ts FROM agent_trades WHERE ticker=? AND action='BUY' "
                "ORDER BY id DESC LIMIT 1", (str(ticker),)).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        dt = str(row[0]).strip().replace("T", " ")[:19]
        try:
            ts = datetime.strptime(dt, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            ts = datetime.fromisoformat(str(row[0]).strip().replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone(timedelta(hours=3)))
        return max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 3600.0)
    except Exception:  # noqa: BLE001 — возраст позиции не роняет торговлю
        return None


def _safe_lot(ticker: str) -> int:
    """Размер лота бумаги (для бюджета покупки); сбой справочника = 1."""
    try:
        inst = _client().get_instrument_by_ticker(ticker)
        return int(inst.get("lot") or 1)
    except Exception:  # noqa: BLE001 — справочник не блокирует торговлю
        return 1


def _gpt_gate(ticker: str, act: str, adv: dict, entry: dict,
              learning: list) -> str | None:
    """Симбиоз-гейт GPT перед сделкой (волна 22, разбор Gemini).

    Жалоба владельца 29.12: «одни и те же вопросы GPT по кругу каждые
    5 минут» + «программа не должна тормозить сама себя». Правила:
    (1) GPT зовём только когда сделка реально рассматривается (BUY ≥60 /
    SELL-позиции ≥50); (2) только в ЗОНЕ СОМНЕНИЯ — уверенное решение
    локальной модели (≥75) исполняется сразу, а вопрос GPT уходит ФОНОМ
    после исполнения (самообучение не отключается на главных сделках).
    Возвращает None (GPT не против / консульт не нужен) или «GPT против».
    Уверенность в adv может быть пересчитана (голоса 1:1:1).
    """
    conf = int(adv.get("confidence") or 0)
    # порог BUY берётся из активного режима (волна 25): day=60, week=65, month=70
    conf_min = int(agent.mode_params()["conf_min"])
    actionable = ((act == "BUY" and adv.get("kind") == "buy" and conf >= conf_min)
                  or (act == "SELL" and adv.get("kind") == "have"
                      and conf >= 50))
    if not actionable or adv.get("advice_source") == "gpt":
        return None   # решение, принятое самим GPT (Ollama была недоступна),
    uncertain = conf < 75
    if not uncertain:
        # сделка уверенная — GPT спрошаем фоном, после исполнения
        learning.append((ticker, act, dict(adv)))
        return None
    consult = _gpt_consult(ticker, act, adv, entry.get("market_trend"))
    if consult and consult.get("error"):
        adv["gpt_error"] = consult["error"]
        return None
    if not (consult and consult.get("verdict")):
        return None
    adv["gpt_verdict"] = consult["verdict"]
    adv["gpt_confidence"] = consult["confidence"]
    adv["gpt_opinion"] = consult["answer"][:300]
    # уровни СТОП/ТЕЙК от GPT — в совет: EV-гейт считает по ним
    # (валидность: стоп ниже цены, тейк выше — иначе мусор игнорируем)
    try:
        px = float(adv.get("price") or 0)
        gs, gt = consult.get("stop"), consult.get("take")
        if px > 0 and gs and 0 < float(gs) < px:
            adv["stop_loss_price"] = float(gs)
        if px > 0 and gt and float(gt) > px:
            adv["take_profit_price"] = float(gt)
    except (TypeError, ValueError):
        pass
    if consult["verdict"] != act:
        return "GPT против"
    if consult["confidence"] is not None:
        # итог 1:1:1 (владелец 28.12): математика + рынок/новости + GPT
        mk = int(consult.get("market_conf") or 50)
        conf = int(round((conf + mk + consult["confidence"]) / 3))
        adv["confidence"] = conf
        adv["reason"] = (str(adv.get("reason") or "")
                         + f" [голоса: техника+рынок {mk}, "
                           f"GPT {consult['confidence']}%]")
    return None


def _agent_auto_execute(entry: dict) -> list:
    """Автоторговля: исполняет советы последнего прогона.

    ВОЛНА 23 (аддитивный патч, не ломая волну 22): ЧАСЫ БИРЖИ — вне торговой
    сессии сделок нет вовсе (жалоба владельца: «купили РусГидро, продать не
    смогли, когда выросли» — заявка вне сессии висит до открытия); ДВА
    ПРОХОДА — сначала все SELL (выручка сразу пополняет бюджет прогона),
    затем ВСЁ свободное money распределяется между лучшими BUY по индексу
    ожидаемой выручки (profit_score), а не «1 покупка за прогон».

    Предохранители: BUY только confidence>=60, не больше 5 открытых позиций;
    SELL — уверенные (≥50). ЗАЩИТА ОТ КОМИССИОННОГО ЧЕРНА: кассовые/валютные
    бумаги не покупаются, бумага с ошибкой брокера (30052 и т.п.) уходит в
    чёрный список на 7 дней, сделка с ожидаемой доходностью ниже круглых
    издержек (~1.1%) не открывается вовсе.
    СИМБИОЗ: в зоне сомнения (conf < 75) сделку согласовывает платный GPT
    (_gpt_gate); при conf ≥ 75 сделка не тормозится, а вопрос GPT уходит
    фоном на самообучение (ответ оседает в advisor_qa).
    """
    executions: list = []
    learning: list[tuple[str, str, dict]] = []
    open_positions = len([p for p in entry.get("positions", []) if p.get("ticker")])
    # ТОРГОВЫЙ РЕЖИМ (волна 25): пороги уверенности и правила времени — свои
    # у каждого режима (day/week/month), переключается в UI автоторговля
    mode = agent.current_mode()
    mp = agent.mode_params()
    conf_min = int(mp["conf_min"])

    # --- ЧАСЫ БИРЖИ: вне сессии не торгуем ---
    session_open, session_txt = _market_session_now()
    if not session_open:
        for adv in entry.get("advice", []):
            act0 = str(adv.get("action", "")).upper()
            if act0 in ("BUY", "SELL"):
                executions.append({
                    "ticker": str(adv.get("ticker") or ""), "action": act0,
                    "skipped": f"рынок закрыт ({session_txt}) — сделку "
                               f"рассмотрим в ближайшей сессии"})
        return executions

    # бюджет прогона: свободный кэш счёта на старте; продажи его пополняют
    remaining_cash = float(entry.get("cash") or 0.0)

    # --- ПРОХОД 1: SELL — сначала освобождаем деньги ---
    for adv in entry.get("advice", []):
        if len(executions) >= 3:
            break  # не больше 3 сделок за прогон
        act = str(adv.get("action", "")).upper()
        ticker = adv.get("ticker", "")
        if not ticker or act != "SELL" or adv.get("kind") != "have":
            continue
        if (adv.get("confidence") or 0) < 50:
            continue   # неуверенная продажа — тихо держим
        veto = _gpt_gate(ticker, act, adv, entry, learning)
        if veto:
            executions.append({"ticker": ticker, "action": "SELL",
                               "skipped": veto,
                               "gpt_verdict": adv.get("gpt_verdict"),
                               "gpt_opinion": str(adv.get("gpt_opinion") or "")[:200]})
            continue
        block_reason = _auto_blocked(ticker)
        if block_reason:
            executions.append({
                "ticker": ticker, "action": "SELL",
                "skipped": f"в чёрном списке на 7 дней: {block_reason}"})
            continue
        try:
            res = _execute_advice(ticker, "SELL", advice=adv, source="auto")
            executions.append(res)
            # продано успешно — бумаге нужен перерыв (анти-перемотка),
            # а выручка сразу в бюджет покупок этого прогона (волна 23)
            sold_orders = (res.get("orders") or []) if isinstance(res, dict) else []
            # факт продажи = только исполненный market_sell (30.12: неоколненная
            # лимитка/зависшая заявка фактом не считается)
            if any(o.get("type") == "market_sell" for o in sold_orders):
                _mark_sold(ticker)
                # 31.12: выручка = цена ЗА ШТУКУ × лоты × размер лота —
                # без множителя лота (SBER=10) в кассу падала 1/10 суммы
                for o in sold_orders:
                    if o.get("type") == "market_sell" and o.get("price"):
                        remaining_cash += (float(o["price"])
                                           * float(o.get("lots") or 0)
                                           * _safe_lot(ticker)
                                           * (1.0 - FEE_PCT))
        except (TinkoffError, HTTPException) as exc:
            err = str(getattr(exc, "detail", exc))
            _maybe_block_from_error(ticker, err)
            executions.append({"ticker": ticker, "action": "SELL", "error": err})

    # --- ПРОХОД 1б: ЛИМИТ УДЕРЖАНИЯ ПО РЕЖИМУ (волна 25) — позиция, живущая
    # дольше, чем положено режиму, продаётся принудительно, что бы ни говорила
    # модель: day — сделка дня не превращается в «купил и забыл» (урок HYDR:
    # просидели +8 до −24), week — 5 торговых дней, month — месяц.
    hold_limit = float(mp.get("max_holding_hours") or 0)
    if hold_limit > 0 and session_open:
        done_tickers = {str(e.get("ticker") or "") for e in executions}
        for adv in entry.get("advice", []):
            if len(executions) >= 3:
                break
            act1 = str(adv.get("action", "")).upper()
            hold_t = str(adv.get("ticker") or "")
            if (not hold_t or adv.get("kind") != "have"
                    or act1 in ("SELL", "") or hold_t in done_tickers):
                continue
            age = _position_age_hours(hold_t)
            if age is None or age < hold_limit:
                continue
            try:
                res = _execute_advice(hold_t, "SELL", advice=adv, source="auto")
                if isinstance(res, dict):
                    res["forced_exit"] = (f"лимит удержания режима «{mp['title']}»: "
                                          f"позиция открыта {round(age)} ч назад "
                                          f"(лимит {int(hold_limit)} ч)")
                executions.append(res)
                sold_orders = (res.get("orders") or []) if isinstance(res, dict) else []
                if any(o.get("type") == "market_sell" for o in sold_orders):
                    _mark_sold(hold_t)
                    for o in sold_orders:
                        if o.get("type") == "market_sell" and o.get("price"):
                            remaining_cash += (float(o["price"])
                                               * float(o.get("lots") or 0)
                                               * _safe_lot(hold_t)
                                               * (1.0 - FEE_PCT))
            except (TinkoffError, HTTPException) as exc:
                err = str(getattr(exc, "detail", exc))
                _maybe_block_from_error(hold_t, err)
                executions.append({"ticker": hold_t, "action": "SELL",
                                   "error": err,
                                   "forced_exit": f"возраст {round(age)} ч > лимита"})

    # --- ПРОХОД 2: BUY — распределяем ВЕСЬ remaining_cash по profit_score ---
    approved: list[dict] = []
    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)
    late_txt = _late_session_block_for_mode(mode, msk_now.weekday(),
                                            msk_now.hour * 100 + msk_now.minute)
    for adv in entry.get("advice", []):
        if len(executions) >= 6:
            break
        act = str(adv.get("action", "")).upper()
        ticker = adv.get("ticker", "")
        if not ticker or act != "BUY" or adv.get("kind") != "buy":
            continue
        if late_txt:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": f"{late_txt} — сигнал перенесём на следующий рабочий день",
                "confidence": int(adv.get("confidence") or 0)})
            continue
        conf = int(adv.get("confidence") or 0)
        if conf < conf_min:
            # причина скипа — В ЖУРНАЛ: «не покупает» должно быть объяснимо
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": (f"уверенность {conf} < {conf_min} "
                            f"(режим «{mp['title']}») — сигнал слабый"),
                "confidence": conf})
            continue
        if open_positions >= 5:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": "лимит позиций: максимум 5 открытых"})
            continue
        if str(ticker).upper() in NO_AUTOBUY_TICKERS:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": "кассовая/валютная бумага — автоторговля не покупает "
                           "(комиссия туда-обратно съест весь смысл)"})
            continue
        block_reason = _auto_blocked(ticker)
        if block_reason:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": f"в чёрном списке на 7 дней: {block_reason}"})
            continue
        cooldown = _sold_recently(ticker)
        if cooldown:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": cooldown})
            continue
        # БЮДЖЕТ: нечего спрашивать GPT про сделку, на которую нет денег
        px = float(adv.get("price") or 0)
        lot = _safe_lot(ticker) if px > 0 else 1
        lot_cost = px * lot * (1.0 + FEE_PCT)
        if lot_cost <= 0 or remaining_cash < lot_cost:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": (f"not_enough_cash: свободного кэша "
                            f"{round(remaining_cash, 2)} ₽ не хватает даже на "
                            f"1 лот (≈{round(lot_cost, 2)} ₽)"),
                "confidence": conf})
            continue
        veto = _gpt_gate(ticker, act, adv, entry, learning)
        if veto:
            executions.append({"ticker": ticker, "action": "BUY",
                               "skipped": veto,
                               "gpt_verdict": adv.get("gpt_verdict"),
                               "gpt_opinion": str(adv.get("gpt_opinion") or "")[:200]})
            continue
        # МАТЕМАТИКА СДЕЛКИ: ожидаемая доходность должна окупить комиссию
        # туда-обратно (0.6%) + спред/проскальзывание (~0.5%). Урок 28.12:
        # агент покупал «уверенно» с малым потенциалом — минус за счёт комиссий.
        ev = _expected_value_pct(adv.get("price"), conf,
                                 adv.get("stop_loss_price"),
                                 adv.get("take_profit_price"))
        if ev is not None and ev < MIN_EV_PCT + MIN_EV_EDGE_PCT:
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": f"математика не сходится: ожидаемая доходность "
                           f"{round(ev * 100, 2)}% ниже порога "
                           f"~{round((MIN_EV_PCT + MIN_EV_EDGE_PCT) * 100, 1)}% "
                           f"(издержки ~{round(MIN_EV_PCT * 100, 1)}% + запас "
                           f"на чистую прибыль {round(MIN_EV_EDGE_PCT * 100, 1)}пп, "
                           f"стоп/тейк по совету)", "confidence": conf})
            continue
        if ev is None and conf < 75:
            # стоп/тейк не заданы — окупаемость проверить нельзя, требуем
            # заметно больше уверенности, чем обычный порог 60
            executions.append({
                "ticker": ticker, "action": "BUY",
                "skipped": "стоп/тейк не заданы, а уверенность < 75 — "
                           "окупаемость сделки проверить нельзя",
                "confidence": conf})
            continue
        # ИНДЕКС ОЖИДАЕМОЙ ВЫРУЧКИ (волна 23): ожидаемый ход вверх в %
        # (тейк тех-карты; нет тейка — размах ATR%) минус двойная комиссия,
        # взвешенный уверенности. Деньги идут к самым доходным и надёжным.
        try:
            take = float(adv.get("take_profit_price") or 0)
        except (TypeError, ValueError):
            take = 0.0
        if px > 0 and take > px:
            upside = (take / px - 1.0) * 100.0
        else:
            atr = adv.get("atr_pct")
            try:
                upside = float(atr) if atr else 2.0   # консервативно: 2% хода
            except (TypeError, ValueError):
                upside = 2.0
        adv["expected_upside_pct"] = round(upside, 2)
        # Чистая прибыль: ход минус две комиссии минус НДФЛ с прибыли (урок
        # владельца: «учти не только комиссию, но и налог на прибыль»).
        gain_pct = upside - 2 * FEE_PCT * 100
        adv["profit_score"] = round(
            max(gain_pct - ndfl_pct_on_gain(gain_pct), 0.5) * conf / 100.0, 2)
        approved.append(adv)

    executed_tickers: set[str] = set()

    def _buy(adv: dict, lots: int) -> bool:
        """Покупка N лотов; успех пополняет учёт позиций и возвращает True."""
        nonlocal open_positions
        try:
            res = _execute_advice(str(adv["ticker"]), "BUY", advice=adv,
                                  source="auto", lots=lots)
        except (TinkoffError, HTTPException) as exc:
            err = str(getattr(exc, "detail", exc))
            _maybe_block_from_error(str(adv["ticker"]), err)
            executions.append({"ticker": adv["ticker"], "action": "BUY",
                               "error": err})
            return False
        if isinstance(res, dict):
            res.setdefault("lots", lots)
            res.setdefault("profit_score", adv.get("profit_score"))
            res.setdefault("expected_upside_pct", adv.get("expected_upside_pct"))
        executions.append(res)
        if isinstance(res, dict) and not res.get("skipped"):
            executed_tickers.add(str(adv["ticker"]))
            open_positions += 1
            return True
        return False

    if approved:
        total_score = sum(a["profit_score"] for a in approved)
        if total_score <= 0:
            for a in approved:
                a["profit_score"] = 1.0
            total_score = float(len(approved))
        # ПРОХОД 2а: доля кассы пропорционально profit_score (лимит
        # концентрации: одна бумага ≤90%, две ≤55%, три+ ≤40% кэша)
        share_cap = {1: 0.9, 2: 0.55}.get(len(approved), 0.40)
        for adv in sorted(approved, key=lambda a: -a["profit_score"]):
            # отказ брокера в этом же прогоне (30049/30051/90002) — второй ордер
            # не шлём: _maybe_block_from_error уже поставил бумагу в блок,
            # а ПРОХОД 2б шёл бы в тот же отказ (урок 31.12: LEAS дважды)
            if _auto_blocked(str(adv["ticker"])):
                continue
            px = float(adv.get("price") or 0)
            lot = _safe_lot(str(adv["ticker"])) if px > 0 else 1
            lot_cost = px * lot * (1.0 + FEE_PCT)
            if lot_cost <= 0:
                continue
            budget = remaining_cash * min(share_cap,
                                          adv["profit_score"] / total_score)
            lots = int(budget // lot_cost)
            # потолок по риску (как в _execute_advice): стоп валиден — риск
            # лота ограничивает размер, явные лоты минуют авторасчёт
            try:
                stop_f = float(adv.get("stop_loss_price") or 0)
            except (TypeError, ValueError):
                stop_f = 0.0
            if lots >= 1 and 0 < stop_f < px:
                risk_per_lot = (px - stop_f) * lot
                if risk_per_lot > 0:
                    lots = min(lots, int(config.MAX_RISK_PER_TRADE_RUB // risk_per_lot))
            if lots >= 1 and _buy(adv, lots):
                remaining_cash -= lots * lot_cost
        # ПРОХОД 2б: добивка остатка — кэш, не влезший в дорогие лоты,
        # разбирают по очереди убывания profit_score (в т.ч. докупкой уже
        # купленной бумаги), пока не останется меньше самого дешёвого лота
        # (владелец 29.12: «распределяй весь бюджет на максимальную выручку»)
        for adv in sorted(approved, key=lambda a: -a["profit_score"]):
            if _auto_blocked(str(adv["ticker"])):
                continue
            px = float(adv.get("price") or 0)
            lot = _safe_lot(str(adv["ticker"])) if px > 0 else 1
            lot_cost = px * lot * (1.0 + FEE_PCT)
            if lot_cost <= 0 or remaining_cash < lot_cost:
                continue
            lots2 = int(remaining_cash // lot_cost)
            if lots2 >= 1 and _buy(adv, lots2):
                remaining_cash -= lots2 * lot_cost
        # одобренные, но так и не купленные — денег реально не хватило
        for adv in approved:
            if str(adv["ticker"]) not in executed_tickers and not any(
                    e.get("ticker") == adv["ticker"] and e.get("error")
                    for e in executions):
                px = float(adv.get("price") or 0)
                lot = _safe_lot(str(adv["ticker"])) if px > 0 else 1
                lot_cost = px * lot * (1.0 + FEE_PCT)
                executions.append({
                    "ticker": adv["ticker"], "action": "BUY",
                    "skipped": (f"not_enough_cash: свободного кэша "
                                f"{round(remaining_cash, 2)} ₽ не хватает даже на "
                                f"1 лот (≈{round(lot_cost, 2)} ₽)"),
                    "confidence": adv.get("confidence"),
                    "profit_score": adv.get("profit_score")})

    # ФОНОВОЕ САМООБУЧЕНИЕ (не тормозит цикл): daemon-потоки по 2 самым
    # приоритетным бумагам — мнение GPT и «ЧТО ПРОВЕРИТЬ» лягут в advisor_qa
    # и подхватятся следующими прогонами локальной модели
    for l_ticker, l_act, l_adv in learning[:2]:
        threading.Thread(
            target=_gpt_background_consult,
            args=(l_ticker, l_act, l_adv, entry.get("market_trend")),
            daemon=True, name=f"gpt-learn-{l_ticker}").start()
    # РАЗБОР ИСТОРИИ ПО СДЕЛКЕ (урок владельца 29.12: «нужно понимать
    # новостной коридор — почему так могло сыграть»): по первой исполненной
    # сделке фоном отдаём 3-летнюю историю в GPT — вывод падает в advisor_qa
    executed = [e for e in executions
                if not e.get("skipped") and e.get("action") in ("BUY", "SELL")]
    if executed:
        threading.Thread(
            target=_gpt_history_review,
            args=(executed[0]["ticker"],), daemon=True,
            name=f"gpt-history-{executed[0]['ticker']}").start()
    return executions


def _gpt_history_review(ticker: str) -> None:
    """Фоновый разбор «история 3 года → GPT» для журнала автоторговли.
    Тот же вопрос, что и кнопка на «Аналитике»: коридор, выбросы, сезонность
    + новости → структурированное мнение GPT с «новостным коридором»."""
    try:
        candles, _src = _fetch_candles(ticker, 1095)
        stats = depth_analysis(candles)
        if stats.get("error"):
            return
        stats["ticker"] = ticker
        stats["price"] = stats.get("price")
        news_items: list[str] = []
        try:
            items = fetch_news(feeds=_parse_feeds())
            news_items, _tone = digest_for_ticker(items, ticker, hours=24)
        except Exception:  # noqa: BLE001
            pass
        world_news: list[str] = []
        try:
            econ = econ_digest(hours=24, max_items=40)
            world_news = [f"{it.get('theme', '')}: {it.get('title', '')[:160]}"
                          for it in (econ.get("items") or [])[:5]]
        except Exception:  # noqa: BLE001
            pass
        if not (gpt_advisor.available()
                and gpt_advisor.status().get("logged_in")):
            _gpt_log_skip("фон-разбор истории: GPT не подключён — вопрос "
                          "не отправлен (вкладка 🧠 GPT → «Подключить GPT»).")
            return
        question = gpt_advisor.build_history_question(ticker, stats,
                                                      news_items, world_news)
        answer = gpt_advisor.ask(question, timeout=240)
        verdict, conf = gpt_advisor.parse_verdict(answer or "")
        conn = create_connection(str(config.DB_PATH))
        try:
            gpt_advisor.save_qa(conn, ticker, question, answer or "",
                                verdict, conf)
        finally:
            conn.close()
        log.info("фон-разбор истории %s: вердикт %s (%s)", ticker, verdict, conf)
    except Exception as exc:  # noqa: BLE001 — обучалка не роняет поток
        try:
            log.warning("фон-разбор истории %s: %s", ticker, exc)
        except Exception:  # noqa: BLE001
            pass


def _gpt_background_consult(ticker: str, action: str, adv: dict,
                            regime: str | None) -> None:
    """Консультация GPT для САМООБУЧЕНИЯ по уже исполненной сделке (фон).
    Ошибки только в журнал — торговле они не мешают."""
    try:
        _gpt_consult(ticker, action, adv, regime, background=True)
    except Exception as exc:  # noqa: BLE001 — обучалка не роняет поток
        try:
            log.warning("фон-консультация GPT %s: %s", ticker, exc)
        except Exception:  # noqa: BLE001
            pass


agent.set_auto_executor(_agent_auto_execute)


class AgentScheduleIn(BaseModel):
    enabled: bool
    interval_min: int = 60


@app.get("/api/agent/status")
def agent_status() -> dict:
    """Состояние автопилота: включён, интервал, идёт ли прогон, последний запуск."""
    return agent.status()


@app.post("/api/agent/run")
def agent_run() -> dict:
    """Разовый прогон автопилота прямо сейчас (в фоне)."""
    return agent.run_now()


@app.post("/api/agent/full-scan")
def agent_full_scan() -> dict:
    """⚡ Большой прогон по кнопке (владелец 31.12): полный скан всей биржи
    с нуля, минуя кэш выборки. Для случаев «убрал бумагу из чёрного списка /
    дал доступ — не жду до 2 часов, пересобираем рынок сейчас»."""
    global _FORCE_FULL_SCAN
    _FORCE_FULL_SCAN = True
    agent._log_act("wake", "⚡ БОЛЬШОЙ ПРОГОН по кнопке — полный скан всей биржи")
    res = agent.run_now()
    return {"ok": True, "force": True, "run": res}


@app.post("/api/agent/schedule")
def agent_schedule(body: AgentScheduleIn) -> dict:
    """Включить/выключить таймер автопилота и задать интервал (мин, минимум 5)."""
    return agent.schedule(body.enabled, body.interval_min)


@app.get("/api/agent/history")
def agent_history(limit: int = 20) -> dict:
    """Журнал прогонов автопилота (советы по бумагам, последние — первыми)."""
    return {"items": agent.history(limit=limit)}


@app.get("/api/agent/activity")
def agent_activity(limit: int = 50) -> dict:
    """Лента «что агент делает прямо сейчас»: прогоны, ожидание, сделки."""
    return {"items": agent.activity(limit=limit)}


@app.post("/api/agent/history-clear")
def agent_history_clear() -> dict:
    """Очистить журнал действий агента (сделки в базе остаются)."""
    return agent.clear_history()


# ---------------- ЧЁРНЫЙ СПИСОК (волна 29, 30.12) ----------------
# Логика (владелец 30.12): ПОПАДАЮТ бумаги ТОЛЬКО автоматически — отказ
# брокера («Only for qualified investors» 90002, 30052 forbidden, закрытый
# рынок) через _maybe_block_from_error. УБИРАЕТ владелец ВРУЧНУЮ (например,
# получил статус квал-инвестора — и EVRZ можно снять с ручника).

@app.get("/api/agent/blacklist")
def agent_blacklist() -> dict:
    """Чёрный список автопилота: кто блокирован, за что и до когда."""
    now = _time.time()
    items = [{"ticker": t, "reason": r, "until_ts": u,
              "expires_in_days": round(max(u - now, 0) / 86400, 1)}
             for t, (u, r) in sorted(_AUTO_BLOCK.items()) if u > now]
    return {"items": items}


class BlacklistRemoveIn(BaseModel):
    ticker: str


@app.post("/api/agent/blacklist/remove")
def agent_blacklist_remove(body: BlacklistRemoveIn) -> dict:
    """Ручное удаление бумаги из чёрного списка (единственный способ убрать)."""
    t = str(body.ticker or "").upper().strip()
    _AUTO_BLOCK.pop(t, None)
    _auto_block_save()
    return {"ok": True, "ticker": t}


class AgentAutoIn(BaseModel):
    enabled: bool


@app.post("/api/agent/auto")
def agent_auto(body: AgentAutoIn) -> dict:
    """Кнопка «Автоторговля»: агент сам исполняет свои советы.

    Предохранители: покупка только action=BUY с уверенным советом, максимум
    1 новая покупка за прогон, не больше 5 позиций агента, лимитный ордер +
    обязательный стоп. На прод-контуре требует разрешение реальных ордеров
    (галочка «Разрешить реальные ордера» в Настройках = ALLOW_REAL_ORDERS).
    """
    agent.set_auto(bool(body.enabled))
    return agent.status()


class AgentModeIn(BaseModel):
    mode: str   # day | week | month


@app.post("/api/agent/mode")
def agent_mode(body: AgentModeIn) -> dict:
    """Переключить торговый режим автопилота (волна 25).

    day — микроколебания дня (как раньше), week — недельный свинг,
    month — месячный строй. Меняет частоту прогонов, порог уверенности,
    лимит удержания позиции и ширину стоп/тейков. Переживает рестарт.
    """
    try:
        return agent.set_mode(str(body.mode).lower().strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class AgentExecuteIn(BaseModel):
    ticker: str
    action: str   # BUY | SELL
    lots: int | None = None   # ручник: сколько лотов купить/продать (по умолчанию — авторасчёт)


@app.post("/api/agent/execute")
def agent_execute(body: AgentExecuteIn) -> dict:
    """Кнопка «Исполнить» на карточке совета (полуавтомат) + ручник из кабины.

    BUY: лимитный ордер + стоп из совета (если задан). Без lots — размер
    позиции считает агент (деньги/риск). С lots — покупаем ровно столько
    лотов, сколько ввёл пользователь (потолок — свободные деньги).
    SELL: без lots — рыночная продажа всей позиции; с lots — продажа
    указанного числа лотов (не больше, чем есть на счёте).
    """
    ticker = body.ticker.upper().strip()
    action = body.action.upper().strip()
    if action not in ("BUY", "SELL"):
        raise HTTPException(400, "action должен быть BUY или SELL")
    if body.lots is not None and (body.lots < 1 or body.lots > 100000):
        raise HTTPException(400, "lots должен быть от 1 до 100000")
    return _execute_advice(ticker, action, source="manual", lots=body.lots)


FEE_PCT = 0.003   # оценочная комиссия Т-Инвестиций 0.3% (уточняется в тарифе)

_REJECT_STATUSES = {"REJECTED", "CANCELLED",
                    "EXECUTION_REPORT_STATUS_REJECTED",
                    "EXECUTION_REPORT_STATUS_CANCELLED"}


def _wait_order_confirmed(client: "TinkoffClient", figi: str, order_id: str,
                          wait_s: float = 8.0) -> dict:
    """Ждёт факта по заявке. Возвращает {status, lots_executed, executed_price}:
    status 'REJECTED' — заявка отклонена/отменена (в журнал сделок писать
    НЕЛЬЗЯ: урок 28.12 — 12 незаполненных покупок записались с комиссией
    и нарисовали фиктивный «минус 281 ₽»); иначе — последний статус брокера
    и сколько лотов он реально исполнил на момент опроса (может быть 0:
    лимитка висит — вызывающий обязан отменить её и НЕ писать сделку,
    урок 30.12 «покупок 10, а продаж 7, на счёте ноль»)."""
    empty = {"status": "UNKNOWN", "lots_executed": 0, "executed_price": 0.0}
    if not order_id:
        return empty
    deadline = _time.time() + wait_s
    last, lots, px = "", 0, 0.0
    while True:
        try:
            st = client.get_order_state(order_id)
            last = str(st.get("status") or "")
            lots = int(st.get("lots_executed") or 0)
            px = float(st.get("executed_price") or 0.0)
        except Exception as exc:  # noqa: BLE001 — статус не получили, не блокируем
            log.warning("order state %s: %s", order_id, exc)
            return {"status": last or "UNKNOWN", "lots_executed": lots,
                    "executed_price": px}
        if last and (last in _REJECT_STATUSES
                     or last.endswith("_REJECTED") or last.endswith("_CANCELLED")):
            return {"status": "REJECTED", "lots_executed": lots,
                    "executed_price": px}
        if lots:
            return {"status": last or "FILL", "lots_executed": lots,
                    "executed_price": px}
        if _time.time() >= deadline:
            return {"status": last or "UNKNOWN", "lots_executed": 0,
                    "executed_price": 0.0}
        _time.sleep(1.0)


def _cancel_and_recheck(client: "TinkoffClient", order_id: str) -> tuple[int, float]:
    """Отменяет зависшую заявку и перепроверяет факт (вдруг исполнилась в
    момент отмены). Возвращает (lots_executed, executed_price) после отмены."""
    if not order_id:
        return 0, 0.0
    try:
        client.cancel_order(order_id)
    except Exception as exc:  # noqa: BLE001 — «уже исполнилась/уже отменена» тоже сюда
        log.info("cancel order %s: %s", order_id, exc)
    try:
        st = client.get_order_state(order_id)
        return (int(st.get("lots_executed") or 0),
                float(st.get("executed_price") or 0.0))
    except Exception:  # noqa: BLE001
        return 0, 0.0


def _last_price_fallback(client: TinkoffClient, ticker: str, figi: str) -> float | None:
    """Цена: GetLastPrices, при пустом ответе — закрытие последней свечи."""
    try:
        p = client.get_last_price(figi)
        if p and p > 0:
            return float(p)
    except TinkoffError:
        pass
    try:
        raw, _ = _fetch_candles(ticker, days=5)
        if raw and raw[-1].get("close"):
            return float(raw[-1]["close"])
    except Exception:  # noqa: BLE001
        pass
    return None


def _log_trade(ticker: str, action: str, lots: int, lot_size: int, price: float,
               pnl: float | None, source: str, order_id: str | None,
               reason: str = "") -> None:
    """Фактическая сделка агента — в БД (agent_trades). Ошибка журнала не роняет."""
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            add_agent_trade(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                            ticker, action, lots, lot_size, price,
                            round(price * lots * lot_size * FEE_PCT, 2),
                            None if pnl is None else round(pnl, 2),
                            source, order_id, reason)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("agent_trades journal: %s", exc)
    # MAX (волна v30.21): уведомление о каждой ФАКТИЧЕСКОЙ сделке — из
    # отдельного потока; сбой мессенджера сделку не тормозит и не роняет
    if config.MAX_NOTIFY_ENABLED and config.MAX_BOT_TOKEN and (
            config.MAX_CHAT_ID or config.MAX_USER_ID):
        max_notify.send_trade_async(max_notify.format_trade(
            ticker, action, lots, lot_size, price, pnl, source, reason))
    # волна v30.23: тот же текст — себе в личку от СВОЕГО имени (PyMax)
    if config.MAX_SELF_ENABLED:
        max_user.send_trade_async(max_notify.format_trade(
            ticker, action, lots, lot_size, price, pnl, source, reason))


@app.get("/api/agent/trades")
def agent_trades(limit: int = 100, from_: str | None = None, to: str | None = None) -> dict:
    """Полный расчёт сделок агента: что купили/продали, комиссия, PnL.

    realized_pnl — сумма PnL закрытых продаж (против средней цены покупки);
    unrealized_pnl — текущий PnL открытых позиций счёта; commissions — 0.3%
    от оборота (оценка по тарифу); net_pnl — честный итог автоторговли
    (реализованный минус комиссии); total_result — весь счёт против затрат
    (net_pnl + плавающий PnL позиций).

    Аргументы from_/to — даты «YYYY-MM-DD» (включительно): если заданы, в
    summary добавляется периодная разбивка period_* — реализованный PnL,
    комиссия и число сделок за выбранный календариком диапазон.
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        items = agent_trades_list(conn, limit=limit)
        summary = agent_trades_summary(conn)
        # За день (29.12, владелец): реализованный PnL и комиссия отдельно,
        # из журнала agent_trades.
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl),0), COALESCE(SUM(commission),0) "
            "FROM agent_trades WHERE date(ts) >= date('now', '-0 day')").fetchone()
        summary["day_pnl"] = round(float(row[0] or 0), 2)
        summary["day_commission"] = round(float(row[1] or 0), 2)
        # Произвольный период (владелец: «выбираю подряд дни и смотрю
        # выручку/комиссию») — календарик на фронте задаёт from/to.
        if from_ or to:
            params: list = []
            conds = []
            if from_:
                conds.append("date(ts) >= ?")
                params.append(from_)
            if to:
                conds.append("date(ts) <= ?")
                params.append(to)
            prow = conn.execute(
                "SELECT COALESCE(SUM(pnl),0), COALESCE(SUM(commission),0), COUNT(*) "
                f"FROM agent_trades WHERE {' AND '.join(conds)}", params).fetchone()
            summary["period_pnl"] = round(float(prow[0] or 0), 2)
            summary["period_commission"] = round(float(prow[1] or 0), 2)
            summary["period_trades"] = int(prow[2] or 0)
            summary["period_from"] = from_
            summary["period_to"] = to
    finally:
        conn.close()
    # Честный итог: реализованный PnL МИНУС комиссии. Урок 28.12: владелец
    # видел «плюс» по сделкам, но счёт таял — комиссии не вычитались.
    summary["net_pnl"] = round(float(summary.get("realized_pnl") or 0.0)
                               - float(summary.get("commissions") or 0.0), 2)
    pf: dict | None = None   # если брокер недоступен — сверка ниже это переживёт
    try:
        pf = _portfolio_with_retry()
        # Счётчики позиций по модели (владелец 30.12: «купил тикер — счётчик:
        # сколько планируем, сколько комиссии, сколько дней ждать»): для каждой
        # открытой позиции — дни в позиции, сколько ждать по режиму
        # автопилота, комиссии по тикеру из журнала, плавающий PnL.
        from .agent import MODES, current_mode
        mode = current_mode()
        mp = MODES.get(mode, MODES["day"])
        hold_days = round(mp["max_holding_hours"] / 24)
        plans = []
        from datetime import datetime
        for p in pf.get("positions", []):
            tk = p.get("ticker", "")
            brow = conn2 = None
            try:
                conn2 = create_connection(str(config.DB_PATH))
                brow = conn2.execute(
                    "SELECT MAX(ts), COALESCE(SUM(commission),0) FROM agent_trades "
                    "WHERE ticker=? AND action='BUY'", (tk,)).fetchone()
            finally:
                if conn2:
                    conn2.close()
            last_buy = brow[0] if brow and brow[0] else None
            comm = float(brow[1] or 0) if brow else 0.0
            days_in = 0
            if last_buy:
                try:
                    d = datetime.fromisoformat(last_buy.replace("T", " ")[:19])
                    days_in = max(0, round((datetime.now() - d).total_seconds() / 86400, 1))
                except Exception:  # noqa: BLE001
                    days_in = 0
            plans.append({
                "ticker": tk,
                "days_in": days_in,
                "hold_days": hold_days,
                "days_left": round(max(0, hold_days - days_in), 1),
                "mode": mode,
                "mode_title": mp["title"],
                "commission_by_ticker": round(comm, 2),
                "unrealized": p.get("unrealized_pnl_rub"),
                "qty": p.get("quantity"),
            })
        summary["position_plans"] = plans
        summary["mode"] = mode
        summary["mode_title"] = mp["title"]
        summary["unrealized_pnl"] = round(
            sum(float(p.get("unrealized_pnl_rub") or 0.0)
                for p in pf.get("positions", [])), 2)
        summary["open_positions"] = len(pf.get("positions", []))
        summary["portfolio_value"] = pf.get("total_rub")
        summary["available_cash"] = pf.get("available_cash_rub")
        # Полный итог по счёту: всё, что есть, против нуля стартовых денег
        # автоторговли; плюс/минус счёта в целом.
        summary["total_result"] = round(
            float(summary["unrealized_pnl"] or 0.0) + float(summary["net_pnl"]), 2)
    except Exception:  # noqa: BLE001
        summary["unrealized_pnl"] = None
        summary["open_positions"] = None
        summary["portfolio_value"] = None
        summary["available_cash"] = None
        summary["total_result"] = None
    # СВЕРКА ЖУРНАЛА СО СЧЁТОМ (урок 30.12 «покупок 10, а продаж 7 — где
    # ещё 3?»): по журналу считаем открытые лоты (BUY плюс, SELL минус) и
    # сравниваем с фактом брокера. Журнал держит больше, чем счёт, — значит
    # в журнале следы сделок другого счёта (токен менялся) или фантомов
    # старых заявок; показываем расхождение владельцу честно, а не молча.
    mismatch: list[dict] = []
    try:
        conn3 = create_connection(str(config.DB_PATH))
        try:
            rows = conn3.execute(
                "SELECT ticker, SUM(CASE WHEN action='BUY' THEN lots "
                "ELSE -lots END) AS net FROM agent_trades GROUP BY ticker "
                "HAVING net > 0").fetchall()
        finally:
            conn3.close()
        jpos = {str(r[0]): int(r[1] or 0) for r in rows}
        bpos = {str(p.get("ticker") or ""): int(float(p.get("lots") or 0))
                for p in (pf.get("positions", [])
                          if isinstance(pf, dict) else [])}
        for tk, net in jpos.items():
            bl = bpos.get(tk, 0)
            if bl < net:
                mismatch.append({"ticker": tk, "journal_lots": net,
                                 "broker_lots": bl})
    except Exception:  # noqa: BLE001 — сверка не роняет отчёт
        pass
    summary["journal_mismatch"] = mismatch
    return {"items": items, "summary": summary}


@app.post("/api/agent/trades/close-phantoms")
def agent_trades_close_phantoms() -> dict:
    """Зачистить фантомы сверки «журнал расходится со счётом брокера».

    По каждому расхождению журнал держит лоты, которых на счёте НЕТ: следы
    сделок старого счёта (токен менялся) или заявок, биржа не исполнивших.
    Кнопка добавляет компенсирующую запись SELL с пометкой source="phantom"
    (pnl не пишется — в точность и налоги фантомы не попадают), после чего
    неттинг журнала сходится с брокером. История сделок не удаляется.
    """
    # пересчитать расхождение так же, как это делает /api/agent/trades
    from .agent import _log_act  # журнал действий — в гит, разбираем вместе
    mismatch: list[dict] = []
    conn = create_connection(str(config.DB_PATH))
    try:
        rows = conn.execute(
            "SELECT ticker, SUM(CASE WHEN action='BUY' THEN lots "
            "ELSE -lots END) AS net FROM agent_trades GROUP BY ticker "
            "HAVING net > 0").fetchall()
        jpos = {str(r[0]): int(r[1] or 0) for r in rows}
        pf = None
        try:
            pf = _portfolio_with_retry()
        except Exception as exc:  # noqa: BLE001 — сверка переживает недоступность
            _log_act("error", f"🧹 фантомы: брокер недоступен ({exc}) — повтори позже")
            return {"ok": False, "closed": 0,
                    "message": "брокер недоступен — зачистку повтори позже"}
        bpos = {str(p.get("ticker") or ""): int(float(p.get("lots") or 0))
                for p in (pf.get("positions", []) if isinstance(pf, dict) else [])}
        for tk, net in jpos.items():
            bl = bpos.get(tk, 0)
            if bl < net:
                mismatch.append({"ticker": tk, "excess": net - bl})
    finally:
        conn.close()
    if not mismatch:
        # Журнал не расходится в ПЛЮС, но расходиться может и в МИНУС:
        # фантомных SELL больше, чем факта (жали кнопку дважды или журнал
        # из старого счёта). Это не чинится компенсирующим SELL — честно
        # объясняем в журнал.
        conn2 = create_connection(str(config.DB_PATH))
        try:
            rows2 = conn2.execute(
                "SELECT ticker, SUM(CASE WHEN action='BUY' THEN lots "
                "ELSE -lots END) AS net FROM agent_trades GROUP BY ticker "
                "HAVING net < 0").fetchall()
            neg = ", ".join(f"{r[0]} (−{abs(int(r[1] or 0))})" for r in rows2[:6])
        finally:
            conn2.close()
        msg = "расхождений в плюс нет — зачищать нечего"
        if neg:
            msg += (f"; но есть избыток SELL (журнал меньше счёта): {neg} — "
                    "это следы другого счёта, компенсировать нечем")
        _log_act("skip", f"🧹 фантомы: {msg}")
        return {"ok": True, "closed": 0, "message": msg}
    conn = create_connection(str(config.DB_PATH))
    closed = 0
    closed_tks: list[str] = []
    try:
        now = datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S")
        for m in mismatch:
            add_agent_trade(conn, now, str(m["ticker"]), "SELL",
                            int(m["excess"]), 1, 0.0, 0.0, None, "phantom",
                            None, "фантом закрыт вручную: следы старого счёта/"
                            "неисполненной заявки — сверка журнала с брокером")
            closed += int(m["excess"])
            closed_tks.append(f"{m['ticker']} −{m['excess']}")
    finally:
        conn.close()
    _log_act("exec", f"🧹 фантомы закрыты ({closed} лот): "
                     f"{', '.join(closed_tks)} — сверка журнала с брокером сойдётся")
    return {"ok": True, "closed": closed,
            "message": f"закрыто фантомных лотов: {closed} — сверка сходится"}


def _journal_review_journals(src: str) -> dict:
    """Разбор ПРОГОНОВ или ДЕЙСТВИЙ моделью Ollama (кнопка во вкладке
    Автотрейдер). Модель читает человеческий журнал и отвечает текстом:
    что агент делал, почему не покупал, что поправить. Без Ollama —
    техническая сводка (source=tech)."""
    if src == "runs":
        entries = agent.history(limit=30)
        lines = ["Журнал ПРОГОНОВ автопилота (свежие сверху), последний месяц."]
        for e in entries:
            advs = e.get("advice") or []
            acts: dict[str, int] = {}
            for a in advs:
                k = str(a.get("action") or ("error" if a.get("error") else "?"))
                acts[k] = acts.get(k, 0) + 1
            ex_txt = "; ".join(
                f"{x.get('ticker')} {x.get('action')}: "
                f"{'скип ' + str(x.get('skipped')) if x.get('skipped') else ''}"
                f"{'ошибка ' + str(x.get('error')) if x.get('error') else ''}"
                f"{str(len(x.get('orders') or [])) + ' ордер(ов)' if x.get('orders') else ''}"
                for x in (e.get("executions") or [])[:5])
            scan = e.get("scan") or {}
            lines.append(
                f"{e.get('ts')} ver={e.get('ver')} касса={e.get('cash')} "
                f"режим={e.get('mode')} "
                f"скан={'биржа ' + str(scan.get('scanned')) + ' бумаг, по кассе ' + str(scan.get('fit')) if scan else 'нет'} "
                f"советы={acts or '{}'} "
                f"исполнение={ex_txt or '—'}"
                + (f" ОШИБКА: {e.get('error')}" if e.get("error") else ""))
        title = "журнал прогонов автопилота"
        prompt = ("Ты наставник частного инвестора на Московской бирже. Тебе дают "
                  "журнал ПРОГОНОВ торгового агента: что он сканировал, какие давал "
                  "советы и почему ничего не купил/не продал. Разбери: 1) почему "
                  "сделок нет или так мало — какие предохранители срабатывают чаще "
                  "всего; 2) какие тикеры повторяются и стоят ли они того; "
                  "3) что конкретно поправить в правилах (касса, порог уверенности, "
                  "режим, EV-гейт). Ответь кратко по-русски: 3-5 пунктов с цифрами "
                  "из журнала.")
    else:
        acts_list = agent.activity(limit=120)
        lines = ["Журнал ДЕЙСТВИЙ автопилота (свежие сверху)."]
        for a in acts_list:
            lines.append(f"{a.get('ts')} [{a.get('kind')}] {a.get('text')}")
        title = "журнал действий автопилота"
        prompt = ("Ты наставник частного инвестора на Московской бирже. Тебе дают "
                  "ленту ДЕЙСТВИЙ торгового агента (что он делал по шагам: сканы, "
                  "идеи, отказы, паузы, вопросы GPT). Разбери: 1) где агент топтался "
                  "на месте и тратил время; 2) какие идеи были отвергнуты и справедливо "
                  "ли; 3) что поправить в его поведении, чтобы торговать продуктивнее. "
                  "Ответь кратко по-русски: 3-5 пунктов с конкретикой.")
    user_text = "\n".join(lines[:140])
    try:
        answer = chat(prompt, user_text, fmt=None)
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   f"llm:{src}", answer, None)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — сохранение не роняет разбор
            log.warning("journal_reviews save (%s): %s", src, exc)
        return {"text": answer, "source": f"llm:{src}"}
    except LLMError as exc:
        n = max(0, len(user_text.splitlines()) - 1)
        text = (f"Разбор «{title}»: записей {n}. Ollama недоступна ({exc}) — "
                "это техническая сводка без выводов; установите Ollama, "
                "чтобы получать разбор от модели.")
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   f"tech:{src}", text, None)
            finally:
                conn.close()
        except Exception as exc2:  # noqa: BLE001
            log.warning("journal_reviews save (tech:%s): %s", src, exc2)
        return {"text": text, "source": f"tech:{src}"}


@app.post("/api/agent/journal-review")
def agent_journal_review(body: dict | None = None) -> dict:
    """Разбор журнала моделью: что хорошо, что плохо, что поправить.

    body={"source": ...} выбирает журнал (30.12, владелец: «сделай кнопку
    попросить модель или GPT разобрать журнал действий и журнал прогонов»):
    - "trades" (по умолчанию) — журнал СДЕЛОК из БД: как торгует агент;
    - "runs" — журнал ПРОГОНОВ (agent_log.json): почему не купил, что мешает;
    - "activity" — лента ДЕЙСТВИЙ (agent_activity.jsonl): что агент делал
      и чего в этом не хватает.
    Без Ollama — честная техническая сводка (source=tech).
    """
    src = str((body or {}).get("source") or "trades")
    if src not in ("trades", "runs", "activity"):
        src = "trades"
    if src in ("runs", "activity"):
        return _journal_review_journals(src)
    conn = create_connection(str(config.DB_PATH))
    try:
        items = agent_trades_list(conn, limit=50)
        summary = agent_trades_summary(conn)
    finally:
        conn.close()
    try:
        regime_trend = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001
        regime_trend = None

    lines = [
        f"Сводка журнала: сделок {summary['trades']} "
        f"(куплено {summary['buys']}, продано {summary['sells']}), "
        f"комиссии ≈{summary['commissions']} руб, "
        f"реализованный PnL {summary['realized_pnl']} руб. "
        f"Рынок в целом: {regime_trend or 'не определён'}.",
        "Сделки (свежие сверху):",
    ]
    for t in items[:50]:
        pnl_txt = "позиция открыта" if t["pnl"] is None else f"PnL {t['pnl']} руб"
        lines.append(f"{t['ts']} {t['ticker']} {t['action']} {t['lots']} лот "
                     f"по {t['price']} руб, комиссия {t['commission']} руб, {pnl_txt} "
                     f"({t['source']}); причина: {t.get('reason', '')[:120]}")
    if summary["trades"] == 0:
        lines.append("(журнал пуст — сделок ещё не было)")

    user_text = "\n".join(lines)
    try:
        answer = chat(
            "Ты наставник частного инвестора на Московской бирже. Тебе дают журнал "
            "сделок торгового агента. Проанализируй его: как торгует агент (частота, "
            "размер позиций, результативность), какие тикеры удачные/неудачные, что "
            "поправить в правилах (стопы, отбор, риск на сделку). Ответь кратко "
            "по-русски: 3-5 пунктов с конкретикой по цифрам журнала.",
            user_text, fmt=None)   # свободный текст, без JSON-схемы
        # разбор сохраняем: раньше он жил только на экране и пропадал
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   "llm", answer, None)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — сохранение не роняет разбор
            log.warning("journal_reviews save: %s", exc)
        return {"text": answer, "source": "llm", "summary": summary}
    except LLMError as exc:
        # техническая сводка кодом: чтобы блок не молчал без Ollama
        pnls = [float(t["pnl"]) for t in items if t.get("pnl") is not None]
        best = worst = None
        for t in items:
            if t.get("pnl") is None:
                continue
            if best is None or float(t["pnl"]) > float(best["pnl"]):
                best = t
            if worst is None or float(t["pnl"]) < float(worst["pnl"]):
                worst = t
        win = len([p for p in pnls if p > 0])
        stats = [
            f"Сделок в журнале: {summary['trades']} (куплено {summary['buys']}, "
            f"продано {summary['sells']}).",
            f"Реализованный PnL: {summary['realized_pnl']} руб, "
            f"комиссии ≈{summary['commissions']} руб (0.3% оборота).",
            (f"Закрытых продаж: {len(pnls)}, из них прибыльных {win} "
             f"({round(100 * win / len(pnls)) if pnls else 0}%)."),
        ]
        if best:
            stats.append(f"Лучшая сделка: {best['ticker']} {best['action']} "
                         f"{best['ts']} — PnL {best['pnl']} руб.")
        if worst and (best is None or worst["ticker"] != best["ticker"]):
            stats.append(f"Худшая сделка: {worst['ticker']} {worst['action']} "
                         f"{worst['ts']} — PnL {worst['pnl']} руб.")
        stats.append(f"Ollama недоступна ({exc}) — это техническая сводка; "
                     "установите Ollama, чтобы получать разбор от модели.")
        text = "\n".join(stats)
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                add_journal_review(conn, datetime.now(_MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                   "tech", text, None)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("journal_reviews save (tech): %s", exc)
        return {"text": text, "source": "tech", "summary": summary}


@app.get("/api/agent/journal-review")
def agent_journal_review_last() -> dict:
    """Последний сохранённый разбор журнала (переживает перезагрузку страницы)."""
    conn = create_connection(str(config.DB_PATH))
    try:
        last = last_journal_review(conn)
    finally:
        conn.close()
    if last and last.get("summary"):
        try:
            last["summary"] = json.loads(last["summary"])
        except Exception:  # noqa: BLE001
            last["summary"] = None
    return {"review": last}


def _execute_advice(ticker: str, action: str, advice: dict | None = None,
                    source: str = "manual", lots: int | None = None) -> dict:
    """Исполнение совета: ордер + стоп + запись сделки в журнал agent_trades."""
    client = _client()
    inst = client.get_instrument_by_ticker(ticker)
    figi = inst.get("figi", "")
    lot = int(inst.get("lot") or 1)
    if not figi:
        raise HTTPException(404, f"Инструмент {ticker} не найден")
    reason = str((advice or {}).get("reason", ""))[:200]
    manual_lots = int(lots) if lots else 0   # ручник: пользователь сам ввёл размер
    out: dict = {"ticker": ticker, "action": action, "orders": []}
    if action == "BUY":
        # случайный повторный клик «Исполнить» удваивает позицию молча —
        # в авторежиме докупать бумагу, которая уже в портфеле, запрещаем явно.
        # РУЧНИК (пользователь ввёл число лотов) — исключение: осознанное
        # усреднение разрешаем, подтверждающий диалог это проговаривает.
        pf_now = client.get_portfolio()
        dup = next((p for p in pf_now.get("positions", []) if p.get("ticker") == ticker), None)
        if dup is not None and not manual_lots:
            raise HTTPException(400, f"{ticker} уже в портфеле ({dup.get('lots')} лот(ов)). "
                                     f"Повторная покупка заблокирована — усреднение делайте осознанно "
                                     f"через ручник (введите число лотов) или приложение Т-Банка.")
        price = _last_price_fallback(client, ticker, figi) or 0.0
        if price <= 0:
            raise HTTPException(502, f"Не удалось получить цену {ticker}")
        # рынок может быть закрыт (вечер/выходные/клиринг) — иначе T-Invest
        # отвечает непонятным «Instrument forbidden for trading by API» (30052)
        try:
            st = client.get_trading_status(figi)
            status_now = st.get("trading_status", "")
            # торги могут идти в нескольких фазах (NORMAL_TRADING, DEALER_NORMAL_TRADING…);
            # блокируем только явное «торги недоступны» — иначе биржа сама ответит
            if not st.get("demo") and status_now == "SECURITY_TRADING_STATUS_NOT_AVAILABLE_FOR_TRADING":
                raise HTTPException(400, f"Рынок по {ticker} сейчас закрыт — заявка не отправлена. "
                                         f"Агент повторит попытку на следующем прогоне "
                                         f"(суббота: сессия 09:50–19:00 МСК; будни: 10:00–18:50, вечер 19:05–23:50).")
        except TinkoffError:
            pass  # статус не получили — отправляем как раньше, биржа ответит сама
        # РАЗМЕР ПОЗИЦИИ: по убеждению, а не по 1 лоту (просьба владельца 28.12:
        # «нашёл крутую позицию — закупился, по одной торговать такое себе»).
        # 1) потолок по деньгам: сколько целых лотов хватает с запасом на
        #    комиссию (0.3% + буфер, иначе брокер ответит 30042);
        # 2) ДОЛЯ КАССЫ ПО УВЕЖДЕНИЮ: слабый сигнал — 40% свободных денег,
        #    70+ уверенности — 65%, 80+ — 90%; если EV вдвое выше порога
        #    (математика сделки сильно в плюс) — доля поднимается до 90%;
        # 3) потолок по риску: риск лота = (цена − стоп) × размер лота,
        #    MAX_RISK_PER_TRADE_RUB — сколько лотов вписывается в лимит.
        cash = float(pf_now.get("available_cash_rub") or 0.0)
        usable = cash / (1.0 + FEE_PCT) - 1.0      # запас на комиссию и копейки
        lots_cash = int(usable // (price * lot)) if price * lot > 0 else 0
        if lots_cash < 1:
            raise HTTPException(
                400, f"Не хватает денег даже на 1 лот {ticker} "
                     f"(лот ≈ {round(price * lot, 2)} ₽, свободно {round(cash, 2)} ₽). "
                     f"Заявка не отправлена.")
        stop = (advice or {}).get("stop_loss_price")
        try:
            stop_f = float(stop) if stop else 0.0
        except (TypeError, ValueError):
            stop_f = 0.0
        lots = lots_cash
        if manual_lots > 0:
            # РУЧНИК: размер позиции выбрал пользователь — авторасчёт по риску
            # не применяем (его осознанное решение), но потолок по деньгам
            # остаётся: больше, чем хватает свободных денег, не отправим
            if manual_lots > lots_cash:
                raise HTTPException(
                    400, f"Не хватает денег на {manual_lots} лот(ов) {ticker} "
                         f"(1 лот ≈ {round(price * lot, 2)} ₽, свободно "
                         f"{round(cash, 2)} ₽ — влезает максимум {lots_cash}). "
                         f"Заявка не отправлена.")
            lots = manual_lots
        else:
            # АВТОПИЛОТ: доля кассы по убеждению сигнала
            conf_auto = float((advice or {}).get("confidence") or 0)
            ev_auto = _expected_value_pct(price, conf_auto, stop_f,
                                          (advice or {}).get("take_profit_price"))
            lots_budget = int(usable * _position_share(conf_auto, ev_auto)
                              // (price * lot)) if price * lot > 0 else 0
            lots = max(1, min(lots_cash, lots_budget))
            # потолок по риску: стоп валиден — риск лота ограничивает размер
            if 0 < stop_f < price:
                risk_per_lot = (price - stop_f) * lot
                if risk_per_lot > 0:
                    lots_risk = max(1, int(config.MAX_RISK_PER_TRADE_RUB // risk_per_lot))
                    lots = min(lots, lots_risk)
            else:
                # стопа нет — лимит риска считаем по позиции ЦЕЛИКОМ
                # (худший случай): не больше MAX_RISK_PER_TRADE_RUB в бумагу
                lots = min(lots, max(1, int(config.MAX_RISK_PER_TRADE_RUB // (price * lot)))
                           if price * lot > 0 else lots)
        # postOnly (из Т-Invest выжимки): вход в позицию — только maker-заявка.
        # Если расчётная цена задела стакан (цена ушла вверх, пока считали),
        # брокер отклонит заявку вместо taker-исполнения дороже расчёта —
        # экономика сделки сохраняется, комиссия maker ниже taker.
        order = client.post_limit_order(figi, lots, "Buy", price, post_only=True)
        confirm = _wait_order_confirmed(client, figi, str(order.get("orderId", "")))
        c_status = str(confirm.get("status", ""))
        if c_status == "REJECTED":
            # заявка отклонена брокером — сделки не было, в журнал не пишем
            out["orders"].append({"type": "limit_buy_rejected", "lots": lots,
                                  "price": round(price, 2), "status": c_status,
                                  "note": "postOnly: цена задела стакан — "
                                          "вход только по расчётной цене"})
            return out
        exec_lots = int(confirm.get("lots_executed") or 0)
        exec_price = float(confirm.get("executed_price") or 0.0) or price
        if exec_lots <= 0:
            # Урок 30.12 («покупок 10, а продаж 7, на счёте ноль»): лимитка
            # за 8 секунд не исполнилась — она ещё висит. Отменяем (иначе
            # купит «сама» позже, а журнал про это не узнает) и в журнал
            # сделок НЕ пишем: сделки не было, комиссии не было.
            exec_lots, exec_price = _cancel_and_recheck(
                client, str(order.get("orderId", "")))
            if exec_lots <= 0:
                out["orders"].append({
                    "type": "limit_buy_unfilled", "lots": lots,
                    "price": round(price, 2), "status": c_status,
                    "note": "не исполнилась за 8 с — отменена, в журнал "
                            "сделок не пишем (сделки не было)"})
                return out
        out["orders"].append({"type": "limit_buy", "lots": exec_lots,
                              "price": round(exec_price, 2),
                              "status": c_status, **order})
        _log_trade(ticker, "BUY", exec_lots, lot, exec_price, None, source,
                   str(order.get("orderId", "")), reason)
        if stop_f and stop_f < price:
            so = client.post_stop_order(figi, exec_lots, stop_f)
            out["orders"].append({"type": "stop_loss", "lots": exec_lots,
                                  "stop": round(stop_f, 2), **so})
    else:  # SELL — рыночная продажа всей позиции
        pf = client.get_portfolio()
        pos = next((p for p in pf.get("positions", []) if p.get("ticker") == ticker), None)
        if not pos or int(pos.get("lots") or 0) <= 0:
            raise HTTPException(400, f"Позиции {ticker} на счёте нет — продавать нечего")
        pos_lots = int(pos["lots"])
        # РУЧНИК: можно продать часть позиции — но не больше, чем есть на счёте
        lots = min(int(lots), pos_lots) if lots else pos_lots
        order = client.post_market_order(figi, lots, "Sell")
        confirm = _wait_order_confirmed(client, figi, str(order.get("orderId", "")))
        c_status = str(confirm.get("status", ""))
        if c_status == "REJECTED":
            out["orders"].append({"type": "market_sell_rejected", "lots": lots,
                                  "status": c_status})
            return out
        exec_lots = int(confirm.get("lots_executed") or 0)
        if exec_lots <= 0:
            # честный журнал (30.12): рыночная продажа тоже может не успеть —
            # отменяем зависшую заявку и не пишем сделку без факта
            exec_lots, _px = _cancel_and_recheck(
                client, str(order.get("orderId", "")))
            if exec_lots <= 0:
                out["orders"].append({
                    "type": "market_sell_unfilled", "lots": lots,
                    "status": c_status,
                    "note": "не исполнилась за 8 с — отменена, в журнал "
                            "сделок не пишем"})
                return out
        # PnL продажи: фактическая цена против средней цены покупки из портфеля
        avg = float(pos.get("average_price") or 0.0)
        last = (float(confirm.get("executed_price") or 0.0)
                or _last_price_fallback(client, ticker, figi) or avg)
        pnl = (last - avg) * exec_lots * lot if avg > 0 else None
        out["orders"].append({"type": "market_sell", "lots": exec_lots,
                              "price": round(last, 2), "status": c_status, **order})
        _log_trade(ticker, "SELL", exec_lots, lot, last, pnl, source,
                   str(order.get("orderId", "")), reason)
    return out


# ---------------- модельный портфель (правая панель) ----------------

@app.get("/api/model-portfolio")
def model_portfolio(months: int = 2, top: int = 6) -> dict:
    """«Портфель от модели»: раскладка свободных денег по итогам анализа рынка.

    Анализ ~2 месяца по пулу ликвидных бумаг, отбор топ-N по рангу, веса
    пропорциональны рангу (потолок 35% на бумагу — тот же секторальный лимит),
    лоты считаются от свободных денег счёта.
    """
    try:
        pf = _client().get_portfolio()
        cash = max(0.0, float(pf.get("available_cash_rub") or 0.0))
    except Exception:  # noqa: BLE001
        cash = 0.0
    rec = _build_recommendation(cash, days=max(30, int(months) * 30))
    picks = [p for p in rec["picks"] if p.get("rank") is not None][:max(1, int(top))]
    if not picks:
        return {"total_cash": cash, "items": [], "cash_left": cash,
                "market_trend": rec.get("market_trend")}
    ranks = [max(1.0, p["rank"]) for p in picks]
    s = sum(ranks)
    items = []
    used = 0.0
    for p, r in zip(picks, ranks):
        weight = min(0.35, r / s)          # потолок на бумагу
        amount = cash * weight
        lots = int(amount // p["lot_cost"]) if p["lot_cost"] > 0 else 0
        used += lots * p["lot_cost"]
        items.append({"ticker": p["ticker"], "rank": p["rank"], "score": p.get("score"),
                      "ensemble_vote": p.get("ensemble_vote"),
                      "news_tone": p.get("news_tone"),
                      "weight_pct": round(weight * 100, 1),
                      "amount_rub": round(amount, 0),
                      "price": p.get("price"), "lot_cost": p["lot_cost"],
                      "lots": lots})
    # перенормировка: недобор из-за потолка 35% отдаём в кэш
    return {"total_cash": round(cash, 2), "items": items,
            "cash_left": round(cash - used, 2),
            "market_trend": rec.get("market_trend")}


class PortfolioGptCheckIn(BaseModel):
    tickers: list[str] = []


@app.post("/api/model-portfolio/gpt-check")
def model_portfolio_gpt_check(body: PortfolioGptCheckIn) -> dict:
    """GPT-согласование подборки (просьба владельца 28.12: «подборку тоже
    с GPT согласовываешь?»). Прогоняет ТОП-3 бумаги через тот же _gpt_consult,
    что и автопилот: полный вопрос (тех-карта + новости + сезонность + прогноз)
    → вердикт/уверенность GPT. Ответы оседают в advisor_qa — «учебник»
    локальной модели пополняется.
    """
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    if not (gpt_advisor.available() and gpt_advisor.status().get("logged_in")):
        raise HTTPException(400, "GPT не подключён — вкладка «🧠 GPT» → «Подключить GPT»")
    tickers = [t.upper().strip() for t in body.tickers if t.strip()][:6]
    if not tickers:
        raise HTTPException(400, "Пустой список тикеров")
    try:
        regime = _market_regime(days=90).get("trend") or "не определён"
    except Exception:  # noqa: BLE001 — режим не блокирует согласование
        regime = "не определён"
    items: list[dict] = []
    for t in tickers:
        # мини тех-карта для вопроса (как в advisor_ask, но компактно)
        adv: dict = {"ticker": t, "kind": "buy", "confidence": 60}
        try:
            raw, _src = _fetch_candles(t, 30)
            df = calculate_indicators(pd.DataFrame(raw))
            if not df.empty:
                last = df.iloc[-1]
                px = round(float(last["close"]), 2)
                adv["price"] = px
                if not pd.isna(last.get("rsi_14")):
                    adv["rsi"] = round(float(last["rsi_14"]), 1)
                if not pd.isna(last.get("sma_10")):
                    adv["ma10"] = round(float(last["sma_10"]), 2)
                if len(df) >= 2 and float(df.iloc[-2]["close"]):
                    adv["day_change"] = round(
                        (px - float(df.iloc[-2]["close"])) / float(df.iloc[-2]["close"]) * 100, 2)
                if "volume" in df.columns and not pd.isna(last.get("volume")):
                    adv["volume"] = int(float(last["volume"]))
        except Exception:  # noqa: BLE001 — без цен вопрос всё равно уйдёт
            pass
        try:
            items_raw = fetch_news(feeds=_parse_feeds())
            news_lines, tone = digest_for_ticker(items_raw, t, hours=24)
            adv["news_items"] = [str(x) for x in news_lines[:3]]
            adv["news_tone"] = tone
            adv["news_count"] = news_lines.count("\n") + (1 if news_lines.strip() else 0)
        except Exception:  # noqa: BLE001
            pass
        consult = _gpt_consult(t, "BUY", adv, regime)
        if consult is None:
            items.append({"ticker": t, "error": "GPT недоступен"})
            continue
        items.append({"ticker": t, "verdict": consult.get("verdict"),
                      "confidence": consult.get("confidence"),
                      "stop": consult.get("stop"), "take": consult.get("take"),
                      "answer": (consult.get("answer") or "")[:300],
                      "market_conf": consult.get("market_conf"),
                      "error": consult.get("error")})
    return {"items": items, "regime": regime}


# ---------------- прогноз на 5 / 15 дней ----------------

FORECAST_SYSTEM_PROMPT = (
    "Ты аналитик Московской биржи. Тебе дают сводки по нескольким бумагам: "
    "цена, моментум, техскор, голоса стратегий, тон новостей, состояние рынка. "
    "Спрогнозируй ожидаемое изменение цены каждой бумаги через 5 и 15 торговых дней. "
    "Ответь СТРОГО JSON без пояснений: {\"items\": [{\"ticker\": str, "
    "\"change_pct_5d\": число, \"change_pct_15d\": число, \"comment\": \"кратко по-русски\"}]}. "
    "change_pct — проценты (может быть отрицательным). Не выдумывай тикеров — "
    "используй только перечисленные."
)


# ПРОГНОЗЫ ОБНОВЛЯЮТСЯ РАЗ В ЧАС (30.12, владелец: «все прогнозы старайся
# раз в час обновлять, кроме автоторговли»): /api/forecast (5 и 15 дней)
# тяжёлый — свечи, новости и батч-промпт LLM на топ-N бумаг. Кэшируем ответ
# на час: обновлять прогнозы чаще бессмысленно (дневные данные не меняются),
# автоторговлю это не касается — у неё свой цикл по 5-минутным прогонам.
_FORECAST_TTL_S = 3600.0
_FORECAST_CACHE: dict[str, tuple[float, dict]] = {}

# ГЛУБИНА/ВЫБРОСЫ — тоже раз в час (30.12, владелец: «проклятые выбросы
# крутятся как загрузка»): сбор 3 лет истории тянет свечи с биржи, считает
# сезонность/выбросы/коридор и перестраивает 30-дневный конус — на каждый
# клик это 10–40 с и повторная запись прогноза в журнал. Кэшируем на час:
# повторный клик отдаётся мгновенно, прогноз в журнале не дублируется.
_DEPTH_TTL_S = 3600.0
_DEPTH_CACHE: dict[str, tuple[float, dict]] = {}

# СВИНГ 1–3 ДНЯ — тоже прогнозная панель, кэш на час (30.12: включённая
# автоторговля грузила CPU/API, /api/swing висел и «Микроколебания» показывали
# «Считаю…» бесконечно). Голос дня в журнал пишется при первом расчёте за час —
# дедуп «тикер+дата+голос» и так защищает от дублей.
_SWING_TTL_S = 3600.0
_SWING_CACHE: dict[str, tuple[float, dict]] = {}


def _tech_forecast(raw: list, rank: float, regime_trend: str | None,
                   tone: int) -> dict:
    """Экстраполяция без LLM: моментум с затуханием + поправки рынка/новостей."""
    try:
        summary = analysis_summary(raw)
        mom = summary.get("momentum_%", {}) or {}
        chg5 = float(mom.get("chg_5") or 0.0)
        chg20 = float(mom.get("chg_20") or 0.0)
    except Exception:  # noqa: BLE001
        chg5, chg20 = 0.0, 0.0
    f5 = chg5 * 0.5          # недельный моментум затухает примерно вдвое
    f15 = chg20 * 0.4        # месячный — примерно на 60%
    if regime_trend == "down":
        f5, f15 = f5 - 1.0, f15 - 2.0
    elif regime_trend == "up":
        f5, f15 = f5 + 0.5, f15 + 1.0
    f5 += tone * 0.7
    f15 += tone * 1.2
    return {"change_pct_5d": round(max(-15.0, min(15.0, f5)), 1),
            "change_pct_15d": round(max(-25.0, min(25.0, f15)), 1),
            "comment": f"экстраполяция моментума (ранг {rank}, рынок {regime_trend or '?'}, "
                       f"новости {'+' if tone > 0 else ''}{tone})"}


@app.get("/api/forecast")
def forecast(top: int = 5) -> dict:
    """Прогноз «что вырастет через 5 и 15 дней»: LLM по топ-N бумагам пула.

    LLM смотрит сводки (техника + стратегии + новости + рынок) и даёт ожидаемое
    изменение в %. Без LLM — честная экстраполяция моментума (advice_source=tech).

    Ответ кэшируется на _FORECAST_TTL_S (час): обновлять 5/15-дневный прогноз
    чаще бессмысленно, а пересчёт без кэша дёргал LLM и новости на каждый клик.
    """
    cache_key = f"top{max(1, int(top))}"
    cached = _FORECAST_CACHE.get(cache_key)
    if cached and _time.time() - cached[0] < _FORECAST_TTL_S:
        return cached[1]
    # подборка с огромным cash — берём весь ранжированный пул без фильтра лотов
    rec = _build_recommendation(1_000_000_000.0, days=60)
    picks = [p for p in rec["picks"] if p.get("rank") is not None][:max(1, int(top))]
    regime_trend = rec.get("market_trend")
    try:
        all_news = fetch_news(feeds=_parse_feeds())
    except Exception:  # noqa: BLE001
        all_news = []
    out = []
    for p in picks:
        try:
            raw, source = _fetch_candles(p["ticker"], days=60)
            _, tone = digest_for_ticker(all_news, p["ticker"])
            out.append({"ticker": p["ticker"], "rank": p["rank"], "price": p.get("price"),
                        "score": p.get("score"), "news_tone": tone, "source": source,
                        **_tech_forecast(raw, p["rank"], regime_trend, tone)})
        except Exception as exc:  # noqa: BLE001
            out.append({"ticker": p["ticker"], "error": str(exc)})
    # LLM-слой поверх техники: один батч-промпт по всем топ-N
    if out:
        lines = [f"Рынок в целом: {regime_trend or 'не определён'}."]
        for r in out:
            if "error" in r:
                continue
            lines.append(
                f"{r['ticker']}: цена {r.get('price')} руб, техскор {r.get('score')}, "
                f"тон новостей {r.get('news_tone')}, "
                f"экстраполяция: 5д {r['change_pct_5d']}%, 15д {r['change_pct_15d']}%")
        try:
            answer = chat(FORECAST_SYSTEM_PROMPT, "\n".join(lines), fmt=FORECAST_SCHEMA)
            data = extract_json(answer)
            by_ticker = {str(d.get("ticker", "")).upper(): d
                         for d in data.get("items", []) if isinstance(d, dict)}
            for r in out:
                d = by_ticker.get(r.get("ticker", ""))
                if d:
                    r["change_pct_5d"] = d.get("change_pct_5d", r["change_pct_5d"])
                    r["change_pct_15d"] = d.get("change_pct_15d", r["change_pct_15d"])
                    r["comment"] = d.get("comment", r["comment"])
                    r["advice_source"] = "llm"
        except LLMError:
            for r in out:
                r["advice_source"] = "tech"
    else:
        pass
    result = {"market_trend": regime_trend, "items": out}
    _FORECAST_CACHE[cache_key] = (_time.time(), result)
    return result


# ============================== market data ==============================

@app.get("/api/candles/{ticker}")
def candles(ticker: str, days: int = 30) -> dict:
    """Свечи + индикаторы (SMA10, EMA10, RSI14) по тикеру. Свечи сохраняются в БД.

    days ограничен 1150: больше дневных свечей всё равно нет, а неограниченный
    параметр превращает любую кривую ссылку в долгий запрос (зависание UI)."""
    days = max(5, min(int(days), 1150))
    raw, source = _fetch_candles(ticker, days)
    try:
        _store_candles(ticker, raw, source)
    except Exception as exc:  # noqa: BLE001 — сохранение не должно ломать выдачу
        log.warning("store candles %s: %s", ticker, exc)
    df = calculate_indicators(pd.DataFrame(raw))
    rows = df.tail(days * 3).to_dict(orient="records")
    last = df.iloc[-1] if not df.empty else None
    return {
        "ticker": ticker.upper(), "source": source, "demo": source == "DEMO",
        "count": len(rows), "candles": rows,
        "last": None if last is None else {
            "ts": str(last.get("ts", "")), "close": float(last["close"]),
            "sma_10": None if pd.isna(last.get("sma_10")) else float(last["sma_10"]),
            "ema_10": None if pd.isna(last.get("ema_10")) else float(last["ema_10"]),
            "rsi_14": None if pd.isna(last.get("rsi_14")) else float(last["rsi_14"]),
        },
    }


@app.get("/api/news")
def news(limit: int = 40, include_empty: bool = False) -> dict:
    """Свежие RSS-новости (РБК, Интерфакс, Ведомости, Ъ — или из .env RSS_FEEDS).

    Каждая новость помечается привязками к бумагам: поле tickers — список
    {ticker, tone}, где tone = news_tone заголовка (−2..+2, минус — падение).
    Привязка — только прямое упоминание компании (вес company из словаря
    сущностей: «сберманк», «греф», сам тикер и т.п.); отрасль/макро НЕ
    проставляем, иначе стрелки будут у каждой второй новости.

    Вердикт GPT (волна v30.21, кнопка «Прогнать все новости через GPT»):
    gpt_tickers / gpt_sentiment (pos/neg/neutral/empty) / gpt_note — если
    разметка уже была. Пустые (empty) по умолчанию СПРЯТАНЫ: владелец —
    «если GPT говорит что новость пустая — уберём её»; вернуть можно
    ?include_empty=1.
    """
    items = fetch_news(feeds=_parse_feeds(), limit_per_feed=limit)
    # вселенная тикеров: словарь сущностей + позиции портфеля (что реально держим)
    universe = list(TICKER_KEYWORDS.keys())
    try:
        pf = _client().get_portfolio()
        for p in pf.get("positions", []):
            t = (p.get("ticker") or "").upper()
            if t and t not in universe:
                universe.append(t)
    except Exception:  # noqa: BLE001 — без портфеля тегаем только словарь
        pass
    for it in items:
        title = it.get("title", "")
        # ВЕС НОВОСТИ (владелец 30.12: «хочу понимать, влияет ли на рынок»):
        # impact 0–10 + класс (macro/exchange/company/noise) на каждую новость
        imp, bucket = impact_of(title)
        it["impact"] = imp
        it["impact_kind"] = bucket
        tags = []
        for tk in universe:
            ok, _how, w = match_ticker_detail(title, tk)
            if ok and w >= WEIGHT_COMPANY:
                tags.append({"ticker": tk, "tone": news_tone(title)})
        it["tickers"] = tags
    # вердикты GPT из БД (если разметка уже проводилась)
    gpt_map: dict[str, dict] = {}
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            gpt_map = news_gpt_map(
                conn, [str(it.get("link") or "") for it in items])
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без БД просто без разметки
        pass
    for it in items:
        g = gpt_map.get(str(it.get("link") or ""))
        if g:
            it.update(g)
    if not include_empty:
        items = [it for it in items
                 if it.get("gpt_sentiment") != "empty"]
    # v30.29 (владелец: «должна быть чёткая структура по дате и времени»):
    # строгий хронологический порядок — свежие сверху (весimpact остаётся
    # бейджем ⚡ на каждой новости, но не перемешивает список)
    items.sort(key=lambda x: str(x.get("ts") or x.get("published") or ""),
               reverse=True)
    return {"count": len(items), "news": items}


# ===== НОВОСТИ → GPT: экспертное мнение «на что влияет» (владелец 31.12) =====

def _news_gpt_question(items: list[dict]) -> str:
    """Компактная передача новостей (только данные, БЕЗ подсказок — владелец
    31.12: «вопрос масштабный и расширенный, никаких указаний, на что смотреть;
    ты просто спрашиваешь его») + открытый вопрос."""
    lines = []
    for i, it in enumerate(items, 1):
        ts = str(it.get("ts") or it.get("published") or it.get("dt") or "")[:16]
        src = str(it.get("source") or it.get("feed") or "").strip()
        title = " ".join(str(it.get("title") or "").split())[:160]
        lines.append(f"{i}. {ts} {src}: {title}")
    return (
        "Привет! Ниже — все свежие новости за сегодня, собранные нашими лентами "
        "(время, источник, заголовок). Посмотри на них целиком, как эксперт по "
        "рынку, и скажи развёрнуто всё, что видишь: что из этого важно, что на "
        "что влияет и чего стоит ждать дальше. Отвечай свободно, как считаешь "
        "нужным.\n\n"
        "НОВОСТИ:\n" + "\n".join(lines)
    )


def _news_gpt_followup_question() -> str:
    """Второй ход диалога (владелец 31.12: «ответ должен родить ещё минимум
    1 вопрос») — GPT сам ставит уточняющий вопрос и сам на него отвечает."""
    return (
        "Твой анализ принял. Теперь дальше: из того, что ты только что сказал, "
        "сформулируй 1–2 самых важных уточняющих вопроса, которые реально "
        "рождаются из твоего вывода, и сразу же дай на каждый развёрнутый "
        "ответ. Формат свободный: «Вопрос: …» — «Ответ: …»."
    )


@app.post("/api/news/gpt-impact")
def news_gpt_impact() -> dict:
    """Кнопка «🧠 Спросить GPT: на что влияют новости» на вкладке Новости.

    ДВА ХОДА ДИАЛОГА (владелец 31.12: вопрос масштабный, без подсказок; ответ
    должен породить минимум один вопрос): (1) отдаём GPT все свежие деловые
    новости (вес ≥3, до 25 штук) компактным списком и задаем ОТКРЫТЫЙ вопрос —
    что он видит и на что это влияет; (2) на его ответ просим поставить 1–2
    собственных уточняющих вопроса и тут же ответить на них. Возвращаем оба
    текста — вкладка Новости рисует их друг под другом.
    """
    items = fetch_news(feeds=_parse_feeds(), limit_per_feed=40)
    scored = []
    for it in items:
        imp, bucket = impact_of(str(it.get("title") or ""))
        it["impact"], it["impact_kind"] = imp, bucket
        if imp >= 3:
            scored.append(it)
    scored.sort(key=lambda x: -int(x["impact"]))
    scored = scored[:25]
    if not scored:
        return {"ok": False, "error": "деловых новостей за окно нет (вес ≥3)"}
    try:
        answer = gpt_advisor.ask(_news_gpt_question(scored), timeout=360)
    except Exception as exc:  # noqa: BLE001 — GPT может лежать, это не 500
        return {"ok": False, "error": f"GPT недоступен: {exc}",
                "count": len(scored)}
    followup = ""
    try:
        followup = gpt_advisor.ask(_news_gpt_followup_question(), timeout=360)
    except Exception as exc:  # noqa: BLE001 — второй ход не роняет первый
        followup = f"(уточняющий вопрос не удался: {exc})"
    agent._log_act("gpt", f"новости→GPT: {len(scored)} новостей, "
                          f"ответ {len(answer)} зн. + уточнение {len(followup)} зн.")
    return {"ok": True, "count": len(scored), "answer": answer,
            "followup": followup}


# ===== ПРОГОН ВСЕХ НОВОСТЕЙ ЧЕРЕЗ GPT (владелец 31.12): каждой новости —
# тикер(ы) и настроение (+/−/0), пустые помечаем и убираем из ленты =====

def _news_gpt_classify_question(items: list[dict]) -> str:
    """Список новостей + жёсткий построчный формат ответа (тут подсказки
    ОПРАВДАНЫ: нам нужна разметка, которую можно распарсить)."""
    lines = []
    for i, it in enumerate(items, 1):
        ts = str(it.get("ts") or it.get("published") or it.get("dt") or "")[:16]
        src = str(it.get("source") or it.get("feed") or "").strip()
        title = " ".join(str(it.get("title") or "").split())[:160]
        lines.append(f"{i}. {ts} {src}: {title}")
    return (
        "Ты — опытный трейдер-аналитик Московской биржи (и финансист тоже). "
        "Ниже свежие новости с наших лент. Пройди по ним по одной и для "
        "КАЖДОЙ ответь на вопрос: НА КАКОЙ ТИКЕР (или тикеры) влияет эта "
        "новость? Ты САМ определяешь тикер: если в новости названа компания, "
        "бренд, банк или фамилия первого лица — переведи её в тикер MOEX "
        "(Сбербанк → SBER, Газпром → GAZP, Лукойл → LKOH, Яндекс → YDEX, "
        "МТС → MTSS, Татнефть → TATN, Северсталь → CHMF, Норникель → GMKN, "
        "аэрофлот → AFLT и т.д.). ВАЖНО: этот список — только ПРИМЕРЫ, "
        "НЕ ограничивайся им: используй любой реальный тикер MOEX (их "
        "несколько сотен — Сургутнефтегаз → SNGS, Полюс → PLZL, Яндекс — "
        "YDEX, Озон → OZON, ВкусВилл → VSKT, РусГидро → HYDR, Интер РАО "
        "→ IRAO, Мосбиржа → MOEX и любые другие). Отраслевые новости — "
        "тикеры главных представителей отрасли; рынок целиком — IMOEX; "
        "рубль/ставка — RUB. "
        "Для КАЖДОЙ новости выдай ровно одну строку в формате:\n"
        "N | ТИКЕРЫ | ЗНАК | СУТЬ\n"
        "ТИКЕРЫ — тикеры бумаг MOEX, на которые новость влияет (пример: "
        "SBER, GAZP), через запятую; рынок целиком — IMOEX, рубль — RUB; "
        "«-» только если новость вовсе не касается ни одной бумаги.\n"
        "ЗНАК: «+» — положительно (цена вверх), «-» — отрицательно (вниз), "
        "«0» — нейтрально или неясно, «ПУСТО» — новость пустая (рынок не "
        "касается: реклама, пиар, шоу-бизнес, происшествия без рыночных "
        "последствий) — такие уйдут в мусорку.\n"
        "СУТЬ — своими словами до 60 знаков, почему такой знак.\n"
        "Ничего не пропускай и ничего не добавляй: строк ровно столько же, "
        "сколько новостей.\n\n"
        "НОВОСТИ:\n" + "\n".join(lines)
    )


def _parse_news_gpt_classify(answer: str) -> dict[int, dict]:
    """Разбор строк «N | ТИКЕРЫ | ЗНАК | СУТЬ» → {N: {tickers, sentiment, note}}."""
    out: dict[int, dict] = {}
    for raw in str(answer).splitlines():
        m = re.match(
            r"^\s*(\d{1,3})\s*[|｜]\s*([^|]*?)\s*[|｜]\s*([^|]*?)\s*[|｜]\s*(.+?)\s*$",
            raw)
        if not m:
            continue
        try:
            n = int(m.group(1))
        except ValueError:
            continue
        tick = m.group(2).strip().upper().replace("Ё", "Е")
        sign = m.group(3).strip().upper()
        note = m.group(4).strip()
        if sign in ("ПУСТО", "ПУСТАЯ", "EMPTY", "ПУСТАЯ НОВОСТЬ"):
            sent = "empty"
        elif sign.startswith("+"):
            sent = "pos"
        elif sign.startswith(("−", "-")):
            sent = "neg"
        else:
            sent = "neutral"
        out[n] = {
            "tickers": "" if tick in ("-", "—", "–", "") else tick,
            "sentiment": sent,
            "note": note,
        }
    return out


_CLASSIFY_BATCH = 100


def _run_news_gpt_classify() -> dict:
    """Общий механизм прогона новостей через GPT (ручник + авто-каждые 3 ч).

    Пул — ВСЕ новости, которые копит сборщик в БД и у которых ещё нет
    вердикта (news_list_unmarked, до 100 за заход; следующий прогон
    доберёт остальные). Каждой GPT назначает тикер(ы) MOEX и знак:
    «+»/«−»/«0» или «ПУСТО». Привязанные — в ленту и выборку направлений,
    непривязанные («ПУСТО») удаляются НАВСЕГДА из ленты И из БД
    (владелец 31.12: «новости, которые не влияют, авто удаляются из ленты
    и памяти»).
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        items = news_list_unmarked(conn, limit=_CLASSIFY_BATCH)
    finally:
        conn.close()
    if not items:
        return {"ok": True, "total": 0, "classified": 0, "empty": 0,
                "purged": 0, "answer": "",
                "note": "все новости в копилке уже размечены"}
    try:
        answer = gpt_advisor.ask(_news_gpt_classify_question(items),
                                 timeout=600)
    except Exception as exc:  # noqa: BLE001 — GPT может лежать, это не 500
        return {"ok": False, "error": f"GPT недоступен: {exc}",
                "count": len(items)}
    parsed = _parse_news_gpt_classify(answer)
    saved = 0
    conn = create_connection(str(config.DB_PATH))
    try:
        for i, it in enumerate(items, 1):
            v = parsed.get(i)
            if not v:
                continue
            save_news_gpt(conn, it["link"], v["tickers"],
                          v["sentiment"], v["note"])
            saved += 1
        # v30.28: мусор («ПУСТО») — не спрятать, а СТЕРЕТЬ из памяти (БД):
        # пул самоочищается, разметка остаётся чистой выборкой для LLM
        cur = conn.execute("DELETE FROM news WHERE gpt_sentiment = 'empty'")
        purged = cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    empty = sum(1 for v in parsed.values() if v["sentiment"] == "empty")
    agent._log_act("gpt", f"прогон новостей: {len(items)} шт, разметил {saved} "
                          f"(в мусор {empty}, стёрто из БД {purged})")
    return {"ok": True, "total": len(items), "classified": saved,
            "empty": empty, "purged": purged, "answer": answer}


@app.post("/api/news/gpt-classify")
def news_gpt_classify() -> dict:
    """Кнопка «🧹 Прогнать все новости через GPT» на вкладке Новости."""
    return _run_news_gpt_classify()


def _news_gpt_classify_loop() -> None:
    """Каждые NEWS_GPT_CLASSIFY_HOURS (по умолчанию 3) часов прогоняем ВСЕ
    накопленные новости через GPT (владелец 31.12: «каждые 3 часа мы
    прогоняем все новости, которые собрал, через GPT; непривязанные авто
    удаляются из ленты и памяти»). Первый прогон — через 5 минут после
    старта; GPT-окно одно, _ask_lock разруливает наложение с ручными
    вопросами. Сбой цикла не роняет поток."""
    hours = max(1, int(config.NEWS_GPT_CLASSIFY_HOURS))
    _time.sleep(300)   # даём бэкенду и GPT-окну спокойно подняться
    while True:
        try:
            res = _run_news_gpt_classify()
            if res.get("ok") and res.get("total"):
                agent._log_act(
                    "gpt",
                    f"⟳ авто-прогон новостей (каждые {hours} ч): разметил "
                    f"{res.get('classified')}/{res.get('total')}, в мусор "
                    f"{res.get('empty')}")
        except Exception as exc:  # noqa: BLE001 — живём дальше
            log.warning("auto news classify: %s", exc)
        _time.sleep(hours * 3600)


def _news_gpt_day_question(items: list[dict]) -> str:
    """«Итог дня»: весь список новостей за день + открытый вопрос — обзор
    и мнение GPT по всему дню (владелец 31.12: «GPT отдал информацию и
    своё мнение по всему дню»)."""
    lines = []
    for i, it in enumerate(items, 1):
        ts = str(it.get("ts") or "")[11:16]
        src = str(it.get("source") or "").strip()
        title = " ".join(str(it.get("title") or "").split())[:160]
        lines.append(f"{i}. {ts} {src}: {title}")
    return (
        "Привет! Ниже — ВСЕ новости за сегодня, которые накопили наши ленты "
        "(время, источник, заголовок). Дай итог всего дня, как эксперт по "
        "рынку: 1) что сегодня произошло по фактам; 2) что из этого "
        "главное и на что это влияет (акции, сектора, рубль); 3) твоё "
        "мнение — чего ждать завтра и на что смотреть. Отвечай свободно и "
        "развёрнуто, как считаешь нужным.\n\n"
        f"НОВОСТИ ЗА ДЕНЬ ({len(items)} шт.):\n" + "\n".join(lines)
    )


@app.post("/api/news/gpt-day")
def news_gpt_day() -> dict:
    """Кнопка «📅 Итог дня через GPT» на вкладке Новости.

    Собираем ВСЕ новости, накопленные сборщиком за сегодня (пустые уже
    выброшены), отдаём GPT одним списком и просим обзор всего дня +
    личное мнение. Печатает несколько минут — GPT пишет в своём окне.
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        items = news_of_day(conn, limit=150)
    finally:
        conn.close()
    if not items:
        return {"ok": False, "error": "новостей за день в копилке нет"}
    try:
        answer = gpt_advisor.ask(_news_gpt_day_question(items), timeout=600)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"GPT недоступен: {exc}",
                "count": len(items)}
    agent._log_act("gpt", f"итог дня: {len(items)} новостей, "
                          f"ответ {len(answer)} зн.")
    return {"ok": True, "count": len(items), "answer": answer}


# ===== ВСЕ НОВОСТИ → ВЛИЯНИЕ НА ТИКЕРЫ (владелец 31.12): «прям кнопка,
# отправить все новости в GPT… проанализируй новости и дай их как влияние
# на тикеры, красные вниз, зелёные вверх»; «важно, чтобы одни и те же
# новости не выводились в GPT — один прогон кусок, новый прогон — новый
# кусок»; «а потом их уже разбираешь сам с помощью ЛЛМ» =====

def _split_gpt_tickers(raw: str) -> set[str]:
    """Строку «SBER, GAZP» из разметки GPT → множество тикеров."""
    return {t.strip().upper() for t in str(raw or "").split(",")
            if t.strip()}


def _gpt_tone_map(hours: int = 24) -> dict[str, int]:
    """{тикер: −1|0|+1} из GPT-разметки новостей за окно — ОДИН запрос
    на весь скан (в _scan_row ходит 8 потоков, им разметку отдаём готовой).

    Это тот самый «одинаковый анализ новостей» (владелец 31.12): разметка,
    которую расставил классификатор GPT (кнопка «Все новости → тикеры» и
    авто-прогон), теперь влияет и на подборку, и на советы автопилота,
    а не только на ленту вкладки Новости."""
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            rows = conn.execute(
                "SELECT gpt_tickers, gpt_sentiment FROM news "
                "WHERE ts >= datetime('now', 'localtime', ?) "
                "AND gpt_tickers IS NOT NULL AND gpt_tickers != '' "
                "AND gpt_sentiment IN ('pos','neg')",
                (f"-{int(hours)} hours",)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без разметки просто без тона
        return {}
    score: dict[str, int] = {}
    for tick, sent in rows:
        w = 1 if sent == "pos" else -1
        for t in _split_gpt_tickers(tick):
            if re.fullmatch(r"[A-Z0-9_]{2,12}", t):
                score[t] = score.get(t, 0) + w
    return {t: (1 if s > 0 else -1 if s < 0 else 0) for t, s in score.items()}


def _gpt_tone_for_ticker(ticker: str, hours: int = 24) -> int:
    """Тон GPT-разметки по одной бумаге (для советов _advice_for)."""
    return _gpt_tone_map(hours).get(str(ticker).upper(), 0)


def _gpt_ticker_rows(hours: int = 24) -> list[dict]:
    """Красно-зелёная таблица «новости → тикеры» из РАЗМЕТКИ в БД.

    Собирается на стороне приложения из всех отмеченных новостей за окно:
    по каждой бумаге — сколько «+» и «−» новостей, итоговое направление
    (dir: up/down/flat) и сила 1–5 (сеть перевешивает одиночку). Один и
    тот же кусок новостей в GPT НЕ уходит повторно — таблица растёт из
    копилки разметки (владелец 31.12)."""
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            rows = conn.execute(
                "SELECT gpt_tickers, gpt_sentiment, gpt_note FROM news "
                "WHERE ts >= datetime('now', 'localtime', ?) "
                "AND gpt_tickers IS NOT NULL AND gpt_tickers != '' "
                "AND gpt_sentiment IN ('pos','neg','neutral') "
                "ORDER BY id DESC", (f"-{int(hours)} hours",)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без БД просто пустая таблица
        return []
    agg: dict[str, dict] = {}
    for tick, sent, note in rows:
        s = {"pos": "pos", "neg": "neg"}.get(str(sent or ""), "neutral")
        for t in _split_gpt_tickers(tick):
            if not re.fullmatch(r"[A-Z0-9_]{2,12}", t):
                continue
            a = agg.setdefault(t, {"pos": 0, "neg": 0, "neutral": 0,
                                   "news": 0, "notes": []})
            a[s] += 1
            a["news"] += 1
            if note and note not in a["notes"] and len(a["notes"]) < 3:
                a["notes"].append(str(note))
    out = []
    for t, a in agg.items():
        net = a["pos"] - a["neg"]
        out.append({
            "ticker": t,
            "dir": "up" if net > 0 else ("down" if net < 0 else "flat"),
            "strength": min(5, max(1, abs(net) + (1 if a["news"] >= 3 else 0))),
            "pos": a["pos"], "neg": a["neg"], "news": a["news"],
            "note": " • ".join(a["notes"]),
        })
    # сверху — самые сильные движения (в любую сторону), затем остальные
    out.sort(key=lambda r: (-int(r["strength"]), r["ticker"]))
    return out


def _only_gpt_marked(items: list[dict]) -> list[dict]:
    """Оставить только новости, размеченные GPT (есть вердикт pos/neg/neutral
    с тикерами). Единый фильтр выборки направлений — тестируется отдельно."""
    return [i for i in items
            if i.get("gpt_sentiment") in ("pos", "neg", "neutral")]


@app.post("/api/news/gpt-tickers")
def news_gpt_tickers() -> dict:
    """ЕДИНСТВЕННАЯ GPT-кнопка вкладки Новости — «Разобрать свежие новости».

    Полный конвейер (владелец 31.12: «каждые 3 часа мы прогоняем все
    новости, которые собрал, через GPT; новости, которые не влияют, авто
    удаляются из ленты и памяти»): (1) в GPT уходит ТОЛЬКО новый кусок —
    новости копилки ещё без вердикта (без повторов!); (2) GPT сам
    определяет по каждой тикер(ы) MOEX и знак; (3) привязанные — в БД
    (питают таблицу, подборку направлений и автопилот), «ПУСТО» —
    стираются из ленты И из БД; (4) красно-зелёная таблица — из ВСЕЙ
    разметки за 24 ч (_gpt_tone_map)."""
    conn = create_connection(str(config.DB_PATH))
    try:
        items = news_list_unmarked(conn, limit=_CLASSIFY_BATCH)
    finally:
        conn.close()
    sent_n, classified_n, empty_n, purged_n = 0, 0, 0, 0
    if items:
        res = _run_news_gpt_classify()
        if not res.get("ok"):
            return {**res, "rows": _gpt_ticker_rows()}
        sent_n = int(res.get("total") or 0)
        classified_n = int(res.get("classified") or 0)
        empty_n = int(res.get("empty") or 0)
        purged_n = int(res.get("purged") or 0)
    rows = _gpt_ticker_rows()
    agent._log_act("gpt", f"разбор свежих новостей: в GPT ушло {sent_n} новых, "
                          f"размечено {classified_n}, мусор {empty_n} "
                          f"(стёрто {purged_n}); таблица по 24 ч: {len(rows)} бумаг")
    return {"ok": True, "sent": sent_n, "classified": classified_n,
            "empty": empty_n, "purged": purged_n, "rows": rows}


# ============================== экономика → курс рубля ==============================
# ВАЖНО: эти роуты объявлены ДО /api/news/{ticker}, иначе FastAPI съедает
# "directions"/"econ"/"direction" как имя тикера.

# Парсер макро-новостей (ЦБ РФ, РБК-Экономика, Ведомости-Финансы, Ъ-Финансы):
# сухие выжимки по темам с механикой влияния. Работает без LLM; нарратив — опционально.

@app.get("/api/news/econ")
def news_econ(hours: int = 24) -> dict:
    """Сухая выжимка экономических новостей за часы: тема + влияние на рубль."""
    return econ_digest(hours=hours)


@app.get("/api/news/directions")
def news_directions() -> dict:
    """Список готовых направлений для фильтра новостей (любой тикер тоже подходит)."""
    return {"directions": sorted(DIRECTION_KEYWORDS.keys())}


@app.get("/api/news/direction/{name}")
def news_direction(name: str, hours: int = 24) -> dict:
    """Сухая выжимка новостей ПО ЛЮБОМУ НАПРАВЛЕНИЮ: сектор (нефтегаз, банки,
    металлы, тех, ритейл, валюта, облигации), макро (econ) или любой тикер.
    Выбираете направление — новости и механика влияния перестраиваются под него.

    Вердикты GPT (v30.28): в выборку направления идут ТОЛЬКО новости,
    размеченные GPT (с тикером(ами) и знаком) — «сюда ты заливаешь все,
    что тебе разметил GPT, для своего анализа от LLM». Неразмеченные ещё
    появятся после ближайшего прогона (авто каждые 3 ч или кнопка
    «Разобрать свежие новости»); мусор («ПУСТО») стирается из БД сразу.
    """
    name = name.strip()
    digest = (econ_digest(hours=hours) if normalize_direction(name) == "econ"
              else direction_digest(name, hours=hours))
    items = digest.get("items") or []
    # v30.29 (владелец: «тут все новости, уже прошедшие через GPT с метками
    # тикеров»): дополняем свежий срез RSS копилкой GPT-разметки из БД за 48 ч
    # — размеченная новость видна в направлении, даже если ушла из лент RSS.
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            rows = conn.execute(
                "SELECT ts, source, title, link, gpt_tickers, gpt_sentiment, "
                "gpt_note FROM news "
                "WHERE gpt_sentiment IN ('pos','neg','neutral') "
                "AND ts >= datetime('now', 'localtime', '-48 hours') "
                "ORDER BY id DESC LIMIT 300").fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — без БД только свежий срез
        rows = []
    seen = {str(i.get("link") or "") for i in items}
    dir_key = str(name).strip().upper()
    for ts, source, title, link, tick, sent, note in rows:
        if str(link or "") in seen:
            continue
        # v30.30 (владелец: «все новости, прогнанные через GPT, не
        # подставляются в Направление»): раньше матчили только заголовок —
        # новость «Сбербанк повысил ставки» с разметкой «SBER» не попадала
        # в направление SBER. Теперь достаточно и совпадения ТИКЕРА из
        # разметки GPT — ради этих меток копилка и существует.
        gpt_hits = dir_key and dir_key in _split_gpt_tickers(tick)
        if gpt_hits or match_direction(str(title or ""), name):
            items.append({
                "ts": ts, "source": source, "title": title, "link": link,
                "theme": "GPT-копилка", "impact": 0,
                "tone": 1 if sent == "pos" else -1 if sent == "neg" else 0,
                "gpt_tickers": tick or "", "gpt_sentiment": sent,
                "gpt_note": note or "",
            })
    items.sort(key=lambda i: str(i.get("ts") or ""), reverse=True)
    if items:
        try:
            conn = create_connection(str(config.DB_PATH))
            try:
                gmap = news_gpt_map(conn, [str(i.get("link") or "")
                                           for i in items])
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — без БД без разметки
            gmap = {}
        for it in items:
            g = gmap.get(str(it.get("link") or ""))
            if g:
                it.update(g)
        digest["items"] = _only_gpt_marked(items)
        digest["count"] = len(digest["items"])
    return digest


@app.post("/api/news/direction/{name}/summary")
def news_direction_summary(name: str, hours: int = 24) -> dict:
    """LLM-обзор новостей по направлению (перестраивает картину под выбор)."""
    name = name.strip()
    digest = (econ_digest(hours=hours) if normalize_direction(name) == "econ"
              else direction_digest(name, hours=hours))
    if not digest.get('items',''):
        return {"summary": "За окно времени новостей по направлению не найдено.",
                "count": 0, "direction": digest.get("direction", name)}
    system = (
        "Ты — финансовый аналитик. По заголовкам новостей составь сухой обзор "
        "для частного инвестора ПО ВЫБРАННОМУ НАПРАВЛЕНИЮ: что происходит, "
        "какие факторы сейчас главные и как они обычно влияют на этот актив/сектор. "
        "Без советов покупать/продавать. 5-8 предложений по-русски."
    )
    digest.setdefault('direction', name); user = direction_summary_prompt(digest)
    try:
        raw = chat(system, user)
        from .llm_client import extract_json
        data = extract_json(raw)
        summary = str(data.get("summary") or data.get("text") or "").strip()
        if not summary:
            summary = "Модель не вернула текст обзора — см. сырые выжимки."
    except LLMError as exc:
        raise HTTPException(502, str(exc))
    return {"summary": summary, "count": digest.get('count',''), "tone": digest.get('tone',''),
            "direction": digest.get("direction", name)}


class NewsGptIn(BaseModel):
    direction: str = ""
    question: str = ""


@app.post("/api/news/gpt-analyze")
def news_gpt_analyze(body: NewsGptIn) -> dict:
    """Полноценный промпт (форма запроса) в платный GPT: новости направления +
    вопрос владельца. Ответ сохраняется в журнал advisor_qa (GPT учит модель),
    подсвеченные им ключевые слова автоматически вливаются в поиск новостей."""
    if not (gpt_advisor.available() and gpt_advisor.status().get("logged_in")):
        raise HTTPException(
            400, "GPT не подключён — открой вкладку «🧠 GPT» и нажми «Подключить GPT»")
    name = body.direction.strip() or "econ"
    digest = (econ_digest() if normalize_direction(name) == "econ"
              else direction_digest(name))
    if not digest.get("items"):
        return {"answer": "Свежих новостей по направлению нет — анализировать нечего. "
                          "Выбери другое направление или зайди позже.",
                "count": 0, "tone": 0, "direction": name,
                "keywords_added": [], "keywords_all": []}
    user = news_gpt_prompt(digest, body.question.strip())
    try:
        answer = gpt_advisor.ask(user, timeout=300)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"GPT не ответил: {exc}")
    # ответ → в обучающий журнал (локальная модель читает прошлые мнения GPT)
    conn = create_connection(str(config.DB_PATH))
    if conn is not None:
        try:
            gpt_advisor.save_qa(conn, name.upper(), user, answer, None, None)
        finally:
            conn.close()
    # самонастройка поиска: «КЛЮЧЕВЫЕ СЛОВА» из ответа → в фильтр новостей
    kws = extract_gpt_keywords(answer)
    merged = add_gpt_keywords(name, kws) if kws else []
    return {"answer": answer, "count": digest.get("count", 0),
            "tone": digest.get("tone", 0), "direction": digest.get("direction", name),
            "keywords_added": kws, "keywords_all": merged}


@app.get("/api/news/gpt-keywords")
def news_gpt_keywords() -> dict:
    """Накопленные ключевые слова от GPT: что уже добавлено в поиск по направлениям."""
    return {"keywords": load_gpt_keywords()}


@app.post("/api/news/econ/summary")
def news_econ_summary(hours: int = 24) -> dict:
    """LLM-обзор выжимки экономических новостей (сухой нарратив, JSON)."""
    digest = econ_digest(hours=hours)
    if not digest.get('items',''):
        return {"summary": "За окно времени экономических новостей не найдено.",
                "count": 0}
    system = (
        "Ты — финансовый аналитик. По заголовкам экономических новостей составь "
        "сухой обзор для частного инвестора: какие факторы сейчас двигают рубль "
        "и рынок (ставка ЦБ, нефть, санкции, мировые ЦБ). Без советов покупать/"
        "продавать. 5-8 предложений по-русски."
    )
    user = econ_summary_prompt(digest)
    try:
        raw = chat(system, user)
        from .llm_client import extract_json
        data = extract_json(raw)
        summary = str(data.get("summary") or data.get("text") or "").strip()
        if not summary:
            summary = "Модель не вернула текст обзора — см. сырые выжимки."
    except LLMError as exc:
        raise HTTPException(502, str(exc))
    return {"summary": summary, "count": digest.get('count',''), "tone": digest.get('tone',''),
            "themes": digest.get('themes','')}


@app.get("/api/news/{ticker}")
def news_by_ticker(ticker: str, hours: int = 24) -> dict:
    """Дайджест новостей по тикеру + суммарная тональность (-2..+2)."""
    items = fetch_news(feeds=_parse_feeds())
    digest, tone = digest_for_ticker(items, ticker.upper(), hours=hours)
    return {"ticker": ticker.upper(), "hours": hours, "tone": tone, "digest": digest}


# ============================== глубокий анализ (история 3 года) ==============================
# Фишка «зашёл — хочу купить доллар — смотрю историю пары за 3 года»: сезонность,
# выбросы, коридор. Ответ даёт код (числа) + опционально LLM (проговаривание).

@app.post("/api/depth/{ticker}/gpt-history")
def depth_gpt_history(ticker: str) -> dict:
    """Мнение платного GPT по 3-летней истории бумаги (кнопка на «Аналитике»).

    Собирает: карточку depth_analysis (коридор, сезонность, выбросы, годы,
    what-if, конус) + новости по бумаге + макро-ленту. Вопрос структурирован
    (build_history_question), ответ GPT строго фиксированной формы — падает
    в advisor_qa, локальная модель учится на полях КАРТИНА/ВЫБРОСЫ/ЗАДАНИЕ.
    """
    ticker = ticker.upper().strip()
    candles, src = _fetch_candles(ticker, 1095)
    stats = depth_analysis(candles)
    if stats.get("error"):
        raise HTTPException(400, f"История коротка для разбора: {stats['error']}")
    stats["ticker"] = ticker
    stats["price"] = stats.get("price")
    news_items: list[str] = []
    try:
        items = fetch_news(feeds=_parse_feeds())
        news_items, _tone = digest_for_ticker(items, ticker, hours=24)
    except Exception:  # noqa: BLE001 — новости не блокируют вопрос
        pass
    world_news: list[str] = []
    try:
        econ = econ_digest(hours=24, max_items=40)
        world_news = [f"{it.get('theme', '')}: {it.get('title', '')[:160]}"
                      for it in (econ.get("items") or [])[:5]]
    except Exception:  # noqa: BLE001
        pass
    if not (gpt_advisor.available() and gpt_advisor.status().get("logged_in")):
        raise HTTPException(400, "GPT не подключён: открой вкладку «Настройки» "
                                 "→ «Подключить GPT» и войди в Merlin.")
    question = gpt_advisor.build_history_question(ticker, stats,
                                                  news_items, world_news)
    answer = None
    for attempt in range(2):   # как в _gpt_consult: Merlin бывает занят
        try:
            answer = gpt_advisor.ask(question, timeout=240)
            break
        except RuntimeError as exc:
            if "занят" in str(exc) or attempt:
                raise HTTPException(504, f"GPT занят другим вопросом: {exc}")
            _time.sleep(20)
    if not answer:
        raise HTTPException(504, "GPT не ответил (Merlin занят или таймаут) — "
                                 "попробуй ещё раз через пару минут.")
    verdict, conf = gpt_advisor.parse_verdict(answer)
    saved = False
    try:
        conn = create_connection(str(config.DB_PATH))
        gpt_advisor.save_qa(conn, ticker, question, answer, verdict, conf)
        conn.close()
        saved = True
    except Exception as exc:  # noqa: BLE001 — журнал не роняет кнопку
        log.warning("advisor_qa (gpt-history): %s", exc)
    return {"answer": answer, "verdict": verdict, "confidence": conf,
            "saved": saved, "stats": {k: stats.get(k) for k in
                                      ("range_3y", "total_return_%", "outliers")}}


@app.get("/api/depth/{ticker}")
def depth(ticker: str, days: int = 1095, narrative: bool = True) -> dict:
    """Глубокий анализ истории: сезонность по месяцам, выбросы, коридор 3 лет.

    narrative=true — добавляет сухое текстовое резюме (код, без LLM, всегда быстро).

    Результат кэшируется на _DEPTH_TTL_S (час): повторный клик по «выбросам»
    отдаётся мгновенно, свечи и конус не пересчитываются, прогноз не дублируется.
    """
    ticker = ticker.upper().strip()
    cached = _DEPTH_CACHE.get(ticker)
    if cached and _time.time() - cached[0] < _DEPTH_TTL_S:
        stats = dict(cached[1])
    else:
        candles, source = collect_history(_fetch_candles, ticker, days=min(days, 1100))
        stats = depth_analysis(candles)
        stats["ticker"] = ticker
        stats["source"] = source
        if not stats.get("error"):
            # самокоррекция по журналу прогнозов + запись нового прогноза в журнал
            try:
                conn = create_connection(str(config.DB_PATH))
                if conn is not None:
                    try:
                        cal = calibration_for(conn, ticker)
                        if stats.get("forecast"):
                            pts = stats["forecast"].get("points") or []
                            if pts:
                                stats["forecast"]["base_price"] = float(candles[-1]["close"])
                                # переточек конуса с калибровкой (дрейф/ширина)
                                fc = forecast_cone(candles, horizon=30, fit_days=120,
                                                   band_mult=cal.get("band_mult", 1.0),
                                                   drift_scale=cal.get("drift_scale", 1.0))
                                if fc:
                                    stats["forecast"] = fc
                                record_forecast(conn, ticker, stats["forecast"],
                                                source="depth", horizon=30,
                                                fit_days=120,
                                                base_date=str(candles[-1]["ts"])[:10])
                        note = correction_note(cal)
                        if note:
                            stats["forecast_correction"] = note
                    finally:
                        conn.close()
            except Exception as exc:  # noqa: BLE001 — журнал не роняет анализ
                log.warning("forecast journal (depth %s): %s", ticker, exc)
        _DEPTH_CACHE[ticker] = (_time.time(), dict(stats))
    if narrative and not stats.get("error"):
        stats["narrative"] = narrative_text(stats)
    return stats


@app.get("/api/depth/{ticker}/llm")
def depth_llm(ticker: str, days: int = 1095) -> dict:
    """LLM-нарратив по глубокому анализу (объяснение истории человеческим языком)."""
    ticker = ticker.upper().strip()
    candles, source = collect_history(_fetch_candles, ticker, days=min(days, 1100))
    stats = depth_analysis(candles)
    stats["ticker"] = ticker
    if stats.get("error"):
        return {"narrative": stats["error"], "stats": stats}
    try:
        raw = chat(
            "Ты — финансовый аналитик. Отвечай СТРОГО JSON без текста вокруг: "
            '{"summary": "объяснение по-русски, 6-10 предложений"}. '
            "Опирайся только на данные пользователя, без советов покупать/продавать.",
            llm_narrative_prompt(stats), fmt=SUMMARY_SCHEMA)
        try:
            data = extract_json(raw)
            narrative = str(data.get("summary") or data.get("text") or "").strip()
        except LLMError:
            narrative = ""
        if not narrative:
            narrative = raw.strip() or narrative_text(stats)
    except LLMError as exc:
        raise HTTPException(502, f"Ollama недоступна, используй обычный "
                                 f"/api/depth/{ticker} (текст из кода): {exc}")
    return {"narrative": narrative, "stats": stats}


@app.get("/api/dividends/{ticker}")
def dividends_endpoint(ticker: str, ahead_days: int = 45) -> dict:
    """Дивиденды и ближайшая отсечка реестра («дивидендный гэп»).

    Двойной контур: T-Invest GetDividends (если есть токен) → открытый
    MOEX ISS → source="none". Токен не обязателен: MOEX отдаёт бесплатно.
    """
    ticker = ticker.upper().strip()
    from .dividends import dividends_info
    client = None
    if not config.demo_mode():
        try:
            client = _client()
        except Exception as exc:  # noqa: BLE001 — есть фолбэк на MOEX
            log.warning("dividends: tinkoff client недоступен: %s", exc)
    return dividends_info(ticker, client=client, ahead_days=ahead_days)


# ============================== стратегии, скоринг, бэктест ==============================
# Супер-проект (25.12): лучшее из открытых проектов Т-Инвестиций —
# слой стратегий (invest-bot), Калман (NeuroInvest), скоринг-карточки (ttb),
# бэктест-эмулятор (tinkoff-invest). Всё работает без LLM — мгновенно.

@app.get("/api/strategies/{ticker}")
def strategies_endpoint(ticker: str, days: int = 60) -> dict:
    """Голоса всех стратегий по тикеру + итоговый ансамбль-совет."""
    ticker = ticker.upper().strip()
    raw, source = _fetch_candles(ticker, days)
    ens = ensemble(raw)
    return {"ticker": ticker, "source": source, "bars": len(raw),
            "vote": ens["vote"], "score": ens["score"], "agree": ens["agree"],
            "signals": ens.get("signals", [])}


@app.get("/api/score/{ticker}")
def score_endpoint(ticker: str, days: int = 90) -> dict:
    """Скоринг-карточка инструмента (0..100) с компонентами + режим рынка."""
    ticker = ticker.upper().strip()
    raw, source = _fetch_candles(ticker, days)
    regime = _market_regime(days=90)
    card = instrument_score(raw, market_trend=regime.get("trend"))
    card.update({"ticker": ticker, "source": source, "market_regime_source": regime.get("source")})
    return card


@app.get("/api/watchlist-score")
def watchlist_score(days: int = 90) -> dict:
    """Скоринг-карточки всех тикеров ватчлиста (для дашборда одним запросом)."""
    tickers = [t.strip().upper() for t in config.WATCHLIST.split(",") if t.strip()]
    # режим рынка один на весь ватчлист: сначала IMOEX, фолбэк — композит по кэшу
    try:
        regime_trend = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001 — режим не должен ломать скоринг
        regime_trend = None
    out = []
    for t in tickers:
        try:
            raw, source = _fetch_candles(t, days)
            card = instrument_score(raw, market_trend=regime_trend)
            out.append({"ticker": t, "source": source, **card})
        except HTTPException as exc:
            out.append({"ticker": t, "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001 — один тикер не роняет ватчлист
            out.append({"ticker": t, "error": str(exc)})
    out.sort(key=lambda c: (c.get("score") is None, -(c.get("score") or 0)))
    return {"count": len(out), "scores": out}


class BacktestIn(BaseModel):
    ticker: str
    days: int = 180
    strategy: str = "sma_cross"
    fee: float = 0.003                 # комиссия за сделку (0.0005 — активный тариф)
    slippage: float = 0.0005           # проскальзывание на сделку (доля)
    risk_free_annual_pct: float = 0.0  # безрисковая ставка, % годовых (напр. LQDT)
    max_hold_bars: int | None = None   # свинг: time-stop, баров
    stop_pct: float | None = None      # свинг: стоп-лосс от входа
    take_pct: float | None = None      # свинг: тейк-профит от входа


@app.post("/api/backtest")
def backtest(body: BacktestIn) -> dict:
    """Бэктест: fee + проскальзывание, эталоны buy&hold и безрисковая ставка."""
    ticker = body.ticker.upper().strip()
    raw, source = _fetch_candles(ticker, body.days)
    result = run_backtest(raw, strategy=body.strategy,
                          fee=body.fee,
                          slippage=body.slippage,
                          risk_free_annual_pct=body.risk_free_annual_pct,
                          max_hold_bars=body.max_hold_bars,
                          stop_pct=body.stop_pct,
                          take_pct=body.take_pct)
    return {"ticker": ticker, "source": source, "bars": len(raw), **result}


@app.get("/api/styles")
def styles_summary(ticker: str, fee: float = 0.0005) -> dict:
    """Модели торговли (стили) по бумаге: свинг/моментум/позиционная/
    долгосрочная — сигнал каждой сейчас + бэктест именно её правил."""
    tk = ticker.upper().strip()
    if not tk:
        raise HTTPException(400, "Пустой тикер")
    candles, _src = _fetch_candles(tk, days=400)
    if len(candles) < 60:
        raise HTTPException(502, f"мало истории по {tk} ({len(candles)} свечей)")
    return styles.style_report(candles, fee=fee)


@app.get("/api/swing")
def swing_summary(ticker: str, days: int = 180, fee: float = 0.0005,
                  max_hold_bars: int = 3, stop_pct: float = 0.02,
                  take_pct: float = 0.03) -> dict:
    """Свинг-сводка 1–3 дня: сигналы трёх свинг-стратегий + общий вердикт +
    мини-бэктест каждой (time-stop/стоп/тейк, активный тариф 0.05% по умолчанию).

    Это отдельный режим от общего ансамбля: mean reversion на растущем рынке
    честно говорит «жди отката», а не «продавай позицию».
    Кэш 1 час — как все прогнозные панели (правило 30.12: прогнозы раз в час,
    кроме прогонов автоторговли).
    """
    tk = ticker.upper().strip()
    cache_key = f"{tk}|{days}|{fee}|{max_hold_bars}|{stop_pct}|{take_pct}"
    hit = _SWING_CACHE.get(cache_key)
    now = _time.time()
    if hit and now - hit[0] < _SWING_TTL_S:
        return hit[1]
    raw, source = _fetch_candles(tk, days)
    vote = swing_vote(raw)
    # голос дня пишется в журнал свинг-сигналов (дедуп: тикер+дата+голос)
    if vote.get("vote") in ("BUY", "SELL") and raw:
        try:
            conn = create_connection(str(config.DB_PATH))
            if conn is not None:
                try:
                    record_swing(conn, tk, vote["vote"], vote["score"],
                                 vote["signals"], float(raw[-1]["close"]))
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001 — журнал не должен ломать выдачу
            pass
    backtests = []
    for name in SWING_STRATEGIES:
        r = run_backtest(raw, strategy=name, fee=fee,
                         max_hold_bars=max_hold_bars, stop_pct=stop_pct,
                         take_pct=take_pct, risk_free_annual_pct=16.0)
        backtests.append({
            "strategy": name,
            "total_return_%": r.get("total_return_%"),
            "alpha_vs_risk_free_%": r.get("alpha_vs_risk_free_%"),
            "trades": r.get("trades"),
            "win_rate_%": r.get("win_rate_%"),
            "max_drawdown_%": r.get("max_drawdown_%"),
            "avg_hold_bars": r.get("avg_hold_bars"),
            "exit_reasons": r.get("exit_reasons"),
        })
    result = {"ticker": tk, "source": source, "bars": len(raw),
              "fee_%": round(fee * 100, 3),
              "params": {"max_hold_bars": max_hold_bars, "stop_pct": stop_pct,
                         "take_pct": take_pct},
              **vote, "backtests": backtests}
    _SWING_CACHE[cache_key] = (now, result)
    return result


@app.get("/api/swing/accuracy")
def swing_accuracy_ep() -> dict:
    """Винрейт свинг-сигналов: всего и по неделям (закрытые сигналы)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        return swing_accuracy(conn)
    finally:
        conn.close()


@app.post("/api/swing/verify")
def swing_verify_ep() -> dict:
    """Сверить открытые свинг-сигналы с фактом (вход на след. открытии, выход через 3 торговых дня)."""
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        return verify_swings(conn, lambda tk, days: _fetch_candles(tk, days)[0])
    finally:
        conn.close()


# ============================== analyze ==============================

class AnalyzeIn(BaseModel):
    ticker: str


@app.post("/api/analyze")
def analyze(body: AnalyzeIn) -> dict:
    """Полный цикл анализа: свечи + индикаторы + новости -> LLM -> риск-фильтр.

    LLM только советует: решение проходит validate() из risk_manager.py.
    Возвращает решение, вердикт риск-фильтра и список причин запрета.
    """
    ticker = body.ticker.upper().strip()
    if not ticker:
        raise HTTPException(400, "Пустой тикер")

    # 1. данные
    raw, source = _fetch_candles(ticker, days=30)
    df = calculate_indicators(pd.DataFrame(raw))
    if df.empty or len(df) < 15:
        raise HTTPException(502, f"Слишком мало свечей по {ticker} ({len(df)}), анализ невозможен")
    last = df.iloc[-1]
    price = float(last["close"])
    prev_close = float(df.iloc[-2]["close"])
    change_24h = (price / prev_close - 1) * 100 if prev_close else 0.0

    # 2. новости
    items = fetch_news(feeds=_parse_feeds())
    news_lines, tone = digest_for_ticker(items, ticker, hours=24)
    # «горячие слова»: новостные триггеры (дивиденды, санкции, допэмиссия…)
    hw = hot_words_for(items, ticker, hours=24)

    # 3. портфель и лимиты
    portfolio = _demo_portfolio_state()
    limits = _limits()

    # 4. промпт
    name = ticker
    # режим рынка («поводырь»): IMOEX → композит по кэшу → None
    regime_trend = None
    regime_source = "none"
    try:
        _reg = _market_regime(days=90)
        regime_trend = _reg.get("trend")
        regime_source = _reg.get("source", "none")
    except Exception as exc:  # noqa: BLE001 — режим не должен ломать анализ
        log.warning("market regime %s: %s", ticker, exc)
    lot = 1
    try:
        _ins = _client().get_instrument_by_ticker(ticker)
        name = _ins.get("name", ticker)
        lot = int(_ins.get("lot") or 1)
    except TinkoffError:
        pass
    context = {
        "current_datetime": datetime.now(_MSK).strftime("%Y-%m-%d %H:%M МСК"),
        "ticker": ticker, "instrument_name": name,
        "current_price": round(price, 2),
        "lot_size": lot,
        "lot_cost": round(price * lot, 2),
        "price_change_24h": round(change_24h, 2),
        "sma_10": None if pd.isna(last.get("sma_10")) else round(float(last["sma_10"]), 2),
        "ema_10": None if pd.isna(last.get("ema_10")) else round(float(last["ema_10"]), 2),
        "rsi_14": None if pd.isna(last.get("rsi_14")) else round(float(last["rsi_14"]), 2),
        "period_high": round(float(df["high"].tail(30).max()), 2),
        "period_low": round(float(df["low"].tail(30).min()), 2),
        "available_cash_rub": round(portfolio.available_cash_rub, 2),
        "max_risk_per_trade_rub": limits.max_risk_per_trade_rub,
        "max_allocation_percent": limits.max_issuer_percent,
        "min_confidence": limits.min_confidence,
        "parsed_news_list": news_lines,
        "news_tone": ("нейтральный" if tone == 0 else
                      ("позитивный" if tone > 0 else "негативный")) + f" ({tone})",
        "hot_words": hot_words_text(hw) if hw else "нет за 24 ч",
        "hot_words_score": sum(h["tone"] for h in hw) if hw else 0,
    }
    # Расширенная тех-сводка: Калман-тренд, волатильность, просадка, моментум,
    # Боллинджер + голоса стратегий (ансамбль). LLM получает готовую математику.
    try:
        summary = analysis_summary(raw)
        context["tech_summary"] = summary
        # плоские плейсхолдеры для USER_PROMPT_TEMPLATE.md
        kal = summary.get("kalman", {})
        context["kalman_trend"] = kal.get("trend", "—")
        context["kalman_strength"] = kal.get("trend_strength", "—")
        context["kalman_forecast"] = kal.get("predicted_next", "—")
        context["vol_annual"] = summary.get("volatility_annual_%", "—")
        dd = summary.get("drawdown_%", {})
        context["drawdown_current"] = dd.get("current_dd", "—")
        mom = summary.get("momentum_%", {})
        context["momentum_1d"] = mom.get("chg_1", "—")
        context["momentum_5d"] = mom.get("chg_5", "—")
        context["momentum_20d"] = mom.get("chg_20", "—")
        context["volume_ratio"] = (summary.get("volume_vs_avg") or {}).get("ratio", "—")
        context["market_regime"] = (
            f"{regime_trend} (источник: {regime_source})" if regime_trend
            else "не определён")
        atr14 = summary.get("atr_14") or {}
        context["atr_14"] = atr14.get("atr", "—")
        # рекомендуемый технический стоп по ATR: модель не должна ставить стоп «на глаз»
        s15, s2 = atr14.get("stop_long_1_5x"), atr14.get("stop_long_2x")
        context["atr_stop_recommended"] = (
            f"стоп-лосс для лонга 1.5–2 ATR: {s15}–{s2} руб (ATR(14)={atr14.get('atr')})"
            if s15 and s2 else "—")
        ens = ensemble(raw)
        context["strategies_vote"] = {k: v for k, v in ens.items() if k != "signals"}
        context["strategies_detail"] = [
            {k: s[k] for k in ("strategy", "action", "confidence", "reasons")}
            for s in ens.get("signals", [])]
        # текстовые строки для промпта: "sma_cross: BUY 62 — ..."
        context["strategies_lines"] = "\n".join(
            f"- {s['strategy']}: {s['action']} (уверенность {s['confidence']}) — "
            f"{'; '.join(s['reasons'])}" for s in ens.get("signals", []))
        context["strategies_vote_text"] = (
            f"{ens.get('vote', '—')} (баланс {ens.get('score', '—')}, "
            f"согласие {ens.get('agree', '—')})")
    except Exception as exc:  # noqa: BLE001 — сводка не должна ломать анализ
        log.warning("tech_summary %s: %s", ticker, exc)
    # Обучение локальной модели: последние мнения платного GPT по тикеру
    # (advisor_qa) подмешиваем в промпт — модель видит сильные чужие вердикты.
    try:
        conn = create_connection(str(config.DB_PATH))
        ops = gpt_advisor.recent_opinions(conn, ticker, limit=3)
        conn.close()
        if ops:
            context["gpt_opinions"] = "\n".join(
                f"- {o['ts'][:16]} GPT: {o['verdict'] or '—'} "
                f"(уверенность {o['confidence'] if o['confidence'] is not None else '—'}%) — "
                f"{(o['answer'] or '').strip()[:200]}" for o in ops)
    except Exception as exc:  # noqa: BLE001 — обучение не должно ломать анализ
        log.warning("gpt_opinions: %s", exc)
    try:
        answer = chat(load_system_prompt({"min_confidence": limits.min_confidence}),
                      build_user_prompt(context), fmt=SIGNAL_JSON_SCHEMA)
        decision = extract_json(answer)
    except LLMError as exc:
        raise HTTPException(502, str(exc))

    # 5. подстраховка слабой модели: пересчитываем Risk/Reward.
    # ВАЖНО: тикер перезаписываем ВСЕГДА — галлюцинированный тикер LLM иначе
    # ломает проверку концентрации (позиция ищется по несуществующему тикеру).
    # Базой R/R берём лимитную цену, если задана (та же логика в risk_manager).
    decision["ticker"] = ticker
    decision["_current_price"] = price
    # 31.12: размер лота — в риск-менеджер (там цена за штуку, а quantity —
    # лоты; без него риск/стоимость занижались в lot_size раз)
    decision["lot_size"] = lot
    try:
        stop, target = decision.get("stop_loss_price"), decision.get("take_profit_price")
        if stop and target:
            base = float(decision.get("limit_price") or price)
            decision["risk_reward_ratio"] = round(
                abs(float(target) - base) / abs(base - float(stop)), 2)
    except (TypeError, ValueError, ZeroDivisionError):
        pass

    # 6. жёсткий риск-фильтр
    phase_name = "TRADING"
    try:
        status = _client().get_trading_status(_client().get_instrument_by_ticker(ticker)["figi"])
        phase_name = str(status.get("trading_status", "TRADING"))
    except Exception:  # noqa: BLE001 — статус торгов не критичен
        pass
    trading_phase = TradingPhase(is_trading=phase_name == "TRADING", name=phase_name)
    risk_ok, reasons = validate(decision, portfolio, trading_phase, limits)
    decision.pop("_current_price", None)  # служебное поле — не в журнал и не в UI
    decision.pop("lot_size", None)       # тоже служебное

    # 7. журналы: llm_answers (все ответы модели + скоринг для будущей
    #    разбивки винрейта по корзинам) + deals (пропущенные фильтром)
    try:
        conn = create_connection(str(config.DB_PATH))
        try:
            signal_score = instrument_score(raw, market_trend=regime_trend).get("score")
        except Exception:  # noqa: BLE001 — скоринг не обязателен для журнала
            signal_score = None
        save_llm_answer(conn, ticker, price, answer, decision, risk_ok, reasons,
                        signal_score=signal_score)
        conn.close()
    except Exception as exc:  # noqa: BLE001 — журнал не должен ломать анализ
        log.warning("llm_answers journal: %s", exc)
    if risk_ok and str(decision.get("action", "")).upper() not in ("HOLD", "NONE", ""):
        try:
            conn = create_connection(str(config.DB_PATH))
            create_deal(conn, (ticker, datetime.now(timezone.utc).isoformat(),
                               str(decision.get("action")),
                               float(decision.get("limit_price") or price),
                               int(decision.get("quantity_lots") or 0),
                               str(decision.get("reason", ""))[:2000]))
            conn.close()
        except Exception as exc:  # noqa: BLE001 — журнал не должен ломать анализ
            log.warning("deal journal: %s", exc)

    return {
        "ticker": ticker, "source": source, "price": price,
        "context": context,
        "decision": decision,
        "risk_ok": risk_ok, "risk_reasons": reasons,
        "phase": phase_name,
        "hot_words": [{"word": h["word"], "tone": h["tone"], "title": h["title"],
                       "source": h["source"]} for h in hw],
        "sandbox": config.SANDBOX, "demo_mode": config.demo_mode(),
    }


@app.get("/api/news-impact")
def news_impact(hours: int = 24) -> dict:
    """Как свежие новости влияют на каждую открытую позицию портфеля.

    По каждой позиции: тон новостей за N часов, найденные «горячие слова»
    (с заголовками) и короткий вердикт влияния. Самые тревожные — сверху.
    """
    try:
        pf = _client().get_portfolio()
    except (TinkoffError, HTTPException) as exc:
        raise HTTPException(502, f"Портфель недоступен: {getattr(exc, 'detail', exc)}")
    positions = [p for p in pf.get("positions", []) if p.get("ticker")]
    if not positions:
        return {"hours": hours, "positions": []}
    try:
        items = fetch_news(feeds=_parse_feeds())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Новости недоступны: {exc}")
    out: list[dict] = []
    for p in positions:
        ticker = p["ticker"]
        hw = hot_words_for(items, ticker, hours=hours)
        try:
            _, tone = digest_for_ticker(items, ticker, hours=hours)
        except Exception:  # noqa: BLE001
            tone = 0
        score = sum(h["tone"] for h in hw)
        if score <= -3:
            impact = "⚠️ Негативные новости давят на позицию — риск, стоп должен быть на месте"
        elif score >= 2:
            impact = "✅ Новости поддерживают позицию — повод держать"
        elif tone < 0:
            impact = "Лёгкий негативный фон — следи за стопом"
        elif tone > 0 or score > 0:
            impact = "Позитивный фон"
        else:
            impact = "Нейтрально — значимых новостей за период нет"
        out.append({
            "ticker": ticker, "name": p.get("name", ""),
            "lots": p.get("lots"), "pnl": p.get("unrealized_pnl_rub"),
            "tone": tone, "hot_score": score, "impact": impact,
            "hot_words": [{"word": h["word"], "tone": h["tone"],
                           "title": h["title"], "source": h["source"],
                           "via": h.get("via", "")} for h in hw],
        })
    out.sort(key=lambda r: (r["hot_score"], r["tone"]))   # тревожные сверху
    return {"hours": hours, "positions": out}


# ====================== платный GPT-советник (getmerlin.in) ======================
# ИТОГ = ТРИ РАВНЫХ ГОЛОСА (владелец 28.12: вес GPT «плюс-минус», а не решает
# единолично — итог 1:1:1):  1) математика (тех-анализ/локальная модель),
# 2) ситуация на рынке + новости,  3) совет GPT (он видит оба пункта выше).
# Каждый вопрос-ответ пишется в advisor_qa и подмешивается в промпт локальной
# модели — так локальная учится на чужих сильных вердиктах.


def _market_situation_score(news_tone: int | None, regime: str | None,
                            news_count: int = 0) -> int:
    """Голос №2 «ситуация на рынке и новости» (0..100).

    50 = нейтрально. Волна 26 — голос стал чувствительнее:
    - тон новостей учитывается СИЛОЙ (tone −2..+2, а не только знак) и
      объёмом: 1 негативный заголовок весит меньше, чем 5 (до ±11 за единицу
      тона при полном наборе новостей);
    - тренд индекса учитывается СИЛОЙ (trend_strength Калмана из кэша
      market_regime): уверенный downtrend отнимает до 16 пунктов, слабый — 8.
    Математика может говорить «покупай», но негативный фон должен тянуть
    итог вниз — это самостоятельный голос, а не примесь к технике."""
    s = 50.0
    if news_tone:
        # digest_for_ticker даёт ≤5 заголовков: чем их больше, тем надёжнее тон
        volume_boost = min(max(news_count, 0), 5) / 5.0
        s += news_tone * (7.0 + 4.0 * volume_boost)
    r = (regime or "").lower()
    if r and "не определён" not in r:
        try:
            info = _market_regime(days=90) or {}
            strength = min(max(float(info.get("strength") or 0.0), 0.0), 1.0)
        except Exception:  # noqa: BLE001 — режим не блокирует голос
            strength = 0.0
        if "up" in r or "рост" in r:
            s += 8.0 + 8.0 * strength
        elif "down" in r or "паден" in r:
            s -= 8.0 + 8.0 * strength
    return int(max(0, min(100, s)))

class AdvisorAskIn(BaseModel):
    ticker: str
    action: str = "HOLD"
    question: str | None = None   # свой вопрос: ЛЛМ/человек спрашивает GPT о чём угодно


@app.get("/api/advisor/status")
def advisor_status() -> dict:
    """Состояние GPT-советника: открыт ли браузер, залогинен ли, ошибки."""
    return gpt_advisor.status()


@app.post("/api/advisor/login")
def advisor_login() -> dict:
    """Открыть браузер с getmerlin.in и войти (авто из .env, иначе руками).

    Запуск в ФОНЕ: навигация + проверка Cloudflare занимают до минуты, и
    запрос-передача «Подключить GPT» не должен ждать (урок 28.12 — «в модели
    всё висит»: start держал блокировку, «Я вошёл» стоял в очереди).
    Статус открытия — /api/advisor/status."""
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    if not gpt_advisor.available():
        raise HTTPException(400, "Selenium не установлен: pip install selenium")
    threading.Thread(target=gpt_advisor.start, kwargs={"manual_ok": True},
                     daemon=True, name="gpt-advisor-start").start()
    st = gpt_advisor.status()
    st["opening"] = True
    return st


@app.post("/api/advisor/confirm")
def advisor_confirm() -> dict:
    """Владелец говорит «я вошёл» — проверяем окно и помечаем GPT готовым.

    Никаких таймеров: момент входа регулирует человек (анонимный
    «ограниченный» чат Merlin выглядит как обычный — по времени не отличить).
    """
    if not gpt_advisor.available():
        raise HTTPException(400, "Selenium не установлен: pip install selenium")
    return gpt_advisor.confirm_login()


@app.post("/api/advisor/stop")
def advisor_stop() -> dict:
    """Закрыть окно браузера советника."""
    return gpt_advisor.stop()


@app.get("/api/advisor/history")
def advisor_history(ticker: str = "", limit: int = 20, full: int = 0) -> dict:
    """Последние вопросы-ответы платного GPT (обучение локальной модели).

    full=1 — вернуть ответ ЦЕЛИКОМ (вкладка «🧠 GPT»), иначе — первые 400 символов.
    """
    conn = create_connection(str(config.DB_PATH))
    if conn is None:
        raise HTTPException(500, "нет базы")
    try:
        cut = (lambda a: a) if full else (lambda a: (a or "")[:400])
        if ticker.strip():
            rows = gpt_advisor.recent_opinions(conn, ticker.strip(), limit=limit)
        else:
            cur = conn.execute(
                "SELECT ts, ticker, question, answer, verdict, confidence "
                "FROM advisor_qa ORDER BY id DESC LIMIT ?", (int(limit),))
            rows = [{"ts": r[0], "ticker": r[1], "question": r[2],
                     "answer": cut(r[3]), "verdict": r[4],
                     "confidence": r[5]} for r in (cur.fetchall() or [])]
        return {"items": rows}
    finally:
        conn.close()


@app.get("/api/advisor/events")
def advisor_events() -> dict:
    """Живая лента советника: вопрос отправлен → ответ забран → разобран.

    Вкладка «🧠 GPT» показывает её в реальном времени — видно, что ответы
    действительно забираются из окна и анализируются."""
    return {"items": gpt_advisor.events()}


@app.post("/api/advisor/ask")
def advisor_ask(body: AdvisorAskIn) -> dict:
    """Спросить платный GPT о сделке и смешать его вердикт с локальным.

    Итоговая уверенность = 0.4*локальная + 0.6*GPT (владелец: GPT — «60% правды»).
    """
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    ticker = body.ticker.upper().strip()
    if not ticker:
        raise HTTPException(400, "Пустой тикер")
    action = body.action.upper().strip()
    if action not in ("BUY", "SELL", "HOLD"):
        raise HTTPException(400, "action: BUY / SELL / HOLD")

    st = gpt_advisor.status()
    if not st.get("logged_in"):
        raise HTTPException(400, "GPT не подключён — нажми «Подключить GPT», "
                                 "войди в окне и подтверди «Я вошёл»")

    free_q = (body.question or "").strip()
    if free_q:
        # СВОБОДНЫЙ вопрос: ЛЛМ/человек спрашивает GPT о чём угодно —
        # ответ всё равно падает в обучалку (advisor_qa → промпты локальной
        # модели), так копится «общая картина» от хорошего эксперта.
        try:
            answer = gpt_advisor.ask(free_q, timeout=180)
        except RuntimeError as exc:
            raise HTTPException(502, str(exc))
        gpt_verdict, gpt_conf = gpt_advisor.parse_verdict(answer)
        try:
            conn = create_connection(str(config.DB_PATH))
            gpt_advisor.save_qa(conn, ticker, free_q, answer, gpt_verdict, gpt_conf)
            conn.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("advisor_qa journal: %s", exc)
        return {"ticker": ticker, "action": action, "price": None,
                "local": {"verdict": None, "confidence": None},
                "gpt": {"verdict": gpt_verdict, "confidence": gpt_conf},
                "final": {"verdict": gpt_verdict, "confidence": gpt_conf,
                          "agreement": None},
                "question": free_q, "answer": answer, "source": "free"}

    # локальный контекст: цена/RSI/ансамбль стратегий/тон новостей/режим рынка
    raw, source = _fetch_candles(ticker, days=30)
    df = calculate_indicators(pd.DataFrame(raw))
    if df.empty or len(df) < 15:
        raise HTTPException(502, f"Слишком мало свечей по {ticker} ({len(df)})")
    last = df.iloc[-1]
    price = round(float(last["close"]), 2)
    rsi = None if pd.isna(last.get("rsi_14")) else round(float(last["rsi_14"]), 1)
    ma10 = (None if pd.isna(last.get("sma_10"))
            else round(float(last["sma_10"]), 2))
    day_change = month_change = volume = None
    if len(df) >= 2:
        prev = float(df.iloc[-2]["close"])
        if prev:
            day_change = round((price - prev) / prev * 100, 2)
    if len(df) >= 21:
        m = float(df.iloc[-21]["close"])
        if m:
            month_change = round((price - m) / m * 100, 2)
    if "volume" in df.columns and not pd.isna(last.get("volume")):
        volume = int(float(last["volume"]))
    try:
        ens = ensemble(raw)
        local_verdict = str(ens.get("vote", "HOLD")).upper()
        local_conf = int(ens.get("agree") or 50)
    except Exception:  # noqa: BLE001 — ансамбль не обязателен
        local_verdict, local_conf = "HOLD", 50
    news_items: list[str] = []
    tone = 0
    try:
        items = fetch_news(feeds=_parse_feeds())
        lines, tone = digest_for_ticker(items, ticker, hours=24)
        news_items = [str(x) for x in lines[:3]]
        tone_txt = ("нейтральный" if tone == 0 else
                    ("позитивный" if tone > 0 else "негативный"))
    except Exception:  # noqa: BLE001
        tone_txt = "неизвестно"
    try:
        regime = _market_regime(days=90).get("trend") or "не определён"
    except Exception:  # noqa: BLE001
        regime = "не определён"
    # позиция по этой бумаге из журнала сделок (сколько куплено и по какой)
    position_txt = "позиции в портфеле нет"
    try:
        conn = create_connection(str(config.DB_PATH))
        rows = agent_trades_list(conn, limit=200)
        conn.close()
        mine = [t for t in rows if t["ticker"] == ticker]
        lots = sum((t["lots"] if t["action"] == "BUY" else -t["lots"])
                   for t in mine)
        if lots > 0:
            buys = [(t["lots"], t["price"], int(t.get("lot_size") or 1))
                    for t in mine if t["action"] == "BUY"]
            wsum = sum(l * p for l, p, _ in buys)
            avg = round(wsum / max(sum(l for l, _, _ in buys), 1), 2)
            # 31.12: цена — за штуку, PnL = ×лоты×размер_лота (как в исполнителе)
            lot = max((ls for _, _, ls in buys), default=1)
            pnl = round((price - avg) * lots * lot, 2)
            position_txt = (f"{lots} лот(а) (лот {lot} шт.), средняя цена {avg} ₽, "
                            f"плавающий PnL {pnl:+} ₽")
        elif lots < 0:
            position_txt = f"шорт {abs(lots)} лот(а)"
    except Exception:  # noqa: BLE001 — журнал не должен ломать вопрос
        pass
    # прошлые мнения GPT по бумаге — в вопрос (GPT помнит контекст) и в ответ
    gpt_ops: list[str] = []
    try:
        conn = create_connection(str(config.DB_PATH))
        for o in gpt_advisor.recent_opinions(conn, ticker, limit=3):
            gpt_ops.append(f"{o['ts'][:10]}: {o['verdict'] or '—'} "
                           f"({o['confidence'] if o['confidence'] is not None else '—'}%) "
                           f"— {(o['answer'] or '').strip()[:150]}")
        conn.close()
    except Exception:  # noqa: BLE001
        pass

    local_ctx = {
        "price": price, "rsi": rsi if rsi is not None else "—",
        "day_change": day_change if day_change is not None else "—",
        "month_change": month_change if month_change is not None else "—",
        "volume": (f"{volume:,}".replace(",", " ") if volume else "—"),
        "ma10": ma10 if ma10 is not None else "—",
        "regime": regime, "news_tone": tone_txt, "news_items": news_items,
        "position": position_txt,
        "local_verdict": local_verdict, "local_conf": local_conf,
        "gpt_opinions": gpt_ops,
    }
    # сезонность + прогнозный конус — в вопрос тоже (каждая цифра подкреплена
    # методом: monthly_seasonality 3 года + регрессия с калибровкой журнала)
    try:
        cur_month = datetime.now().month
        row = next((r for r in (monthly_seasonality(raw).get("months") or [])
                    if r.get("month") == cur_month and r.get("years")), None)
        if row:
            local_ctx["season"] = (f"месяц {cur_month:02d}: средняя доходность "
                                   f"{row.get('avg_%')}%, таких лет {row.get('years')} "
                                   f"(винрейт {row.get('win_rate_%')}%)")
        cal = None
        try:
            _conn3 = create_connection(str(config.DB_PATH))
            cal = calibration_for(_conn3, ticker) if _conn3 else None
            _conn3.close()
        except Exception:  # noqa: BLE001
            pass
        cal = cal or {"band_mult": 1.0, "drift_scale": 1.0}
        fc = forecast_cone(raw, horizon=3, fit_days=60,
                           band_mult=cal.get("band_mult", 1.0),
                           drift_scale=cal.get("drift_scale", 1.0))
        if fc and fc.get("points"):
            p = fc["points"][-1]
            local_ctx["forecast"] = (f"центр {p['center']} ₽, коридор "
                                     f"[{p['lower']} … {p['upper']}] ₽ "
                                     f"(инерция {fc.get('trend', '—')})")
    except Exception:  # noqa: BLE001 — история не должна ломать вопрос
        pass
    question = gpt_advisor.build_question(ticker, action, local_ctx)
    try:
        answer = gpt_advisor.ask(question, timeout=150)
    except RuntimeError as exc:
        raise HTTPException(502, str(exc))
    gpt_verdict, gpt_conf = gpt_advisor.parse_verdict(answer)

    try:
        conn = create_connection(str(config.DB_PATH))
        gpt_advisor.save_qa(conn, ticker, question, answer, gpt_verdict, gpt_conf)
        conn.close()
    except Exception as exc:  # noqa: BLE001 — журнал не должен ломать ответ
        log.warning("advisor_qa journal: %s", exc)

    # ИТОГ 1:1:1 (владелец 28.12): математика + рынок/новости + GPT —
    # три равных голоса, GPT не решает единолично
    base_conf = local_conf if 0 <= local_conf <= 100 else 50
    market_conf = _market_situation_score(tone, regime)
    gpt_c = gpt_conf if gpt_conf is not None else 50
    final_conf = round((base_conf + market_conf + gpt_c) / 3)
    final_verdict = gpt_verdict or local_verdict
    agree = bool(gpt_verdict) and (
        gpt_verdict == local_verdict or
        {gpt_verdict, local_verdict} <= {"HOLD"} or
        (action == "BUY" and "SELL" not in {gpt_verdict, local_verdict}) or
        (action == "SELL" and "BUY" not in {gpt_verdict, local_verdict}))
    return {
        "ticker": ticker, "action": action, "price": price,
        "local": {"verdict": local_verdict, "confidence": local_conf},
        "market": {"confidence": market_conf,
                   "news_tone": tone, "regime": regime},
        "gpt": {"verdict": gpt_verdict, "confidence": gpt_conf},
        "final": {"verdict": final_verdict, "confidence": final_conf,
                  "agreement": agree},
        "question": question, "answer": answer, "source": source,
    }


class AdvisorFetchIn(BaseModel):
    ticker: str = ""
    question: str | None = None   # если не передан — берём последний заданный


@app.post("/api/advisor/fetch-answer")
def advisor_fetch_answer(body: AdvisorFetchIn | None = None) -> dict:
    """Кнопка «📥 Забрать ответ»: прочитать последнюю реплику из окна GPT.

    Если авто-ловушка ответа капризнула (GPT думал дольше таймаута, вкладка
    перезагрузилась) — владелец забирает ответ руками, и он ВСЁ РАВНО оседает
    в журнале advisor_qa: история мнений не теряется.
    """
    if not config.GPT_ADVISOR_ENABLED:
        raise HTTPException(400, "GPT-советник выключен (GPT_ADVISOR_ENABLED)")
    try:
        answer = gpt_advisor.fetch_answer()
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))
    question = (body.question if body and body.question else None) \
        or gpt_advisor.last_question()
    ticker = (body.ticker if body else "ОБЩИЙ").upper().strip() or "ОБЩИЙ"
    verdict, conf = gpt_advisor.parse_verdict(answer)
    saved = False
    if question and verdict:
        try:
            conn = create_connection(str(config.DB_PATH))
            gpt_advisor.save_qa(conn, ticker, question, answer, verdict, conf)
            conn.close()
            saved = True
        except Exception as exc:  # noqa: BLE001 — журнал не должен ронять кнопку
            log.warning("advisor_qa journal (fetch): %s", exc)
    return {"answer": answer, "verdict": verdict, "confidence": conf,
            "question": question, "saved": saved}


@app.get("/api/tax")
def tax_overview() -> dict:
    """Вкладка «Налоги»: НДФЛ с реализованной прибыли по журналам сделок.

    Разбивка по годам + итог. Прибыль берётся из закрытых продаж
    (agent_trades, поле pnl против средней цены покупки). Налог — оценка
    по прогрессивной шкале; удерживает сам брокер.
    """
    conn = create_connection(str(config.DB_PATH))
    try:
        trades = agent_trades_list(conn, limit=100000)
    finally:
        conn.close()
    out = tax_summary(trades)
    out["current_rate"] = ndfl_rate(0.0)
    return out


@app.post("/api/tax/estimate")
def tax_estimate(body: dict | None = None) -> dict:
    """Калькулятор: сколько останется с прибыли gain_rub после НДФЛ.

    annual_base — уже заработанное в этом году (для прогрессии), по умолчанию
    берётся реализованная прибыль текущего года из журналов.
    """
    body = body or {}
    try:
        gain = float(body.get("gain_rub") or 0.0)
    except (TypeError, ValueError):
        raise HTTPException(400, "gain_rub должен быть числом (руб)")
    annual_base = body.get("annual_base")
    if annual_base is None:
        conn = create_connection(str(config.DB_PATH))
        try:
            trades = agent_trades_list(conn, limit=100000)
        finally:
            conn.close()
        cur_year = datetime.now(_MSK).strftime("%Y")
        annual_base = sum(
            float(t.get("pnl") or 0.0) for t in trades
            if str(t.get("action")).upper() == "SELL"
            and str(t.get("ts") or "").startswith(cur_year))
    base = float(annual_base or 0.0)
    tax = ndfl_on_gain(gain, base)
    return {"gain_rub": round(gain, 2), "annual_base": round(base, 2),
            "rate": ndfl_rate(base + max(gain, 0.0)),
            "tax": tax, "net_after_tax": net_after_tax(gain, base)}


# ============================== Git-синк ==============================
# Сценарий владельца: журналы автоторговли едут через GitHub — он пушит их
# с одного ПК, агент/приложение на другом ПК делает пул, анализирует и
# отправляет разбор назад. Журналы: data/agent_log.json, agent_state.json,
# agent_activity.jsonl, gpt_events.jsonl, gpt_keywords.json.

REPO_DIR = Path(__file__).resolve().parents[1]
# Файлы-журналы для синка (gpt_chrome_profile — куки Merlin — НИКОГДА).
SYNC_FILES = ["data/agent_log.json", "data/agent_state.json",
              "data/agent_log_archive.jsonl",
              "data/agent_activity.jsonl", "data/gpt_events.jsonl",
              "data/gpt_keywords.json"]


def _git_exe() -> str:
    """git.exe: env GIT_EXE → PATH → типовые пути установки Git for Windows."""
    cand = os.environ.get("GIT_EXE") or shutil.which("git")
    if cand:
        return cand
    for p in (r"C:\Users\pmyakishev\AppData\Local\Programs\Git\cmd\git.exe",
              r"C:\Program Files\Git\cmd\git.exe",
              "/usr/bin/git", "/bin/git"):
        if os.path.exists(p):
            return p
    raise RuntimeError("git не найден: установите Git for Windows или "
                       "пропишите путь в переменной GIT_EXE (.env)")


def _git(args: list[str], timeout: float = 120.0) -> tuple[int, str]:
    """Запуск git в папке репозитория; возвращает (код, вывод+ошибки)."""
    kw: dict = {}
    if os.name == "nt":
        # Windows: без этого флага каждый вызов git.exe мигает ЧЁРНОЙ
        # консолью (жалоба владельца 29.12: «2 чёрных окна вылетают» —
        # статус/пул/пуш дёргают git по несколько раз)
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run([_git_exe(), "-C", str(REPO_DIR), *args],
                           capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", **kw)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return -1, "git не найден"
    except subprocess.TimeoutExpired:
        return -1, f"git timeout: {args}"


def _git_or_400(args: list[str]) -> str:
    code, out = _git(args)
    if code != 0:
        raise HTTPException(400, f"git {' '.join(args)}: {out}")
    return out


def _git_journals_add() -> None:
    """Стейджит только журналы-файлы, которые реально есть на диске."""
    existing = [f for f in SYNC_FILES if (REPO_DIR / f).exists()]
    if existing:
        _git(["add", "--", *existing])


@app.get("/api/git/status")
def git_status() -> dict:
    """Статус синка: ветка, отставание/опережение от GitHub, грязные файлы."""
    out: dict = {"repo_dir": str(REPO_DIR), "ok": False}
    try:
        branch = _git_or_400(["rev-parse", "--abbrev-ref", "HEAD"]).strip()
        code_ab, ab = _git(["rev-list", "--left-right", "--count",
                            "HEAD...@{upstream}"])
        ahead = behind = None
        if code_ab == 0:
            parts = ab.split()
            if len(parts) == 2:
                ahead, behind = int(parts[0]), int(parts[1])
        _, last_commit = _git(["log", "-1", "--format=%h %ad %s",
                               "--date=format:%d.%m %H:%M"])
        _, dirty = _git(["status", "--porcelain"])
        out.update(ok=True, branch=branch, ahead=ahead, behind=behind,
                   last_commit=last_commit,
                   dirty=[d[3:] for d in dirty.splitlines() if d.strip()],
                   git=_git_exe())
    except HTTPException as exc:
        out["error"] = str(exc.detail)
    except Exception as exc:  # noqa: BLE001 — статус не должен ронять UI
        out["error"] = str(exc)
    return out


@app.post("/api/git/pull")
def git_pull() -> dict:
    """Пул с GitHub: забрать журналы/разборы.

    Ошибка владельца 29.12: «local changes would be overwritten by merge» —
    git НЕ ДОЛЖЕН мерджить поверх грязных журналов, и -X theirs тут не
    спасает (он решает только конфликты, а не незастейдженные правки).
    Решение: локальные журналы СНАЧАЛА коммитим (как это делает пуш),
    потом тянем. При конфликте берём удалённую версию (theirs) — на гите
    всегда самый свежий разбор владельца. Свой коммит журналов после
    успешного пула уезжает обратно на гит (best effort), чтобы связка
    локал ↔ GitHub не расходилась.
    """
    parts: list[str] = []
    _git_journals_add()
    _, staged = _git(["diff", "--cached", "--name-only"])
    if staged.strip():
        msg = f"Журналы автоторговли {datetime.now(_MSK).strftime('%d.%m %H:%M')}"
        parts.append(_git_or_400(["commit", "-m", msg]))
    parts.append(_git_or_400(["pull", "--no-rebase", "--autostash", "-X", "theirs"]))
    if staged.strip():
        code, push_out = _git(["push"])
        if code == 0 and push_out and "up-to-date" not in push_out.lower():
            parts.append(push_out)
    return {"ok": True, "log": "\n".join(p for p in parts if p)}


@app.post("/api/git/push")
def git_push() -> dict:
    """Пуш на GitHub: коммит журналов + push. Если гит просит сначала
    затянуть чужие коммиты — делает pull (своё держим: ours) и повторяет."""
    _git_journals_add()
    _, staged = _git(["diff", "--cached", "--name-only"])
    if not staged.strip():
        _, log_txt = _git(["push"])
        return {"ok": True, "log": "Журналы без изменений. Push: "
                                   + (log_txt or "нечего отправлять")}
    msg = f"Журналы автоторговли {datetime.now(_MSK).strftime('%d.%m %H:%M')}"
    commit_out = _git_or_400(["commit", "-m", msg])
    code, push_out = _git(["push"])
    if code != 0:
        # Удалённый убежал вперёд — затягиваем (своё держим), повторяем пуш
        pull_out = _git_or_400(["pull", "--no-rebase", "-X", "ours"])
        push_out = _git_or_400(["push"]) + "\n" + pull_out
    return {"ok": True, "log": f"{commit_out}\n{push_out}"}


@app.post("/api/shutdown")
def shutdown_app() -> dict:
    """Кнопка «Стоп» в шапке: аккуратно завершить процесс приложения.

    Таймер на 0.6с — чтобы успеть отдать ответ фронту до os._exit.
    Запуск обратно — ЗАПУСК.bat (или ОЛЛАМА.bat, если нужен только бэкенд).
    """
    def _bye() -> None:
        log.warning("Остановка приложения по кнопке «Стоп» (веб-интерфейс)")
        os._exit(0)
    threading.Timer(0.6, _bye).start()
    return {"ok": True, "message": "Приложение останавливается"}


@app.post("/api/git/pull-restart")
def git_pull_restart() -> dict:
    """Кнопка «⤓ Обновить» в шапке (30.12, владелец: «баты не нужны, в ярлыке
    всё должно работать»): git pull ЖУРНАЛОВ И КОДА + самоперезапуск бэкенда.

    Раньше после git pull процесс продолжал жить со старым кодом в памяти
    («я всё обновил, всё равно крутится») — приходилось дёргать батник.
    Теперь бэкенд сам: тянем гит (свои журналы коммитим, как в /api/git/pull),
    затем отложенно (2 с) поднимаем новый pythonw run.py detached-командой и
    выходим. Порт 8920 к моменту старта нового процесса уже свободен.
    Фронтенд vite перечитает код сам (hot reload), страница переподключится.
    """
    _git_journals_add()
    _, staged = _git(["diff", "--cached", "--name-only"])
    parts: list[str] = []
    msg = f"Журналы автоторговли {datetime.now(_MSK).strftime('%d.%m %H:%M')}"
    if staged.strip():
        parts.append(_git_or_400(["commit", "-m", msg]))
    # ГОНКА С ЖУРНАЛОМ (30.12, у владельца «Обновить» молча не доезжала):
    # сборщик дописывает data/*.jsonl МЕЖДУ коммитом и pull — merge падает
    # («Please commit your changes») и обновление не происходит. Повторяем:
    # докоммитить подросшие журналы и потянуть снова; с третьей попытки —
    # stash журналов (пара строк не стоит срыва обновления).
    pull_code, pull_out = _git(["pull", "--no-rebase", "-X", "ours"])
    if pull_code != 0:
        parts.append(f"ретрай pull: {pull_out}")
        _git_journals_add()
        _git(["commit", "-m", msg])
        pull_code, pull_out = _git(["pull", "--no-rebase", "-X", "ours"])
    if pull_code != 0:
        parts.append(f"pull не удался ({pull_out}) — stash журналов и обновление кода")
        _git(["stash", "push", "-m", "auto-upgrade", "--", "data"])
        pull_code, pull_out = _git(["pull", "--no-rebase", "-X", "ours"])
        if pull_code != 0:
            raise HTTPException(400, f"git pull не удался даже после stash: {pull_out}")
        _git(["stash", "pop"])   # вернём журналы — процесс всё равно перезапускается
    parts.append(pull_out)
    if staged.strip():
        code, push_out = _git(["push"])
        if code == 0 and push_out and "up-to-date" not in push_out.lower():
            parts.append(push_out)
    new_pyw = REPO_DIR / ".venv" / "scripts" / "pythonw.exe"
    if not new_pyw.exists():
        raise HTTPException(
            500, "Код обновлен, но перезапустить бэкенд не удалось: не найден "
                 f"{new_pyw}. Запусти ЗАПУСК.bat вручную.")
    # 31.12 (владелец: «Windows не удалось найти \\…», HTTP 500): раньше новый
    # бэкенд поднимала cmd /c start с ОТНОСИТЕЛЬНЫМ путём — на кириллице в пути
    # проекта («Трекер_manrep») cmd его не находил, старый процесс уже гас, а
    # новый не поднимался. Теперь pythonw стартует НАПРЯМУЮ с абсолютными
    # путями (без cmd/start — ломаться нечему): через 2 с (порт освободится)
    # он поднимет run.py рядом с собой.
    flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
             | getattr(subprocess, "DETACHED_PROCESS", 0)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    run_py = str(REPO_DIR / "run.py")
    wrapper = (
        "import subprocess, sys, time\n"
        "time.sleep(2)\n"
        f"subprocess.Popen([sys.executable, {run_py!r}], cwd={str(REPO_DIR)!r})\n"
    )
    try:
        subprocess.Popen([str(new_pyw), "-c", wrapper],
                         cwd=str(REPO_DIR), creationflags=flags, close_fds=True)
    except OSError as exc:
        raise HTTPException(
            500, f"Код обновлён, но pythonw не запустился: {exc}. "
                 f"Запусти ЗАПУСК.bat вручную — он поднимет всё заново.")
    def _bye() -> None:
        log.warning("Самоперезапуск после git pull (кнопка «Обновить»)")
        os._exit(0)
    threading.Timer(0.8, _bye).start()
    return {"ok": True,
            "message": "Обновлено с гита, бэкенд перезапускается (~5 с). "
                       "Страница переподключится сама; если бейдж версии не "
                       "поменялся — Ctrl+F5.",
            "log": "\n".join(parts)}


@app.post("/api/positions-review")
def positions_review() -> dict:
    """Полный разбор всех открытых позиций моделью: держать или продавать.

    По каждой позиции — тот же совет, что получает автопилот (LLM, при
    недоступности техника): действие, уверенность, стоп/тейк, причины,
    горячие слова. Не больше 8 позиций за раз (LLM считает по очереди).
    """
    try:
        pf = _client().get_portfolio()
    except (TinkoffError, HTTPException) as exc:
        raise HTTPException(502, f"Портфель недоступен: {getattr(exc, 'detail', exc)}")
    positions = [p for p in pf.get("positions", []) if p.get("ticker")][:8]
    if not positions:
        return {"review": []}
    try:
        regime = _market_regime(days=90).get("trend")
    except Exception:  # noqa: BLE001
        regime = None
    try:
        all_news = fetch_news(feeds=_parse_feeds())
    except Exception:  # noqa: BLE001
        all_news = []
    cash = float(pf.get("available_cash_rub") or 0.0)
    review = []
    for p in positions:
        try:
            adv = _advice_for(p["ticker"], "have", regime, all_news,
                              cash=cash, position=p)
        except Exception as exc:  # noqa: BLE001 — одна бумага не роняет разбор
            adv = {"ticker": p["ticker"], "kind": "have", "error": str(exc)}
        review.append(adv)
    return {"review": review}


@app.get("/api/deals")
def deals(limit: int = 100) -> dict:
    """Журнал решений (таблица deals в SQLite)."""
    import sqlite3
    conn = create_connection(str(config.DB_PATH))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, ticker, datetime, action, price, quantity, reason "
            "FROM deals ORDER BY id DESC LIMIT ?", (limit,))
        rows = [{"id": r[0], "ticker": r[1], "datetime": r[2], "action": r[3],
                 "price": r[4], "quantity": r[5], "reason": r[6]} for r in cur.fetchall()]
        return {"count": len(rows), "deals": rows}
    except sqlite3.Error as exc:
        raise HTTPException(500, f"Ошибка БД: {exc}")
    finally:
        conn.close()


# ============================== журнал ответов модели ==============================

@app.get("/api/llm/answers")
def llm_answers(limit: int = 50, bad_only: bool = False) -> dict:
    """Журнал ВСЕХ ответов модели (llm_answers в SQLite): сырость + решение
    + вердикт риск-фильтра. bad_only=true — только забракованные фильтром.

    Зачем: разбор ошибок слабой модели -> правка SYSTEM_PROMPT.md -> снова тест.
    """
    import json
    import sqlite3
    conn = None
    try:
        conn = create_connection(str(config.DB_PATH))
        cur = conn.cursor()
        where = "WHERE risk_ok=0" if bad_only else ""
        cur.execute(
            f"SELECT id, ticker, ts, price, raw, decision, risk_ok, risk_reasons "
            f"FROM llm_answers {where} ORDER BY id DESC LIMIT ?", (limit,))
        rows = [{"id": r[0], "ticker": r[1], "ts": r[2], "price": r[3], "raw": r[4],
                 "decision": json.loads(r[5]) if r[5] else None,
                 "risk_ok": bool(r[6]), "risk_reasons": r[7]} for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*), SUM(risk_ok) FROM llm_answers")
        total, ok = cur.fetchone()
        return {"count": len(rows), "total": total or 0,
                "ok": ok or 0, "answers": rows}
    except (sqlite3.Error, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Ошибка БД: {exc}")
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/llm/answers/export")
def llm_answers_export() -> dict:
    """Выгрузка журнала ответов модели в CSV (для Excel/обучающих датасетов)."""
    import csv
    import io
    import sqlite3
    from fastapi import Response
    conn = None
    try:
        conn = create_connection(str(config.DB_PATH))
        cur = conn.cursor()
        cur.execute("SELECT id, ticker, ts, price, decision, risk_ok, risk_reasons "
                    "FROM llm_answers ORDER BY id")
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["id", "ticker", "ts_utc", "price", "decision_json",
                    "risk_ok", "risk_reasons"])
        w.writerows(cur.fetchall())
        return Response(
            content="﻿" + buf.getvalue(),  # BOM: Excel читает UTF-8
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     "attachment; filename=llm_answers.csv"})
    except sqlite3.Error as exc:
        raise HTTPException(500, f"Ошибка БД: {exc}")
    finally:
        if conn is not None:
            conn.close()


# ============================== накопленное ==============================

# ---------------- заливка истории 3 года по всей бирже (v30.9) ----------------
# Просьба владельца: «Давай все таки всю историю скачаем за 3 года по каждому
# тикеру и будем её всё анализировать при прогоне». Объём ~1.9 млн строк
# (150–200 МБ) — в 2 ГБ влезает с запасом.
from . import candles_backfill  # noqa: E402


def _backfill_get_tickers() -> list[str]:
    """Весь рынок для заливки: ватчлист и голубой список первыми, далее все
    классы (акции → фонды → валюты → фьючерсы → облигации), БЕЗ квот."""
    head: list[str] = []
    for t in _watchlist() + [s.strip().upper() for s in CANDIDATE_UNIVERSE.split(",")
                             if s.strip()]:
        if t and t not in head:
            head.append(t)
    try:
        uni = get_universe(_client())
    except Exception as exc:  # noqa: BLE001 — справочник мог не ответить
        log.warning("backfill universe: %s — зальём то, что есть", exc)
        return head
    rank = {"share": 0, "etf": 1, "currency": 2, "future": 3, "bond": 4}
    rest = sorted((i for i in uni if i["ticker"] not in head),
                  key=lambda i: (rank.get(i["type"], 9), i["ticker"]))
    return head + [i["ticker"] for i in rest]


def _backfill_one(ticker: str) -> dict:
    """Залить один тикер: 3 года кусками через collect_history -> в копилку."""
    raw, source = collect_history(_fetch_candles, ticker, days=1095)
    _store_candles(ticker, raw, source)
    return {"ticker": ticker, "candles": len(raw), "source": source}


@app.post("/api/candles/backfill/start")
def candles_backfill_start() -> dict:
    """Запустить заливку истории (фон, вежливый темп, резюм после рестарта)."""
    return candles_backfill.start(_backfill_get_tickers, _backfill_one)


@app.get("/api/candles/backfill")
def candles_backfill_status() -> dict:
    """Прогресс заливки: сколько тикеров готово/осталось, текущий, ошибки."""
    return candles_backfill.status()


@app.post("/api/candles/backfill/stop")
def candles_backfill_stop() -> dict:
    """Остановить заливку (прогресс сохранён, продолжится с места)."""
    return candles_backfill.stop()


@app.get("/api/accuracy")
def accuracy_daily() -> dict:
    """Точность модели по дням (v30.11): снапшот один на дату.

    deals — реальные закрытые сделки (главная метрика, честный winrate с
    комиссиями); advice — гипотетический винрейт советов LLM; forecast —
    точность прогнозных панелей 5/15 дней.
    """
    hist = accuracy_mod.history()
    return {"latest": hist[-1] if hist else None, "history": hist}


@app.get("/api/collect/status")
def collect_status() -> dict:
    """Статус накопления: график сбора, сколько данных уже в БД."""
    conn = create_connection(str(config.DB_PATH))
    cur = conn.cursor()

    def count(table: str) -> int:
        try:
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            return int(cur.fetchone()[0])
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть
            conn.rollback()
            return 0

    per_ticker = []
    try:
        cur.execute(
            "SELECT ticker, COUNT(*), MIN(datetime), MAX(datetime) "
            "FROM candles GROUP BY ticker ORDER BY ticker")
        per_ticker = [
            {"ticker": r[0], "candles": r[1], "from": r[2], "to": r[3]}
            for r in cur.fetchall()]
    except Exception:  # noqa: BLE001
        conn.rollback()
    db_counts = {"candles": count("candles"), "news": count("news"),
                 "deals": count("deals")}
    try:
        market = market_candles_stats(conn)
    except Exception:  # noqa: BLE001 — таблицы может ещё не быть
        market = {"tickers": 0, "rows": 0, "last_date": ""}
    conn.close()
    return {
        "interval_min": config.COLLECT_INTERVAL_MIN,
        "watchlist": _watchlist(),
        "collecting_now": _collector_state["collecting"],
        "last_run": _collector_state["last_run"],
        "runs": _collector_state["runs"],
        "last_stats": _collector_state["last_stats"],
        "recent_errors": _collector_state["errors"][-5:],
        "market_candles": market,
        "db": db_counts,
        "candles_per_ticker": per_ticker,
    }


@app.post("/api/collect/run")
def collect_run() -> dict:
    """Ручной проход сбора (не дожидаясь таймера)."""
    stats = _collect_pass()
    _collector_state["last_run"] = datetime.now(timezone.utc).isoformat()
    _collector_state["runs"] += 1
    _collector_state["last_stats"] = stats
    return stats


def _latest_closes(conn) -> dict[str, float]:
    """Последняя цена закрытия по каждому тикеру из накопленных свечей.

    30.12: помимо старой таблицы candles (MOEX-фолбэк) смотрим копилку
    market_candles — туда оседает всё, что агент посмотрел при сканах рынка.
    """
    cur = conn.cursor()
    out: dict[str, float] = {}
    for table, col in (("candles", "datetime"), ("market_candles", "d")):
        try:
            cur.execute(f"SELECT ticker, close FROM {table} ORDER BY {col} DESC")
            for t, c in cur.fetchall():
                if t not in out and c is not None:
                    out[t] = float(c)
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть
            conn.rollback()
    return out


@app.get("/api/glossary")
def glossary_endpoint() -> dict:
    """Шпаргалка «для чайника»: что значит каждая цифра в анализе."""
    from .quant import RU_EXPLAIN
    return {"items": RU_EXPLAIN}


@app.get("/api/stats")
def stats() -> dict:
    """Анализ накопленного: как «сработали» бы решения из журнала.

    Для каждого решения сравниваем цену на момент решения с последней
    накопленной ценой закрытия: гипотетический PnL (BUY: рост цены = прибыль,
    SELL: падение = прибыль). Плюс сводка по накопленным данным.
    """
    conn = create_connection(str(config.DB_PATH))
    cur = conn.cursor()
    closes = _latest_closes(conn)
    try:
        cur.execute("SELECT ticker, datetime, action, price FROM deals ORDER BY id")
        rows = cur.fetchall()
    except Exception:  # noqa: BLE001
        conn.rollback()
        rows = []
    items = []
    wins = losses = 0
    pnls = []
    for t, dt, action, price in rows:
        action = str(action).upper()
        if t not in closes or not price or action not in ("BUY", "SELL"):
            continue
        price = float(price)
        move = (closes[t] - price) / price * 100.0
        pnl = move if action == "BUY" else -move
        wins += 1 if pnl > 0 else 0
        losses += 1 if pnl <= 0 else 0
        pnls.append(pnl)
        items.append({"ticker": t, "datetime": dt, "action": action,
                      "price": price, "current_price": closes[t],
                      "pnl_percent": round(pnl, 2)})
    conn.close()
    # винрейт самой LLM: разметка WIN/LOSS/EXPIRED по журналу llm_answers
    # (фоновая авто-сверка + разбивка по корзинам скоринга)
    llm_summary: dict = {}
    try:
        conn2 = create_connection(str(config.DB_PATH))
        if conn2 is not None:
            try:
                llm_summary = llm_winrate_summary(conn2)
            finally:
                conn2.close()
    except Exception as exc:  # noqa: BLE001 — сводка LLM не должна ломать stats
        log.warning("llm winrate summary: %s", exc)
    candles_market: dict = {"tickers": 0, "rows": 0, "last_date": ""}
    try:
        conn3 = create_connection(str(config.DB_PATH))
        if conn3 is not None:
            try:
                candles_market = market_candles_stats(conn3)
            finally:
                conn3.close()
    except Exception:  # noqa: BLE001 — копилка не должна ломать stats
        pass
    return {
        "decisions": len(rows), "evaluated": len(items),
        "wins": wins, "losses": losses,
        "win_rate": round(wins / (wins + losses) * 100, 1) if wins + losses else None,
        "avg_pnl_percent": round(sum(pnls) / len(pnls), 2) if pnls else None,
        "best": max(items, key=lambda x: x["pnl_percent"])["pnl_percent"] if items else None,
        "worst": min(items, key=lambda x: x["pnl_percent"])["pnl_percent"] if items else None,
        "llm": llm_summary,
        "candles_market": candles_market,
        "latest_closes": closes,
        "details": items,
    }
>>>>>>> Stashed changes
