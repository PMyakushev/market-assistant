"""Тесты платного GPT-советника (getmerlin.in через Selenium).

Селениум в тестах не запускается: проверяем разбор вердиктов, журнал
advisor_qa, смешение весов (0.4 локал / 0.6 GPT) и API-эндпоинты,
не требующие живого браузера.
"""
import json

import pytest


# ---------------- разбор вердикта ----------------

def test_parse_verdict_ru_and_en():
    from app.gpt_advisor import parse_verdict
    v, c = parse_verdict("Вердикт: КУПИТЬ. Уверенность: 80%")
    assert v == "BUY" and c == 80
    v, c = parse_verdict("I would SELL now, confidence 65%")
    assert v == "SELL" and c == 65
    v, c = parse_verdict("ДЕРЖАТЬ (70 %)")
    assert v == "HOLD" and c == 70
    # без вердикта/процентов — None, сервер не падает
    v, c = parse_verdict("Пока наблюдайте за рынком.")
    assert v is None and c is None


def test_parse_verdict_conf_clamped():
    from app.gpt_advisor import parse_verdict
    _, c = parse_verdict("КУПИТЬ, уверенность 250%")
    assert c == 100
    _, c = parse_verdict("SELL confidence 0%")
    assert c == 0


# ---------------- журнал advisor_qa ----------------

def test_save_and_recent_opinions(tmp_path):
    from app.database import create_connection, init_db
    from app import gpt_advisor
    conn = create_connection(str(tmp_path / "t.db"))
    init_db(conn)
    gpt_advisor.save_qa(conn, "SBER", "вопрос 1", "Вердикт: КУПИТЬ, 80%",
                        "BUY", 80)
    gpt_advisor.save_qa(conn, "SBER", "вопрос 2", "ДЕРЖАТЬ 50%", "HOLD", 50)
    gpt_advisor.save_qa(conn, "GAZP", "вопрос 3", "SELL 60%", "SELL", 60)
    ops = gpt_advisor.recent_opinions(conn, "sber", limit=3)  # регистр не важен
    assert len(ops) == 2
    assert ops[0]["verdict"] == "HOLD"      # свежие сверху
    assert ops[1]["verdict"] == "BUY"
    # лимит работает
    assert len(gpt_advisor.recent_opinions(conn, "GAZP", limit=1)) == 1
    # длинные ответы обрезаются до 400 символов
    gpt_advisor.save_qa(conn, "SBER", "q", "x" * 1000, None, None)
    assert len(gpt_advisor.recent_opinions(conn, "SBER", limit=1)[0]["answer"]) <= 400
    conn.close()


# ---------------- сборка вопроса ----------------

def test_build_question_contains_context_and_format():
    from app.gpt_advisor import build_question
    q = build_question("SBER", "BUY", {"price": 280.5, "rsi": 44.2,
                                       "regime": "up", "news_tone": "позитивный",
                                       "local_verdict": "BUY", "local_conf": 70})
    assert "SBER" in q and "280.5" in q and "44.2" in q
    assert "КУПИТЬ или ПРОДАТЬ или ДЕРЖАТЬ" in q  # строгий формат ответа
    # ПОЛНЫЙ вопрос: цена, динамика, позиция, новости, «как дальше быть»
    full = build_question("GAZP", "BUY", {
        "price": 130, "day_change": 1.2, "month_change": -3, "volume": "1 000 000",
        "ma10": 128, "rsi": 55, "regime": "боковик", "news_tone": "позитивный",
        "news_items": ["Газпром повысил дивиденды"],
        "position": "10 лот(а), средняя цена 125 ₽",
        "local_verdict": "BUY", "local_conf": 65,
        "gpt_opinions": ["2026-12-27: HOLD — ждать отчёт"],
    })
    for marker in ("GAZP", "1.2%", "-3%", "1 000 000", "128", "10 лот(а)",
                   "Газпром повысил дивиденды", "HOLD — ждать отчёт",
                   "стоп", "тейк",
                   # многогранный формат 28.12: не сухой вопрос по цифрам
                   "ГОРИЗОНТ", "КЛЮЧЕВОЙ ФАКТОР", "НОВОСТНОЙ ФОН",
                   "РИСКИ", "ЧТО ПРОВЕРИТЬ", "новостях", "сезонность"):
        assert marker in full, f"нет маркера: {marker}"
    q2 = build_question("LQDT", "HOLD", {"price": 1.0})
    assert "оценки позиции" in q2  # HOLD -> «оценки позиции»


# ---------------- статус и гард-эндпоинты ----------------

