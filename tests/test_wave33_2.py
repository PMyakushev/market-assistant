"""Волна v30.33.2 (01.01.2027): главная цифра точности ПО ТИКЕРАМ (одна
единица = один прогноз, тикер верен, если большинство его прогнозов сбылось),
вселенная скана под ВЕСЬ рынок (1901 акция / 277 фондов / 14 валют),
90% железа в параллельных пулах, воронка прогона с причинами отсеяных."""
import json


# ---------------- 1. Точность по тикерам: главная цифра ----------------

def _pts(n, corridor, dir_ok):
    return [{"date": f"2026-12-{i+1:02d}", "center": 100.0, "upper": 102.0, "lower": 98.0,
             "actual": 110.0 if dir_ok else 90.0,
             "in_corridor": corridor, "dir_ok": dir_ok, "dev_%": 10.0}
            for i in range(n)]


def _fc(conn, ticker, base_date, verd):
    from app.database import save_forecast, update_forecast_verdicts
    points = [{"date": v["date"], "center": 100.0, "upper": 102.0, "lower": 98.0}
              for v in verd]
    fid = save_forecast(conn, ticker, "2026-12-01T00:00:00Z", base_date,
                        100.0, len(points), 3, "up", "test", json.dumps(points))
    update_forecast_verdicts(conn, fid, json.dumps(verd), "done")
    return fid


def test_accuracy_ticker_level_headline(tmp_path):
    """Главная цифра (владелец 01.01: «60% точность = 60 тикеров
    спрогнозировали правильно, из них тенденцию угадали 80%»):
    SBER — 2 прогноза (сбылся + не сбылся) → тикер ВЕРЕН (большинство);
    GAZP — 1 прогноз не сбылся → тикер не верен. Итого 1 из 2 тикеров (50%)."""
    from app import forecast_journal as fj
    from app.database import create_connection, init_db
    conn = create_connection(str(tmp_path / "a.db"))
    init_db(conn)
    # SBER: прогноз 1 — все точки в коридоре
    _fc(conn, "SBER", "2026-11-30", _pts(3, corridor=True, dir_ok=True))
    # SBER: прогноз 2 — вне коридора, но сторона верна
    _fc(conn, "SBER", "2026-11-29", _pts(3, corridor=False, dir_ok=True))
    # GAZP: прогноз — вне коридора и сторона мимо
    _fc(conn, "GAZP", "2026-11-28", _pts(3, corridor=False, dir_ok=False))
    acc = fj.accuracy(conn)
    # уровень ПРОГНОЗОВ: 3 всего, сбылся 1, сторона угадана у 2
    assert acc["forecasts_total"] == 3
    assert acc["forecasts_ok"] == 1
    assert acc["forecasts_dir_ok"] == 2
    # уровень ТИКЕРОВ: 2 тикера, верен 1 (SBER: 1 из 2 прогнозов = большинство)
    assert acc["tickers_total"] == 2
    assert acc["tickers_ok"] == 1
    assert acc["tickers_dir_ok"] == 1
    # разбивка по тикеру несёт уровень прогнозов
    s = acc["tickers"]["SBER"]
    assert s["forecasts"] == 2 and s["forecasts_ok"] == 1 and s["forecasts_dir_ok"] == 2
    conn.close()


def test_accuracy_ticker_level_empty(tmp_path):
    """Без проверенных точек тикерные счётчики = 0 и не ломают проценты."""
    from app import forecast_journal as fj
    from app.database import create_connection, init_db
    conn = create_connection(str(tmp_path / "b.db"))
    init_db(conn)
    acc = fj.accuracy(conn)
    assert acc["tickers_total"] == 0 and acc["tickers_ok"] == 0
    assert acc["forecasts_total"] == 0
    conn.close()


# ---------------- 1б. Прогноз по ВСЕМ бумагам скана (v30.33.5) ----------------

def _scan_candles(ticker, days):
    """Свечи для любой бумаги: мягкий рост, 60 закрытий — конус строится."""
    from datetime import date, timedelta
    out, price = [], 100.0
    d0 = date(2026, 10, 1)
    for i in range(60):
        price *= 1.002
        out.append({"ts": (d0 + timedelta(days=i)).isoformat(),
                    "close": round(price + len(ticker) * 0.01, 2)})
    return out


def test_record_scan_forecasts_all_tickers(monkeypatch, tmp_path):
    """Каждой бумаге скана — свой дневной прогноз (source="scan"); бумаги
    с ошибкой пропускаются; повторный прогон того же дня — дедуп, рядов
    не прибавляется (владелец 01.01: «точность по всем тикерам скана»)."""
    import app.main as m
    from app.database import create_connection, init_db, forecasts_list
    old_db = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "s.db"
    try:
        conn = create_connection(str(m.config.DB_PATH))
        init_db(conn)
        conn.close()
        monkeypatch.setattr(m, "_fetch_candles",
                            lambda t, days: (_scan_candles(t, days), "cache"))
        rows = [{"ticker": "SBER"}, {"ticker": "GAZP"}, {"ticker": "BAD", "error": "нет свечей"},
                {"ticker": "LKOH"}]
        m._record_scan_forecasts(rows)
        conn = create_connection(str(m.config.DB_PATH))
        try:
            got = forecasts_list(conn, 100)
            assert {f["ticker"] for f in got} == {"SBER", "GAZP", "LKOH"}
            assert all(f["source"] == "scan" for f in got)
            n_first = len(got)
        finally:
            conn.close()
        # повторный прогон той же вселенной — дедуп, новых рядов нет
        m._record_scan_forecasts(rows)
        conn = create_connection(str(m.config.DB_PATH))
        try:
            assert len(forecasts_list(conn, 100)) == n_first
        finally:
            conn.close()
    finally:
        m.config.DB_PATH = old_db


