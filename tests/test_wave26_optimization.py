"""Волна 26 — оптимизация анализа: MACD, свечные паттерны, уровни, бета,
кэш рыночного режима и умный голос №2 «рынок + новости» (1:1:1)."""
from __future__ import annotations

import numpy as np
import pytest

from app.analysis import (beta, candle_patterns, macd, support_resistance,
                          analysis_summary)
from app.main import _market_situation_score
from app.strategies import ensemble, strategy_macd_cross


def _mk(closes, volume=1000.0):
    """Свечи из закрытий: [{ts, open, high, low, close, volume}]."""
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        out.append({"ts": str(i), "open": o, "high": max(o, c) * 1.001,
                    "low": min(o, c) * 0.999, "close": c, "volume": volume})
    return out


# ----------------------------- MACD -----------------------------

def test_macd_uptrend_hist_positive_and_growing():
    # ускоряющийся рост (квадратичный импульс): гистограмма растёт
    closes = [100 + 0.02 * i * i for i in range(60)]
    m = macd(closes)
    assert m["hist"] > 0
    assert m["hist"] > m["prev_hist"]


def test_macd_short_series_zero():
    m = macd([100.0] * 10)
    assert m == {"macd": 0.0, "signal_line": 0.0, "hist": 0.0, "prev_hist": 0.0}


def test_strategy_macd_cross_registered_in_ensemble():
    closes = [100 + 0.02 * i * i for i in range(60)]   # ускоряющийся рост
    sig = strategy_macd_cross(_mk(closes))
    assert sig["action"] == "BUY"
    names = [s["strategy"] for s in ensemble(_mk(closes))["signals"]]
    assert "macd_cross" in names   # ансамбль стал из 6 стратегий


# ------------------------ свечные паттерны ------------------------

def test_hammer_after_decline():
    # предыдущая свеча падения, последняя — молот: длинная нижняя тень,
    # тело вверху диапазона (верхняя тень меньше тела)
    prev = {"ts": "0", "open": 100, "high": 100.5, "low": 92, "close": 93,
            "volume": 100}
    last = {"ts": "1", "open": 93.2, "high": 93.7, "low": 88, "close": 93.5,
            "volume": 100}
    pats = candle_patterns([prev, last])
    assert any("молот" in p for p in pats)


def test_bullish_engulfing():
    prev = {"ts": "0", "open": 100, "high": 100.5, "low": 96.5, "close": 97,
            "volume": 100}
    last = {"ts": "1", "open": 96.8, "high": 102, "low": 96.5, "close": 101,
            "volume": 200}
    pats = candle_patterns([prev, last])
    assert any("бычье поглощение" in p for p in pats)


def test_doji_detected():
    prev = {"ts": "0", "open": 100, "high": 101, "low": 99, "close": 100.5,
            "volume": 100}
    last = {"ts": "1", "open": 100.2, "high": 102, "low": 98, "close": 100.25,
            "volume": 100}
    pats = candle_patterns([prev, last])
    assert any("доджи" in p for p in pats)


def test_no_patterns_on_flat_body():
    c = {"ts": "0", "open": 100, "high": 100.2, "low": 99.8, "close": 100.1,
         "volume": 100}
    assert candle_patterns([c]) == []


# ------------------- уровни поддержки/сопротивления -------------------

def test_support_resistance_finds_levels():
    # пилообразный ряд: развороты на 100 и 110
    closes = []
    for _ in range(6):
        closes += list(np.linspace(100, 110, 10)) + list(np.linspace(110, 100, 10))
    closes.append(105.0)
    lv = support_resistance(closes, n=len(closes))
    assert lv["support"] and max(lv["support"]) < 105.0
    assert lv["resistance"] and min(lv["resistance"]) > 105.0


def test_support_resistance_short_series():
    assert support_resistance([100, 101, 102]) == {"support": [], "resistance": []}


# ------------------------------ бета ------------------------------

def test_beta_market_like_series():
    rng = np.random.default_rng(42)
    index = list(np.cumsum(rng.normal(0, 1, 80)) + 100)
    asset = [100 + (v - 100) * 1.0 for v in index]   # бета = 1
    b = beta(asset, index)
    assert b is not None and 0.8 <= b <= 1.2


def test_beta_inverse_series_low():
    rng = np.random.default_rng(7)
    index = list(np.cumsum(rng.normal(0, 1, 80)) + 100)
    asset = [100 - (v - 100) for v in index]          # обратное движение
    b = beta(asset, index)
    assert b is not None and b < 0