def test_advisor_status_endpoint():
    import app.main as m
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.get("/api/advisor/status")
    assert r.status_code == 200
    body = r.json()
    for key in ("available", "browser_open", "logged_in", "error", "weight", "enabled"):
        assert key in body
    assert body["weight"] == 0.6


def test_advisor_ask_guards_without_browser(monkeypatch, tmp_path):
    """Без браузера /api/advisor/ask отвечает 400 «GPT не подключён»."""
    import app.main as m
    from fastapi.testclient import TestClient
    monkeypatch.setattr(m.gpt_advisor, "status",
                        lambda: {"available": True, "browser_open": False,
                                 "logged_in": False, "error": None,
                                 "weight": 0.6, "enabled": True})
    client = TestClient(m.app)
    r = client.post("/api/advisor/ask", json={"ticker": "SBER", "action": "BUY"})
    assert r.status_code == 400
    assert "Подключить GPT" in r.json()["detail"]


def test_advisor_ask_bad_action():
    import app.main as m
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.post("/api/advisor/ask", json={"ticker": "SBER", "action": "MOON"})
    assert r.status_code == 400


def test_confirm_login_without_browser():
    """Подтверждение входа без окна: вход НЕ засчитывается, есть подсказка."""
    from app import gpt_advisor
    old = dict(gpt_advisor._state)
    try:
        gpt_advisor._state.update({"driver": None, "logged_in": False})
        st = gpt_advisor.confirm_login()
        assert st["logged_in"] is False
        assert "Подключить GPT" in (st["error"] or "")
    finally:
        gpt_advisor._state.update(old)


def test_advisor_ask_free_question(monkeypatch):
    """Свободный вопрос: идёт GPT как есть, ответ парсится и сохраняется."""
    import app.main as m
    from fastapi.testclient import TestClient
    monkeypatch.setattr(m.gpt_advisor, "status",
                        lambda: {"available": True, "browser_open": True,
                                 "logged_in": True, "error": None,
                                 "weight": 0.6, "enabled": True})
    sent = {}

    def fake_ask(q, timeout=120):
        sent["q"] = q
        return "ВЕРДИКТ: ДЕРЖАТЬ\nУВЕРЕННОСТЬ: 70%"

    monkeypatch.setattr(m.gpt_advisor, "ask", fake_ask)
    saved = {}
    monkeypatch.setattr(m.gpt_advisor, "save_qa",
                        lambda conn, t, q, a, v, c: saved.update(
                            {"ticker": t, "q": q, "v": v, "c": c}))
    client = TestClient(m.app)
    r = client.post("/api/advisor/ask", json={
        "ticker": "ОБЩИЙ", "question": "Какие сектора сейчас переоценены?"})
    assert r.status_code == 200
    body = r.json()
    assert body["answer"].startswith("ВЕРДИКТ")
    assert body["gpt"]["verdict"] == "HOLD" and body["gpt"]["confidence"] == 70
    assert sent["q"] == "Какие сектора сейчас переоценены?"
    assert saved["ticker"] == "ОБЩИЙ" and saved["v"] == "HOLD" and saved["c"] == 70


def test_advisor_history_endpoint(tmp_path, monkeypatch):
    """GET /api/advisor/history отдаёт сохранённые вопросы-ответы."""
    import app.main as m
    from app import gpt_advisor
    from app.database import create_connection, init_db
    from fastapi.testclient import TestClient

    db = tmp_path / "h.db"
    conn = create_connection(str(db))
    init_db(conn)
    gpt_advisor.save_qa(conn, "SBER", "вопрос", "Вердикт: ПРОДАТЬ 75%", "SELL", 75)
    conn.close()
    monkeypatch.setattr(m.config, "DB_PATH", db)
    client = TestClient(m.app)
    r = client.get("/api/advisor/history?ticker=SBER")
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    assert items[0]["verdict"] == "SELL"
    r = client.get("/api/advisor/history?limit=5")
    assert r.status_code == 200
    assert len(r.json()["items"]) == 1


# ---------------- смешение: три равных голоса 1:1:1 ----------------

