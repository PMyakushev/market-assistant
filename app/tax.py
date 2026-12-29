"""НДФЛ по сделкам — оценка налога на прибыль с торговли.

Брокер (Т-Инвестиции) — налоговый агент: НДФЛ удерживает сам при закрытии
года или при выводе денег. Но для честной математики сделки нужно ЗНАТЬ,
сколько съест налог ДО того, как сделка совершена: +2% по тейку — это не
+2%, а 2% минус две комиссии минус 13% налога с остатка.

Ставки: прогрессивная шкала НДФЛ (с 2025 года) по ГОДОВОЙ базе:
  13% до 2.4 млн, 15% 2.4–5 млн, 18% 5–20 млн, 20% 20–50 млн, 22% свыше.
ЛДВ (льгота 3 года владения) и сальдирование с убытками прошлых лет здесь
не учитываются — это оценка для кармана, не налоговая декларация.
"""
from __future__ import annotations

from collections import defaultdict

# Прогрессивная шкала: (верхняя граница базы, ставка)
NDFL_BRACKETS: list[tuple[float, float]] = [
    (2_400_000.0, 0.13),
    (5_000_000.0, 0.15),
    (20_000_000.0, 0.18),
    (50_000_000.0, 0.20),
    (float("inf"), 0.22),
]


def ndfl_rate(annual_base: float) -> float:
    """Предельная ставка НДФЛ для текущего уровня годового дохода."""
    base = max(float(annual_base or 0.0), 0.0)
    for cap, rate in NDFL_BRACKETS:
        if base <= cap:
            return rate
    return NDFL_BRACKETS[-1][1]


def ndfl_on_gain(gain_rub: float, annual_base: float = 0.0) -> float:
    """Налог с прибыли (gain_rub > 0) поверх годовой базы annual_base.
    Отрицательная прибыль налога не порождает (сальдирование внутри года
    учитывается сводкой, здесь вернём 0)."""
    g = float(gain_rub or 0.0)
    if g <= 0:
        return 0.0
    return round(g * ndfl_rate(float(annual_base or 0.0) + g), 2)


def net_after_tax(gain_rub: float, annual_base: float = 0.0) -> float:
    """Прибыль чистыми: минус НДФЛ."""
    g = float(gain_rub or 0.0)
    return round(g - ndfl_on_gain(g, annual_base), 2)


def ndfl_pct_on_gain(gain_pct: float, annual_base: float = 0.0) -> float:
    """Сколько ПРОЦЕНТОВ прибыли съест НДФЛ (для profit_score автопилота:
    upside − комиссии − налог)."""
    g = float(gain_pct or 0.0)
    if g <= 0:
        return 0.0
    return g * ndfl_rate(float(annual_base or 0.0))


def tax_summary(trades: list[dict]) -> dict:
    """Сводка НДФЛ по журналам сделок (agent_trades) — по годам.

    Реализованная прибыль берётся из поля pnl строк SELL (агент уже считает
    её против средней цены покупки). Налог — по прогрессии от базы года.
    Возвращает: {years: [{year, sells, realized_pnl, tax, net_after_tax}],
    total: {...}, rate_note}.
    """
    by_year: dict[str, dict] = defaultdict(
        lambda: {"year": "", "sells": 0, "realized_pnl": 0.0})
    for t in trades:
        action = str(t.get("action") or "").upper()
        pnl = t.get("pnl")
        year = str(t.get("ts") or "")[:4]
        if not year.isdigit():
            continue
        bucket = by_year[year]
        bucket["year"] = year
        if action == "SELL":
            bucket["sells"] += 1
            bucket["realized_pnl"] += float(pnl or 0.0)
    years = []
    tot_pnl = tot_tax = 0.0
    for year in sorted(by_year):
        b = by_year[year]
        pnl = round(b["realized_pnl"], 2)
        tax = ndfl_on_gain(pnl)
        years.append({"year": year, "sells": b["sells"], "realized_pnl": pnl,
                      "tax": tax, "net_after_tax": round(pnl - tax, 2)})
        tot_pnl += pnl
        tot_tax += tax
    return {"years": years,
            "total": {"realized_pnl": round(tot_pnl, 2), "tax": round(tot_tax, 2),
                      "net_after_tax": round(tot_pnl - tot_tax, 2)},
            "rate_note": "НДФЛ по прогрессивной шкале (13% до 2.4 млн ₽ в год, "
                         "далее 15/18/20/22%). Брокер удерживает сам — это "
                         "оценка «сколько останется на руки»."}
