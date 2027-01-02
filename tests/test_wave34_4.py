"""Волна v31.01.7 (02.01.2027): скан в ~2.5 раза быстрее — копилка + хвост.

(1) Владелец: «скан биржи 1:00–1:30 всегда — не слишком ли долго?».
    Старое правило отключало копилку на время сессии целиком, и каждый скан
    перекачивал 3 года по каждой бумаге (4 ступени + справочник ≈ 11 500
    запросов). Теперь история читается из market_candles, по сети — только
    хвост 7 дней (свеча дня всегда живая из API), хвост дописывается в
    копилку, повторные ступени collect_history идут без сети.
(2) _history_fresh — возраст копилки без привязки к сессии.
"""
from datetime import datetime, timedelta


def _db(m, tmp_path):
    from app.database import create_connection, init_db
    old = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "t.db"
    conn = create_connection(str(m.config.DB_PATH))
    init_db(conn)
    conn.close()
    return old


def _seed_db(m, ticker, last_close=100.0, last_day=None, n=40):
    """История в копилке: n дневных свечей, последняя — last_day."""
    from app.database import create_connection, upsert_market_candles
    last_day = last_day or datetime.now().strftime("%Y-%m-%d")
    d0 = datetime.fromisoformat(last_day)
    candles = [{"ts": (d0 - timedelta(days=n - 1 - i)).strftime("%Y-%m-%d"),
                "open": last_close, "high": last_close, "low": last_close,
                "close": last_close, "volume": 1000}
               for i in range(n)]
    conn = create_connection(str(m.config.DB_PATH))
    try:
        upsert_market_candles(conn, ticker, candles, "T-INVEST")
    finally:
        conn.close()
    return candles


class _FakeClient:
    """Клиент с одной свечой «сегодня» в хвосте; считает обращения."""

    demo = False

    def __init__(self, today_price=123.0, today_ts=None):
        self.calls_instr = 0
        self.calls_candles = 0
        self.today = {"ts": today_ts or datetime.now().strftime("%Y-%m-%d"),
                      "open": today_price, "high": today_price,
                      "low": today_price, "close": today_price, "volume": 5}

    def get_instrument_by_ticker(self, t):
        self.calls_instr += 1
        return {"figi": "F1", "lot": 1, "instrument_type": "share"}

    def get_candles(self, figi, frm, to, interval="day"):
        self.calls_candles += 1
        assert (to - frm).days <= 10, "хвост не должен качать 3 года!"
        return [self.today]


def test_history_fresh_ages():
    from app.main import _history_fresh
    today = datetime.now().strftime("%Y-%m-%d")
    old = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
    assert _history_fresh(today) and not _history_fresh(old)
    assert not _history_fresh("мусор")


def test_db_plus_tail_merges_and_stores(monkeypatch, tmp_path):
    """Копилка + хвост: сетевая свеча сегодня перекрывает копилку,
    хвост дописан в копилку (следующая ступень прочитает без сети)."""
    import app.main as m
    old_db = _db(m, tmp_path)
    try:
        seed = _seed_db(m, "SBER", last_close=100.0)
        fc = _FakeClient(today_price=123.0)
        monkeypatch.setattr(m, "_client", lambda: fc)
        monkeypatch.setattr(m, "_history_ok_for_session", lambda *a, **k: False)
        m._CANDLE_CACHE.clear()
        m._TAIL_FETCHED.clear()
        merged = m._db_plus_tail("SBER", 350)
        assert merged is not None and len(merged) >= len(seed)
        assert merged[-1]["close"] == 123.0          # свеча дня — из сети
        assert merged[0]["close"] == 100.0           # история — из копилки
        # хвост дописан в копилку
        from app.database import create_connection, load_market_candles
        conn = create_connection(str(m.config.DB_PATH))
        try:
            rows = load_market_candles(conn, "SBER", 350)
        finally:
            conn.close()
        assert rows[-1]["close"] == 123.0
        assert fc.calls_candles == 1
    finally:
        m.config.DB_PATH = old_db


def test_db_plus_tail_reuse_window(monkeypatch, tmp_path):
    """Повторный вызов в окне _TAIL_REUSE_S — без сети (ступени
    collect_history 350→700→1050→1100 не качают хвост 4 раза)."""
    import app.main as m
    old_db = _db(m, tmp_path)
    try:
        _seed_db(m, "GAZP")
        fc = _FakeClient()
        monkeypatch.setattr(m, "_client", lambda: fc)
        monkeypatch.setattr(m, "_history_ok_for_session", lambda *a, **k: False)
        m._CANDLE_CACHE.clear()
        m._TAIL_FETCHED.clear()
        assert m._db_plus_tail("GAZP", 350) is not None
        assert m._db_plus_tail("GAZP", 700) is not None
        assert m._db_plus_tail("GAZP", 1100) is not None
        assert fc.calls_candles == 1                 # сеть один раз
    finally:
        m.config.DB_PATH = old_db


def test_fetch_candles_session_uses_tail(monkeypatch, tmp_path):
    """В сессию _fetch_candles идёт по пути «DB+API», а не перекачивает
    историю: один запрос свечей на бумагу."""
    import app.main as m
    old_db = _db(m, tmp_path)
    try:
        _seed_db(m, "LKOH")
        fc = _FakeClient()
        monkeypatch.setattr(m, "_client", lambda: fc)
        monkeypatch.setattr(m, "_history_ok_for_session", lambda *a, **k: False)
        m.candle_cache_clear()
        rows, source = m._fetch_candles("LKOH", 350)
        assert source == "DB+API" and rows[-1]["close"] == fc.today["close"]
        # второе окно (следующая ступень) — из кэша, сеть не дёргается
        rows2, source2 = m._fetch_candles("LKOH", 700)
        assert source2 == "DB+API"
        assert fc.calls_candles == 1 and fc.calls_instr == 1
    finally:
        m.config.DB_PATH = old_db


def test_fetch_candles_empty_db_full_network(monkeypatch, tmp_path):
    """Пустая копилка — старый полный путь по сети (свечи за всё окно)."""
    import app.main as m
    old_db = _db(m, tmp_path)
    try:
        calls = []

        class _Full:
            demo = False

            def get_instrument_by_ticker(self, t):
                return {"figi": "F2"}

            def get_candles(self, figi, frm, to, interval="day"):
                calls.append((to - frm).days)
                return [{"ts": "2026-12-01", "open": 1, "high": 1,
                         "low": 1, "close": 9, "volume": 1}]

        monkeypatch.setattr(m, "_client", lambda: _Full())
        monkeypatch.setattr(m, "_history_ok_for_session", lambda *a, **k: False)
        m.candle_cache_clear()
        rows, source = m._fetch_candles("VTBR", 350)
        assert source == "T-INVEST" and rows[-1]["close"] == 9
        assert calls and calls[0] >= 300             # окно полное, не хвост
    finally:
        m.config.DB_PATH = old_db


def test_candle_cache_clear_resets_tail_marker():
    """Сброс кэша (смена токена) сбрасывает и маркер дозагрузки хвоста."""
    import app.main as m
    m._TAIL_FETCHED["SBER"] = 1e18
    m.candle_cache_clear()
    assert "SBER" not in m._TAIL_FETCHED
