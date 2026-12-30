"""Волна 27: 3-летний depth-контекст в вопросе GPT ДО сделки.

Раньше «сезонность 3 года» в вопросе считалась по 120 свечам (~4 месяца),
а глубокий разбор истории уходил GPT только ПОСЛЕ сделки (_gpt_history_review).
Теперь _depth_ctx (кэш 6 ч) честно собирает 1095 дней и кладёт в вопрос
коридор 3 лет, положение цены, доходность по годам и макс. просадку.
"""
from __future__ import annotations

import time as _time

import pytest


def _candles(days: int = 400, base: float = 100.0) -> list[dict]:
    import math
    out = []
    for i in range(days):
        # мягкий рост с синус-качелями, чтобы были и коридор, и экстремумы;
        # месяцы циклим 1..12 — у каждого месяца есть наблюдения для сезонности
        p = base * (1.0 + 0.001 * i + 0.03 * math.sin(i / 9.0))
        out.append({"ts": f"2025-{1 + i % 12:02d}-{1 + (i // 12) % 28:02d}T00:00:00Z",
                    "open": p * 0.999, "high": p * 1.005,
                    "low": p * 0.995, "close": p, "volume": 1_000_000})
    return out


def test_depth_ctx_builds_and_caches(monkeypatch):
    """_depth_ctx отдаёт season+depth3y на реальном depth_analysis и кэшируется."""
    import app.main as m
    calls = {"n": 0}

    def fake_fetch(ticker: str, days: int):
        calls["n"] += 1
        return _candles(days), "TEST"

    monkeypatch.setattr(m, "_fetch_candles", fake_fetch)
    monkeypatch.setattr(m, "collect_history", lambda f, t, days=1095: f(t, days))
    m._DEPTH_CTX.clear()
    try:
        ctx = m._depth_ctx("TEST")
        assert ctx.get("season"), "сезонность не собралась"
        d3 = ctx.get("depth3y") or ""
        for marker in ("коридор", "3 года", "просадка"):
            assert marker in d3, f"нет маркера «{marker}» в depth3y: {d3}"
        # кэш: второй вызов не дёргает fetch
        m._depth_ctx("TEST")
        assert calls["n"] == 1
    finally:
        m._DEPTH_CTX.clear()


def test_depth_ctx_empty_on_short_history(monkeypatch):
    """Мало истории (<60 свечей) — пустой dict, а не падение."""
    import app.main as m
    monkeypatch.setattr(m, "_fetch_candles", lambda t, d: (_candles(30), "TEST"))
    monkeypatch.setattr(m, "collect_history", lambda f, t, days=1095: f(t, days))
    m._DEPTH_CTX.clear()
    try:
        assert m._depth_ctx("SHORT") == {}
    finally:
        m._DEPTH_CTX.clear()


def test_build_question_renders_depth3y():
    """Вопрос GPT содержит блок ИСТОРИЯ 3 ГОДА с выжимкой."""
    from app.gpt_advisor import build_question
    q = build_question("SBER", "BUY", {
        "price": 280, "depth3y": ("коридор 3 года 200–330 ₽ (текущая цена в "
                                  "65% диапазона), за 3 года +18.4%, макс. "
                                  "просадка -35.1%, волатильность 32.5%, "
                                  "по годам: 2024: +12%, 2025: +3%")})
    assert "ИСТОРИЯ 3 ГОДА" in q
    assert "коридор 3 года 200–330" in q
    assert "65% диапазона" in q and "макс. просадка" in q
    # без depth3y блока нет и вопрос не падает
    q2 = build_question("GAZP", "BUY", {"price": 130})
    assert "ИСТОРИЯ 3 ГОДА" not in q2


def test_gpt_consult_ctx_carries_depth3y(monkeypatch, tmp_path):
    """_gpt_consult кладёт depth3y/season в ctx вопроса (ловим build_question)."""
    import app.main as m

    monkeypatch.setattr(m.gpt_advisor, "available", lambda: True)
    monkeypatch.setattr(m.gpt_advisor, "status",
                        lambda: {"available": True, "browser_open": True,
                                 "logged_in": True, "error": None,
                                 "weight": 0.6, "enabled": True})
    monkeypatch.setattr(m, "_gpt_last_ask_dt", lambda t: None)
    # «свежий» кэш depth-контекста — пересчитываться не должен
    monkeypatch.setattr(m, "_DEPTH_CTX", {"SBER": (_time.time(), {
        "season": "месяц 12 за 3 года: средняя 2.1%, винрейт 66% (3 года)",
        "depth3y": "коридор 3 года 200–330 ₽ (текущая цена в 65% диапазона)"})})
    monkeypatch.setattr(m, "_market_regime", lambda days=90: {"trend": "flat",
                                                              "source": "test",
                                                              "strength": 0.0,
                                                              "vol_%": 0.0})
    monkeypatch.setattr(m, "fetch_news", lambda feeds=None: [])
    monkeypatch.setattr(m, "econ_digest", lambda hours=24, max_items=40: {"items": []})
    monkeypatch.setattr(m, "create_connection", lambda p: _FakeConn())
    monkeypatch.setattr(m.config, "DB_PATH", tmp_path / "t.db")
    captured = {}

    def fake_build(ticker, action, ctx):
        captured.update(ctx)
        return "тестовый вопрос"

    monkeypatch.setattr(m.gpt_advisor, "build_question", fake_build)
    monkeypatch.setattr(m.gpt_advisor, "ask",
                        lambda q, timeout=120, wait_lock=True:
                        "ВЕРДИКТ: ДЕРЖАТЬ\nУВЕРЕННОСТЬ: 70%")
    monkeypatch.setattr(m.gpt_advisor, "save_qa", lambda *a, **k: None)
    res = m._gpt_consult("SBER", "BUY", {"price": 280, "confidence": 68}, "flat")
    assert res and res["verdict"] == "HOLD"
    assert "depth3y" in captured and "коридор 3 года" in captured["depth3y"]
    assert "season" in captured


class _FakeConn:
    def execute(self, *a, **k):
        return self

    def fetchall(self):
        return []

    def close(self):
        pass
