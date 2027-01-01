"""Волна v30.33 (01.01.2027): конвейер day-режима, мягкий чёрный список,
нормализация новостей, честные счётчики точности, потолок калибровки 3.0."""
import json
import time as _time
from datetime import datetime, timezone


# ---------------- 1. Даты лент (жалоба «новости без дат») ----------------

def test_parse_date_investing_naive():
    """Лента «Инвестинг» отдаёт pubDate «2027-01-01 10:00:06» без таймзоны:
    раньше не парсилось — всем писалось время ЗАГРУЗКИ (одна куча «свежих»).
    Naive-время считается UTC и конвертируется честно."""
    from app.news import _parse_date
    iso = _parse_date("2027-01-01 10:00:06")
    assert iso.startswith("2027-01-01T10:00:06"), iso
    assert "+00:00" in iso or iso.endswith("Z")


def test_parse_date_known_formats_still_work():
    """Старые форматы (RFC 822 с таймзоной, ISO) не сломаны."""
    from app.news import _parse_date
    # ТАСС/РИА/Интерфакс: RFC 822 с +0300
    iso = _parse_date("Thu, 01 Jan 2027 10:00:00 +0300")
    assert iso.startswith("2027-01-01T07:00:00"), iso  # в UTC = 07:00
    # ISO с Z
    assert _parse_date("2027-01-01T10:00:00Z").startswith("2027-01-01T10:00:00")
    # мусор — не роняет, отдаёт «сейчас»
    now = datetime.now(timezone.utc).year
    assert _parse_date("совсем не дата").startswith(str(now))


# ---------------- 2. Нормализация копилки новостей ----------------

def _news_conn(tmp_path):
    from app.database import create_connection, init_db
    conn = create_connection(str(tmp_path / "n.db"))
    init_db(conn)
    return conn


def _ins(conn, ts, title, link, tick="", sent="", note=""):
    conn.execute(
        "INSERT INTO news (ts, source, title, link, gpt_tickers, gpt_sentiment, gpt_note) "
        "VALUES (?,?,?,?,?,?,?)", (ts, "Тест", title, link, tick, sent, note))
    conn.commit()


def test_news_normalize_pool_trims_note_and_dashes(tmp_path):
    """Длинная «суть» подрезается, пробелы схлопываются, прочерки-тикетеры
    превращаются в пустую строку."""
    from app.database import news_normalize_pool
    conn = _news_conn(tmp_path)
    _ins(conn, "2027-01-01T10:00:00+00:00", "Сбербанк повысил прогноз по прибыли",
         "https://e/1", tick="-", sent="pos", note="суть   с  переносами\nи  мусором   " + "х" * 200)
    touched = news_normalize_pool(conn, note_max=120)
    assert touched == 1
    tick, note = conn.execute(
        "SELECT gpt_tickers, gpt_note FROM news WHERE link='https://e/1'").fetchone()
    assert tick == ""                       # прочерк → пусто
    assert len(note) <= 120 and "  " not in note and "\n" not in note
    conn.close()


def test_news_normalize_pool_deletes_garbage(tmp_path):
    """«Новости без дат» (пустой ts) и обрезки лент (<8 знаков) — вон из БД."""
    from app.database import news_normalize_pool
    conn = _news_conn(tmp_path)
    _ins(conn, "", "Без даты вообще", "https://e/2")
    _ins(conn, "2027-01-01T10:00:00+00:00", "Обрез", "https://e/3")
    _ins(conn, "2027-01-01T10:00:00+00:00", "Нормальная новость остаётся", "https://e/4")
    touched = news_normalize_pool(conn)
    assert touched == 2
    left = [r[0] for r in conn.execute("SELECT link FROM news").fetchall()]
    assert left == ["https://e/4"]
    # повторный прогон ничего не портит и ничего не трогает
    assert news_normalize_pool(conn) == 0
    conn.close()


# ---------------- 3. Мягкий чёрный список (воронка 01.01) ----------------

