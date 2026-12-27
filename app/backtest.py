"""Бэктест стратегий market-assistant (идея эмулятора из tinkoff-invest).

Длинная позиция, без плеча. Издержки честные: комиссия (дефолт 0.3% — типовой
тариф Т-Инвестиций) + проскальзывание slippage (дефолт 0.05%: покупка дороже
open, продажа дешевле). Сигнал стратегии на закрытии свечи i исполняется по
open свечи i+1 (без заглядывания в будущее).

Возвращает метрики: доходность vs buy&hold vs безрисковая ставка (годизованная,
например LQDT), число сделок, win-rate, максимальная просадка кривой стратегии.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from .strategies import STRATEGIES, Signal

DEFAULT_FEE = 0.003        # 0.3% на сделку
DEFAULT_SLIPPAGE = 0.0005  # 0.05% проскальзывания на сделку


def run_backtest(candles: list[dict], strategy: str = "sma_cross",
                 fee: float = DEFAULT_FEE, slippage: float = DEFAULT_SLIPPAGE,
                 risk_free_annual_pct: float = 0.0, max_hold_bars: int | None = None,
                 stop_pct: float | None = None, take_pct: float | None = None,
                 **kwargs) -> dict[str, Any]:
    """Прогон стратегии по свечам (старые -> новые).

    candles: [{ts, open, high, low, close, volume}]; стратегия из
    app/strategies.STRATEGIES. Эталоны: buy&hold и безрисковая ставка
    (risk_free_annual_pct, % годовых — например доходность LQDT; 0 = не считать).

    Режим свинга (стиль «1–3 дня»):
      max_hold_bars — принудительное закрытие через N баров (time-stop);
      stop_pct      — стоп-лосс от цены входа (низ свечи задел стоп → выход;
                      гэп вниз хуже стопа → выход по open, честно);
      take_pct      — тейк-профит от цены входа (верх свечи дотянул → выход);
      стоп проверяется раньше тейка на той же свече (пессимистично).
    """
    if strategy not in STRATEGIES:
        return {"error": f"неизвестная стратегия: {strategy}. "
                         f"Доступны: {', '.join(sorted(STRATEGIES))}"}
    n = len(candles)
    if n < 35:
        return {"error": f"мало свечей для бэктеста ({n} < 35)"}

    opens = np.asarray([float(c["open"]) for c in candles], dtype=float)
    highs = np.asarray([float(c["high"]) for c in candles], dtype=float)
    lows = np.asarray([float(c["low"]) for c in candles], dtype=float)
    closes = np.asarray([float(c["close"]) for c in candles], dtype=float)
    ts = [str(c.get("ts", "")) for c in candles]

    cash = 1.0       # единица капитала
    shares = 0.0     # доля капитала в бумагах (в штуках условных)
    entry_price = 0.0
    entry_i = -1
    trades: list[dict[str, Any]] = []
    equity = np.empty(n)

    def _close(i: int, price: float, reason: str) -> None:
        nonlocal cash, shares
        px = price * (1.0 - slippage)          # продаём дешевле
        cash = shares * px * (1 - fee)
        trades[-1]["exit_ts"] = ts[i]
        trades[-1]["exit_price"] = round(px, 4)
        trades[-1]["exit_reason"] = reason
        entry_eff = entry_price / (1.0 - fee)
        exit_eff = px * (1.0 - fee)
        trades[-1]["pnl_%"] = round((exit_eff / entry_eff - 1.0) * 100, 2)
        shares = 0.0

    fn = STRATEGIES[strategy]
    for i in range(n):
        if shares > 0:
            stop_px = entry_price * (1.0 - stop_pct) if stop_pct else None
            take_px = entry_price * (1.0 + take_pct) if take_pct else None
            hold = i - entry_i
            if stop_px is not None and lows[i] <= stop_px:
                _close(i, min(opens[i], stop_px), "stop")       # гэп вниз — по open
            elif take_px is not None and highs[i] >= take_px:
                _close(i, max(opens[i], take_px), "take")       # гэп вверх — по open
            elif max_hold_bars is not None and hold >= max_hold_bars:
                _close(i, opens[i], "time")                     # time-stop: 3 дня
        # исполнение сигнала вчерашнего закрытия по сегодняшнему open (+ проскальзывание)
        if i > 0:
            prev_window = candles[:i]
            sig: Signal = fn(prev_window, **kwargs) if kwargs else fn(prev_window)
            act, conf = sig["action"], sig["confidence"]
            if act == "BUY" and shares == 0 and conf >= 55:
                price = opens[i] * (1.0 + slippage)   # купили хуже open
                shares = cash * (1 - fee) / price
                cash = 0.0
                entry_price = price
                entry_i = i
                trades.append({"ts": ts[i], "action": "BUY", "price": round(price, 4)})
            elif act == "SELL" and shares > 0 and conf >= 55:
                _close(i, opens[i], "signal")
        equity[i] = cash + shares * closes[i]

    # принудительное закрытие по последней цене
    final = equity[-1] if shares == 0 else shares * closes[-1] * (1.0 - fee)

    total_ret = (final - 1.0) * 100.0
    bh_ret = (closes[-1] / closes[0] - 1.0) * 100.0
    peak = np.maximum.accumulate(equity)
    dd = ((equity - peak) / np.where(peak == 0, 1e-9, peak)).min() * 100.0
    closed = [t for t in trades if "pnl_%" in t]
    wins = [t for t in closed if t["pnl_%"] > 0]

    # годизованная доходность (бары считаем торговыми днями: 252 в году)
    years = max(n / 252.0, 1e-9)
    ann = ((1.0 + final) / 1.0) ** (1.0 / years) - 1.0 if final > 0 else -1.0

    out: dict[str, Any] = {
        "strategy": strategy,
        "bars": n,
        "from": ts[0], "to": ts[-1],
        "total_return_%": round(total_ret, 2),
        "buy_hold_return_%": round(bh_ret, 2),
        "alpha_%": round(total_ret - bh_ret, 2),
        "max_drawdown_%": round(float(dd), 2),
        "trades": len(closed),
        "win_rate_%": round(len(wins) / len(closed) * 100, 1) if closed else None,
        "avg_hold_bars": round(sum((ts.index(t["exit_ts"]) - ts.index(t["ts"]))
                                   for t in closed) / len(closed), 1) if closed else None,
        "exit_reasons": {k: sum(1 for t in closed if t.get("exit_reason") == k)
                         for k in ("take", "stop", "time", "signal")},
        "trade_list": trades[-20:],  # последние сделки — чтобы не раздувать ответ
        "fee_per_trade_%": round(fee * 100, 3),
        "slippage_per_trade_%": round(slippage * 100, 3),
        "annualized_return_%": round(ann * 100.0, 2),
    }
    # честная alpha: минус безрисковая ставка за тот же период (напр. LQDT)
    if risk_free_annual_pct:
        rf_period = ((1.0 + risk_free_annual_pct / 100.0) ** years - 1.0) * 100.0
        out["risk_free_annual_%"] = risk_free_annual_pct
        out["alpha_vs_risk_free_%"] = round(total_ret - rf_period, 2)
    return out