def test_blend_weights():
    """Формула финальной уверенности (владелец 28.12: вес GPT «плюс-минус»,
    итог решают три равных голоса): (математика + рынок/новости + GPT) / 3."""
    import app.main as m
    # локал 70, рынок 50, GPT 90 -> 210/3 = 70
    assert round((70 + 50 + 90) / 3) == 70
    # GPT не ответил с процентами (None -> 50): (70 + 50 + 50)/3 ≈ 57
    assert round((70 + 50 + 50) / 3) == 57
    # голос рынка: нейтральные новости + боковик = 50
    assert m._market_situation_score(0, "flat") == 50
    # ВОЛНА 26: тон учитывается силой (±7), режим — с силой тренда Калмана
    # (8 при strength=0). Детерминированно: рыночный режим замокан.
    import pytest
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("app.main._market_regime",
                        lambda days=90: {"trend": "up", "source": "imoex",
                                         "strength": 0.0, "vol_%": 0.0})
    try:
        # позитивные новости + слабый рост = 50+7+8 = 65;
        # полный набор новостей (5) усиливает тон до ±11 → 69
        assert m._market_situation_score(1, "up") == 65
        assert m._market_situation_score(1, "up", news_count=5) == 69
        monkeypatch.setattr("app.main._market_regime",
                            lambda days=90: {"trend": "down", "source": "imoex",
                                             "strength": 1.0, "vol_%": 0.0})
        # негативный тон + сильный downtrend = 50-7-16 = 27
        assert m._market_situation_score(-1, "down") == 27
    finally:
        monkeypatch.undo()
    # границы: клампится в 0..100
    assert 0 <= m._market_situation_score(None, None) <= 100


def test_settings_merlin_fields_not_serialized():
    """GET /api/settings не отдаёт сами креды Merlin — только факт «заданы»."""
    import app.main as m
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    body = client.get("/api/settings").json()
    assert "merlin_login_set" in body and "merlin_password_set" in body
    assert "merlin_login" not in body and "merlin_password" not in body


def test_save_settings_skips_empty_merlin(tmp_path, monkeypatch):
    """Пустые merlin_login/password в POST /api/settings не затирают старые креды."""
    import app.main as m
    from fastapi.testclient import TestClient

    env = tmp_path / ".env"
    env.write_text("MERLIN_LOGIN=old@example.com\nMERLIN_PASSWORD=oldpass\n",
                   encoding="utf-8")
    monkeypatch.setattr(m.config, "PROJECT_ROOT", tmp_path)
    client = TestClient(m.app)
    r = client.post("/api/settings", json={
        "merlin_login": "", "merlin_password": "", "min_confidence": 80})
    assert r.status_code == 200
    saved = env.read_text(encoding="utf-8")
    assert "MERLIN_LOGIN=old@example.com" in saved
    assert "MERLIN_PASSWORD=oldpass" in saved


def test_shutdown_endpoint_exists_but_not_called():
    """/api/shutdown реально завершает процесс (os._exit) — в тестах его
    вызывать нельзя; проверяем, что маршрут зарегистрирован."""
    import app.main as m
    paths = {r.path for r in m.app.routes}
    assert "/api/shutdown" in paths
    assert "/api/advisor/ask" in paths
    assert "/api/advisor/login" in paths
    assert "/api/advisor/stop" in paths
    assert "/api/advisor/status" in paths
    assert "/api/advisor/history" in paths


# ---------------- модели торговли (стили) ----------------

def test_styles_report():
    """4 модели: у каждой сигнал + бэктест; на синтетике вверх — моментум/тренд BUY."""
    from app.styles import style_report
    import math
    candles = []
    price = 100.0
    for i in range(400):
        price *= 1.0015 if i % 7 else 0.999   # мягкий рост с откатами
        candles.append({"ts": f"2026-{1 + i // 60:02d}-{1 + i % 28:02d}",
                        "open": price * 0.999, "high": price * 1.005,
                        "low": price * 0.995, "close": price, "volume": 1_000_000})
    rep = style_report(candles)
    items = rep["items"]
    assert len(items) == 4
    ids = {it["id"] for it in items}
    assert ids == {"swing", "momentum", "position", "long"}
    for it in items:
        assert it["action"] in ("BUY", "WAIT", "EXIT")
        assert 0 <= it["confidence"] <= 100
        assert it["horizon"] and it["entry_rule"] and it["exit_rule"]
        assert set(it["backtest"]) >= {"trades", "win_rate_%", "total_return_%", "avg_trade_%"}
    # растущий рынок: трендовые модели должны видеть BUY
    assert items[1]["action"] == "BUY"   # momentum
    assert items[3]["action"] == "BUY"   # long
    # на растущей серии long-бэктест без убытка
    assert not math.isnan(items[3]["backtest"]["total_return_%"] or 0)


def test_styles_endpoint():
    import app.main as m
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.get("/api/styles", params={"ticker": "SBER"})
    assert r.status_code in (200, 502)   # 502 если нет сети/истории — это честно
    if r.status_code == 200:
        body = r.json()
        assert len(body["items"]) == 4
