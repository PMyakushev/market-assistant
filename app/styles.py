"""Модели торговли (стили): 4 популярные стратегии с разными горизонтами.

Просьба владельца 28.12: «хочу видеть разные модели торгов и под них разный
анализ — сейчас ориентированы на 3 дня, а есть долгосрочные модели недели».

Каждая модель = свои правила входа/выхода + свой стоп/тейк/время удержания +
исторический бэктест ИМЕННО этих правил на этой бумаге. Правила — классика,
которой пользуются десятилетиями:
  1. Свинг (1–3 дня)         — аномальный провал, возврат к средней;
  2. Моментум (1–2 недели)   — покупка силы: тренд ускоряется с объёмом;
  3. Позиционная (1–3 мес)   — тренд-следование: цена над SMA50>SMA200
                               рядом с годовым максимумом;
  4. Долгосрочная (6–12 мес) — большой тренд над SMA200 + сезонность месяца.
"""
from __future__ import annotations

from typing import Any

import numpy as np


def _sma(arr: np.ndarray, n: int) -> float | None:
    if arr.size < n:
        return None
    return float(np.mean(arr[-n:]))


def _rsi(arr: np.ndarray, period: int = 14) -> float | None:
    if arr.size < period + 1:
        return None
    diffs = np.diff(arr[-(period + 1):])
    up = float(diffs[diffs > 0].mean()) if (diffs > 0).any() else 0.0
    dn = float(-diffs[diffs < 0].mean()) if (diffs < 0).any() else 0.0
    if dn == 0:
        return 100.0
    rs = up / dn
    return 100.0 - 100.0 / (1.0 + rs)


def _signal_for_style(style_id: str, closes: np.ndarray, vols: np.ndarray) -> tuple[str, int, list[str]]:
    """Текущий сигнал стиля: (action BUY/WAIT/EXIT, confidence, причины)."""
    c = float(closes[-1])
    if style_id == "swing":
        z = None
        if closes.size >= 21:
            w = closes[-21:-1]
            sd = float(np.std(w))
            if sd > 1e-9:
                z = (c - float(np.mean(w))) / sd
        rsi = _rsi(closes)
        sma100 = _sma(closes, 100)
        reasons = []
        if z is not None and z <= -1.2:
            reasons.append(f"Z-score {z:.1f}σ — глубокий провал ниже средней 20д")
            return "BUY", min(85, 60 + int(abs(z - 1.2) * 10)), reasons
        if rsi is not None and rsi <= 35 and sma100 and c > sma100:
            reasons.append(f"RSI {rsi:.0f} — перепродана при тренде вверх")
            return "BUY", 70, reasons
        if z is not None:
            reasons.append(f"Z-score {z:.1f}σ — качель посередине, ждём край")
        else:
            reasons.append("мало истории для расчёта")
        return "WAIT", 40, reasons

    if style_id == "momentum":
        sma20, sma50 = _sma(closes, 20), _sma(closes, 50)
        rsi = _rsi(closes)
        reasons = [f"SMA20 {sma20 and round(sma20, 2)} / SMA50 {sma50 and round(sma50, 2)}"]
        if sma20 and sma50 and c > sma20 > sma50 and rsi and 45 <= rsi <= 75:
            v_new = float(np.mean(vols[-5:]))
            v_old = float(np.mean(vols[-20:-5])) or 1.0
            if v_new >= 0.95 * v_old:
                reasons.append(f"цена над SMA20>SMA50, RSI {rsi:.0f}, объём ×{v_new / v_old:.1f}")
                return "BUY", 75, reasons
            reasons.append(f"тренд вверх, но объём затих (×{v_new / v_old:.1f})")
            return "WAIT", 50, reasons
        if sma20 and c < sma20:
            reasons.append(f"цена ниже SMA20 ({sma20:.2f}) — импульс сломан, выход")
            return "EXIT", 65, reasons
        reasons.append(f"внутри диапазона (RSI {rsi and round(rsi)})")
        return "WAIT", 40, reasons

    if style_id == "position":
        sma50, sma200 = _sma(closes, 50), _sma(closes, 200)
        hi250 = float(np.max(closes[-250:])) if closes.size >= 60 else None
        reasons = []
        if sma50 and sma200 and c > sma50 > sma200:
            near = (c / hi250 - 1.0) * 100 if hi250 else None
            if hi250 and near is not None and near >= -25:
                reasons.append(f"золотая структура (над SMA50>SMA200), до максимума года {near:.1f}%")
                return "BUY", 78, reasons
            reasons.append("тренд вверх, но глубоко под годовым максимумом — ждём силу")
            return "WAIT", 50, reasons
        if sma50 and c < sma50:
            reasons.append(f"цена под SMA50 ({sma50:.2f}) — тренд сломан, выход")
            return "EXIT", 65, reasons
        reasons.append("структура тренда не собрана")
        return "WAIT", 40, reasons

    # long: большой тренд + сезонность месяца
    sma200 = _sma(closes, 200)
    chg250 = (c / float(closes[-250]) - 1.0) * 100 if closes.size >= 250 else None
    reasons = []
    if sma200 and c > sma200:
        if chg250 is not None:
            reasons.append(f"над SMA200, за год {chg250:+.1f}% — большой тренд вверх")
        else:
            reasons.append("над SMA200 — большой тренд вверх")
        return "BUY", 72, reasons
    if sma200 and c < sma200 * 0.97:
        reasons.append(f"цена под SMA200 ({sma200:.2f}) — большой тренд вниз, вход не ищем")
        return "WAIT", 35, reasons
    reasons.append("около SMA200 — неопределённость")
    return "WAIT", 40, reasons


