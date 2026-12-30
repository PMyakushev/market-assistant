"""Скоринг-карточка инструмента (фишка дашборда из tinkoff-trading-bot).

Сводит техсостояние бумаги к оценке 0..100 и понятным компонентам —
быстрый взгляд на ватчлист без запуска LLM. Это НЕ сигнал «покупать»:
карточка показывает техническое состояние; решение — за человеком и LLM-ревью.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from .analysis import beta, bollinger, drawdown, momentum, rsi, volatility_daily
from .market_regime import long_penalty_points
from .strategies import ensemble


def instrument_score(candles: list[dict], market_trend: str | None = None,
                     index_closes: list[float] | None = None) -> dict[str, Any]:
    """Оценка 0..100 + компоненты. 50 = нейтрально; >65 технически сильна;
    <35 технически слаба. Компоненты с весами:

    - тренд (ансамбль-скор −100..100 → 0..100), вес 35%
    - RSI (перекупленность/перепроданность), вес 20%
    - моментум 5 дней (±5% → 0..100), вес 20%
    - положение в полосах Боллинджера, вес 15%
    - просадка от пика (меньше — лучше), вес 10%

    market_trend — режим рынка («поводырь», IMOEX или композит): при 'down'
    из итога вычитается 15 пунктов, при 'flat' — 5 (защита от «падающих ножей»:
    не покупать отдельную бумагу, когда весь рынок идёт вниз).
    """
    closes = [float(c["close"]) for c in candles]
    if len(closes) < 35:
        return {"score": None, "verdict": "мало данных", "components": {},
                "bars": len(candles)}
    price = closes[-1]

    ens = ensemble(candles)
    trend_0_100 = (ens["score"] + 100) / 2
    c_trend = trend_0_100

    r = rsi(closes)
    r = 50.0 if r is None else r   # None = мало данных; RSI=0 легитимен (falsy! не трогаем)
    c_rsi = (r - 50) * 2 + 50          # RSI 50 -> 50; 30 -> 10; 70 -> 90
    c_rsi = max(0.0, min(100.0, c_rsi))

    m = momentum(closes)
    chg5 = m.get("chg_5", 0.0)
    c_mom = max(0.0, min(100.0, 50 + chg5 * 10))

    bb = bollinger(closes)
    width = max(bb["upper"] - bb["lower"], 1e-9)
    pos = (price - bb["lower"]) / width          # 0..1
    # у нижней границы чуть «мягче покупка», но у верхней риск отката:
    c_bb = max(0.0, min(100.0, 100.0 - abs(pos - 0.5) * 140))

    dd = drawdown(closes)
    c_dd = max(0.0, min(100.0, 100.0 + dd["current_dd"] * 2))  # −20% → 60

    score = round(0.35 * c_trend + 0.20 * c_rsi + 0.20 * c_mom
                  + 0.15 * c_bb + 0.10 * c_dd, 1)
    penalty = long_penalty_points(market_trend)
    # Волна 26: бета-усиление штрафа. Бумага с beta > 1 на падающем рынке
    # падает сильнее индекса — «защитная» beta < 1 штрафуется мягче.
    if penalty and index_closes:
        try:
            b = beta(closes, index_closes)
        except Exception:  # noqa: BLE001 — бета не должна ломать карточку
            b = None
        if b is not None:
            penalty = round(penalty * max(0.6, min(1.4, b)), 1)
    if penalty:
        score = round(max(0.0, score - penalty), 1)
    if score >= 65:
        verdict = "технически сильна"
    elif score <= 35:
        verdict = "технически слаба"
    else:
        verdict = "нейтрально"

    return {
        "score": score,
        "verdict": verdict,
        "market_regime": {
            "trend": market_trend,
            "penalty_applied": penalty,
        },
        "volatility_annual_%": volatility_daily(closes),
        "components": {
            "trend": round(c_trend, 1), "rsi": round(c_rsi, 1),
            "momentum": round(c_mom, 1), "bollinger": round(c_bb, 1),
            "drawdown": round(c_dd, 1),
        },
        "ensemble_vote": ens["vote"], "ensemble_score": ens["score"],
        "rsi_14": r, "momentum_%": m,
        "bars": len(candles),
    }
