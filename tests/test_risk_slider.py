# -*- coding: utf-8 -*-
"""ШКАЛА РИСКОВ (слайдер 0..100, 31.12): профиль, API, персистентность, гейты.

Владелец: «шкалу рисков сделай слайдером. Подумай, что он будет значить в
середине. Минимум — торговля с самыми жёсткими рамками, максимум — вообще
пофиг на риске, нет ни лимитов, ни ограничений».

Середина (50) = прежнее поведение автопилота; крайние значения сжимают
и снимают предохранители. Профиль — чистая функция (app/risk_profile.py),
автопилот читает только её словарь.
"""
import types

import pytest


# ============================== профиль (числа) ==============================

def test_profile_level_50_is_current_behavior():
    """Середина шкалы = сегодняшнее поведение: сдвига порога нет, 5 позиций,
    3 продажи/6 покупок за прогон, капы кассы 0.9/0.55/0.40, EV 1.5%,
    GPT-вето и вечерний блок на месте, перемотка 4 ч, риск ×1."""
    from app import risk_profile as rp
    p = rp.profile(50)
    assert p["conf_min_shift"] == 0
    assert p["max_positions"] == 5
    assert p["max_sells_per_run"] == 3
    assert p["max_buys_per_run"] == 6
    assert (p["share_cap_single"], p["share_cap_two"], p["share_cap_many"]) == \
        (0.9, 0.55, 0.4)
    assert p["ev_gate"] is True and abs(p["ev_min_pct"] - 0.015) < 1e-9
    assert p["ev_conf_floor"] == 75
    assert p["gpt_veto"] is True and p["late_session_block"] is True
    assert p["sold_cooldown_hours"] == 4.0
    assert p["risk_per_trade_mult"] == 1.0


def test_profile_strict_and_wild_edges():
    """Края: 0 — жёстче (порог +12, 3 позиции, EV 3%, перемотка 8 ч,
    риск ×0.6); 100 — без рамок (порог −12, позиций без лимита, EV-гейт и
    GPT-вето сняты, вечерние покупки разрешены, перемотки нет, риск ×3)."""
    from app import risk_profile as rp
    s = rp.profile(0)
    assert s["conf_min_shift"] == 12 and s["max_positions"] == 3
    assert abs(s["ev_min_pct"] - 0.030) < 1e-9
    assert s["sold_cooldown_hours"] == 8.0 and s["risk_per_trade_mult"] == 0.6
    w = rp.profile(100)
    assert w["conf_min_shift"] == -12 and w["max_positions"] is None
    assert w["ev_gate"] is False and w["gpt_veto"] is False
    assert w["late_session_block"] is False
    assert w["sold_cooldown_hours"] == 0.0 and w["risk_per_trade_mult"] == 3.0


def test_profile_clamps_and_monotonic():
    """Уровень за пределами 0..100 обрезается; предохранители ослабевают
    монотонно слева направо (без скачков)."""
    from app import risk_profile as rp
    assert rp.profile(-7)["level"] == 0
    assert rp.profile(155)["level"] == 100
    evs = [rp.profile(l)["ev_min_pct"] for l in range(0, 81, 10)]
    assert evs == sorted(evs, reverse=True)
    hrs = [rp.profile(l)["sold_cooldown_hours"] for l in range(0, 101, 10)]
    assert hrs == sorted(hrs, reverse=True)


def test_profile_switch_thresholds():
    """Выключатели снимаются по порогам, не по краям: 70 открывает вечер,
    80 снимает EV-гейт, 85 — GPT-вето, 90 — перемотку."""
    from app import risk_profile as rp
    p69, p70 = rp.profile(69), rp.profile(70)
    p79, p80 = rp.profile(79), rp.profile(80)
    p84, p85 = rp.profile(84), rp.profile(85)
    p89, p90 = rp.profile(89), rp.profile(90)
    assert p69["late_session_block"] and not p70["late_session_block"]
    assert p79["ev_gate"] and not p80["ev_gate"]
    assert p84["gpt_veto"] and not p85["gpt_veto"]
    assert p89["sold_cooldown_hours"] > 0 and p90["sold_cooldown_hours"] == 0.0


# ============================== API + персистентность ==============================

