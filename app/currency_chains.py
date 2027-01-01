"""Валютные цепочки: пары и валютные бумаги (владелец 01.01: «чтобы
анализировал валютные пары и валютные бумаги»).

ИДЕЯ: рублёвый счёт владеет валютной бумагой только через цепочку
RUB → валюта → бумага → валюта → RUB. Доходность такой цепочки считается
процентовым умножением, потому что ход бумаги измеряется В ЕЁ ВАЛЮТЕ:

    (1 + ход бумаги, %) × (1 + ход пары к рублю, %) − 1 − издержки круга

Ход бумаги и ход пары берём из того же ядра прогноза, что и у акций —
forecast_cone по 60 свечам (конус 3 дня, центр). Издержки круга честно
складываются из двух обменов и двух сделок — они главный враг коротких
цепочек, поэтому показываем их отдельной строкой.

ЧЕСТНО О ГРАНИЦАХ: USD и EUR на Мосбирже не торгуются с 06.2024 (санкции
на НКЦ) — конвертация возможна только у брокера по банковскому курсу со
спредом, биржевого хода пары нет. Такие валюты помечаются «пара не
торгуется», EV не считается. Рабочие валюты цепочек — юань (CNYRUB_TOM
жив на Мосбирже) и золото (GLDRUB_TOM).

Это АНАЛИЗ, не автоторговля: панели достаточно, чтобы видеть, где цепочка
перекрывает издержки; валютные бумаги в ордера автопилота не идут
(_api_trade_skip в main.py).
"""
from __future__ import annotations

from typing import Callable

# Издержки одной ноги, % (консервативно для тарифа «Инвестор»):
# конвертация = комиссия валютной секции + спред обмена,
# сделка = комиссия за покупку/продажу бумаги.
COST_CONVERT_PCT = 0.40
COST_TRADE_PCT = 0.30

# Какая биржевая пара соответствует валюте бумаги.
PAIR_FOR_CURRENCY = {"cny": "CNYRUB_TOM", "xau": "GLDRUB_TOM"}

# Валюты, биржевые пары которых на MOEX не торгуются (санкции 06.2024)
NO_PAIR_NOTE = ("биржевая пара к рублю не торгуется (USD/EUR на MOEX "
                "остановлены с 06.2024) — конвертация только у брокера "
                "по банковскому курсу со спредом")

TRADEABLE_TYPES = ("share", "etf", "bond")


def round_trip_costs_pct() -> float:
    """Полный круг цепочки: два обмена + покупка и продажа бумаги, %."""
    return round(2 * COST_CONVERT_PCT + 2 * COST_TRADE_PCT, 2)


def chain_ev_pct(paper_move_pct: float | None, pair_move_pct: float | None,
                 costs: float | None = None) -> float | None:
    """EV валютной цепочки, %: умножение ходов минус полный круг издержек.

    None — если хотя бы один ход неизвестен (пара не торгуется / нет
    прогноза): показывать «EV неизвестен» честнее, чем ноль.
    """
    if paper_move_pct is None or pair_move_pct is None:
        return None
    c = round_trip_costs_pct() if costs is None else costs
    total = (1.0 + paper_move_pct / 100.0) * (1.0 + pair_move_pct / 100.0) - 1.0
    return round(total * 100.0 - c, 2)


def _cone_move_pct(candles: list[dict], horizon: int = 3) -> float | None:
    """Центральная оценка хода на horizon дней по forecast_cone, %."""
    if not candles:
        return None
    from .depth import forecast_cone
    fc = forecast_cone(candles, horizon=horizon, fit_days=60)
    if not fc or not fc.get("points"):
        return None
    base = float(fc.get("base_price") or candles[-1]["close"])
    center = float(fc["points"][-1]["center"])
    if base <= 0:
        return None
    return round((center / base - 1.0) * 100.0, 2)


