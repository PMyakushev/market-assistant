# Волна 25: три торговых режима (day/week/month) в автопилоте.
# Проверяем параметры MODES, переключение с персистом, режимные предохранители
# (поздняя сессия, интервалы) и API-эндпоинт /api/agent/mode.
import json
from datetime import datetime, timedelta, timezone

import pytest


# ---------------- параметры MODES ----------------

def test_modes_present_and_complete():
    from app import agent as ag
    assert set(ag.MODES) == {"day", "week", "month"}
    for key, m in ag.MODES.items():
        # обязательные поля каждого режима
        for field in ("title", "desc", "interval", "conf_min",
                      "max_holding_hours", "stop_atr", "take_atr"):
            assert field in m, f"{key}: нет {field}"
        iv = m["interval"]
        assert iv["session"] > 0 and iv["around"] >= iv["session"] and iv["off"] >= iv["around"]
        # режим — это порядок, не хаос: чем длиннее горизонт, тем строже порог
    assert ag.MODES["day"]["conf_min"] < ag.MODES["week"]["conf_min"] < ag.MODES["month"]["conf_min"]
    # дневной — самый быстрый, месячный — самый редкий
    assert (ag.MODES["day"]["interval"]["session"]
            < ag.MODES["week"]["interval"]["session"]
            < ag.MODES["month"]["interval"]["session"])
    # недельный не покупает в пятницу, месячному вечер не важен
    assert ag.MODES["week"]["no_friday_buy"] is True
    assert ag.MODES["month"]["late_session_block"] is False


def test_mode_switch_and_status(tmp_path, monkeypatch):
    from app import agent as ag
    monkeypatch.setattr(ag, "_STATE_PATH", tmp_path / "agent_state.json")
    monkeypatch.setattr(ag, "_ACT_PATH", tmp_path / "agent_activity.jsonl")
    ag._activity.clear()
    try:
        st = ag.set_mode("week")
        assert st["mode"] == "week" and "свин" in st["mode_title"].lower()
        assert ag.mode_params() is ag.MODES["week"]
        # персист: режим переживает рестарт
        saved = json.loads((tmp_path / "agent_state.json").read_text(encoding="utf-8"))
        assert saved["mode"] == "week"
        ag._restore_state()
        assert ag.current_mode() == "week"
        # неизвестный режим — ValueError, состояние не трогаем
        with pytest.raises(ValueError):
            ag.set_mode("hour")
        assert ag.current_mode() == "week"
    finally:
        ag.set_mode("day")


def test_mode_persist_bad_file_defaults_day(tmp_path, monkeypatch):
    """Битое/чужое значение mode в state — падаем на day, а не на исключение."""
    from app import agent as ag
    monkeypatch.setattr(ag, "_STATE_PATH", tmp_path / "agent_state.json")
    (tmp_path / "agent_state.json").write_text(
        json.dumps({"enabled": True, "auto": False, "mode": "turbo"}),
        encoding="utf-8")
    ag._restore_state()
    assert ag.current_mode() == "day"


# ---------------- режимные предохранители в main ----------------

def _late(m, mode, wd, hm):
    return m._late_session_block_for_mode(mode, wd, hm)


def test_late_session_block_by_mode():
    from app import main as m
    # пятница вечером: day — блок (урок HYDR), week — блок (день фиксации), month — нет
    assert _late(m, "day", 4, 1730)
    assert _late(m, "week", 4, 1730)
    assert _late(m, "month", 4, 1730) is None
    # будний день 18:30: day и week закрывают покупки, month — нет
    assert _late(m, "day", 2, 1830)
    assert _late(m, "week", 2, 1830)
    assert _late(m, "month", 2, 1830) is None
    # день середины сессии — никто не блокирует
    assert _late(m, "day", 2, 1200) is None
    assert _late(m, "week", 1, 1200) is None
    # неделя: пятница закрыта весь день (no_friday_buy)
    assert _late(m, "week", 4, 1000)


def test_effective_interval_follows_mode(tmp_path, monkeypatch):
    from app import agent as ag
    monkeypatch.setattr(ag, "_STATE_PATH", tmp_path / "agent_state.json")
    monkeypatch.setattr(ag, "_ACT_PATH", tmp_path / "agent_activity.jsonl")

    # УРОК 30.12: тест был time-dependent — без мока часов падал днём в сессию
    # (сейчас 120 вместо off 360). Замокали часы: суббота 12:00 UTC = рынок закрыт.
    class FakeDT(ag.datetime):
        @classmethod
        def now(cls, tz=None):
            return ag.datetime(2026, 12, 26, 12, 0, tzinfo=ag.timezone.utc)  # суббота

    monkeypatch.setattr(ag, "datetime", FakeDT)
    try:
        ag.schedule(False, 0)   # адаптивный интервал
        ag.set_mode("month")
        assert ag._effective_interval() == ag.MODES["month"]["interval"]["off"]  # сб/вс
        ag.set_mode("day")
        assert ag._effective_interval() == ag.MODES["day"]["interval"]["off"]
        # ручной интервал сильнее режима
        ag.schedule(True, 7)
        assert ag._effective_interval() == 7
    finally:
        ag.schedule(False, 60)
        ag.set_mode("day")


# ---------------- API /api/agent/mode ----------------

def test_api_agent_mode(monkeypatch):
    from app import main as m
    monkeypatch.setattr(m.config, "T_INVEST_TOKEN", "")
    from app import agent as ag
    from fastapi.testclient import TestClient
    monkeypatch.setattr(ag, "_STATE_PATH", __import__("pathlib").Path("/tmp/_t25_state.json"))
    monkeypatch.setattr(ag, "_ACT_PATH", __import__("pathlib").Path("/tmp/_t25_act.jsonl"))
    client = TestClient(m.app)
    try:
        r = client.post("/api/agent/mode", json={"mode": "week"})
        assert r.status_code == 200
        body = r.json()
        assert body["mode"] == "week"
        assert body["mode_conf_min"] == ag.MODES["week"]["conf_min"]
        assert set(body["modes"]) == {"day", "week", "month"}
        # неизвестный режим — 400 с текстом
        r2 = client.post("/api/agent/mode", json={"mode": "hour"})
        assert r2.status_code == 400
    finally:
        ag.set_mode("day")


# ---------------- возраст позиции (лимит удержания) ----------------

def test_position_age_hours(tmp_path, monkeypatch):
    from app import main as m
    # фейковая БД: сделка BUY 30 часов назад (возраст читается из agent_trades —
    # реальные сделки автопилота/ручника, а не журнал гипотетических deals)
    import sqlite3
    db = tmp_path / "market.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE agent_trades (id INTEGER PRIMARY KEY, ts TEXT, "
                 "ticker TEXT, action TEXT, lots INTEGER, lot_size INTEGER, "
                 "price REAL, commission REAL, pnl REAL, source TEXT, "
                 "order_id TEXT, reason TEXT)")
    # наивное время в agent_trades — московское (см. докстринг _position_age_hours)
    old = (datetime.now(timezone.utc) - timedelta(hours=30)) \
        .astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("INSERT INTO agent_trades (ts, ticker, action, lots, "
                 "lot_size, price) VALUES (?, 'SBER', 'BUY', 10, 1, 280.0)",
                 (old,))
    conn.commit()
    conn.close()
    orig = m.create_connection
    monkeypatch.setattr(m, "create_connection", lambda p: sqlite3.connect(str(db)))
    try:
        age = m._position_age_hours("SBER")
        assert age is not None and 29 <= age <= 31
        # нет позиции — None
        assert m._position_age_hours("GAZP") is None
    finally:
        m.create_connection = orig
