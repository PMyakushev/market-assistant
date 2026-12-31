"""Режим рынка («поводырь») для market-assistant.

Идея: на Мосбирже большинство бумаг двигаются синхронно с индексом.
Покупать отдельную акцию, когда весь рынок по Калману идёт вниз, —
ловить «падающий нож». Этот модуль определяет режим рынка:

1. IMOEX через MOEX ISS (индексы лежат на борде SNDX, маркет index —
   НЕ shares/TQBR, там IMOEX пуст).
2. Фолбэк — композитный режим по широкому списку голубых фишек
   (голоса Калман-трендов, majority).
3. Если и этого нет — None (режим неизвестен, штраф не применяется).
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import Any

import numpy as np

from .analysis import kalman_adaptive, volatility_daily

log = logging.getLogger("market-assistant.market-regime")

# Композитные «голоса» рынка: голубые фишки основных секторов.
# Используются, когда IMOEX недоступен (нет сети / нет candles).
COMPOSITE_TICKERS = ("SBER", "LKOH", "GAZP", "GMKN", "MTSS", "ROSN", "MGNT")

IMOEX_CANDLES_URL = (
    "https://iss.moex.com/iss/engines/stock/markets/index/boards/SNDX/"
    "securities/IMOEX/candles.json"
)


def trend_from_candles(candles: list[dict]) -> str:
    """Калман-тренд по свечам: 'up' | 'down' | 'flat' (мало данных → 'flat')."""
    closes = [float(c["close"]) for c in candles if c.get("close") is not None]
    if len(closes) < 6:
        return "flat"
    return str(kalman_adaptive(closes).get("trend", "flat"))


def composite_regime(candles_by_ticker: dict[str, list[dict]]) -> str:
    """Композитный режим: большинство Калман-трендов по списку бумаг.

    Ничья/мало данных → 'flat'.
    """
    votes: Counter[str] = Counter()
    for ticker, candles in candles_by_ticker.items():
        if candles:
            votes[trend_from_candles(candles)] += 1
    if not votes:
        return "flat"
    top = votes.most_common()
    if len(top) > 1 and top[0][1] == top[1][1]:
        return "flat"  # ничья — рынок не определился
    return top[0][0]


def fetch_imoex_candles(days: int = 40, timeout: float = 10.0) -> list[dict]:
    """Свечи индекса IMOEX через MOEX ISS (board SNDX, market index).

    Возвращает [{ts, close}] (старые -> новые) или [] при любой ошибке —
    режим рынка не должен ломать анализ.
    """
    import requests
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    from datetime import datetime, timedelta

    params = {
        "interval": 24,
        "from": (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d"),
        "till": datetime.now().strftime("%Y-%m-%d"),
    }
    try:
        resp = requests.get(IMOEX_CANDLES_URL, params=params,
                            verify=False, timeout=timeout)
        data = resp.json()
        cols = data["candles"]["columns"]
        rows = data["candles"]["data"]
        idx_ts = cols.index("begin")
        idx_close = cols.index("close")
        return [{"ts": str(r[idx_ts]), "close": float(r[idx_close])} for r in rows]
    except Exception as exc:  # noqa: BLE001 — режим не обязан получаться
        log.warning("imoex candles: %s", exc)
        return []


def _closes_from_db(days: int) -> dict[str, list[dict]]:
    """Свечи из кэша SQLite (таблица candles) по COMPOSITE_TICKERS."""
    import sqlite3

    from .config import config
    out: dict[str, list[dict]] = {}
    conn = None
    try:
        conn = sqlite3.connect(str(config.DB_PATH), timeout=15)
        conn.execute("PRAGMA busy_timeout=5000")
        cur = conn.cursor()
        for ticker in COMPOSITE_TICKERS:
            cur.execute(
                "SELECT datetime, close FROM candles WHERE ticker=? "
                "ORDER BY datetime DESC LIMIT ?", (ticker, int(days) + 5))
            rows = cur.fetchall()
            # 31.12: храним СТАРЫЕ → НОВЫЕ (анализаторы ряда ждут хронологию;
            # раньше отдавали как из БД — новые сверху — и тренд Калмана
            # считался по обращённому ряду: падающий рынок читался как рост)
            out[ticker] = [{"ts": r[0], "close": float(r[1])}
                           for r in reversed(rows)]
    except Exception as exc:  # noqa: BLE001
        log.warning("market regime db cache: %s", exc)
    finally:
        # 31.12: исключение на одном тикере не оставляет соединение открытым
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    return out


# КЭШ РЕЖИМА (волна 26): market_regime() вызывается 6+ раз за прогон
# (подборка, кабина, GPT-гейт, свинг-журнал) — без кэша каждый вызов ходит
# в MOEX ISS или перечитывает SQLite. Режим меняется медленно (дневные
# свечи), TTL 10 минут полностью безопасен.
_REGIME_TTL_S = 600.0
_REGIME_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def market_regime(days: int = 40) -> dict[str, Any]:
    """Определяет режим рынка. Приоритет: IMOEX (ISS/SNDX) → композит
    по кэшу SQLite → None.

    Возвращает {"trend": "up|down|flat|None", "source": "imoex|composite|none",
                "strength": 0..1 — сила тренда Калмана (0 = нет данных),
                "vol_%": годизованная волатильность индекса (0 = нет данных)}.

    Волна 26: strength/vol нужны голосу №2 «рынок+новости» (сильный тренд
    индекса должен весить больше слабого) и кэш 10 минут — 6+ вызовов за
    прогон не должны каждый раз стучаться в сеть.
    """
    import time as _time
    now = _time.time()
    cached = _REGIME_CACHE.get("data")
    if cached is not None and now - float(_REGIME_CACHE.get("ts") or 0) < _REGIME_TTL_S:
        return dict(cached)
    out: dict[str, Any] = {"trend": None, "source": "none",
                           "strength": 0.0, "vol_%": 0.0}
    candles = fetch_imoex_candles(days=days)
    if len(candles) >= 6:
        k = kalman_adaptive([float(c["close"]) for c in candles])
        out = {"trend": k.get("trend", "flat"), "source": "imoex",
               "strength": float(k.get("trend_strength") or 0.0),
               "vol_%": volatility_daily([float(c["close"]) for c in candles])}
    else:
        composite = composite_regime(_closes_from_db(days))
        if composite:
            out = {"trend": composite, "source": "composite",
                   "strength": 0.0, "vol_%": 0.0}
    _REGIME_CACHE["ts"] = now
    _REGIME_CACHE["data"] = out
    return dict(out)


def long_penalty_points(trend: str | None) -> float:
    """Штраф лонговому скорингу при нисходящем рынке (в пунктах 0..100).

    down → 15 пунктов; flat → 5 (осторожность); up/None → 0.
    """
    if trend == "down":
        return 15.0
    if trend == "flat":
        return 5.0
    return 0.0