def test_beta_short_series_none():
    assert beta([100] * 10, [100] * 10) is None


# --------------------------- анализ-сводка ---------------------------

def test_analysis_summary_has_wave26_blocks():
    closes = list(np.linspace(100, 120, 60))
    sm = analysis_summary(_mk(closes))
    assert "macd_12_26_9" in sm
    assert "levels" in sm
    assert set(sm["levels"]) == {"support", "resistance"}


# ------------------- рыночный режим: кэш и сила -------------------

def test_market_regime_cached(monkeypatch):
    import app.market_regime as mr
    calls = {"n": 0}

    def fake_fetch(days=40, timeout=10.0):
        calls["n"] += 1
        # ускоряющийся рост: slope > 0.002 → тренд up
        return [{"ts": str(i), "close": 3000 * (1 + 0.001 * i * i)}
                for i in range(60)]

    monkeypatch.setattr(mr, "fetch_imoex_candles", fake_fetch)
    monkeypatch.setattr(mr, "_REGIME_CACHE", {"ts": 0.0, "data": None})
    r1 = mr.market_regime()
    r2 = mr.market_regime()
    assert calls["n"] == 1                      # второй вызов из кэша
    assert r1 == r2
    assert r1["trend"] == "up"
    assert r1["strength"] > 0.0
    assert "vol_%" in r1


def test_long_penalty_unchanged():
    from app.market_regime import long_penalty_points
    assert long_penalty_points("down") == 15.0
    assert long_penalty_points("flat") == 5.0
    assert long_penalty_points("up") == 0.0


# --------------- голос №2 «рынок + новости» (1:1:1) ---------------

def test_market_score_tone_strength_now_weighted():
    # тон −2 при 5 новостях должен бить сильнее, чем тон −1 при 1 новости
    strong = _market_situation_score(-2, None, news_count=5)
    weak = _market_situation_score(-1, None, news_count=0)
    assert strong < 50 - 10
    assert 50 - 15 < weak < 50


def test_market_score_regime_strength_matters(monkeypatch):
    # main.py держит собственную ссылку _market_regime — патчим именно её
    monkeypatch.setattr("app.main._market_regime",
                        lambda days=90: {"trend": "down", "source": "imoex",
                                         "strength": 1.0, "vol_%": 20.0})
    strong_down = _market_situation_score(0, "down")
    monkeypatch.setattr("app.main._market_regime",
                        lambda days=90: {"trend": "down", "source": "imoex",
                                         "strength": 0.0, "vol_%": 20.0})
    weak_down = _market_situation_score(0, "down")
    assert strong_down < weak_down              # сильный downtrend весит больше
    assert strong_down <= 50 - 16


def test_market_score_bounds():
    assert 0 <= _market_situation_score(2, "up", news_count=5) <= 100
    assert 0 <= _market_situation_score(-2, "down", news_count=5) <= 100
    neutral = _market_situation_score(0, None)
    assert neutral == 50


# ------------------- score: бета-усиление штрафа -------------------

def test_score_beta_scales_market_penalty():
    from app.score import instrument_score
    rng = np.random.default_rng(3)
    index = list(np.cumsum(rng.normal(0, 0.01, 80)) * 100 + 100)
    # высокая бета: бумага усиливает движение индекса
    high_beta = [100 * (1 + 2 * (v / 100 - 1)) for v in index]
    low_beta = [100 * (1 + 0.3 * (v / 100 - 1)) for v in index]
    idx_closes = [float(v) for v in index]
    candles_hb = _mk([float(v) for v in high_beta])
    candles_lb = _mk([float(v) for v in low_beta])
    s_hb = instrument_score(candles_hb, market_trend="down",
                            index_closes=idx_closes)["market_regime"]["penalty_applied"]
    s_lb = instrument_score(candles_lb, market_trend="down",
                            index_closes=idx_closes)["market_regime"]["penalty_applied"]
    assert s_hb > s_lb                          # высокобетовая штрафуется сильнее
    assert s_hb <= 15 * 1.4 + 1e-6


def test_score_without_index_backward_compatible():
    from app.score import instrument_score
    candles = _mk(list(np.linspace(100, 105, 40)))
    card = instrument_score(candles, market_trend="down")
    assert card["market_regime"]["penalty_applied"] == 15.0