def _pair_card(ticker: str, candles: list[dict]) -> dict | None:
    """Карточка валютной пары: курс, ходы 7/30 дней, волатильность, прогноз 3д."""
    if len(candles) < 8:
        return None
    closes = [float(c["close"]) for c in candles]
    rate = closes[-1]

    def _chg(days: int) -> float | None:
        if len(closes) <= days or closes[-1 - days] == 0:
            return None
        return round((rate / closes[-1 - days] - 1.0) * 100.0, 2)

    atr_pct = None
    try:
        from .analysis import analysis_summary
        sm = analysis_summary(candles)
        atr_pct = float((sm.get("atr_14") or {}).get("atr_%") or 0.0) or None
    except Exception:  # noqa: BLE001 — метрика не критична
        atr_pct = None
    return {
        "ticker": ticker,
        "rate": rate,
        "chg_7d": _chg(7),
        "chg_30d": _chg(30),
        "atr_pct": atr_pct,
        "move_3d": _cone_move_pct(candles),
    }


def analyze(candles_fetcher: Callable[[str, int], list[dict]],
            uni: list[dict], days: int = 60) -> dict:
    """Валютный блок для панели автоторговли.

    candles_fetcher(ticker, days) -> список свечей (обёртка над
    _fetch_candles); uni — вселенная инструментов (instruments.get_universe).
    Возвращает пары (все type=currency) и цепочки по валютам бумаг.
    """
    pairs: list[dict] = []
    papers: dict[str, list[dict]] = {}
    for it in uni or []:
        t = str(it.get("ticker") or "").upper()
        if not t:
            continue
        if it.get("type") == "currency":
            cc = candles_fetcher(t, days)
            card = _pair_card(t, cc)
            if card:
                pairs.append(card)
        elif it.get("type") in TRADEABLE_TYPES:
            ccy = (it.get("currency") or "rub").lower()
            if ccy and ccy != "rub":
                papers.setdefault(ccy, []).append(it)
    pairs.sort(key=lambda p: p["ticker"])

    costs = round_trip_costs_pct()
    chains: list[dict] = []
    for ccy in sorted(papers):
        items = papers[ccy][:400]
        pair_ticker = PAIR_FOR_CURRENCY.get(ccy)
        pair_card = next((p for p in pairs if p["ticker"] == pair_ticker), None)
        if pair_ticker is None or pair_card is None:
            chains.append({
                "currency": ccy, "pair": pair_ticker, "status": "no_pair",
                "note": NO_PAIR_NOTE, "papers": len(items),
                "ev_pct": None, "examples": [],
            })
            continue
        pair_move = pair_card.get("move_3d")
        examples: list[dict] = []
        tried = 0
        for it in items:                       # до 3 бумаг с живыми свечами
            if tried >= 6 or len(examples) >= 3:
                break
            tried += 1
            t = it["ticker"]
            try:
                cc = candles_fetcher(t, days)
            except Exception:  # noqa: BLE001 — одна бумага не роняет цепочку
                cc = []
            paper_move = _cone_move_pct(cc)
            if paper_move is None:
                continue
            examples.append({
                "ticker": t, "name": it.get("name") or t,
                "paper_move_3d": paper_move,
                "pair_move_3d": pair_move,
                "ev_pct": chain_ev_pct(paper_move, pair_move),
            })
        examples.sort(key=lambda e: -(e["ev_pct"] if e["ev_pct"] is not None else -99))
        best = examples[0]["ev_pct"] if examples else None
        chains.append({
            "currency": ccy, "pair": pair_ticker, "status": "ok",
            "papers": len(items), "ev_pct": best,
            "round_trip_costs_pct": costs,
            "verdict": (None if best is None else
                        ("цепочка перекрывает издержки — смотреть примеры"
                         if best > 0 else "издержки круга съедают ход")),
            "examples": examples,
        })
    return {
        "pairs": pairs,
        "chains": chains,
        "costs_pct": {"convert": COST_CONVERT_PCT, "trade": COST_TRADE_PCT,
                      "round_trip": costs},
        "note": ("Доходность цепочки = (1 + ход бумаги в её валюте) × "
                 "(1 + ход пары) − издержки круга. Это оценка инерции на "
                 "3 дня, НЕ гарантия; валютные бумаги автопилотом не "
                 "покупаются."),
    }