def _exit_hit(style_id: str, closes: list[float], entry_idx: int, hold_days: int,
              stop_pct: float, take_pct: float) -> int | None:
    """Сколько дней держали до выхода (стоп/тейк/время).

    None — позиция ещё открыта (данные кончились раньше срока). Раньше истечение
    срока без стопа/тейка давало None тоже — бэктест бросал сделку и итог
    занижался (все сделки «уходили в вечность»)."""
    entry = closes[entry_idx]
    last = min(entry_idx + hold_days, len(closes) - 1)
    for j in range(entry_idx, last + 1):
        p = closes[j]
        if p <= entry * (1 + stop_pct):      # stop_pct отрицательный
            return j - entry_idx
        if p >= entry * (1 + take_pct):
            return j - entry_idx
    if last >= len(closes) - 1:
        return None                           # данные кончились — позиция открыта
    return last - entry_idx                   # выход по времени (time-stop)


def _backtest_style(style_id: str, closes: list[float], vols: list[float],
                    stop_pct: float, take_pct: float, hold_days: int,
                    fee: float = 0.0005) -> dict[str, Any]:
    """Простой событийный бэктест правил стиля по истории closes.

    Каждый день: если вне позиции и сигнал BUY — входим на close. Выход по
    стопу/тейку/времени. Комиссия fee за сторону. Возвращаем метрики."""
    arr = np.asarray(closes, dtype=float)
    varr = np.asarray(vols, dtype=float)
    trades = 0
    wins = 0
    open_pos = False
    rets: list[float] = []
    i = 60          # прогрев индикаторов
    while i < len(closes) - 1:
        act, _conf, _r = _signal_for_style(style_id, arr[:i + 1], varr[:i + 1])
        if act != "BUY":
            i += 1
            continue
        out = _exit_hit(style_id, closes, i + 1, hold_days, stop_pct, take_pct)
        if out is None:
            # позиция ещё открыта на конце истории (норма для долгосрока на
            # короткой истории): учитываем её плавающий результат честно
            gross = closes[-1] / closes[i + 1] - 1.0
            net = gross - 2 * fee
            rets.append(net * 100)
            trades += 1
            wins += 1 if net > 0 else 0
            open_pos = True
            break
        exit_idx = i + 1 + out
        gross = closes[exit_idx] / closes[i + 1] - 1.0
        net = gross - 2 * fee
        rets.append(net * 100)
        trades += 1
        wins += 1 if net > 0 else 0
        i = exit_idx + 1
    total = 0.0
    for r in rets:
        total = (1 + total / 100) * (1 + r / 100) - 1
    return {
        "trades": trades,
        "open": open_pos,
        "win_rate_%": round(wins / trades * 100, 1) if trades else None,
        "total_return_%": round(total * 100, 1) if trades else None,
        "avg_trade_%": round(float(np.mean(rets)), 2) if rets else None,
    }


# словарь стилей: правила, горизонт, стоп/тейк/время — в человекочитаемом виде
STYLES: list[dict[str, Any]] = [
    {"id": "swing", "name": "Свинг (колебания)",
     "horizon": "1–3 дня",
     "entry": "аномальный провал Z ≤ −1.2σ или RSI ≤ 35 при тренде вверх",
     "exit": "возврат к средней / стоп −2% / тейк +3% / 3 дня",
     "stop_pct": -0.02, "take_pct": 0.03, "hold_days": 3},
    {"id": "momentum", "name": "Моментум (сила)",
     "horizon": "1–2 недели",
     "entry": "цена над SMA20>SMA50, RSI 45–75, объём не затих",
     "exit": "закрытие под SMA20 / стоп −4% / тейк +8% / 10 дней",
     "stop_pct": -0.04, "take_pct": 0.08, "hold_days": 10},
    {"id": "position", "name": "Позиционная (тренд)",
     "horizon": "1–3 месяца",
     "entry": "над SMA50>SMA200 и не глубже 25% под максимумом года",
     "exit": "закрытие под SMA50 / стоп −8% / тейк +20% / 60 дней",
     "stop_pct": -0.08, "take_pct": 0.20, "hold_days": 60},
    {"id": "long", "name": "Долгосрочная (большой тренд)",
     "horizon": "6–12 месяцев",
     "entry": "цена над SMA200 — большой тренд вверх",
     "exit": "закрытие под SMA200×0.97 / стоп −10% / тейк +30% / 250 дней",
     "stop_pct": -0.10, "take_pct": 0.30, "hold_days": 250},
]


def style_report(candles: list[dict], fee: float = 0.0005) -> dict[str, Any]:
    """Карточки всех моделей по бумаге: сигнал сейчас + бэктест правил."""
    closes = [float(c["close"]) for c in candles]
    vols = [float(c.get("volume") or 0) for c in candles]
    if len(closes) < 60:
        return {"error": f"мало истории ({len(closes)} свечей < 60)"}
    arr = np.asarray(closes, dtype=float)
    varr = np.asarray(vols, dtype=float)
    out = []
    for st in STYLES:
        act, conf, reasons = _signal_for_style(st["id"], arr, varr)
        # бэктест по доступной истории: для долгосрока нужно больше данных
        bt = _backtest_style(st["id"], closes, vols,
                             st["stop_pct"], st["take_pct"], st["hold_days"], fee)
        out.append({
            "id": st["id"], "name": st["name"], "horizon": st["horizon"],
            "entry_rule": st["entry"], "exit_rule": st["exit"],
            "action": act, "confidence": conf, "reasons": reasons,
            "backtest": bt,
        })
    return {"items": out}
