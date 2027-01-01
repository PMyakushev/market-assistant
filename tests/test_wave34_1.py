"""Волна v31.01.2 (01.01.2027): корень «скан 235, а должно быть больше».

_fetch выбрасывал из вселенной бумаги с apiTradeAvailableFlag=False,
forQualInvestorFlag=True — из BASE-списка биржи (~1900 акций + ~280 фондов
+ ~14 валют) оставалось ~235 бумаг. Теперь весь рынок остаётся в справочнике
с метками api_trade/for_qi; автопилот отсеивает неторгуемые на этапе подбора
с видимой причиной. Кэш вселенной переименован в universe_cache_v2.json —
старый урезанный кэш не должен кормить новый код сутки.
"""
import json


class _FakeClient:
    """Минимальный клиент: _request отдаёт заготовку по имени среза."""

    def __init__(self, slices: dict[str, dict]):
        self._slices = slices
        self.calls: list[tuple[str, dict]] = []

    def _request(self, method: str, payload: dict) -> dict:
        self.calls.append((method, payload))
        return self._slices.get(method, {"instruments": []})


def _ins(ticker, api=True, qi=False, currency="rub", name=""):
    return {"ticker": ticker, "name": name or ticker, "figi": "f-" + ticker,
            "classCode": "TQBR", "lot": 1, "currency": currency,
            "apiTradeAvailableFlag": api, "forQualInvestorFlag": qi}


def test_fetch_keeps_full_market_with_flags():
    """Неторгуемые, неквал и НЕ-РУБЛИ остаются во вселенной с метками
    (v31.01.3: иностранные в USD/EUR — ~1500 бумаг — больше не выбрасываются);
    у торгуемых метки True/False."""
    from app.instruments import _fetch
    client = _FakeClient({
        "InstrumentsService/Shares": {"instruments": [
            _ins("SBER"),                                  # обычная акция
            _ins("EVRZ", api=False),                       # не торгуется через API
            _ins("TCSG", qi=True),                         # только для квалов
            _ins("Foreign", currency="usd"),               # иностранная в USD
        ]},
        "InstrumentsService/Etfs": {"instruments": [_ins("LQDT")]},
        "InstrumentsService/Currencies": {"instruments": [_ins("CNYRUB_TOM")]},
    })
    uni = _fetch(client)
    by_t = {i["ticker"]: i for i in uni}
    # в справочнике весь рынок, включая иностранную
    assert set(by_t) == {"SBER", "EVRZ", "TCSG", "LQDT", "CNYRUB_TOM", "FOREIGN"}
    assert by_t["SBER"]["api_trade"] is True and by_t["SBER"]["for_qi"] is False
    assert by_t["EVRZ"]["api_trade"] is False
    assert by_t["TCSG"]["for_qi"] is True
    assert by_t["FOREIGN"]["currency"] == "usd"
    # статус запроса — BASE (базовый список биржи, как у справочника в шапке)
    assert all(p.get("instrumentStatus") == "INSTRUMENT_STATUS_BASE"
               for _, p in client.calls)


def test_fetch_dedup_prefers_api_tradeable():
    """Тикер в нескольких режимах торгов: остаётся торгуемый экземпляр."""
    from app.instruments import _fetch
    client = _FakeClient({
        "InstrumentsService/Shares": {"instruments": [
            _ins("DUAL", api=False),
            _ins("DUAL", api=True),
        ]},
    })
    uni = _fetch(client)
    assert len(uni) == 1 and uni[0]["api_trade"] is True


def test_cache_file_is_v3():
    """Старый урезанный кэш (~235/377 бумаг) не подхватится новым кодом:
    имя кэш-файла сменили на universe_cache_v3.json."""
    from app.instruments import CACHE_FILE
    assert CACHE_FILE.name == "universe_cache_v3.json"


def test_api_trade_skip_reasons():
    """Гейт автопилота: неторгуемая/неквал/не-рубль — причина в skip,
    торгуемая — None."""
    from app.main import _api_trade_skip
    assert _api_trade_skip({"api_trade": True, "for_qi": False}) is None
    assert _api_trade_skip({"api_trade": True, "for_qi": False, "currency": "rub"}) is None
    # у ватчлиста меток может не быть — считаем торгуемой
    assert _api_trade_skip({}) is None
    r1 = {"api_trade": False}
    assert _api_trade_skip(r1) and "API" in _api_trade_skip(r1)
    r2 = {"api_trade": True, "for_qi": True}
    assert _api_trade_skip(r2) and "квал" in _api_trade_skip(r2)
    r3 = {"api_trade": True, "for_qi": False, "currency": "usd"}
    assert _api_trade_skip(r3) and "валюте" in _api_trade_skip(r3)


def test_fit_loop_skips_non_tradeable(monkeypatch, tmp_path):
    """В подборке (universe=all) неторгуемая бумага уходит в skipped
    с причиной и не попадает в picks, торгуемая — на верх."""
    import app.main as m

    class _C:
        demo = False

        def get_instrument_by_ticker(self, t: str) -> dict:
            return {"lot": 1, "instrument_type": "share"}
    uni = [
        {"ticker": "GOOD", "figi": "", "name": "", "class_code": "TQBR",
         "type": "share", "type_ru": "акция", "lot": 1,
         "api_trade": True, "for_qi": False},
        {"ticker": "BADA", "figi": "", "name": "", "class_code": "TQBR",
         "type": "share", "type_ru": "акция", "lot": 1,
         "api_trade": False, "for_qi": False},
    ]
    candles = [{"ts": f"2026-12-{i+1:02d}", "close": 100.0 + i} for i in range(60)]
    cheap = [{"ts": f"2026-12-{i+1:02d}", "close": 5.0 + i} for i in range(60)]
    monkeypatch.setattr(m, "_client", lambda: _C())
    monkeypatch.setattr(m, "get_universe", lambda c, force=False: uni)
    monkeypatch.setattr(m, "_market_regime", lambda days=90: {"trend": "flat"})
    monkeypatch.setattr(m, "fetch_news", lambda feeds=None: [])
    monkeypatch.setattr(m, "_gpt_tone_map", lambda: {})
    monkeypatch.setattr(m, "_fetch_candles",
                        lambda t, days: (cheap if t == "BADA" else candles, "cache"))
    m._REC_CACHE.clear()
    rec = m._build_recommendation(100_000.0, days=90, universe="all")
    picks_t = {r["ticker"] for r in rec["picks"]}
    skip = {r["ticker"]: r.get("skip", "") for r in rec["skipped"]}
    assert "BADA" not in picks_t
    assert "BADA" in skip and "API" in skip["BADA"]
    # скан при этом посчитал ВСЕ бумаги (24 ватчлист+кандидаты + 2 юниверса) —
    # точность и по неторгуемым тоже
    assert rec["scanned"] == 26