def test_agent_risk_endpoint_and_persistence(tmp_path, monkeypatch):
    """POST /api/agent/risk меняет уровень и запоминает его в state-файле —
    рестарт бэкенда шкалу не сбрасывает; мусор клэмпится, строка = 422."""
    from fastapi.testclient import TestClient

    import app.main as m
    from app import agent as ag
    monkeypatch.setattr(ag, "_STATE_PATH", tmp_path / "agent_state.json")
    monkeypatch.setattr(ag, "_ACT_PATH", tmp_path / "act.jsonl")
    import json as _json
    old = ag.current_risk_level()
    try:
        c = TestClient(m.app)
        st = c.post("/api/agent/risk", json={"level": 0}).json()
        assert st["risk_level"] == 0
        assert st["risk"]["title"].startswith("🛡")
        assert _json.loads((tmp_path / "agent_state.json").read_text())[
            "risk_level"] == 0
        c.post("/api/agent/risk", json={"level": 100})
        assert _json.loads((tmp_path / "agent_state.json").read_text())[
            "risk_level"] == 100
        # мусор: 999 → клэмп в 100; строка → 422 (pydantic)
        assert c.post("/api/agent/risk", json={"level": 999}).json()[
            "risk_level"] == 100
        assert c.post("/api/agent/risk", json={"level": "abc"}).status_code == 422
    finally:
        ag.set_risk_level(old)


# ============================== автоторговля ==============================

@pytest.fixture()
def auto_env(monkeypatch):
    """Обвязка: сессия открыта, вечерних блоков нет, ордера — мок,
    фоновые GPT-потоки не рождаются."""
    import app.main as m
    from app import agent as ag
    monkeypatch.setattr(m, "_market_session_now", lambda: (True, "тест"))
    monkeypatch.setattr(m, "_late_session_block_for_mode", lambda *a, **k: None)
    monkeypatch.setattr(m, "_safe_lot", lambda t: 1)
    monkeypatch.setattr(m.config, "MAX_RISK_PER_TRADE_RUB", 10**9)
    monkeypatch.setattr(m, "_gpt_consult", lambda *a, **k: None)
    monkeypatch.setattr(m.threading, "Thread",
                        lambda *a, **k: types.SimpleNamespace(start=lambda: None))
    calls: list = []

    def _exec(ticker, act, advice=None, source="auto", lots=None):
        calls.append({"ticker": ticker, "action": act, "lots": lots})
        return {"ticker": ticker, "action": act, "orders": [], "lots": lots}

    monkeypatch.setattr(m, "_execute_advice", _exec)
    yield m, calls
    ag.set_risk_level(50)


def _entry(advs, positions=0, cash=100000.0):
    return {"positions": [{"ticker": f"T{i}"} for i in range(positions)],
            "market_trend": "flat", "cash": cash, "advice": advs}


def _buy_adv(ticker="SBER", conf=80, price=300.0, stop=290.0, take=320.0):
    return {"ticker": ticker, "kind": "buy", "action": "BUY",
            "confidence": conf, "advice_source": "tech",
            "price": price, "stop_loss_price": stop, "take_profit_price": take}


def test_wild_level_drops_conf_gate(auto_env):
    """Уровень 100: порог снижен на 12 — совет conf 52 (ниже прежних 60)
    больше не скипается «уверенность < …», сделка проходит."""
    m, calls = auto_env
    m.agent.set_risk_level(100)
    res = m._agent_auto_execute(_entry([_buy_adv(conf=52)]))
    assert not res[0].get("skipped"), res[0]
    assert calls and calls[0]["ticker"] == "SBER" and calls[0]["action"] == "BUY"


def test_strict_level_raises_conf_gate(auto_env):
    """Уровень 0: порог режима +12 (60→72) — тот же совет conf 65 (проходил
    бы при балансе) скипается с повышенным порогом."""
    m, calls = auto_env
    m.agent.set_risk_level(0)
    res = m._agent_auto_execute(_entry([_buy_adv(conf=65)]))
    assert "уверенность 65 < 72" in res[0]["skipped"]
    assert not calls


def test_wild_level_removes_ev_gate(auto_env):
    """Уровень 100 (≥80): EV-гейт снят — сделка с плохой математикой
    (EV отрицательный) проходит, хотя при балансе скипалась бы."""
    m, calls = auto_env
    m.agent.set_risk_level(50)
    bad = _buy_adv(conf=60, stop=299.0, take=300.5)   # EV ≈ −0.07%
    res = m._agent_auto_execute(_entry([dict(bad)]))
    assert "математика не сходится" in res[0]["skipped"]
    calls.clear()
    m.agent.set_risk_level(100)
    res2 = m._agent_auto_execute(_entry([dict(bad)]))
    assert "математика не сходится" not in str(res2[0].get("skipped", ""))
    assert calls


def test_strict_level_tightens_ev(auto_env):
    """Уровень 0: EV-порог строже (3% вместо 1.5%) — сделка с EV ~0.4%
    (проходила бы при балансе) скипается, причина называет шкалу рисков."""
    m, calls = auto_env
    m.agent.set_risk_level(0)
    # conf 80 → p=0.8: EV = 0.8×1.3% − 0.2×1% ≈ 0.84% < 3%
    res = m._agent_auto_execute(_entry([_buy_adv(conf=80, stop=297.0,
                                                 take=303.9)]))
    assert "математика не сходится" in res[0]["skipped"]
    assert "шкала рисков 0/100" in res[0]["skipped"]
    assert not calls


