"""Полная вселенная инструментов (app/instruments.py) и подборка universe=all."""
from app.instruments import get_universe, liquidity_order


class FakeInstrumentsClient:
    """Минимальный фейк TinkoffClient: только то, что нужно instruments.py."""

    demo = False

    def __init__(self):
        self.calls = []

    def _request(self, method, body=None):
        self.calls.append(method)
        data = {
            "InstrumentsService/Shares": {"instruments": [
                {"ticker": "SBER", "figi": "F1", "name": "Сбербанк",
                 "classCode": "TQBR", "currency": "rub", "lot": 10,
                 "apiTradeAvailableFlag": True},
                {"ticker": "HYDR", "figi": "F2", "name": "РусГидро",
                 "classCode": "TQBR", "currency": "rub", "lot": 10,
                 "apiTradeAvailableFlag": True},
                {"ticker": "EVRZ", "figi": "F9", "name": "Евраз ГДР",
                 "classCode": "TQBR", "currency": "rub", "lot": 1,
                 "apiTradeAvailableFlag": True,
                 "forQualInvestorFlag": True},       # только для квалов — мимо
                {"ticker": "USD123", "figi": "F3", "name": "Иностранные",
                 "classCode": "TQBR", "currency": "usd", "lot": 1,
                 "apiTradeAvailableFlag": True},   # не рубль — отфильтруется
            ]},
            "InstrumentsService/Etfs": {"instruments": [
                {"ticker": "LQDT", "figi": "F4", "name": "Денежный рынок",
                 "classCode": "TQTF", "currency": "rub", "lot": 1,
                 "apiTradeAvailableFlag": True},
            ]},
            "InstrumentsService/Currencies": {"instruments": [
                {"ticker": "CNYRUB_TOM", "figi": "F5", "name": "Юань",
                 "classCode": "CETS", "currency": "rub", "lot": 1,
                 "apiTradeAvailableFlag": True},
                {"ticker": "USD000UTSTOM", "figi": "F6", "name": "Доллар",
                 "classCode": "CETS", "currency": "rub", "lot": 1000,
                 "apiTradeAvailableFlag": False},   # торгов через API нет — мимо
            ]},
            "InstrumentsService/Futures": {"instruments": [
                {"ticker": "BRZ6", "figi": "F7", "name": "Brent",
                 "classCode": "SPBFUT", "currency": "", "lot": 1,
                 "apiTradeAvailableFlag": True},
            ]},
            "InstrumentsService/Bonds": {"instruments": [
                {"ticker": "SU26238RMFS4", "figi": "F8", "name": "ОФЗ 26238",
                 "classCode": "TQCB", "currency": "rub", "lot": 1,
                 "apiTradeAvailableFlag": True},
            ]},
        }
        return data[method]


def test_universe_filters_and_dedup():
    c = FakeInstrumentsClient()
    items = get_universe(c, force=True)
    tickers = [i["ticker"] for i in items]
    assert "SBER" in tickers and "LQDT" in tickers and "CNYRUB_TOM" in tickers
    assert "BRZ6" in tickers and "SU26238RMFS4" in tickers
    # v31.01.2/3: никто не выбрасывается — неторгуемые/неквал/не-рубли остаются
    # с метками (владелец: «в выборке 235, должно быть больше» — скан идёт
    # по всему рынку, а в ордер их не пускает _api_trade_skip в main.py)
    by_t = {i["ticker"]: i for i in items}
    assert by_t["USD000UTSTOM"]["api_trade"] is False
    assert by_t["EVRZ"]["for_qi"] is True
    assert by_t["SBER"]["api_trade"] is True and by_t["SBER"]["for_qi"] is False
    assert by_t["USD123"]["currency"] == "usd"   # иностранная — в скане, не в ордерах
    assert all(set(i) >= {"ticker", "figi", "type", "lot"} for i in items)
    assert len(tickers) == len(set(tickers))          # дедуп
    types = {i["ticker"]: i["type"] for i in items}
    assert types["SBER"] == "share" and types["LQDT"] == "etf"
    assert types["CNYRUB_TOM"] == "currency" and types["BRZ6"] == "future"
    assert types["SU26238RMFS4"] == "bond"


def test_universe_cache_memory_and_file(tmp_path, monkeypatch):
    # файл-кэш в отдельной папке, чтобы не трогать живой проект
    import app.instruments as inst
    monkeypatch.setattr(inst, "CACHE_FILE", tmp_path / "u.json")
    monkeypatch.setattr(inst, "_cache", None)
    c = FakeInstrumentsClient()
    first = get_universe(c, force=True)
    second = get_universe(c)                  # из памяти, без новых вызовов API
    assert len(c.calls) == 5                  # 5 срезов — только на первом вызове
    assert first == second
    assert (tmp_path / "u.json").exists()     # файл-кэш записан
    monkeypatch.setattr(inst, "_cache", None)
    third = get_universe(c)                   # теперь из файла, тоже без API
    assert third == first
    assert len(c.calls) == 5


def test_liquidity_order_head_and_classes():
    items = [
        {"ticker": "ZZZ1", "type": "future"},
        {"ticker": "AAA2", "type": "share"},
        {"ticker": "MMM3", "type": "etf"},
        {"ticker": "CCC4", "type": "currency"},
        {"ticker": "BBB5", "type": "share"},
    ]
    order = liquidity_order(items, extra_limit=3, first=["HEAD"])
    assert order[0] == "HEAD"                       # ватчлист всегда первым
    assert "ZZZ1" not in order                      # хвост обрезан (3 места заняты)
    share_idx = [i for i, t in enumerate(order) if t in ("AAA2", "BBB5")]
    etf_idx = order.index("MMM3")
    assert max(share_idx) < etf_idx                 # акции раньше фондов
    assert len(order) == 4                          # HEAD + extra_limit