def test_record_scan_forecasts_empty_rows():
    """Пустой/битый список строк скана — тихий выход без обращения к БД."""
    import app.main as m
    m._record_scan_forecasts([])
    m._record_scan_forecasts([{"error": "x"}, "мусор"])


# ---------------- 2. Вселенная под весь рынок ----------------

def test_liquidity_order_covers_full_market():
    """Квоты сняты под реальный рынок (владелец 01.01: «акций 1901, валют 14,
    фондов 277 — это в любом случае не 260»): все акции/фонды/валюты проходят,
    фьючерсы и облигации по-прежнему не берём (AUTO_TYPES их режет)."""
    from app.instruments import liquidity_order
    items = ([{"ticker": f"S{i:04d}", "type": "share"} for i in range(1901)]
             + [{"ticker": f"F{i:03d}", "type": "etf"} for i in range(277)]
             + [{"ticker": f"C{i:02d}", "type": "currency"} for i in range(14)]
             + [{"ticker": f"FU{i:03d}", "type": "future"} for i in range(50)]
             + [{"ticker": f"BO{i:03d}", "type": "bond"} for i in range(30)])
    picked = liquidity_order(items, extra_limit=2500)
    assert len(picked) == 1901 + 277 + 14          # весь торговый класс
    assert not any(t.startswith("FU") or t.startswith("BO") for t in picked)


def test_liquidity_order_extra_limit_still_gates():
    """extra_limit остаётся предохранителем: при меньшем лимите — первые N."""
    from app.instruments import liquidity_order
    items = [{"ticker": f"S{i:04d}", "type": "share"} for i in range(100)]
    assert len(liquidity_order(items, extra_limit=30)) == 30


# ---------------- 3. 90% железа ----------------

def test_hw_workers_uses_most_of_cpu():
    """Пулы потоков берут ~90% логических ядер, но не меньше minimum."""
    import os
    from app.main import _hw_workers
    cores = os.cpu_count() or 4
    w = _hw_workers()
    assert w >= 8
    assert w >= int(cores * 0.9)
    assert _hw_workers(minimum=4) >= 4


# ---------------- 4. Новости при каждом автопрогоне ----------------

def test_news_classify_after_cycle_skips_when_busy(monkeypatch):
    """Фоновый разбор корзины после прогона не наслаивается: пока прошлый
    идёт (замок занят), новый тихо уходит — плановый цикл доберёт."""
    import app.main as m
    called = []
    monkeypatch.setattr(m, "_run_news_gpt_classify", lambda: called.append(1))
    # 1) замок занят прошлым прогоном — новый тихо уходит
    m._NEWS_CLASSIFY_BUSY.acquire(blocking=False)
    try:
        m._news_classify_after_cycle()
        assert called == []
    finally:
        m._NEWS_CLASSIFY_BUSY.release()
    # 2) свободно — отработал и сам освободил замок
    m._news_classify_after_cycle()
    assert called == [1]
    assert m._NEWS_CLASSIFY_BUSY.acquire(blocking=False)   # замок снова свободен
    m._NEWS_CLASSIFY_BUSY.release()


def test_run_news_classify_batches_and_purge(tmp_path, monkeypatch):
    """Прогон корзины: пачки идут, пока есть неразмеченные; «ПУСТО» стирается
    из БД; размеченные получают тикеры."""
    import app.main as m
    from app.database import create_connection, init_db, news_list_unmarked
    old_db = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "n.db"
    try:
        conn = create_connection(str(m.config.DB_PATH))
        init_db(conn)
        for i in range(3):
            conn.execute("INSERT INTO news (ts, source, title, link) VALUES "
                         "(?,?,?,?)", (f"2027-01-01T10:0{i}:00", "Т", f"Новость {i}",
                                       f"https://e/{i}"))
        conn.commit()
        conn.close()
        # GPT отвечает: строка 1 — тикер, строка 2 — мусор, строка 3 — НЕ ответил
        monkeypatch.setattr(m, "gpt_advisor",
                            type("A", (), {"ask": staticmethod(
                                lambda q, timeout=0: "1 | SBER | + | ок\n\n2 | - | ПУСТО | -\n\n")})())
        res = m._run_news_gpt_classify()
        assert res["ok"] is True
        # GPT ответил на 2 из 3 строк пачки → неразмеченная уехала во вторую
        # пачку и была дочищена (это и есть «при автопрогоне все новости
        # разбираются»): итого размечено все 3, в мусор 1
        assert res["classified"] == 3 and res["empty"] == 1
        conn = create_connection(str(m.config.DB_PATH))
        try:
            left = {r[0] for r in conn.execute("SELECT link FROM news").fetchall()}
            assert "https://e/1" not in left          # empty стёрт
            assert "https://e/0" in left              # размеченная осталась
            unmarked = news_list_unmarked(conn, limit=100)
            assert unmarked == []                     # корзина пуста — всё разобрано
        finally:
            conn.close()
    finally:
        m.config.DB_PATH = old_db
