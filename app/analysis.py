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


# ===================== Волна 26: MACD, паттерны, уровни, бета =====================

def macd(closes: Iterable[float], fast: int = 12, slow: int = 26,
         signal: int = 9) -> dict[str, float]:
    """MACD: EMA(fast) − EMA(slow), сигнальная EMA(signal) и гистограмма.

    Возвращает {macd, signal_line, hist, prev_hist}. hist > 0 и растёт —
    импульс вверх; пересечение нуля снизу — классический сигнал покупки.
    """
    arr = np.asarray([float(c) for c in closes], dtype=float)
    if arr.size < slow + signal:
        return {"macd": 0.0, "signal_line": 0.0, "hist": 0.0, "prev_hist": 0.0}
    ema_fast = arr[0]
    ema_slow = arr[0]
    k_f = 2.0 / (fast + 1.0)
    k_s = 2.0 / (slow + 1.0)
    macd_line = np.empty_like(arr)
    for i, v in enumerate(arr):
        ema_fast = ema_fast + k_f * (v - ema_fast)
        ema_slow = ema_slow + k_s * (v - ema_slow)
        macd_line[i] = ema_fast - ema_slow
    k_sig = 2.0 / (signal + 1.0)
    sig = macd_line[0]
    hist = np.empty_like(macd_line)
    for i, m in enumerate(macd_line):
        sig = sig + k_sig * (m - sig)
        hist[i] = m - sig
    price = float(arr[-1]) or 1.0
    return {"macd": round(float(macd_line[-1]), 4),
            "signal_line": round(float(sig), 4),
            "hist": round(float(hist[-1]) / price * 100.0, 4),   # в % цены
            "prev_hist": round(float(hist[-2]) / price * 100.0, 4)}


def candle_patterns(candles: list[dict]) -> list[str]:
    """Простые свечные паттерны на последних 2–3 свечах (по-русски, для промпта).

    Распознаём только надёжную классику с подтверждением телом/объёмом:
    бычье/медвежье поглощение, молот, падающая звезда, доджи.
    Возвращает список русских названий ([] = паттернов нет).
    """
    if len(candles) < 2:
        return []
    c1, c0 = candles[-2], candles[-1]          # c1 — предыдущая, c0 — последняя
    o0, c_0 = float(c0["open"]), float(c0["close"])
    h0, l0 = float(c0["high"]), float(c0["low"])
    o1, c_1 = float(c1["open"]), float(c1["close"])
    body0 = abs(c_0 - o0)
    range0 = max(h0 - l0, 1e-9)
    body1 = abs(c_1 - o1)
    out: list[str] = []
    # Доджи: тело < 10% диапазона — рынок в нерешительности
    if body0 < 0.1 * range0:
        out.append("доджи (нерешительность рынка)")
    # Молот: длинная нижняя тень, тело вверху диапазона, после падения
    lower_wick = min(o0, c_0) - l0
    upper_wick = h0 - max(o0, c_0)
    if body0 > 0 and lower_wick > 2 * body0 and upper_wick < body0 \
            and c_1 < o1:
        out.append("молот (отскок после падения)")
    # Падающая звезда: длинная верхняя тень после роста
    if body0 > 0 and upper_wick > 2 * body0 and lower_wick < body0 \
            and c_1 > o1:
        out.append("падающая звезда (усталость роста)")
    # Поглощение: тело последней свечи перекрывает тело предыдущей
    if body0 > body1 * 1.2 and body1 > 0:
        if c_0 > o0 and c_1 < o1 and c_0 >= o1 and o0 <= c_1:
            out.append("бычье поглощение (разворот вверх)")
        elif c_0 < o0 and c_1 > o1 and o0 >= c_1 and c_0 <= o1:
            out.append("медвежье поглощение (разворот вниз)")
    return out


def support_resistance(closes: Iterable[float], n: int = 60,
                       pivot: int = 3) -> dict[str, list[float]]:
    """Уровни поддержки/сопротивления по локальным экстремумам последних n свечей.

    Локальный минимум/максимум в окне ±pivot свечей = разворотный уровень.
    Возвращает ближайшие 2 уровня снизу (support) и сверху (resistance)
    от текущей цены. Мало данных → пустые списки.
    """
    arr = np.asarray([float(c) for c in closes], dtype=float)
    if arr.size < 2 * pivot + 3:
        return {"support": [], "resistance": []}
    w = arr[-n:]
    price = float(w[-1])
    lows, highs = [], []
    for i in range(pivot, w.size - pivot):
        win = w[i - pivot:i + pivot + 1]
        if w[i] == win.min():
            lows.append(float(w[i]))
        if w[i] == win.max():
            highs.append(float(w[i]))
    sup = sorted({round(v, 4) for v in lows if v < price}, reverse=True)[:2]
    res = sorted({round(v, 4) for v in highs if v > price})[:2]
    return {"support": sup, "resistance": res}


def beta(closes: Iterable[float], index_closes: Iterable[float]) -> float | None:
    """Бета бумаги к индексу: cov(r_i, r_m) / var(r_m) по дневным доходностям.

    beta > 1 — бумага двигается сильнее рынка (усиливает и рост, и падение);
    beta < 1 — защитная. None = мало данных или нулевая дисперсия рынка.
    """
    a = np.asarray([float(c) for c in closes], dtype=float)
    m = np.asarray([float(c) for c in index_closes], dtype=float)
    n = min(a.size, m.size)
    if n < 20:
        return None
    ra, rm = np.diff(a[-n:]) / a[-n:-1], np.diff(m[-n:]) / m[-n:-1]
    var_m = float(np.var(rm, ddof=1))   # ddof как у np.cov (иначе бета завышена)
    if var_m < 1e-12:
        return None
    return round(float(np.cov(ra, rm)[0, 1] / var_m), 2)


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
    # Волна 26: MACD, свечные паттерны и уровни — LLM видит картину целиком,
    # а не только Калман/RSI/Боллинджер
    try:
        out["macd_12_26_9"] = macd(closes)
    except Exception:
        pass
    try:
        pats = candle_patterns(candles)
        if pats:
            out["candle_patterns"] = pats
    except Exception:
        pass
    try:
        out["levels"] = support_resistance(closes)
    except Exception:
        pass
    return out
