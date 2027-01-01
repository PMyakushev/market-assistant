"""Журнал прогнозов: прогноз → факт → точность → самокоррекция.

Цикл (без аналогов в простоте — один честный принцип: единственный судья
прогноза это ФАКТ):
  1. Каждый прогноз (свечи-призраки, конус «Куда пойдёт», выручка позиций)
     записывается в базу: куда ждали (центр) и в каком коридоре (±1σ).
  2. По мере прихода реальных свечей каждая точка сверяется: попали ли
     в коридор (in_corridor), угадали ли направление (dir_ok), отклонение.
  3. По всем проверенным точкам считается точность тикера:
       hit_rate  — доля попаданий в коридор (математически ожидаемо ~68%)
       dir_rate  — доля угаданных направлений (монета = 50%)
  4. Самокоррекция:
       band_mult = 0.68 / hit_rate  — попаданий меньше 68% → коридор
         расширяется (мы недооценивали волатильность); больше → сужается.
       drift_scale = 2*dir_rate - 1 — направление угадывается хуже монеты →
         дрейф (наклон тренда) гасится к нулю: прогноз прижимается к боковику.
     Множители подставляются в forecast_cone при следующем расчёте.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Callable

from .database import (forecasts_list, forecasts_pending,
                       save_forecast, update_forecast_verdicts)

# падение за пределы коридора в N раз реже ожидаемого — считаем выборку нормой
MIN_POINTS = 10          # точек для личной калибровки тикера
EXPECTED_HIT = 0.68      # теоретический процент попаданий в ±1σ


def record_forecast(conn, ticker: str, fc: dict, source: str = "dashboard",
                    horizon: int | None = None, fit_days: int | None = None,
                    base_date: str | None = None) -> int:
    """Сохраняет прогноз из словаря forecast_cone (или клиентского аналога).

    base_date — дата последней ФАКТИЧЕСКОЙ свечи (якорь прогноза). Если
    передана, точки с датой ≤ base_date отсекаются: точка t=0 бэковского
    конуса совпадает с последней свечой и её «факт» известен сразу — в
    журнале она незаслуженно показывала попадание. Клиентские свечи-призраки
    начинаются с t=1, им фильтр ничего не режет.
    """
    if not fc or not fc.get("points"):
        return -1
    pts = list(fc["points"])
    if base_date:
        pts = [p for p in pts if str(p["date"]) > str(base_date)[:10]]
    if not pts:
        return -1
    h = int(horizon if horizon is not None else len(pts))
    fd = int(fit_days if fit_days is not None else fc.get("fit_days", 60))
    return save_forecast(
        conn, ticker, datetime.now(timezone.utc).isoformat(),
        str(base_date) if base_date else (datetime.fromisoformat(
            str(pts[0]["date"])).date() - timedelta(days=1)).isoformat(),
        float(fc.get("base_price") or pts[0]["center"]),
        h, fd, str(fc.get("trend", "flat")), source,
        json.dumps(pts, ensure_ascii=False))


def verify_pending(conn, fetcher: Callable[[str, int], list[dict]],
                   today: datetime | None = None) -> dict:
    """Сверяет открытые прогнозы с фактическими свечами.

    fetcher(ticker, days) -> candles — обёртка над _fetch_candles (только
    список свечей). Свеча матчится по дате (ts[:10]); выходной/праздник
    пропускается — ждём факт до base_date + horizon + 30 дней, потом
    прогноз закрывается как expired.
    """
    today = today or datetime.now(timezone.utc)
    pending = forecasts_pending(conn)
    by_ticker: dict[str, list[dict]] = {}
    for f in pending:
        by_ticker.setdefault(f["ticker"], []).append(f)
    checked_points = 0
    closed = 0
    for tk, fcs in by_ticker.items():
        try:
            candles = fetcher(tk, 90)
        except Exception:  # noqa: BLE001 — тикер без свечей, пропускаем
            continue
        actual: dict[str, float] = {str(c["ts"])[:10]: float(c["close"])
                                    for c in candles}
        for f in fcs:
            try:
                points = json.loads(f["points"])
            except (ValueError, TypeError):
                points = []
            try:
                old = json.loads(f["verdicts"]) if f["verdicts"] else []
            except (ValueError, TypeError):
                old = []
            old_map = {v["date"]: v for v in old if isinstance(v, dict)}
            deadline = datetime.fromisoformat(f["base_date"]) + timedelta(
                days=int(f["horizon_days"]) + 30)
            all_done = True
            for p in points:
                d = str(p["date"])
                v = old_map.get(d, {"date": d, "center": p["center"],
                                    "upper": p["upper"], "lower": p["lower"]})
                if "actual" not in v or v.get("actual") is None:
                    if d in actual:
                        px = actual[d]
                        v["actual"] = px
                        v["in_corridor"] = bool(p["lower"] <= px <= p["upper"])
                        v["dir_ok"] = bool(
                            (p["center"] >= f["base_price"]) ==
                            (px >= f["base_price"]))
                        v["dev_%"] = round((px / p["center"] - 1.0) * 100.0, 2)
                        checked_points += 1
                    elif datetime.fromisoformat(d) > deadline:
                        v["expired"] = True   # факт так и не пришёл
                    else:
                        all_done = False      # ещё ждём факт
                old_map[d] = v
            have_fact = [v for v in old_map.values() if v.get("actual") is not None]
            complete = all_done and len(have_fact) >= max(1, len(points) - 3)
            if all_done and not have_fact and datetime.fromisoformat(
                    str(points[-1]["date"]) if points else f["base_date"]) > deadline:
                status = "expired"
                closed += 1
            elif complete:
                status = "done"
                closed += 1
            else:
                status = "open"
            update_forecast_verdicts(
                conn, f["id"],
                json.dumps([old_map[p["date"]] for p in points
                            if p["date"] in old_map], ensure_ascii=False)
                if old_map else None, status)
    return {"checked_points": checked_points, "closed": closed,
            "still_open": len(pending) - closed}


def accuracy(conn) -> dict:
    """Точность журнала: точки, ПРОГНОЗЫ и ТИКЕРЫ (владелец 01.01: «должна
    быть 1 цифра — 60% точность = 60 тикеров спрогнозировали правильно,
    40% неправильно, из них тенденцию угадали 80%»).

    Один прогноз (тикер+дата+горизонт) — одна единица:
    - прогноз «сбылся», если ВСЕ его проверенные точки легли в коридор;
    - «сторона угадана», если верных направлений больше половины точек.
    Тикер «спрогнозирован верно», если сбылось большинство его прогнозов.
    """
    per: dict[str, dict] = {}
    fc_tot = {"n": 0, "ok": 0, "dir": 0}
    for f in forecasts_list(conn, limit=500):
        if not f["verdicts"]:
            continue
        try:
            verdicts = json.loads(f["verdicts"])
        except (ValueError, TypeError):
            continue
        tk = f["ticker"]
        agg = per.setdefault(tk, {"points": 0, "hits": 0, "dirs": 0,
                                  "fc": 0, "fc_ok": 0, "fc_dir": 0})
        pts = hits = dirs = 0
        for v in verdicts:
            if not isinstance(v, dict) or v.get("actual") is None:
                continue
            pts += 1
            hits += 1 if v.get("in_corridor") else 0
            dirs += 1 if v.get("dir_ok") else 0
        agg["points"] += pts
        agg["hits"] += hits
        agg["dirs"] += dirs
        if pts:
            agg["fc"] += 1
            fc_tot["n"] += 1
            if hits == pts:                 # все точки в коридоре — прогноз сбылся
                agg["fc_ok"] += 1
                fc_tot["ok"] += 1
            if dirs * 2 > pts:              # большинство точек в верную сторону
                agg["fc_dir"] += 1
                fc_tot["dir"] += 1
    tickers = {}
    tot = {"points": 0, "hits": 0, "dirs": 0}
    tickers_total = tickers_ok = tickers_dir = 0
    for tk, a in per.items():
        if a["points"]:
            tot["points"] += a["points"]
            tot["hits"] += a["hits"]
            tot["dirs"] += a["dirs"]
            tickers[tk] = {
                "points": a["points"],
                "hits": a["hits"], "dirs": a["dirs"],   # честные «N из M» по тикеру
                "hit_rate_%": round(100.0 * a["hits"] / a["points"], 1),
                "dir_rate_%": round(100.0 * a["dirs"] / a["points"], 1),
                # уровень ПРОГНОЗОВ по тикеру: сколько всего / сбылось / со
                # стороной угадано
                "forecasts": a["fc"],
                "forecasts_ok": a["fc_ok"],
                "forecasts_dir_ok": a["fc_dir"],
            }
            if a["fc"]:
                tickers_total += 1
                if a["fc_ok"] * 2 >= a["fc"]:      # большинство прогнозов сбылось
                    tickers_ok += 1
                if a["fc_dir"] * 2 >= a["fc"]:
                    tickers_dir += 1
    return {
        "points_total": tot["points"],
        # ЧЕСТНЫЕ СЧЁТЧИКИ (01.01, владелец: «либо попадаешь в прогноз либо нет
        # и точка»): показываем «N из M», а не голый процент
        "hits_total": tot["hits"],
        "dirs_total": tot["dirs"],
        "hit_rate_%": round(100.0 * tot["hits"] / tot["points"], 1) if tot["points"] else None,
        "dir_rate_%": round(100.0 * tot["dirs"] / tot["points"], 1) if tot["points"] else None,
        # УРОВЕНЬ ПРОГНОЗОВ (один прогноз = одна единица, не точка)
        "forecasts_total": fc_tot["n"],
        "forecasts_ok": fc_tot["ok"],
        "forecasts_dir_ok": fc_tot["dir"],
        # ГЛАВНАЯ ЦИФРА (владелец 01.01): сколько ТИКЕРОВ спрогнозированы
        # верно и у скольких угадана сторона тренда
        "tickers_total": tickers_total,
        "tickers_ok": tickers_ok,
        "tickers_dir_ok": tickers_dir,
        "tickers": tickers,
    }


def calibration(conn) -> dict:
    """Корректирующие множители по тикеру (или глобальный, если данных мало).

    band_mult: во сколько раз расширить/сузить конус ±1σ.
    drift_scale: сколько от наклона тренда оставить (0 = боковик).
    """
    acc = accuracy(conn)
    glob = {"band_mult": 1.0, "drift_scale": 1.0, "n": 0}
    if acc["points_total"] >= MIN_POINTS and acc["hit_rate_%"] is not None:
        hr = acc["hit_rate_%"] / 100.0
        dr = (acc["dir_rate_%"] or 50.0) / 100.0
        # ПРЕДЕЛ 3.0 (01.01): при hit_rate 36% честный множитель 0.68/0.36 = 1.89,
        # но при 23% нужно уже 2.96 — потолок 2.0 коридор не догонял.
        glob = {"band_mult": round(_clamp(EXPECTED_HIT / max(hr, 0.2), 0.7, 3.0), 3),
                "drift_scale": round(_clamp(2.0 * dr - 1.0, 0.0, 1.0), 3),
                "n": acc["points_total"]}
    out = {"global": glob, "tickers": {}}
    for tk, t in acc["tickers"].items():
        if t["points"] < MIN_POINTS:
            out["tickers"][tk] = {**glob, "basis": "global"}
            continue
        hr = t["hit_rate_%"] / 100.0
        dr = t["dir_rate_%"] / 100.0
        out["tickers"][tk] = {
            "band_mult": round(_clamp(EXPECTED_HIT / max(hr, 0.2), 0.7, 3.0), 3),
            "drift_scale": round(_clamp(2.0 * dr - 1.0, 0.0, 1.0), 3),
            "n": t["points"], "basis": "ticker",
        }
    return out


def calibration_for(conn, ticker: str) -> dict:
    cal = calibration(conn)
    return cal["tickers"].get(ticker.upper()) or cal["global"]


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def correction_note(cal: dict) -> str | None:
    """Человекочитаемое объяснение корректировки для интерфейса."""
    if cal.get("n", 0) < MIN_POINTS:
        return None
    bm, ds = cal.get("band_mult", 1.0), cal.get("drift_scale", 1.0)
    parts = []
    if abs(bm - 1.0) >= 0.05:
        word = "расширен" if bm > 1.0 else "сужен"
        parts.append(f"коридор {word} ×{bm:.2f} (попаданий {cal['n']} точек)")
    if ds <= 0.05:
        parts.append("дрейф погашен: направление угадывалось не лучше монеты")
    elif ds <= 0.7:
        parts.append(f"дрейф ослаблен до {ds:.0%}")
    return "; ".join(parts) if parts else None
