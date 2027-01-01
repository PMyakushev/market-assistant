"""Валютные цепочки (v31.01.4, 01.01): анализ пар и валютных бумаг.

Владелец: «чтобы анализировал валютные пары и валютные бумаги». Проверяем
математику EV (умножение ходов минус полный круг издержек), честные статусы
недоступных пар (USD/EUR не торгуются с 06.2024) и сборку карточек пар.
"""
from app.currency_chains import (
    chain_ev_pct,
    round_trip_costs_pct,
    COST_CONVERT_PCT,
    COST_TRADE_PCT,
    analyze,
)


def _candles(closes: list[float]) -> list[dict]:
    return [{"ts": f"2026-12-{(i % 28) + 1:02d}", "close": c}
            for i, c in enumerate(closes)]


def test_round_trip_costs():
    """Полный круг: два обмена + две сделки."""
    assert round_trip_costs_pct() == round(2 * COST_CONVERT_PCT + 2 * COST_TRADE_PCT, 2)


def test_chain_ev_math():
    """EV = (1+бумага)×(1+пара)−издержки: 2% + 1% хода − круг."""
    ev = chain_ev_pct(2.0, 1.0)
    assert ev is not None
    assert abs(ev - ((1.02 * 1.01 - 1) * 100 - round_trip_costs_pct())) < 0.01


def test_chain_ev_unknown_moves():
    """Нет хода бумаги или пары (пара не торгуется / нет прогноза) — EV
    не выдумываем, отдаём None."""
    assert chain_ev_pct(None, 1.0) is None
    assert chain_ev_pct(2.0, None) is None


def test_analyze_pairs_and_chains(monkeypatch):
    """Пары собираются из type=currency; цепочка по валюте с живой парой
    (cny) имеет EV по примерам; валюта без пары (usd) — статус no_pair
    с объяснением про 06.2024, EV None."""
    uni = [
        {"ticker": "CNYRUB_TOM", "type": "currency", "currency": "rub"},
        {"ticker": "USD000UTSTOM", "type": "currency", "currency": "rub"},
        {"ticker": "FOREIGN", "type": "share", "currency": "usd"},
        {"ticker": "SU26238RMFS0", "type": "bond", "currency": "cny",
         "name": "ОФЗ в юанях"},
        # рублёвая бумага в цепочки не попадает
        {"ticker": "SBER", "type": "share", "currency": "rub"},
    ]
    rising = _candles([90.0 + i for i in range(60)])
    slow = _candles([100.0 + (i % 5) for i in range(60)])

    calls: list[str] = []

    def fetcher(ticker: str, days: int) -> list[dict]:
        calls.append(ticker)
        # USD-пара отдаём пустые свечи (нет данных) — пары не будет;
        # юаневая облигация — «плоскую» историю
        return [] if ticker == "USD000UTSTOM" else slow if ticker.startswith("SU") else rising

    res = analyze(fetcher, uni, days=60)

    tickers = {p["ticker"] for p in res["pairs"]}
    assert tickers == {"CNYRUB_TOM"}          # USD без свечей — карточки нет
    card = res["pairs"][0]
    assert card["rate"] == 149.0 and card["chg_7d"] is not None
    assert "SBER" not in {ch["currency"] for ch in res["chains"]}

    by_ccy = {ch["currency"]: ch for ch in res["chains"]}
    usd = by_ccy["usd"]
    assert usd["status"] == "no_pair" and usd["ev_pct"] is None
    assert "06.2024" in usd["note"]           # честная причина, не пустышка
    cny = by_ccy["cny"]
    assert cny["status"] == "ok" and cny["pair"] == "CNYRUB_TOM"
    assert cny["examples"] and all(e["ticker"] == "SU26238RMFS0"
                                   for e in cny["examples"])
    assert cny["ev_pct"] == cny["examples"][0]["ev_pct"]
    assert cny["round_trip_costs_pct"] == round_trip_costs_pct()
    assert res["costs_pct"]["round_trip"] == round_trip_costs_pct()


def test_analyze_no_pair_but_papers(monkeypatch):
    """Пара USD000UTSTOM в юниверсе есть, но свечей по ней нет — цепочка
    usd всё равно честно no_pair (реальная биржа: торговля остановлена)."""
    uni = [
        {"ticker": "USD000UTSTOM", "type": "currency", "currency": "rub"},
        {"ticker": "FOREIGN", "type": "share", "currency": "usd"},
    ]

    def fetcher(ticker: str, days: int) -> list[dict]:
        return [] if ticker == "USD000UTSTOM" else _candles([90.0 + i for i in range(60)])

    res = analyze(fetcher, uni, days=60)
    assert res["pairs"] == []                 # пара без свечей карточки не даёт
    assert res["chains"][0]["status"] == "no_pair"
    assert res["chains"][0]["papers"] == 1


def test_analyze_example_fallback_when_candles_dead():
    """Бумага с мёртвыми свечами не роняет цепочку: примеров просто нет,
    статус остаётся ok, EV честно None (пара жива, ход бумаги неизвестен)."""
    uni = [
        {"ticker": "CNYRUB_TOM", "type": "currency", "currency": "rub"},
        {"ticker": "SU26238RMFS0", "type": "bond", "currency": "cny",
         "name": "ОФЗ в юанях"},
    ]
    rising = _candles([90.0 + i for i in range(60)])

    def fetcher(ticker: str, days: int) -> list[dict]:
        return rising if ticker == "CNYRUB_TOM" else []   # бумага без свечей

    res = analyze(fetcher, uni, days=60)
    ch = res["chains"][0]
    assert ch["status"] == "ok" and ch["examples"] == [] and ch["ev_pct"] is None