def test_wild_level_ignores_sold_cooldown(auto_env):
    """Уровень 100 (≥90): анти-перемотки нет — только что проданная бумага
    снова покупается; при балансе она скипается «перемотка комиссий»."""
    m, calls = auto_env
    m.agent.set_risk_level(50)
    m._mark_sold("HYDR")
    res = m._agent_auto_execute(_entry([_buy_adv(ticker="HYDR", conf=80,
                                                 price=0.5, stop=0.48,
                                                 take=0.54)]))
    assert "перемотка комиссий" in res[0]["skipped"]
    calls.clear()
    m.agent.set_risk_level(100)
    m._mark_sold("HYDR")
    res2 = m._agent_auto_execute(_entry([_buy_adv(ticker="HYDR", conf=80,
                                                  price=0.5, stop=0.48,
                                                  take=0.54)]))
    assert "перемотка комиссий" not in str(res2[0].get("skipped", ""))
    assert calls
    m._SOLD_COOLDOWN.clear()


def test_wild_level_no_position_limit(auto_env):
    """Уровень 100: лимит позиций снят — покупка при 5 открытых всё равно
    проходит (при балансе был бы скип «максимум 5»)."""
    m, calls = auto_env
    m.agent.set_risk_level(50)
    res = m._agent_auto_execute(_entry([_buy_adv()], positions=5))
    assert "лимит позиций" in res[0]["skipped"]
    calls.clear()
    m.agent.set_risk_level(100)
    res2 = m._agent_auto_execute(_entry([_buy_adv()], positions=5))
    assert "лимит позиций" not in str(res2[0].get("skipped", ""))
    assert calls


def test_strict_level_position_limit_mentions_scale(auto_env):
    """Уровень 0: лимит 3 позиции — при 3 открытых покупка скипается,
    причина ссылается на шкалу рисков."""
    m, calls = auto_env
    m.agent.set_risk_level(0)
    res = m._agent_auto_execute(_entry([_buy_adv(conf=90)], positions=3))
    assert "лимит позиций: максимум 3 открытых" in res[0]["skipped"]
    assert "шкала рисков 0/100" in res[0]["skipped"]
    assert not calls


def test_wild_level_no_late_session_block(auto_env, monkeypatch):
    """Уровень 100 (≥70): вечерние покупки разрешены — текст блока поздней
    сессии игнорируется; при балансе покупка переносится на завтра."""
    m, calls = auto_env
    monkeypatch.setattr(m, "_late_session_block_for_mode",
                        lambda *a, **k: "до закрытия сессии меньше часа")
    m.agent.set_risk_level(50)
    res = m._agent_auto_execute(_entry([_buy_adv()]))
    assert "меньше часа" in res[0]["skipped"]
    calls.clear()
    m.agent.set_risk_level(100)
    res2 = m._agent_auto_execute(_entry([_buy_adv()]))
    assert "меньше часа" not in str(res2[0].get("skipped", ""))
    assert calls


def test_wild_level_no_gpt_veto(auto_env, monkeypatch):
    """Уровень 100 (≥85): платный GPT права вето не имеет — его НЕЛЬЗЯ
    позвать (вызовов 0), «GPT против» невозможно; при балансе в зоне
    сомнения GPT вызывается и вето работает."""
    m, calls = auto_env
    gate_calls: list = []

    def _veto(t, act, adv, entry, learning):
        gate_calls.append(t)
        return "GPT против"

    monkeypatch.setattr(m, "_gpt_gate", _veto)
    m.agent.set_risk_level(100)
    res = m._agent_auto_execute(_entry([_buy_adv(conf=65)]))  # зона сомнения
    assert not gate_calls
    assert "GPT против" not in str(res[0].get("skipped", ""))
    assert calls
    calls.clear()
    m.agent.set_risk_level(50)
    res2 = m._agent_auto_execute(_entry([_buy_adv(conf=65)]))
    assert gate_calls
    assert "GPT против" in res2[0]["skipped"]
    assert not calls


def test_buy_risk_ceiling_scales_with_slider(auto_env, monkeypatch):
    """Потолок риска на сделку × множитель шкалы: при MAX_RISK 1000 ₽ и
    риске 10 ₽/лот баланс даёт 100 лотов, строгий (×0.6) — 60."""
    m, calls = auto_env
    monkeypatch.setattr(m.config, "MAX_RISK_PER_TRADE_RUB", 1000)
    m.agent.set_risk_level(50)
    m._agent_auto_execute(_entry([_buy_adv(conf=90)]))
    assert calls[0]["lots"] == 100
    calls.clear()
    m.agent.set_risk_level(0)
    m._agent_auto_execute(_entry([_buy_adv(conf=90)]))
    assert calls[0]["lots"] == 60
