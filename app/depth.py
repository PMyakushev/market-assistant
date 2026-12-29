"""Глубокий анализ инструмента: 3 года истории, сезонность, выбросы, горизонт.

Философия (из NeuroInvest + bulk-архивов T-Invest): перед любым решением
человек должен видеть ИСТОРИЮ бумаги — как она ведёт себя по месяцам, какие
дни-аномалии были, где текущая цена относительно трёхлетнего коридора. Математику
делает код, LLM получает готовые сухие числа и лишь проговаривает вывод.

История тянется из InvestAPI v2 (GetCandles по кускам ~год) с фолбэком MOEX.
Это НЕ прогноз: сезонность показывает, что обычно было, а не что будет.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import numpy as np

from .analysis import drawdown, kalman_adaptive, volatility_daily


# ---------------- сбор истории ----------------

def collect_history(fetcher: Callable[[str, int], tuple[list[dict], str]],
                    ticker: str, days: int = 1095,
                    chunk_days: int = 350) -> tuple[list[dict], str]:
    """Собирает историю за days дней кусками (T-Invest ограничивает диапазон
    одного запроса). fetcher(ticker, days) отдаёт ПОСЛЕДНИЕ days дней от
    «сейчас», поэтому окно растёт ступенями 350 -> 700 -> 1050 -> days:
    каждый следующий кусок привозит только НОВЫЕ (более старые) свечи,
    слияние по ts без дублей, старые -> новые.
    """
    merged: dict[str, dict] = {}
    source = ""
    got_any = False
    # ступени растущего окна: 350, 700, 1050, ... до days
    steps = list(range(chunk_days, days, chunk_days)) + [days]
    for d in steps:
        try:
            candles, source = fetcher(ticker, d)
        except Exception as exc:  # noqa: BLE001 — кусок может упасть, остальные живут
            if not got_any:
                raise
            break
        if not candles and not got_any:
            raise ValueError(f"нет свечей за последние {d} дней")
        got_any = got_any or bool(candles)
        for c in candles:
            merged[str(c["ts"])] = c
        # если источник уже отдал всё, что у него есть — хватит
        if len(merged) < d // 2:
            break
    out = sorted(merged.values(), key=lambda c: c["ts"])
    return out, source


# ---------------- аналитика ----------------

def _month_key(ts: str) -> tuple[int, int]:
    return int(ts[5:7]), int(ts[:4])          # (месяц, год)


def monthly_seasonality(candles: list[dict]) -> dict[str, Any]:
    """Сезонность по месяцам: сглаженная цена закрытия на последний день месяца
    -> доходность месяца. По каждому месяцу: средняя, медиана, win-rate,
    сколько лет наблюдений."""
    closes: dict[tuple[int, int], float] = {}
    for c in candles:
        m, y = _month_key(c["ts"])
        closes[(m, y)] = float(c["close"])
    months = sorted({m for m, _ in closes})
    monthly_rets: dict[int, list[float]] = {m: [] for m in months}
    keys = sorted(closes.keys(), key=lambda k: (k[1], k[0]))
    for (m, y), close in closes.items():
        # доходность месяца = закрытие этого месяца / закрытие предыдущего
        prev = None
        for pm, py in [(m - 1, y), (12, y - 1)]:
            if (pm, py) in closes:
                prev = closes[(pm, py)]
                break
        if prev and prev > 0:
            monthly_rets[m].append((close / prev - 1.0) * 100.0)

    table = []
    for m in range(1, 13):
        rets = monthly_rets.get(m) or []
        if not rets:
            table.append({"month": m, "years": 0, "avg_%": None,
                          "median_%": None, "win_rate_%": None})
            continue
        arr = np.asarray(rets)
        table.append({
            "month": m, "years": int(arr.size),
            "avg_%": round(float(arr.mean()), 2),
            "median_%": round(float(np.median(arr)), 2),
            "win_rate_%": round(float((arr > 0).mean() * 100.0), 1),
        })
    return {"months": table}


def outliers(candles: list[dict], z: float = 3.0, top: int = 5) -> list[dict]:
    """Дни-аномалии: дневная доходность с |z| > z. Возвращает top по |move|."""
    closes = np.asarray([float(c["close"]) for c in candles], dtype=float)
    ts = [c["ts"] for c in candles]
    if closes.size < 30:
        return []
    rets = np.diff(closes) / np.where(closes[:-1] == 0, 1e-9, closes[:-1]) * 100.0
    mu, sd = float(rets.mean()), float(rets.std())
    if sd < 1e-9:
        return []
    zz = (rets - mu) / sd
    idx = np.where(np.abs(zz) > z)[0]
    order = sorted(idx, key=lambda i: -abs(zz[i]))[:top]
    return [{"date": ts[i + 1][:10], "move_%": round(float(rets[i]), 2),
             "z": round(float(zz[i]), 1)} for i in order]


def yearly_summary(candles: list[dict]) -> list[dict]:
    """Итоги по каждому году: доходность, волатильность, макс. просадка."""
    years = sorted({int(c["ts"][:4]) for c in candles})
    out = []
    for y in years:
        part = [c for c in candles if int(c["ts"][:4]) == y]
        if len(part) < 20:
            continue
        closes = [float(c["close"]) for c in part]
        out.append({
            "year": y,
            "return_%": round((closes[-1] / closes[0] - 1.0) * 100.0, 2),
            "vol_annual_%": volatility_daily(closes),
            "max_dd_%": drawdown(closes)["max_dd"],
        })
    return out


# ---------------- прогноз тренда (оценка инерции, НЕ гарантия) ----------------

def forecast_cone(candles: list[dict], horizon: int = 30, fit_days: int = 120,
                  band_mult: float = 1.0, drift_scale: float = 1.0) -> dict[str, Any] | None:
    """Куда пойдёт график: линейная регрессия по последним fit_days закрытиям
    (куда цена дрейфует сейчас) + конус ±1σ — дневная волатильность × sqrt(t)
    (обычный размах колебаний вокруг этого дрейфа).

    Самокоррекция по журналу прогнозов:
      band_mult   — множитель ширины конуса (попаданий меньше 68% → шире);
      drift_scale — сколько от наклона оставить (направление не угадывается → 0).
    Новость может пробить конус в любую сторону.
    """
    closes = [float(c["close"]) for c in candles]
    n = min(fit_days, len(closes))
    if n < 30:
        return None
    y = np.asarray(closes[-n:], dtype=float)
    slope, intercept = np.polyfit(np.arange(n, dtype=float), y, 1)
    slope *= drift_scale
    rets = np.diff(y) / np.where(y[:-1] == 0, 1e-9, y[:-1])
    vol_d = float(rets.std())
    price = float(closes[-1])
    last_date = datetime.fromisoformat(candles[-1]["ts"][:10])
    # дешёвые бумаги (<10 ₽): 2 знака схлопывают коридор в ноль
    # (HYDR 0.5 ₽, дневная σ ~0.005 ₽) — для них 4 знака
    nd = 2 if price >= 10 else 4
    points = []
    for t in range(horizon + 1):
        center = float(intercept + slope * (n - 1 + t))
        width = price * vol_d * (t ** 0.5) * band_mult   # ±1σ растёт как корень дней
        d = last_date + timedelta(days=t)
        points.append({
            "date": d.date().isoformat(),
            "center": round(center, nd),
            "upper": round(center + width, nd),
            "lower": round(center - width, nd),
        })
    chg5 = slope * 5.0 / price * 100.0
    chg30 = slope * 30.0 / price * 100.0
    band30 = vol_d * 100.0 * (30.0 ** 0.5)
    # тренд: дрейф за месяц против обычного размаха колебаний за месяц
    if chg30 > 0.35 * band30:
        trend = "up"
    elif chg30 < -0.35 * band30:
        trend = "down"
    else:
        trend = "flat"
    return {
        "trend": trend,
        "base_price": price,
        "fit_days": n,
        "vol_daily_%": round(vol_d * 100.0, 2),
        "change_5d_%": round(chg5, 2),
        "change_30d_%": round(chg30, 2),
        "band_30d_%": round(band30, 1),
        "points": points,
    }


# ---------------- «а если бы купил» ----------------

WHAT_IF_HORIZONS = [("3 года", 1095), ("2 года", 730), ("1 год", 365),
                    ("6 месяцев", 183), ("3 месяца", 92)]


def what_if(candles: list[dict], amount: float = 100_000.0, fee: float = 0.003) -> list[dict]:
    """Расчёт прибыли при выгрузке истории: сколько дал бы вклад amount руб
    в бумагу N дней назад (buy&hold до сих пор). Комиссия fee вычтена при
    покупке. Без дивидендов и без реинвестирования — сухая арифметика цены.
    """
    if len(candles) < 2:
        return []
    price_now = float(candles[-1]["close"])
    last_date = datetime.fromisoformat(candles[-1]["ts"][:10]).date()
    out = []
    for label, days in WHAT_IF_HORIZONS:
        target = last_date - timedelta(days=days)
        entry = next((c for c in candles
                      if datetime.fromisoformat(c["ts"][:10]).date() >= target), None)
        if entry is None or price_now <= 0:
            continue
        # история должна реально дотягиваться до цели (+30 дней допуска),
        # иначе «3 года» считалось бы по первым доступным свечам короткой истории
        if (datetime.fromisoformat(entry["ts"][:10]).date() - target).days > 30:
            continue
        entry_price = float(entry["close"])
        if entry_price <= 0:
            continue
        value = amount * (1.0 - fee) / entry_price * price_now
        pnl = value - amount
        pct = pnl / amount * 100.0
        cagr = (((value / amount) ** (365.0 / days) - 1.0) * 100.0
                if days >= 365 else None)
        out.append({
            "label": label, "date": entry["ts"][:10],
            "entry_price": round(entry_price, 2),
            "value": round(value), "pnl": round(pnl),
            "pnl_%": round(pct, 1),
            "cagr_%": None if cagr is None else round(cagr, 1),
        })
    return out


def depth_analysis(candles: list[dict]) -> dict[str, Any]:
    """Полная карточка глубокого анализа по истории (сухие числа)."""
    closes = [float(c["close"]) for c in candles]
    if len(closes) < 60:
        return {"error": f"слишком мало истории ({len(closes)} свечей < 60)",
                "bars": len(candles)}
    ts0, ts1 = candles[0]["ts"], candles[-1]["ts"]
    price = closes[-1]

    # трёхлетний коридор: где текущая цена
    lo, hi = min(closes), max(closes)
    pos = (price - lo) / max(hi - lo, 1e-9) * 100.0

    kal = kalman_adaptive(closes)
    now = datetime.now(timezone.utc)
    cur_month = now.month

    seas = monthly_seasonality(candles)
    cur = next((r for r in seas["months"] if r["month"] == cur_month), None)

    # серии для графиков: цена и подводная просадка (peak-to-trough)
    arr = np.asarray(closes, dtype=float)
    peak = np.maximum.accumulate(arr)
    dd_series = ((arr - peak) / np.where(peak == 0, 1e-9, peak) * 100.0).round(2)
    series = [{"date": c["ts"][:10], "close": round(float(cl), 4),
               "dd": float(dd_series[i])}
              for i, (c, cl) in enumerate(zip(candles, closes))]

    outs = outliers(candles)
    yrs = yearly_summary(candles)
    wi = what_if(candles)
    fc = forecast_cone(candles)
    stats = {
        "range_3y": {"low": round(lo, 2), "high": round(hi, 2),
                     "position_%": round(pos, 1)},
        "total_return_%": round((closes[-1] / closes[0] - 1.0) * 100.0, 2),
        "vol_annual_%": volatility_daily(closes),
        "max_dd_%": drawdown(closes)["max_dd"],
        "kalman_trend": kal["trend"],
        "current_month_stat": cur,
        "outliers": outs,
        "years": yrs,
        "what_if": wi,
        "forecast": fc,
        "bars": len(candles),
    }
    return {
        "bars": len(candles),
        "from": ts0[:10], "to": ts1[:10],
        "price": price,
        "range_3y": stats["range_3y"],
        "total_return_%": stats["total_return_%"],
        "vol_annual_%": stats["vol_annual_%"],
        "max_dd_%": stats["max_dd_%"],
        "kalman_trend": kal["trend"],
        "seasonality": seas["months"],
        "current_month_stat": cur,
        "outliers": outs,
        "years": yrs,
        "series": series,
        "what_if": wi,
        "forecast": fc,
        "conclusions": conclusions(stats),
        "history_verdict": history_verdict(stats),
        "note": ("Сезонность — среднее за годы наблюдений, НЕ прогноз. "
                 "Решение — за человеком и риск-фильтром."),
    }


def history_verdict(stats: dict[str, Any]) -> str:
    """«ИТОГО простыми словами» — связный рассказ про 3 года одним абзацем
    (запрос владельца 29.12: «акции падали, но теперь поднимаются; были
    атаки — упала, но успела защититься — была просадка и потом рост»).
    Показывается в шапке блока «История за 3 года» и уезжает в вопрос GPT."""
    if stats.get("error"):
        return ""
    yrs = stats.get("years") or []
    outs = stats.get("outliers") or []
    parts: list[str] = []
    if yrs:
        if len(yrs) >= 2:
            up_after_down = (yrs[-1]["return_%"] or 0) > 0 and \
                any((y["return_%"] or 0) < 0 for y in yrs[:-1])
            path = " → ".join(
                f"{y['year']} {y['return_%']:+.0f}%" for y in yrs)
            parts.append(f"Путь за годы: {path} "
                         f"({'сначала падали, теперь восстанавливаются — форма «горки»: падение уже отыграно частично' if up_after_down else 'характер бумаги виден по ходу лет'}).")
        else:
            parts.append(f"За {yrs[0]['year']} год движение "
                         f"{yrs[0]['return_%']:+.0f}%.")
    if outs:
        worst = min(outs, key=lambda o: o["move_%"])
        best = max(outs, key=lambda o: o["move_%"])
        parts.append(
            f"Резкие дни (выбросы) — обычно это новости, а не математика: "
            f"худший {worst['date']} ({worst['move_%']:+.1f}%)"
            + (f", лучший {best['date']} ({best['move_%']:+.1f}%)" if best is not worst else "")
            + ". Сверь эти даты с новостной лентой — увидишь, на что бумага реагирует.")
    r = stats["range_3y"]
    pos = r["position_%"]
    where = ("в нижней трети своих цен — рынок оценивает её пессимистично"
             if pos <= 30 else
             "в верхней трети — до прошлых максимумов уже близко"
             if pos >= 70 else "в середине своего коридора")
    parts.append(f"Сейчас цена {where} ({pos:.0f}% коридора "
                 f"{r['low']}…{r['high']}), тренд — {stats.get('kalman_trend')}.")
    cur = stats.get("current_month_stat")
    if cur and cur.get("avg_%") is not None:
        parts.append(f"Текущий месяц исторически в среднем {cur['avg_%']:+.2f}% "
                     f"({cur['win_rate_%']}% лет был с плюсом).")
    return " ".join(parts)


def conclusions(stats: dict[str, Any]) -> list[str]:
    """Выводы из истории человеческим языком (код, без LLM, честно).

    Каждый вывод — интерпретация одного факта, без советов покупать/продавать.
    """
    if stats.get("error"):
        return []
    out: list[str] = []
    r = stats["range_3y"]
    pos = r["position_%"]
    if pos <= 30:
        out.append(f"Цена в НИЖНЕЙ трети 3-летнего коридора ({pos:.0f}%): "
                   f"исторически это зона, где покупали дёшево. Но цена могла "
                   f"опуститься не просто так — проверь новости и фундамент, "
                   f"дно может становиться ниже.")
    elif pos >= 70:
        out.append(f"Цена в ВЕРХНЕЙ трети 3-летнего коридора ({pos:.0f}%): "
                   f"покупка сейчас — «на хаях». У истории нет потолка, но и "
                   f"запас до максимальных цен маленький.")
    else:
        out.append(f"Цена в середине 3-летнего коридора ({pos:.0f}%): ни дёшево, "
                   f"ни дорого относительно собственной истории.")
    trend = stats.get("kalman_trend")
    if trend == "up":
        out.append("Тренд по Калману направлен ВВЕРХ — рынок сейчас несёт цену "
                   "в сторону роста. Против тренда покупаться рискованнее.")
    elif trend == "down":
        out.append("Тренд по Калману направлен ВНИЗ — покупать «падающий нож» "
                   "опасно; исторически лучше дождаться разворота.")
    dd = abs(stats.get("max_dd_%") or 0)
    if dd >= 15:
        out.append(f"Максимальная историческая просадка {dd:.0f}%: бумага уже "
                   f"падала с максимумов почти на треть/треть. Стоп-лосс — "
                   f"не опция, а обязательная страховка каждой сделки.")
    vol = stats.get("vol_annual_%")
    if vol:
        out.append(f"Волатильность {vol}% годовых — для сравнения: депозит в "
                   f"банке даёт ставку без колебаний, эта бумага качается "
                   f"заметно. Размер позиции рассчитывай от этого риска.")
    cur = stats.get("current_month_stat")
    if cur and cur.get("avg_%") is not None:
        yrs = cur.get("years") or 0
        if yrs < 3:
            out.append(f"Сезонность текущего месяца: {cur['avg_%']:+.1f}% — НО это "
                       f"всего {yrs} год(лет) наблюдений. Статистика на одном-двух "
                       f"годах — не закономерность, а случайность. Веса в решении "
                       f"у неё минимальные.")
        else:
            wr = cur.get("win_rate_%")
            out.append(f"Сезонность текущего месяца: в среднем {cur['avg_%']:+.1f}% "
                       f"за {yrs} лет, плюс был в {wr}% случаев — "
                       f"{'месяц исторически удачный' if (cur['avg_%'] or 0) > 0 else 'месяц исторически слабый'}.")
    outs = stats.get("outliers") or []
    if outs:
        worst = min(outs, key=lambda o: o["move_%"])
        out.append(f"Крупные дневные выбросы (|z|>3) — простыми словами: "
                   f"это дни, когда бумага сдвинулась настолько резко, что "
                   f"такое случается реже чем в 1 случае из ~700 торговых "
                   f"дней. Почти всегда причина внешняя и видна в новостях: "
                   f"отчёт, санкции, решение ЦБ, паника рынка. За период было "
                   f"{len(outs)} таких дней, худший — {worst['date']} "
                   f"({worst['move_%']:+.1f}%). Нельзя держать позицию без "
                   f"стопа в надежде «отскочит»: выброс вниз может съесть "
                   f"месяцы прибыли за один день.")
    ret = stats.get("total_return_%")
    yrs_all = stats.get("years") or []
    if len(yrs_all) >= 2:
        best = max(yrs_all, key=lambda y: y["return_%"])
        worst_y = min(yrs_all, key=lambda y: y["return_%"])
        out.append(f"По годам: лучший {best['year']} ({best['return_%']:+.1f}%), "
                   f"худший {worst_y['year']} ({worst_y['return_%']:+.1f}%). "
                   f"Итог за весь период {ret:+.1f}% — история не гарантия "
                   f"повторения, это картина прошлого.")
    wi = stats.get("what_if") or []
    if wi:
        w3 = next((r for r in wi if r["label"] == "3 года"), None)
        w1 = next((r for r in wi if r["label"] == "1 год"), None)
        if w1:
            out.append(f"А если бы купил: 100 000 ₽ год назад ({w1['date']}) — "
                       f"сейчас {w1['value']:,.0f} ₽ ({w1['pnl']:+,.0f} ₽, "
                       f"{w1['pnl_%']:+.1f}%).".replace(",", " "))
        if w3 and w3.get("cagr_%") is not None:
            out.append(f"100 000 ₽ три года назад выросли бы в {w3['value']:,.0f} ₽ "
                       f"({w3['pnl_%']:+.1f}% за период, в среднем {w3['cagr_%']:+.1f}% "
                       f"в год) — так бумага исторически «работает».".replace(",", " "))
        if len(wi) >= 2:
            best = max(wi, key=lambda r: r["pnl_%"])
            worst = min(wi, key=lambda r: r["pnl_%"])
            if best["pnl_%"] > 0 and worst["pnl_%"] < 0:
                out.append(f"Момент входа решает: купленный в {best['label']} назад "
                           f"сейчас в плюсе {best['pnl_%']:+.1f}%, купленный в "
                           f"{worst['label']} — в минусе {worst['pnl_%']:+.1f}%. "
                           f"Зашёл неудачно — спасает только стоп и диверсификация.")
    fc = stats.get("forecast")
    if fc:
        arrow = {"up": "ВВЕРХ ↗", "down": "ВНИЗ ↘", "flat": "БОКОВИК →"}[fc["trend"]]
        p30 = fc["points"][-1]
        out.append(f"Куда пойдёт (оценка инерции): регрессия по последним "
                   f"{fc['fit_days']} дням ведёт цену {arrow}; за месяц центр ожидания "
                   f"{p30['center']} ₽ ({fc['change_30d_%']:+.1f}%), обычный размах "
                   f"колебаний ±{fc['band_30d_%']}% — коридор [{p30['lower']} … "
                   f"{p30['upper']}]. Это оценка, не гарантия: новость может "
                   f"пробить конус в любую сторону.")
    out.append("ГЛАВНОЕ: это картина прошлого, не прогноз. Сезонность и коридор — "
               "справка о привычках бумаги, решение принимает человек и риск-фильтр.")
    return out


def narrative_text(stats: dict[str, Any]) -> str:
    """Резюме человека-читаемым текстом из сухих чисел (без LLM)."""
    if stats.get("error"):
        return stats["error"]
    lines = []
    r = stats["range_3y"]
    lines.append(f"История {stats['from']}–{stats['to']} ({stats['bars']} свечей). "
                 f"Цена {stats['price']} — {r['position_%']:.0f}% трёхлетнего коридора "
                 f"[{r['low']} … {r['high']}].")
    lines.append(f"За период: {stats['total_return_%']:+.1f}%, годовая волатильность "
                 f"{stats['vol_annual_%']}%, макс. просадка {stats['max_dd_%']}%, "
                 f"тренд по Калману — {stats['kalman_trend']}.")
    cur = stats.get("current_month_stat")
    if cur and cur.get("avg_%") is not None:
        lines.append(f"Сезонность текущего месяца (#{cur['month']}): в среднем "
                     f"{cur['avg_%']:+.2f}% за {cur['years']} лет наблюдений, "
                     f"положительный месяц был в {cur['win_rate_%']}% случаев.")
    outs = stats.get("outliers") or []
    if outs:
        ol = ", ".join(f"{o['date']} ({o['move_%']:+.1f}%)" for o in outs[:3])
        lines.append(f"Крупные выбросы: {ol}.")
    wi = stats.get("what_if") or []
    if wi:
        w1 = next((r for r in wi if r["label"] == "1 год"), None)
        if w1:
            lines.append(f"100 000 ₽ год назад стали бы {w1['value']:,.0f} ₽ "
                         f"({w1['pnl_%']:+.1f}%).".replace(",", " "))
    fc = stats.get("forecast")
    if fc:
        arrow = {"up": "вверх", "down": "вниз", "flat": "боковик"}[fc["trend"]]
        p30 = fc["points"][-1]
        lines.append(f"Оценка тренда: {arrow}, за месяц центр {p30['center']} ₽ "
                     f"({fc['change_30d_%']:+.1f}%), коридор [{p30['lower']} … "
                     f"{p30['upper']}] (±1σ).")
    lines.append(stats.get("note", ""))
    return "\n".join(lines)


def llm_narrative_prompt(stats: dict[str, Any]) -> str:
    """Промпт для LLM-нарратива по сухим числам глубокого анализа."""
    seas = "; ".join(
        f"мес{r['month']}: {r['avg_%']}% (лет {r['years']})"
        for r in stats.get("seasonality", []) if r.get("avg_%") is not None)
    outs = "; ".join(f"{o['date']} {o['move_%']:+.1f}%"
                     for o in stats.get("outliers", [])[:5])
    yrs = "; ".join(f"{y['year']}: {y['return_%']:+.1f}%"
                    for y in stats.get("years", []))
    return (
        "Объясни частному инвестору историю этой бумаги за 3 года. Опирайся ТОЛЬКО "
        "на числа ниже. Структура ответа: 1) где цена в коридоре и что это значит; "
        "2) сезонность — какие месяцы исторически сильные/слабые; 3) выбросы — "
        "о чём они; 4) честный дисклеймер: сезонность не прогноз. Без советов "
        "«покупать/продавать» — только картина истории. Пиши по-русски, 6–10 предложений.\n\n"
        f"Инструмент: {stats.get('ticker', '?')}, цена {stats.get('price')}\n"
        f"Коридор 3 года: {stats.get('range_3y')}\n"
        f"Итог за период: {stats.get('total_return_%')}%, вол {stats.get('vol_annual_%')}%, "
        f"макс. просадка {stats.get('max_dd_%')}%, тренд Калмана: {stats.get('kalman_trend')}\n"
        f"По годам: {yrs}\n"
        f"Сезонность (средняя доходность месяца): {seas}\n"
        f"Выбросы: {outs or 'нет'}\n"
    )