def test_soft_block_market_closed_three_hours():
    """«Рынок закрыт» — транзиентная причина: 3 часа, не 7 дней. Бумага
    вернётся в воронку сама (по микроколебаниям может стать нужна сегодня)."""
    import app.main as m
    m._AUTO_BLOCK.clear()
    m._maybe_block_from_error("LQDT", "Рынок по LQDT сейчас закрыт — заявка не отправлена")
    entry = m._AUTO_BLOCK.get("LQDT")
    assert entry is not None
    until, _ = entry
    ttl = until - _time.time()
    assert ttl <= m.AUTO_BLOCK_TTL_SOFT + 5
    assert ttl > m.AUTO_BLOCK_TTL_SOFT - 60
    m._AUTO_BLOCK.clear()


def test_hard_block_still_seven_days():
    """Детерминированные отказы (30052/qualified) — по-прежнему 7 дней."""
    import app.main as m
    m._AUTO_BLOCK.clear()
    m._maybe_block_from_error("EVRZ", 'T-Invest 400 code 9: "Only for qualified investors" (90002)')
    until, _ = m._AUTO_BLOCK["EVRZ"]
    ttl = until - _time.time()
    assert ttl > 6 * 24 * 3600              # близко к полным 7 дням
    m._AUTO_BLOCK.clear()


# ---------------- 4. Честные счётчики точности + потолок 3.0 ----------------

def _verdicts(n, corridor=False, dir_ok=True):
    return [{"date": f"2026-12-{i+1:02d}", "center": 100.0, "upper": 102.0, "lower": 98.0,
             "actual": 110.0 if dir_ok else 90.0,
             "in_corridor": corridor, "dir_ok": dir_ok, "dev_%": 10.0 if dir_ok else -10.0}
            for i in range(n)]


def test_accuracy_counts_hits_and_dirs(tmp_path):
    """accuracy() возвращает и проценты, и честные счётчики «N из M»."""
    from app import forecast_journal as fj
    from app.database import create_connection, init_db, save_forecast, update_forecast_verdicts
    conn = create_connection(str(tmp_path / "a.db"))
    init_db(conn)
    points = [{"date": f"2026-12-{i+1:02d}", "center": 100.0, "upper": 102.0, "lower": 98.0}
              for i in range(12)]
    fid = save_forecast(conn, "SBER", "2026-12-01T00:00:00Z", "2026-11-30",
                        100.0, 12, 60, "up", "test", json.dumps(points))
    verd = _verdicts(12, corridor=True, dir_ok=True)
    update_forecast_verdicts(conn, fid, json.dumps(verd), "done")
    acc = fj.accuracy(conn)
    assert acc["points_total"] == 12
    assert acc["hits_total"] == 12          # все в коридоре
    assert acc["dirs_total"] == 12          # все в верную сторону
    assert acc["hit_rate_%"] == 100.0 and acc["dir_rate_%"] == 100.0
    # РАЗБИВКА ПО ТИКЕРАМ с честными счётчиками (владелец: «этот анализ есть
    # по каждому тикеру?» — да, теперь и в API)
    per = acc["tickers"]["SBER"]
    assert per["points"] == 12 and per["hits"] == 12 and per["dirs"] == 12
    conn.close()


def test_accuracy_endpoint_no_tickers_collision(monkeypatch, tmp_path):
    """РЕГРЕСС коллизии ключей (01.01): accuracy() и calibration() клали
    разные словари в «tickers» — калибровка перезаписывала точность, и
    разбивка по тикерам до фронта НЕ доезжала. Теперь точность — в by_ticker."""
    import app.main as m
    from app.database import create_connection, init_db, save_forecast, update_forecast_verdicts
    old_db = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "t.db"
    try:
        conn = create_connection(str(m.config.DB_PATH))
        init_db(conn)
        points = [{"date": f"2026-12-{i+1:02d}", "center": 100.0, "upper": 102.0, "lower": 98.0}
                  for i in range(12)]
        fid = save_forecast(conn, "SBER", "2026-12-01T00:00:00Z", "2026-11-30",
                            100.0, 12, 60, "up", "test", json.dumps(points))
        verd = _verdicts(12, corridor=True, dir_ok=True)
        update_forecast_verdicts(conn, fid, json.dumps(verd), "done")
        conn.close()
        resp = m.forecast_stats()
        assert resp["by_ticker"]["SBER"]["points"] == 12
        assert resp["by_ticker"]["SBER"]["hit_rate_%"] == 100.0
        # «tickers» — по-прежнему калибровка (старые потребители не сломаны)
        assert "band_mult" in resp["tickers"]["SBER"]
        assert "calibration" in resp
    finally:
        m.config.DB_PATH = old_db


