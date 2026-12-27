"""Расширенный анализ для market-assistant: фильтр Калмана + техпоказатели.

Философия (из проекта NeuroInvest, победителя идеологий «система советует —
решает человек»): сглаживаем цену фильтром Калмана, чтобы LLM видела ТРЕНД,
а не шум последней свечи; считаем волатильность/просадку/моментум и отдаём
всё это в промпт цифрами (математику делает код, не модель).

Зависимости: numpy (уже в requirements через pandas).
"""
from __future__ import annotations

import math
from typing import Any, Iterable

import numpy as np


# ============================== Фильтр Калмана ==============================

def kalman_smooth(prices: Iterable[float], q: float = 1.0, r: float = 1.0) -> np.ndarray:
    """Одномерный фильтр Калмана (модель случайного блуждания).

    prices — ряд цен (старые -> новые). q — шум процесса (чем больше, тем
    быстрее фильтр «верит» новым данным), r — шум измерений (шум биржевой цены).
    Возвращает сглаженный ряд той же длины.

    Хорошая точка входа: q=1.0, r=страничная волатильность (см. kalman_adaptive).
    """
    arr = np.asarray([float(p) for p in prices], dtype=float)
    if arr.size == 0:
        return arr
    if not np.all(np.isfinite(arr)):
        arr = np.nan_to_num(arr, nan=np.nanmean(arr))
    x = arr[0]          # оценка состояния
    p = 1.0             # ковариация оценки
    out = np.empty_like(arr)
    out[0] = x
    for i in range(1, arr.size):
        # прогноз
        p = p + q
        # коррекция
        k = p / (p + r)           # коэффициент усиления Калмана
        x = x + k * (arr[i] - x)
        p = (1 - k) * p
        out[i] = x
    return out


def kalman_adaptive(prices: Iterable[float], window: int = 20) -> dict[str, Any]:
    """Калман с адаптивным r = скользящая дисперсия цены (окно window).

    Возвращает {"smooth": [...], "trend": "up|down|flat",
                "trend_strength": float (0..1), "predicted_next": float}.
    """
    arr = np.asarray([float(p) for p in prices], dtype=float)
    if arr.size < 6:  # наклон смотрим по smooth[-1] - smooth[-6], нужно >= 6 точек
        return {"smooth": arr.tolist(), "trend": "flat", "trend_strength": 0.0,
                "predicted_next": float(arr[-1]) if arr.size else 0.0}
    # r адаптивно: дисперсия последних window цен
    sigma = float(np.std(arr[-window:])) if arr.size >= window else float(np.std(arr))
    r = max(sigma ** 2, 1e-6)
    smooth = kalman_smooth(arr, q=r * 0.1, r=r)
    # наклон сглаженного ряда за последние 5 шагов, нормированный на цену
    slope = (smooth[-1] - smooth[-6]) / max(abs(smooth[-6]), 1e-9)
    strength = min(abs(slope) * 100.0, 1.0)   # 1 п.п. на 5 шагов = сильный тренд
    if slope > 0.002:
        trend = "up"
    elif slope < -0.002:
        trend = "down"
    else:
        trend = "flat"
    return {"smooth": [round(float(v), 4) for v in smooth],
            "trend": trend,
            "trend_strength": round(strength, 3),
            "predicted_next": round(float(smooth[-1]), 4)}


# ============================== Техпоказатели ==============================

def bollinger(closes: Iterable[float], window: int = 20, k: float = 2.0) -> dict[str, float]:
    """Полосы Боллинджера: {middle, upper, lower, bandwidth (в % цены)}."""
    arr = np.asarray([float(c) for c in closes], dtype=float)
    if arr.size == 0:
        return {"middle": 0.0, "upper": 0.0, "lower": 0.0, "bandwidth": 0.0}
    w = arr[-window:] if arr.size >= window else arr
    mid = float(np.mean(w))
    sd = float(np.std(w))
    price = float(arr[-1]) or 1.0
    return {"middle": round(mid, 4),
            "upper": round(mid + k * sd, 4),
            "lower": round(mid - k * sd, 4),
            "bandwidth": round(100.0 * (2 * k * sd) / price, 2)}


def volatility_daily(closes: Iterable[float], window: int = 20) -> float:
    """Годизованная волатильность по дневным закрытиям (в %)."""
    arr = np.asarray([float(c) for c in closes], dtype=float)
    if arr.size < 3:
        return 0.0
    rets = np.diff(arr) / np.where(arr[:-1] == 0, 1e-9, arr[:-1])
    w = rets[-window:] if rets.size >= window else rets
    return round(float(np.std(w) * math.sqrt(252) * 100.0), 2)


