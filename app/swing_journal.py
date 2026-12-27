"""Журнал свинг-сигналов: сигнал → факт → винрейт по неделям.

Каждый свод /api/swing (голос BUY/SELL) пишется в базу — один на тикер в день
(UNIQUE(ticker, sig_date, vote); HOLD не пишем: у него нет направления, которое
можно сверить). Сверка честная по правилам самого свинга:

  вход  = open первого торгового дня ПОСЛЕ сигнала (сигнал по закрытию —
          купить по следующему открытию, без заглядывания в будущее);
  выход = open через 3 торговых дня (time-stop свинга);
  WIN   — движение совпало с направлением голоса (|chg| > 0.1%);
  LOSS  — движение противоположно;
  FLAT  — движение внутри полосы ±0.1% (ни то ни другое).

По закрытым сигналам считается винрейт по неделям — это счётчик «работает ли
свинг на реальных данных», калибровка к маю.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .database import (save_swing_signal, swings_list, swings_pending,
                       update_swing_outcome)

FLAT_BAND = 0.1          # % — движение внутри полосы не WIN и не LOSS
HOLD_BARS = 3            # торговых дня удержания (time-stop свинга)


def record_swing(conn, ticker: str, vote: str, score: float,
                 signals: list[dict], base_price: float) -> int:
    """Пишет голос свинга дня (дедуп: тикер+дата+голос уже записан → скип)."""
    if vote not in ("BUY", "SELL") or base_price <= 0:
        return -1
    return save_swing_signal(
        conn, ticker.upper(), datetime.now(timezone.utc).isoformat(),
        datetime.now(timezone.utc).date().isoformat(), float(base_price),
        vote, float(score), json.dumps(signals, ensure_ascii=False))


def verify_swings(conn, fetcher) -> dict:
    """Сверяет открытые свинг-сигналы с фактом. fetcher(ticker, days) -> candles."""
    checked = 0
    closed = 0
    for s in swings_pending(conn):
        try:
            candles = fetcher(s["ticker"], 30)
        except Exception:  # noqa: BLE001 — нет свечей, пропускаем
            continue
        if len(candles) < 2:
            continue
        dates = [str(c["ts"])[:10] for c in candles]
        after = [i for i, d in enumerate(dates) if d > s["sig_date"]]
        if not after:
            continue               # факт ещё не начался
        entry_i = after[0]
        if entry_i + HOLD_BARS >= len(candles):
            continue               # 3 торговых дня ещё не прошло — ждём
        entry = float(candles[entry_i]["open"])
        if entry <= 0:
            continue
        exit_px = float(candles[entry_i + HOLD_BARS]["open"])
        chg = (exit_px / entry - 1.0) * 100.0
        if abs(chg) < FLAT_BAND:
            outcome = "FLAT"
        elif (chg > 0) == (s["vote"] == "BUY"):
            outcome = "WIN"
        else:
            outcome = "LOSS"
        update_swing_outcome(conn, s["id"], outcome, round(chg, 2))
        checked += 1
        if outcome != "FLAT":
            closed += 1
    return {"checked": checked, "closed": closed}


def swing_accuracy(conn, limit: int = 500) -> dict:
    """Винрейт закрытых свинг-сигналов: всего и по неделям (ISO-неделя)."""
    weeks: dict[str, dict] = {}
    tot = {"n": 0, "win": 0, "loss": 0}
    for s in swings_list(conn, limit=limit):
        if not s["outcome"] or s["outcome"] in ("FLAT", "PENDING"):
            continue
        try:
            wk = datetime.fromisoformat(s["ts"][:10]).isocalendar()
            key = f"{wk[0]}-W{wk[1]:02d}"
        except ValueError:
            continue
        w = weeks.setdefault(key, {"n": 0, "win": 0, "loss": 0, "chg_sum": 0.0})
        w["n"] += 1
        w["chg_sum"] += s["fact_chg_pct"] or 0.0
        tot["n"] += 1
        if s["outcome"] == "WIN":
            w["win"] += 1
            tot["win"] += 1
        else:
            w["loss"] += 1
            tot["loss"] += 1
    out_weeks = []
    for key in sorted(weeks):
        w = weeks[key]
        out_weeks.append({
            "week": key, "n": w["n"], "win": w["win"], "loss": w["loss"],
            "win_rate_%": round(100.0 * w["win"] / w["n"], 1),
            "avg_chg_%": round(w["chg_sum"] / w["n"], 2),
        })
    return {
        "total": {
            "n": tot["n"],
            "win": tot["win"], "loss": tot["loss"],
            "win_rate_%": round(100.0 * tot["win"] / tot["n"], 1) if tot["n"] else None,
        },
        "pending": len(swings_pending(conn)),   # записаны, но 3 дня ещё не прошли
        "weeks": out_weeks,
    }
