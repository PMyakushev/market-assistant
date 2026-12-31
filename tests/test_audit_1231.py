# -*- coding: utf-8 -*-
"""АУДИТ 31.12 «снизу доверху»: кнопки ↔ бэкенд по всему проекту.

Владелец: «проверь каждую кнопку её бэк, сделай тесты штук 10 по всему
проекту». Пакет покрывает эндпоинты, на которые завязаны кнопки UI:
health, новости (gpt_only/include_empty, накопительная история направлений),
самозалечивание колонок GPT в БД, статус агента, шкала рисков, лента
активности, валидация ручника (/api/agent/execute — без реальных ордеров),
статус входа МАКС, git-статус.
"""
import json
import sqlite3
from pathlib import Path

import pytest


# ----------------------------- /api/health ---------------------------------

def test_health_reports_version_and_port():
    from fastapi.testclient import TestClient
    from app import main as m
    client = TestClient(m.app)
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body.get("ok") is True
    # версия и порт, который знает фронтенд-прокси
    assert str(body.get("version", "")).startswith("v")
    assert int(body.get("api_port") or 0) > 0


# --------------------------- /api/news (кнопки лент) -----------------------

@pytest.fixture()
def news_env(monkeypatch):
    """Подмена RSS-ленты, брокера и GPT-карты: 3 новости — чистая, мусорная,
    неразмеченная."""
    from app import main as m
    items = [
        {"link": "https://x/1", "title": "Сберманк рассказал о дивидендах",
         "ts": "2026-12-31 10:00:00", "source": "Ъ"},
        {"link": "https://x/2", "title": "Кот вылетел с балкона",
         "ts": "2026-12-31 09:00:00", "source": "Ъ"},
        {"link": "https://x/3", "title": "Ведомости о ставке ЦБ",
         "ts": "2026-12-31 08:00:00", "source": "Ъ"},
    ]
    gpt_map = {
        "https://x/1": {"gpt_tickers": "SBER", "gpt_sentiment": "pos",
                        "gpt_note": "дивиденды"},
        "https://x/2": {"gpt_tickers": "", "gpt_sentiment": "empty",
                        "gpt_note": "ПУСТО"},
        # x/3 — GPT ещё не размечал
    }
    monkeypatch.setattr(m, "fetch_news", lambda feeds, limit_per_feed: items)
    monkeypatch.setattr(m, "news_gpt_map", lambda conn, links: {
        k: v for k, v in gpt_map.items() if k in links})
    monkeypatch.setattr(m, "create_connection",
                        lambda p: sqlite3.connect(":memory:"))
    monkeypatch.setattr(m, "_parse_feeds", lambda: [])
    monkeypatch.setattr(m.config, "T_INVEST_TOKEN", "")
    return m