def drawdown(closes: Iterable[float]) -> dict[str, float]:
    """Текущая просадка от максимума и максимальная просадка ряда (в %)."""
    arr = np.asarray([float(c) for c in closes], dtype=float)
    if arr.size == 0:
        return {"current_dd": 0.0, "max_dd": 0.0}
    peak = np.maximum.accumulate(arr)
    dd = (arr - peak) / np.where(peak == 0, 1e-9, peak) * 100.0
    return {"current_dd": round(float(dd[-1]), 2), "max_dd": round(float(dd.min()), 2)}


def momentum(closes: Iterable[float], periods: Iterable[int] = (1, 5, 20)) -> dict[str, float]:
    """Изменение цены за N периодов (в %). Ключи: 'chg_1', 'chg_5', 'chg_20'."""
    arr = np.asarray([float(c) for c in closes], dtype=float)
    out: dict[str, float] = {}
    for n in periods:
        key = f"chg_{n}"
        if arr.size > n:
            base = arr[-1 - n]
            out[key] = round(float((arr[-1] - base) / base * 100.0), 2) if base else 0.0
        else:
            out[key] = 0.0
    return out


def volume_anomaly(volumes: Iterable[float], window: int = 20) -> dict[str, float]:
    """Последний объём vs средний (ratio >2 = аномальный интерес)."""
    arr = np.asarray([float(v) for v in volumes], dtype=float)
    if arr.size < 2:
        return {"ratio": 1.0}
    w = arr[-window:-1] if arr.size > window else arr[:-1]
    mean = float(np.mean(w)) or 1.0
    return {"ratio": round(float(arr[-1] / mean), 2)}


def rsi(closes: Iterable[float], period: int = 14) -> float | None:
    """RSI (для сводки analysis_summary; основной — в indicators.py)."""
    arr = np.asarray([float(c) for c in closes], dtype=float)
    if arr.size < period + 1:
        return None
    delta = np.diff(arr)
    gain = np.where(delta > 0, delta, 0.0)[-period:].mean()
    loss = np.where(delta < 0, -delta, 0.0)[-period:].mean()
    if gain == 0 and loss == 0:
        # все дельты нулевые (неликвид/одинаковые закрытия) — RSI 0/0 не определён,
        # математически корректно нейтральное значение, а не «перекупленность»
        return 50.0
    if loss == 0:
        return 100.0
    rs = gain / loss
    return round(100.0 - 100.0 / (1.0 + rs), 1)


def atr(candles: list[dict], period: int = 14) -> dict[str, float]:
    """Average True Range (Wilder) + рекомендуемый технический стоп 1.5–2 ATR.

    TR = max(high-low, |high-prev_close|, |low-prev_close|); ATR — среднее TR
    за последние period свечей. Стопы — от последней цены закрытия вниз
    (для лонга): close - 1.5*ATR и close - 2*ATR. Модель в промпте получает
    готовый ориентир, а не выдумывает стоп «на глаз».
    """
    if len(candles) < 2:
        return {"atr": 0.0, "atr_%": 0.0, "stop_long_1_5x": 0.0, "stop_long_2x": 0.0}
    last = candles[-1]
    close = float(last["close"])
    trs: list[float] = []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        hi, lo, pc = float(c["high"]), float(c["low"]), float(p["close"])
        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
    w = trs[-period:] if len(trs) >= period else trs
    a = float(np.mean(w)) if w else 0.0
    return {"atr": round(a, 4),
            "atr_%": round(a / close * 100.0, 2) if close else 0.0,
            "stop_long_1_5x": round(close - 1.5 * a, 4),
            "stop_long_2x": round(close - 2.0 * a, 4)}


def analysis_summary(candles: list[dict]) -> dict[str, Any]:
    """Сводка для LLM-промпта по списку свечей [{ts, open, high, low, close, volume}].

    Возвращает компактный dict: цена, Калман-тренд, RSI, Боллинджер, волатильность,
    просадка, моментум, объём-аномалия. Ни один блок не падает на коротких данных.
    """
    closes = [c["close"] for c in candles]
    volumes = [c.get("volume", 0.0) for c in candles]
    out: dict[str, Any] = {"bars": len(candles)}
    if not closes:
        return out
    out["last_close"] = closes[-1]
    try:
        out["kalman"] = {k: v for k, v in kalman_adaptive(closes).items() if k != "smooth"}
    except Exception:
        out["kalman"] = {}
    r = rsi(closes)
    if r is not None:
        out["rsi_14"] = r
    out["bollinger_20"] = bollinger(closes)
    out["volatility_annual_%"] = volatility_daily(closes)
    out["drawdown_%"] = drawdown(closes)
    out["momentum_%"] = momentum(closes)
    out["volume_vs_avg"] = volume_anomaly(volumes)
    out["atr_14"] = atr(candles)
    return out