# ---------------- 5. Прогноз ВСЕГО РЫНКА (IMOEX, конус 3 дня) ----------------

def _imoex_candles(n=90):
    """[{ts, close}] как отдаёт fetch_imoex_candles (MOEX ISS, board SNDX)."""
    from datetime import date, timedelta
    out, price = [], 2600.0
    d0 = date(2026, 9, 1)
    for i in range(n):
        price *= 1.001                       # мягкий рост
        out.append({"ts": (d0 + timedelta(days=i)).isoformat(), "close": round(price, 2)})
    return out


def test_market_forecast_recorded_once_per_day(monkeypatch, tmp_path):
    """Прогноз всего рынка: IMOEX → конус 3 дня → source="market"; дедуп
    по (тикер, дата, горизонт, источник) даёт ровно один прогноз в день."""
    import app.main as m
    from app.database import (create_connection, init_db, forecasts_list)
    old_db = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "m.db"
    try:
        conn = create_connection(str(m.config.DB_PATH))
        init_db(conn)
        conn.close()
        monkeypatch.setattr(m, "fetch_imoex_candles", lambda days=90: _imoex_candles())
        fid = m._record_market_forecast()
        assert fid > 0
        conn2 = create_connection(str(m.config.DB_PATH))
        rows = forecasts_list(conn2, 10)
        assert len(rows) == 1
        assert rows[0]["ticker"] == "IMOEX" and rows[0]["source"] == "market"
        # повторный вызов в тот же день — дедуп, новой записи нет
        fid2 = m._record_market_forecast()
        assert fid2 == fid
        rows2 = forecasts_list(conn2, 10)
        assert len(rows2) == 1
        conn2.close()
    finally:
        m.config.DB_PATH = old_db


def test_market_forecast_needs_enough_candles(monkeypatch, tmp_path):
    """Мало свечей (<30 закрытий) — конус не строится, прогноз не пишется."""
    import app.main as m
    from app.database import create_connection, init_db
    old_db = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "m2.db"
    try:
        conn = create_connection(str(m.config.DB_PATH))
        init_db(conn)
        conn.close()
        monkeypatch.setattr(m, "fetch_imoex_candles", lambda days=90: _imoex_candles(20))
        assert m._record_market_forecast() == 0
    finally:
        m.config.DB_PATH = old_db


def test_fact_candles_imoex_fallback(monkeypatch):
    """Факт для сверов: IMOEX берётся с MOEX ISS, когда T-Invest/MOEX-тикер
    пуст (индексные свечи через брокера не отдаются)."""
    import app.main as m
    monkeypatch.setattr(m, "_fetch_candles",
                        lambda tk, days: ([], "none"), raising=False)
    monkeypatch.setattr(m, "fetch_imoex_candles",
                        lambda days=100: _imoex_candles(40))
    out = m._fact_candles("IMOEX", 60)
    assert len(out) == 40 and out[0]["close"] > 0
    # обычный тикер без свечей — пусто (точка просто не сверится)
    assert m._fact_candles("UNKNOWN_TK", 60) == []


def test_calibration_band_mult_ceiling_raised_to_3(tmp_path):
    """При hit_rate < 23% честный множитель 0.68/hr > 3 — потолок поднят с
    2.0 до 3.0: коридор должен догонять реальную волатильность, а не упираться."""
    from app import forecast_journal as fj
    from app.database import create_connection, init_db, save_forecast, update_forecast_verdicts
    conn = create_connection(str(tmp_path / "c.db"))
    init_db(conn)
    points = [{"date": f"2026-12-{i+1:02d}", "center": 100.0, "upper": 102.0, "lower": 98.0}
              for i in range(20)]
    fid = save_forecast(conn, "GAZP", "2026-12-01T00:00:00Z", "2026-11-30",
                        100.0, 20, 60, "up", "test", json.dumps(points))
    verd = _verdicts(20, corridor=False, dir_ok=True)   # промахи ВСЕ
    update_forecast_verdicts(conn, fid, json.dumps(verd), "done")
    cal = fj.calibration_for(conn, "GAZP")
    assert cal["band_mult"] == 3.0          # упёрлись в новый потолок, не в старый 2.0
    conn.close()