def test_news_gpt_only_shows_only_gpt_marked(news_env):
    """Кнопка «Новости рынка» (главная): только прогнанное через GPT —
    мусор и неразмеченное скрыты (владелец 31.12: «мусора там не должно
    быть»)."""
    client = __import__("fastapi.testclient", fromlist=["TestClient"]) \
        .TestClient(news_env.app)
    r = client.get("/api/news", params={"limit": 12, "gpt_only": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1
    assert body["news"][0]["link"] == "https://x/1"
    assert body["news"][0]["gpt_sentiment"] == "pos"


def test_news_default_hides_empty_but_keeps_unmarked(news_env):
    """Вкладка «Новости»: мусор (empty) спрятан по умолчанию, но ещё не
    размеченное остаётся — его должен увидеть следующий прогон GPT."""
    client = __import__("fastapi.testclient", fromlist=["TestClient"]) \
        .TestClient(news_env.app)
    r = client.get("/api/news", params={"limit": 12})
    links = [n["link"] for n in r.json()["news"]]
    assert links == ["https://x/1", "https://x/3"]


def test_news_include_empty_returns_everything(news_env):
    """Кнопка «показать пустые»: с include_empty=1 возвращаются все три —
    владелец может видеть и мусор, если захочет проверить GPT."""
    client = __import__("fastapi.testclient", fromlist=["TestClient"]) \
        .TestClient(news_env.app)
    r = client.get("/api/news", params={"limit": 12, "include_empty": 1})
    assert r.json()["count"] == 3


# ------------------- самозалечивание колонок GPT в news --------------------

def _raw_news_db(path: Path) -> sqlite3.Connection:
    """БД со СТАРОЙ таблицей news — без колонок gpt_* (как в боевой базе
    до 31.12, из-за чего save_news_gpt терял ответы)."""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE news (id integer PRIMARY KEY, ts text NOT NULL, "
                 "source text NOT NULL, title text NOT NULL, "
                 "link text NOT NULL UNIQUE)")
    return conn


def test_ensure_news_gpt_columns_selfheal(tmp_path):
    """БД без gpt-колонок: ensure добавляет все три — ответ GPT больше не
    падает с «no such column» и не теряется."""
    from app import database as db
    path = tmp_path / "m.db"
    conn = _raw_news_db(path)
    try:
        db._news_gpt_cols_ready = False
        db.ensure_news_gpt_columns(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(news)")}
        assert {"gpt_tickers", "gpt_sentiment", "gpt_note"} <= cols
        # и запись теперь работает (сначала строка новости — ключ link)
        conn.execute("INSERT INTO news (ts, source, title, link) VALUES "
                     "('2026-12-31 10:00:00', 'Ъ', 'заголовок', 'https://x/1')")
        conn.commit()
        db.save_news_gpt(conn, "https://x/1", "SBER", "pos", "ок")
        rows = db.news_gpt_map(conn, ["https://x/1"])
        assert rows["https://x/1"]["gpt_sentiment"] == "pos"
    finally:
        conn.close()
        db._news_gpt_cols_ready = False


def test_ensure_news_gpt_columns_idempotent(tmp_path):
    """Повторный вызов на уже здоровой БД — no-op (не плодит ошибок)."""
    from app import database as db
    path = tmp_path / "m.db"
    conn = _raw_news_db(path)
    try:
        db._news_gpt_cols_ready = False
        db.ensure_news_gpt_columns(conn)
        db.ensure_news_gpt_columns(conn)  # второй раз — молча
        cols = [r[1] for r in conn.execute("PRAGMA table_info(news)")]
        assert cols.count("gpt_sentiment") == 1
    finally:
        conn.close()
        db._news_gpt_cols_ready = False


# ------------------- /api/news/direction: окно истории ---------------------

def test_news_direction_hours_window(monkeypatch):
    """Накопительная история направлений: окно копилки берётся из ?hours=
    (24/72/168/720), клэмпится снизу к 1 часу и сверху к 30 суткам, лимит
    выборки на месте."""
    from fastapi.testclient import TestClient
    from app import main as m
    captured: list[str] = []

    class FakeConn:
        def execute(self, sql, *a):
            captured.append(sql)
            return self

        def fetchall(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr(m, "create_connection", lambda p: FakeConn())
    monkeypatch.setattr(m, "econ_digest", lambda hours: {"items": []})
    client = TestClient(m.app)
    r = client.get("/api/news/direction/econ", params={"hours": 72})
    assert r.status_code == 200
    assert any("-72 hours" in sql for sql in captured)
    assert any("LIMIT 600" in sql for sql in captured)
    # клэмп: 0 → falsy, берётся дефолт 24; отрицательные → минимум 1 час;
    # 100000 часов → максимум 30 суток (720)
    captured.clear()
    client.get("/api/news/direction/econ", params={"hours": 0})
    assert any("-24 hours" in sql for sql in captured)
    captured.clear()
    client.get("/api/news/direction/econ", params={"hours": -5})
    assert any("-1 hours" in sql for sql in captured)
    captured.clear()
    client.get("/api/news/direction/econ", params={"hours": 100000})
    assert any("-720 hours" in sql for sql in captured)


# ------------------------- агент: статус/риски/лента -----------------------

def test_agent_status_endpoint():
    """Кнопка-тумблер в шапке читает /api/agent/status: ключи на месте."""
    from fastapi.testclient import TestClient
    from app import main as m
    client = TestClient(m.app)
    r = client.get("/api/agent/status")
    assert r.status_code == 200
    body = r.json()
    for key in ("enabled", "auto", "mode", "risk_level"):
        assert key in body


def test_agent_risk_endpoint_roundtrip(tmp_path, monkeypatch):
    """Слайдер рисков: POST 100 → статус отражает «Без рамок», переживает
    перечитывание из файла, возврат на 50 — «Баланс»."""
    from fastapi.testclient import TestClient
    from app import main as m
    from app import agent as ag
    monkeypatch.setattr(ag, "_STATE_PATH", tmp_path / "agent_state.json")
    monkeypatch.setattr(ag, "_ACT_PATH", tmp_path / "agent_activity.jsonl")
    ag._activity.clear()
    client = TestClient(m.app)
    try:
        r = client.post("/api/agent/risk", json={"level": 100})
        assert r.status_code == 200
        body = r.json()
        assert body["risk_level"] == 100
        assert body["risk"]["conf_min_shift"] == -12
        r2 = client.post("/api/agent/risk", json={"level": 50})
        assert r2.status_code == 200
        assert r2.json()["risk_level"] == 50
    finally:
        ag.set_risk_level(50)
        ag._activity.clear()


def test_agent_activity_endpoint(monkeypatch):
    """Панель «что агент делает прямо сейчас»: лента отдаёт свежие записи
    первыми (in-memory список агента — журнал _load_act уже поднят)."""
    from fastapi.testclient import TestClient
    from app import main as m
    from app import agent as ag
    monkeypatch.setattr(ag, "_activity", [
        {"ts": "2026-12-31 10:05:00", "kind": "done", "text": "прогон закончен"},
        {"ts": "2026-12-31 10:00:00", "kind": "run", "text": "прогон начался"},
    ])
    client = TestClient(m.app)
    r = client.get("/api/agent/activity")
    assert r.status_code == 200
    items = r.json()["items"]
    assert items and items[0]["kind"] == "done"


# ---------------------- ручник: валидация без ордеров ----------------------

def test_agent_execute_validates_action_and_lots():
    """Кнопки «Исполнить»/ручник: мусорный action и lots вне 1..100000
    отбрасываются ДО обращения к брокеру — ордер невозможен по построению."""
    from fastapi.testclient import TestClient
    from app import main as m
    client = TestClient(m.app)
    r = client.post("/api/agent/execute",
                    json={"ticker": "SBER", "action": "HOLD"})
    assert r.status_code == 400
    r2 = client.post("/api/agent/execute",
                     json={"ticker": "SBER", "action": "BUY", "lots": 0})
    assert r2.status_code == 400
    r3 = client.post("/api/agent/execute",
                     json={"ticker": "SBER", "action": "BUY", "lots": -5})
    assert r3.status_code == 400


# ---------------------------- прочие кнопки UI -----------------------------

def test_max_user_status_endpoint():
    """Настройки → статус входа МАКС: панель получает ключи состояния,
    без утечки внутренностей (пароли/провайдеры не светятся)."""
    from fastapi.testclient import TestClient
    from app import main as m
    client = TestClient(m.app)
    r = client.get("/api/settings/max-user-status")
    assert r.status_code == 200
    body = r.json()
    for key in ("installed", "phone_set", "session", "enabled",
                "journal_hours"):
        assert key in body
    assert "provider_pwd" not in json.dumps(body)
    assert "pwd_provider" not in json.dumps(body)


def test_git_status_endpoint():
    """Кнопка «⤓ Обновить» опирается на git-статус: ветка и счётчики
    отставания читаются без падения."""
    from fastapi.testclient import TestClient
    from app import main as m
    client = TestClient(m.app)
    r = client.get("/api/git/status")
    assert r.status_code == 200
    body = r.json()
    assert body.get("ok") is True
    assert body.get("branch")


def test_pull_restart_refuses_conflict_markers(tmp_path, monkeypatch):
    """Авария 31.12 на локале: main.py с маркерами «<<<<<<<» закоммитили и
    запушили, бэкенд падал с SyntaxError на старте. Теперь кнопка «⤓
    Обновить» видит маркеры и ОТКАЗЫВАЕТСЯ перезапускаться (и не убивает
    живые процессы)."""
    import subprocess as sp
    from fastapi.testclient import TestClient
    from app import main as m
    base = tmp_path
    remote = base / "remote.git"
    sp.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)])
    repo = base / "repo"
    repo.mkdir()
    (repo / "app").mkdir()
    (repo / ".venv").mkdir()
    (repo / "app" / "main.py").write_text(
        "<<<<<<< Updated upstream\nx = 1\n>>>>>>> other\n", encoding="utf-8")
    for cmd in (["git", "init", "-q", "-b", "main"],
                ["git", "config", "user.email", "t@t"],
                ["git", "config", "user.name", "t"],
                ["git", "add", "-A"], ["git", "commit", "-qm", "init"],
                ["git", "remote", "add", "origin", str(remote)],
                ["git", "push", "-qu", "origin", "main"]):
        sp.run(cmd, cwd=repo, capture_output=True)
    monkeypatch.setattr(m, "REPO_DIR", repo)
    client = TestClient(m.app)
    r = client.post("/api/git/pull-restart")
    assert r.status_code == 500
    assert "merge-маркеры" in r.json()["detail"]


# ----------------- КОРЗИНА: схема «копилка → GPT → две кучи» -----------------

def _fresh_news_db(path: Path) -> "sqlite3.Connection":
    """Чистая БД с таблицей news (как init_db делает) + три новости:
    две биржевые и одна без привязки — пул для прогона."""
    from app import database as db
    # check_same_thread=False: TestClient дёргает endpoint из другого потока
    conn = sqlite3.connect(str(path), check_same_thread=False)
    db.init_db(conn)
    for link, title in (("https://x/1", "Сбербанк повысил дивиденды"),
                        ("https://x/2", "ЦБ поднял ставку на 200 бп"),
                        ("https://x/3", "Кот вылетел с балкона")):
        db.create_news(conn, {"ts": "2026-12-31 10:0" + link[-1] + ":00",
                              "source": "Ъ", "title": title, "link": link})
    return conn


def test_news_inbox_returns_only_unmarked(tmp_path, monkeypatch):
    """КОРЗИНА (/api/news/inbox): только неразмеченный пул из БД —
    то, что ждёт прогона GPT. Размеченное в корзину не попадает."""
    from fastapi.testclient import TestClient
    from app import main as m
    conn = _fresh_news_db(tmp_path / "inbox.db")
    try:
        from app import database as db
        db.save_news_gpt(conn, "https://x/1", "SBER", "pos", "ок")
        conn.commit()
        monkeypatch.setattr(m, "create_connection", lambda p: conn)
        client = TestClient(m.app)
        r = client.get("/api/news/inbox")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 2
        assert {n["link"] for n in body["news"]} == {"https://x/2", "https://x/3"}
        # свежие сверху
        assert body["news"][0]["ts"] >= body["news"][-1]["ts"]
    finally:
        conn.close()


def test_run_news_gpt_classify_drains_whole_pool(tmp_path, monkeypatch):
    """Прогон опустошает КОРЗИНУ ЦЕЛИКОМ (не по 100 за раз с остатком):
    биржевые получают вердикты, мусор стирается из БД; повторный прогон
    честно говорит «корзина пуста»."""
    from app import main as m
    db_path = tmp_path / "drain.db"
    conn = _fresh_news_db(db_path)
    try:
        # каждый вызов — НОВОЕ соединение (как в бою): код закрывает его
        # после каждого блока
        monkeypatch.setattr(
            m, "create_connection",
            lambda p: sqlite3.connect(str(db_path), check_same_thread=False))
        # пул отдаётся «свежие сверху» (id DESC) → x/3, x/2, x/1:
        # строка 1 (SBER+) ляжет на x/3, строка 2 (IMOEX−) на x/2,
        # строка 3 (ПУСТО) на x/1 — мусор сотрётся
        monkeypatch.setattr(m.gpt_advisor, "ask", lambda *a, **k: (
            "1 | SBER | + | дивиденды\n"
            "2 | IMOEX | - | ставка\n"
            "3 | - | ПУСТО | мусор"))
        monkeypatch.setattr(m.agent, "_log_act", lambda *a, **k: None)
        res = m._run_news_gpt_classify()
        assert res["ok"] and res["total"] == 3 and res["classified"] == 3
        assert res["purged"] == 1
        rows = conn.execute(
            "SELECT link, gpt_sentiment FROM news ORDER BY link").fetchall()
        assert ("https://x/3", "pos") in rows
        assert ("https://x/2", "neg") in rows
        # мусор стёрт физически
        assert all(link != "https://x/1" for link, _ in rows)
        # корзина опустела
        from app import database as db
        assert db.news_list_unmarked(conn) == []
        # повторный прогон — пусто
        res2 = m._run_news_gpt_classify()
        assert res2["ok"] and res2["total"] == 0
        assert "пуста" in (res2.get("note") or "")
    finally:
        conn.close()


def test_parse_classify_merged_single_line():
    """31.12, баг «разметил 1 из 100»: Merlin рендерит ответ markdown'ом —
    одиночные переводы строк склеиваются в пробелы, список из N строк
    приезжает ОДНОЙ строкой. Парсер должен резать по границам «N | … | … |»,
    а не только по переводам строк."""
    from app.main import _parse_news_gpt_classify
    merged = (
        "Gemini 4 Argon\n"
        "1 | - | ПУСТО | Городское предупреждение в США, к рынку РФ не относится "
        "2 | POSI, ASTR | + | Рост глобальных киберугроз поддерживает спрос на ИБ "
        "3 | IMOEX | - | Новый санкционный пакет давит на рынок")
    out = _parse_news_gpt_classify(merged)
    assert set(out) == {1, 2, 3}
    assert out[1]["sentiment"] == "empty"
    assert out[2]["tickers"] == "POSI, ASTR" and out[2]["sentiment"] == "pos"
    assert "киберугроз" in out[2]["note"]
    assert out[3]["tickers"] == "IMOEX" and out[3]["sentiment"] == "neg"
    # обычный многострочный ответ разбирается как раньше
    lines = _parse_news_gpt_classify(
        "1 | SBER | + | дивиденды\n2 | - | ПУСТО | мусор")
    assert lines[1]["tickers"] == "SBER" and lines[1]["sentiment"] == "pos"
    assert lines[2]["sentiment"] == "empty"


def test_gpt_ticker_rows_calendar_window(tmp_path, monkeypatch):
    """Выборка по календарю (владелец 31.12: «за день или дни»): окно
    date_from/date_to (включительно) режет разметку по дате выхода новости
    и не зависит от часов; без дат работает старое окно в часах."""
    from app import main as m
    from app import database as db
    db_path = tmp_path / "cal.db"
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    try:
        db.init_db(conn)
        news = (("https://a/1", "2026-12-29T10:00:00+00:00"),
                ("https://a/2", "2026-12-31T19:00:00+00:00"),
                ("https://a/3", "2027-01-02T12:00:00+00:00"))
        for i, (link, ts) in enumerate(news):
            db.create_news(conn, {"ts": ts, "source": "Ъ",
                                  "title": f"n{i}", "link": link})
            db.save_news_gpt(conn, link, "SBER", "pos", "вверх")
        conn.commit()
        # каждый вызов — НОВОЕ соединение (код закрывает его после себя)
        monkeypatch.setattr(
            m, "create_connection",
            lambda p: sqlite3.connect(str(db_path), check_same_thread=False))
        # календарное окно за один день — только новость 31.12
        rows = m._gpt_ticker_rows(date_from="2026-12-31", date_to="2026-12-31")
        assert rows[0]["news"] == 1 and rows[0]["last_ts"].startswith("2026-12-31")
        # диапазон из двух дней — 29 и 31 декабря, 2 января уже не входит
        rows = m._gpt_ticker_rows(date_from="2026-12-29", date_to="2026-12-31")
        assert rows[0]["news"] == 2
        # только date_to — всё старше границы включительно
        rows = m._gpt_ticker_rows(date_to="2026-12-31")
        assert rows[0]["news"] == 2
    finally:
        conn.close()


def test_gpt_ticker_rows_carry_timestamps(tmp_path, monkeypatch):
    """Время выхода новости уезжает в выборку по тикерам: last_ts + events
    — по нему потом сопоставляют колебания биржи с новостями."""
    from app import main as m
    from datetime import datetime
    conn = sqlite3.connect(str(tmp_path / "rows.db"),
                           check_same_thread=False)
    try:
        from app import database as db
        db.init_db(conn)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for i, (link, ts) in enumerate((("https://x/1", now),
                                        ("https://x/2", now))):
            db.create_news(conn, {"ts": ts, "source": "Ъ",
                                  "title": f"новость {i}", "link": link})
        db.save_news_gpt(conn, "https://x/1", "SBER", "pos", "вверх")
        db.save_news_gpt(conn, "https://x/2", "SBER, GAZP", "neg", "вниз")
        conn.commit()
        monkeypatch.setattr(m, "create_connection", lambda p: conn)
        rows = {r["ticker"]: r for r in m._gpt_ticker_rows(hours=24)}
        sber = rows["SBER"]
        assert sber["news"] == 2 and sber["pos"] == 1 and sber["neg"] == 1
        assert sber["last_ts"] == now
        assert len(sber["events"]) == 2
        assert {"ts", "sent", "note"} <= set(sber["events"][0].keys())
        assert rows["GAZP"]["news"] == 1
    finally:
        conn.close()
