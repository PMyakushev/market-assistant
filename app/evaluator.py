"""Авто-сверка «прогноз → факт» для журнала llm_answers.

Фоновый коллектор после каждого прохода проверяет старые сигналы LLM
(BUY/SELL со стопом и тейком) по реальным свечам из кэша SQLite:

- первая свеча ПОСЛЕ сигнала, где пробит стоп → LOSS;
- первая свеча, где пробит тейк → WIN;
- если в ОДНОЙ свече пробиты и стоп, и тейк → LOSS (консервативное
  правило риск-менеджмента: не завышаем винрейт модели);
- за horizon_days (по умолчанию 10 торговых дней) ничего не пробито
  → EXPIRED; пока не исчерпан горизонт — сигнал остаётся неразмеченным (OPEN).

Для SELL всё зеркально: стоп сверху (high >= stop → LOSS), тейк снизу
(low <= take → WIN).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

log = logging.getLogger("market-assistant.evaluator")

HORIZON_DAYS = 10  # торговых дней на достижение тейка/стопа


def _parse_decision(decision_raw: str) -> dict[str, Any] | None:
    try:
        d = json.loads(decision_raw)
        return d if isinstance(d, dict) else None
    except (json.JSONDecodeError, TypeError):
        return None


def _signal_outcome(action: str, stop: float, take: float,
                    candles_after: list[dict]) -> str | None:
    """Исход сигнала по свечам ПОСЛЕ сигнала (старые -> новые).

    Возвращает WIN/LOSS/EXPIRED или None (горизонт ещё не исчерпан).
    Свечи: [{ts, high, low, ...}].
    """
    buy = action == "BUY"
    for i, c in enumerate(candles_after):
        low = float(c.get("low") or 0.0)
        high = float(c.get("high") or 0.0)
        if not low and not high:
            continue
        if buy:
            hit_stop = low <= stop
            hit_take = high >= take
        else:
            hit_stop = high >= stop
            hit_take = low <= take
        if hit_stop and hit_take:
            return "LOSS"  # двойной пробой в одной свече — консервативно стоп
        if hit_stop:
            return "LOSS"
        if hit_take:
            return "WIN"
    if len(candles_after) >= HORIZON_DAYS:
        return "EXPIRED"
    return None  # ждём ещё: OPEN


def evaluate_pending(conn: sqlite3.Connection) -> dict[str, int]:
    """Размечает неразмеченные сигналы llm_answers по свечам из candles.

    Возвращает статистику: {evaluated, win, loss, expired, skipped}.
    """
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, ticker, ts, decision FROM llm_answers "
                    "WHERE outcome IS NULL ORDER BY id")
        rows = cur.fetchall()
    except sqlite3.OperationalError:
        conn.rollback()
        return {"evaluated": 0, "win": 0, "loss": 0, "expired": 0, "skipped": 0}

    stats = {"evaluated": 0, "win": 0, "loss": 0, "expired": 0, "skipped": 0}
    for answer_id, ticker, ts, decision_raw in rows:
        stats["skipped"] += 1
        d = _parse_decision(decision_raw)
        if not d:
            continue
        action = str(d.get("action", "")).upper()
        if action not in ("BUY", "SELL"):
            # HOLD оценивать не по чему — помечаем EXPIRED, чтобы не пересматривать
            from .database import update_outcome
            update_outcome(conn, answer_id, "EXPIRED")
            stats["expired"] += 1
            stats["evaluated"] += 1
            stats["skipped"] -= 1
            continue
        try:
            stop = float(d["stop_loss_price"])
            take = float(d["take_profit_price"])
        except (KeyError, TypeError, ValueError):
            continue  # нет стопа/тейка — сигнал не размечаем (уже забракован фильтром)
        try:
            cur.execute(
                "SELECT datetime, high, low FROM candles "
                "WHERE ticker=? AND datetime>? ORDER BY datetime ASC LIMIT ?",
                (ticker, ts, HORIZON_DAYS + 5))
            candles_after = [{"ts": r[0], "high": r[1], "low": r[2]}
                             for r in cur.fetchall()]
        except sqlite3.OperationalError:
            conn.rollback()
            continue
        outcome = _signal_outcome(action, stop, take, candles_after)
        if outcome:
            from .database import update_outcome
            update_outcome(conn, answer_id, outcome)
            stats["evaluated"] += 1
            stats["skipped"] -= 1
            if outcome == "WIN":
                stats["win"] += 1
            elif outcome == "LOSS":
                stats["loss"] += 1
            else:
                stats["expired"] += 1
    return stats


SCORE_BUCKETS = ((0.0, 50.0, "0–50"), (50.0, 70.0, "50–70"), (70.0, 101.0, "70–100"))


def llm_winrate_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    """Сводный винрейт LLM по размеченным сигналам + разбивка по корзинам
    скоринга (на момент сигнала). Используется в /api/stats."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT outcome, signal_score FROM llm_answers "
                    "WHERE outcome IN ('WIN','LOSS')")
        rows = cur.fetchall()
    except sqlite3.OperationalError:
        conn.rollback()
        return {"evaluated": 0, "win_rate": None, "by_score_bucket": []}
    wins = sum(1 for o, _ in rows if o == "WIN")
    losses = len(rows) - wins
    by_bucket = []
    for lo, hi, label in SCORE_BUCKETS:
        bucket = [(o, s) for o, s in rows if s is not None and lo <= float(s) < hi]
        bw = sum(1 for o, _ in bucket if o == "WIN")
        if bucket:
            by_bucket.append({
                "score_bucket": label, "evaluated": len(bucket),
                "wins": bw, "losses": len(bucket) - bw,
                "win_rate": round(bw / len(bucket) * 100, 1),
            })
    return {
        "evaluated": len(rows),
        "wins": wins, "losses": losses,
        "win_rate": round(wins / len(rows) * 100, 1) if rows else None,
        "by_score_bucket": by_bucket,
    }
