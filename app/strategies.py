"""Слой стратегий market-assistant (паттерн из invest-bot-main).

Каждая стратегия — чистая функция от свечей, возвращает Signal(action, confidence,
reasons). Никакого IO: только numpy. Ансамбль (ensemble) сводит голоса стратегий
в один совет — идея NeuroInvest: «система подсказывает, решает человек».

Action: "BUY" | "SELL" | "HOLD". Confidence 0..100. Обязательное правило промпта
соблюдается на уровне кода: совет даётся только с аргументами из данных.
"""
from __future__ import annotations

from typing import Any, Callable

import numpy as np

from .analysis import bollinger, kalman_adaptive, macd, rsi, volatility_daily


def _as_arrays(candles: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    closes = np.asarray([float(c["close"]) for c in candles], dtype=float)
    volumes = np.asarray([float(c.get("volume", 0.0)) for c in candles], dtype=float)
    return closes, volumes


class Signal(dict):
    """Сигнал стратегии: action, confidence, reasons, strategy."""


def _sig(strategy: str, action: str, confidence: float, reasons: list[str]) -> Signal:
    conf = max(0.0, min(100.0, float(confidence)))
    # Правило ревью: «купить/продать» без аргументов запрещено -> HOLD
    if action in ("BUY", "SELL") and (not reasons or conf < 50.0):
        return Signal(strategy=strategy, action="HOLD", confidence=conf,
                      reasons=reasons + ["недостаточно аргументов для активного действия"])
    return Signal(strategy=strategy, action=action, confidence=round(conf, 1),
                  reasons=reasons)


# ----------------------------- стратегии -----------------------------

def strategy_sma_cross(candles: list[dict], fast: int = 10, slow: int = 30) -> Signal:
    """Пересечение SMA: fast выше slow и растёт — BUY; наоборот — SELL."""
    closes, _ = _as_arrays(candles)
    if closes.size < slow + 2:
        return _sig("sma_cross", "HOLD", 0, ["мало свечей"])
    sma_f = np.convolve(closes, np.ones(fast) / fast, mode="valid")
    sma_s = np.convolve(closes, np.ones(slow) / slow, mode="valid")
    f, s = sma_f[-1], sma_s[-1]
    f_prev = sma_f[-2] - closes[-2]
    s_prev = sma_s[-2] - closes[-2]
    spread = (f - s) / max(s, 1e-9) * 100  # разрыв в %
    if f > s and f_prev <= s_prev:
        return _sig("sma_cross", "BUY", 60 + min(abs(spread) * 10, 25),
                    [f"SMA{fast} пересекла SMA{slow} снизу вверх (разрыв {spread:.2f}%)"])
    if f < s and f_prev >= s_prev:
        return _sig("sma_cross", "SELL", 60 + min(abs(spread) * 10, 25),
                    [f"SMA{fast} пересекла SMA{slow} сверху вниз (разрыв {spread:.2f}%)"])
    if f > s:
        return _sig("sma_cross", "BUY", 50 + min(abs(spread) * 5, 15),
                    [f"восходящий тренд: SMA{fast} выше SMA{slow} на {spread:.2f}%"])
    if f < s:
        return _sig("sma_cross", "SELL", 50 + min(abs(spread) * 5, 15),
                    [f"нисходящий тренд: SMA{fast} ниже SMA{slow} на {abs(spread):.2f}%"])
    return _sig("sma_cross", "HOLD", 30, ["SMA совпадают"])


def strategy_rsi_extremes(candles: list[dict], period: int = 14,
                          oversold: float = 30.0, overbought: float = 70.0) -> Signal:
    """RSI-экстремумы: <30 перепроданность (BUY), >70 перекупленность (SELL)."""
    closes, _ = _as_arrays(candles)
    r = rsi(closes, period)
    if r is None:
        return _sig("rsi_extremes", "HOLD", 0, [f"мало свечей для RSI{period}"])
    if r <= oversold:
        return _sig("rsi_extremes", "BUY", 55 + (oversold - r),
                    [f"RSI={r:.0f} — зона перепроданности (≤{oversold:.0f})"])
    if r >= overbought:
        return _sig("rsi_extremes", "SELL", 55 + (r - overbought),
                    [f"RSI={r:.0f} — зона перекупленности (≥{overbought:.0f})"])
    return _sig("rsi_extremes", "HOLD", 40, [f"RSI={r:.0f} — нейтральная зона"])


def strategy_bollinger_bounce(candles: list[dict], window: int = 20) -> Signal:
    """Возврат к средней полосы Боллинджера: у нижней — BUY, у верхней — SELL."""
    closes, _ = _as_arrays(candles)
    if closes.size < window:
        return _sig("bollinger_bounce", "HOLD", 0, ["мало свечей"])
    bb = bollinger(closes, window)
    price = float(closes[-1])
    width = max(bb["upper"] - bb["lower"], 1e-9)
    pos = (price - bb["lower"]) / width  # 0..1 внутри полосы
    if pos <= 0.05:
        return _sig("bollinger_bounce", "BUY", 60,
                    [f"цена у нижней полосы Боллинджера ({bb['lower']})"])
    if pos >= 0.95:
        return _sig("bollinger_bounce", "SELL", 60,
                    [f"цена у верхней полосы Боллинджера ({bb['upper']})"])
    return _sig("bollinger_bounce", "HOLD", 35,
                [f"цена в средней зоне полосы (позиция {pos:.0%})"])


def strategy_kalman_trend(candles: list[dict]) -> Signal:
    """Тренд по фильтру Калмана (из NeuroInvest): сглаженный наклон."""
    closes, _ = _as_arrays(candles)
    if closes.size < 10:
        return _sig("kalman_trend", "HOLD", 0, ["мало свечей"])
    k = kalman_adaptive(closes)
    if k["trend"] == "up":
        return _sig("kalman_trend", "BUY", 50 + k["trend_strength"] * 40,
                    [f"Калман: восходящий тренд (сила {k['trend_strength']:.0%}), "
                     f"прогноз след. шага {k['predicted_next']}"])
    if k["trend"] == "down":
        return _sig("kalman_trend", "SELL", 50 + k["trend_strength"] * 40,
                    [f"Калман: нисходящий тренд (сила {k['trend_strength']:.0%}), "
                     f"прогноз след. шага {k['predicted_next']}"])
    return _sig("kalman_trend", "HOLD", 35,
                [f"Калман: боковик (сила {k['trend_strength']:.0%})"])


def strategy_volume_spike(candles: list[dict], window: int = 20, ratio: float = 2.0) -> Signal:
    """Аномальный объём усиливает последний ход цены (подтверждение движения)."""
    closes, volumes = _as_arrays(candles)
    if closes.size < window + 1 or volumes[-1] <= 0:
        return _sig("volume_spike", "HOLD", 0, ["мало свечей"])
    mean = float(np.mean(volumes[-window:-1])) or 1.0
    vr = float(volumes[-1] / mean)
    chg = (closes[-1] - closes[-2]) / max(closes[-2], 1e-9) * 100
    if vr >= ratio and chg > 0:
        return _sig("volume_spike", "BUY", 50 + min((vr - ratio) * 10, 25),
                    [f"объём ×{vr:.1f} к среднему подтверждает рост +{chg:.2f}%"])
    if vr >= ratio and chg < 0:
        return _sig("volume_spike", "SELL", 50 + min((vr - ratio) * 10, 25),
                    [f"объём ×{vr:.1f} к среднему подтверждает падение {chg:.2f}%"])
    return _sig("volume_spike", "HOLD", 30, [f"объём в норме (×{vr:.1f})"])


def strategy_swing_zscore(candles: list[dict], window: int = 20,
                          z_buy: float = -1.5, z_sell: float = 0.0) -> Signal:
    """Свинг на «математических колебаниях» (mean reversion, горизонт 1–3 дня).

    Покупаем статистически аномальный провал: цена ниже своей средней за
    window дней на z_buy сигм. Выходим на возврате к средней (z ≥ z_sell) —
    «колебание отработало». Тренд-фильтр не нужен: колебания есть и в боковике,
    и на падающем рынке. Стоп/тейк/лимит 3 дней задаёт бэктест/риск-фильтр.
    """
    closes, _ = _as_arrays(candles)
    if closes.size < window + 2:
        return _sig("swing_zscore", "HOLD", 0, [f"мало свечей (<{window + 2})"])
    w = closes[-window:]
    mean = float(np.mean(w))
    std = float(np.std(w))
    if std < 1e-9:
        return _sig("swing_zscore", "HOLD", 0, ["волатильность нулевая"])
    z = (float(closes[-1]) - mean) / std
    if z <= z_buy:
        return _sig("swing_zscore", "BUY", min(55 + abs(z - z_buy) * 10, 85),
                    [f"цена на {z:.1f}σ ниже средней {window}д (провал ≥ {z_buy}σ) — "
                     f"ставка на возврат колебания"])
    if z >= z_sell:
        return _sig("swing_zscore", "SELL", min(55 + max(z - z_sell, 0.5) * 10, 85),
                    [f"цена вернулась к средней (z={z:.1f} ≥ {z_sell}) — "
                     f"колебание отработано"])
    return _sig("swing_zscore", "HOLD", 35, [f"z={z:.1f}σ — внутри коридора колебания"])


def strategy_swing_pullback(candles: list[dict], rsi_period: int = 14,
                            rsi_buy: float = 35.0, rsi_sell: float = 60.0,
                            trend_n: int = 100) -> Signal:
    """Свинг «отскок в растущем»: провал RSI ≤ rsi_buy при цене выше тренда.

    Более консервативный mean reversion: дип покупаем только если долгий
    тренд вверх (close > SMA{trend_n}) — падающий нож не ловим.
    """
    closes, _ = _as_arrays(candles)
    if closes.size < max(trend_n, rsi_period + 2):
        return _sig("swing_pullback", "HOLD", 0, ["мало свечей"])
    r = rsi(closes, rsi_period)
    if r is None:
        return _sig("swing_pullback", "HOLD", 0, ["RSI не считается"])
    trend_ok = closes[-1] > float(np.mean(closes[-trend_n:]))
    if r <= rsi_buy and trend_ok:
        return _sig("swing_pullback", "BUY", min(60 + (rsi_buy - r), 80),
                    [f"RSI={r:.0f} ≤ {rsi_buy:.0f} при цене выше SMA{trend_n} — "
                     f"отскок в растущем"])
    if r >= rsi_sell:
        return _sig("swing_pullback", "SELL", 60,
                    [f"RSI={r:.0f} ≥ {rsi_sell:.0f} — импульс отработан"])
    return _sig("swing_pullback", "HOLD", 35, [f"RSI={r:.0f}, тренд "
                                               f"{'вверх' if trend_ok else 'вниз'}"])


def strategy_swing_breakout(candles: list[dict], n: int = 20,
                            vol_mult: float = 1.5) -> Signal:
    """Свинг на пробое: закрытие выше максимума n дней + объём выше среднего.

    Моментум-вход на 1–3 дня: пробой уровня с подтверждением объёмом часто
    продолжает движение 2–3 сессии. Выход — по time-stop/стопу/тейку бэктеста
    или закрытии ниже SMA{n}.
    """
    closes, volumes = _as_arrays(candles)
    if closes.size < n + 2:
        return _sig("swing_breakout", "HOLD", 0, [f"мало свечей (<{n + 2})"])
    hi_n = float(np.max(closes[-n:-1]))
    vmean = float(np.mean(volumes[-n:-1])) or 1.0
    brk = closes[-1] > hi_n
    vol_ok = volumes[-1] >= vol_mult * vmean
    if brk and vol_ok:
        return _sig("swing_breakout", "BUY", 70,
                    [f"пробой max {n}д ({hi_n:.2f}) с объёмом ×{volumes[-1] / vmean:.1f}"])
    sma = float(np.mean(closes[-n:]))
    if closes[-1] < sma * 0.99:
        return _sig("swing_breakout", "SELL", 60,
                    [f"закрытие ниже SMA{n} ({sma:.2f}) — пробой не удержался"])
    return _sig("swing_breakout", "HOLD", 30, ["внутри диапазона"])


def strategy_macd_cross(candles: list[dict]) -> Signal:
    """MACD-гистограмма (12/26/9): пересечение нуля = импульс тренда.

    Классика, которой не хватало ансамблю: hist пересёк 0 снизу вверх —
    BUY, сверху вниз — SELL; растущая гистограмма подтверждает импульс.
    """
    closes, _ = _as_arrays(candles)
    m = macd(closes)
    if m["macd"] == 0.0 and m["hist"] == 0.0 and m["prev_hist"] == 0.0 \
            and closes.size < 35:
        return _sig("macd_cross", "HOLD", 0, ["мало свечей для MACD"])
    h, h_prev = m["hist"], m["prev_hist"]
    if h > 0 and h_prev <= 0:
        return _sig("macd_cross", "BUY", 65,
                    [f"MACD-гистограмма пересекла ноль снизу вверх ({h:.2f}% цены) — "
                     f"импульс вверх"])
    if h < 0 and h_prev >= 0:
        return _sig("macd_cross", "SELL", 65,
                    [f"MACD-гистограмма пересекла ноль сверху вниз ({h:.2f}% цены) — "
                     f"импульс вниз"])
    if h > 0 and h > h_prev:
        return _sig("macd_cross", "BUY", 55,
                    [f"MACD-гистограмма выше нуля и растёт ({h:.2f}%) — импульс продолжается"])
    if h < 0 and h < h_prev:
        return _sig("macd_cross", "SELL", 55,
                    [f"MACD-гистограмма ниже нуля и падает ({h:.2f}%) — давление продолжается"])
    return _sig("macd_cross", "HOLD", 35,
                [f"MACD-гистограмма затухает ({h:.2f}% против {h_prev:.2f}% ранее)"])


SWING_STRATEGIES: dict[str, Callable[..., Signal]] = {
    "swing_zscore": strategy_swing_zscore,
    "swing_pullback": strategy_swing_pullback,
    "swing_breakout": strategy_swing_breakout,
}

STRATEGIES: dict[str, Callable[..., Signal]] = {
    "sma_cross": strategy_sma_cross,
    "rsi_extremes": strategy_rsi_extremes,
    "bollinger_bounce": strategy_bollinger_bounce,
    "kalman_trend": strategy_kalman_trend,
    "volume_spike": strategy_volume_spike,
    "macd_cross": strategy_macd_cross,
    **SWING_STRATEGIES,
}


# ----------------------------- ансамбль -----------------------------

def _vote(signals: list[Signal]) -> dict[str, Any]:
    """Взвешенный свод голосов (общий для ensemble и swing_vote)."""
    buy_w = sum(s["confidence"] for s in signals if s["action"] == "BUY")
    sell_w = sum(s["confidence"] for s in signals if s["action"] == "SELL")
    total_w = buy_w + sell_w + sum(s["confidence"] for s in signals if s["action"] == "HOLD")
    score = round((buy_w - sell_w) / max(total_w, 1e-9) * 100, 1)
    if score >= 25:
        vote = "BUY"
    elif score <= -25:
        vote = "SELL"
    else:
        vote = "HOLD"
    agree_w = buy_w if vote == "BUY" else sell_w if vote == "SELL" else \
        sum(s["confidence"] for s in signals if s["action"] == "HOLD")
    agree = round(agree_w / max(total_w, 1e-9), 2)
    return {"signals": signals, "vote": vote, "score": score, "agree": agree}


def ensemble(candles: list[dict]) -> dict[str, Any]:
    """Голоса всех стратегий -> единый совет (взвешенный по уверенности).

    Возвращает {signals: [...], vote: BUY|SELL|HOLD, score: -100..100,
                agree: 0..1 (доля согласных с итогом)}.
    score = Σ(confidence × +1 BUY / −1 SELL) / Σ(confidence) × 100.
    """
    if len(candles) < 15:
        return {"signals": [], "vote": "HOLD", "score": 0.0, "agree": 0.0,
                "error": "мало свечей (<15)"}
    # свинг-стратегии в ансамбль не входят: mean reversion по определению
    # голосует SELL на растущем рынке (ставка на откат) — это режим 1–3 дней
    # с time-stop'ом, а не общий совет; в бэктесте доступны по имени.
    signals = [fn(candles) for name, fn in STRATEGIES.items()
               if name not in SWING_STRATEGIES]
    return _vote(signals)


def swing_vote(candles: list[dict]) -> dict[str, Any]:
    """Голос трёх свинг-стратегий (режим 1–3 дня: zscore/pullback/breakout).

    Отдельный свод для свинг-кабины: mean reversion здесь и есть стратегия,
    а выход (time-stop/стоп/тейк) задаёт бэктест, не сигнал SELL.
    """
    if len(candles) < 15:
        return {"signals": [], "vote": "HOLD", "score": 0.0, "agree": 0.0,
                "error": "мало свечей (<15)"}
    return _vote([fn(candles) for fn in SWING_STRATEGIES.values()])
