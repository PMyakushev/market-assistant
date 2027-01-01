"""Тесты супер-проекта: Калман/анализ, стратегии/ансамбль, бэктест, скоринг, клиент v2."""
import math
import os

import numpy as np
import datetime
import pytest

from app.analysis import (analysis_summary, bollinger, drawdown, kalman_adaptive,
                          kalman_smooth, momentum, volume_anomaly)
from app.backtest import run_backtest
from app.score import instrument_score
from app.strategies import STRATEGIES, ensemble, strategy_rsi_extremes
from app.tinkoff_client import _quotation_to_float, INTERVALS, TinkoffError


# ---------------- фикстуры ----------------

def _trend_candles(n=60, up=True, base=100.0):
    """Линейный тренд с шумом — детерминированный."""
    rng = np.random.RandomState(42)
    out = []
    price = base
    for i in range(n):
        drift = 0.4 if up else -0.4
        o = price
        c = price + drift + rng.randn() * 0.3
        out.append({"ts": f"2026-01-{i:02d}T10:00:00Z", "open": round(o, 2),
                    "high": round(max(o, c) + 0.2, 2), "low": round(min(o, c) - 0.2, 2),
                    "close": round(c, 2), "volume": float(10_000 + rng.randint(-3000, 3000))})
        price = c
    return out


# ---------------- Калман и анализ ----------------

def test_kalman_smooth_removes_noise():
    # на плоском сигнале Калман обязан шум «давить» (у трендового ряда малый q
    # даёт лаг — это корректное поведение, не баг)
    rng = np.random.RandomState(7)
    true = np.full(50, 110.0)
    noisy = true + rng.randn(50) * 2.0
    smooth = kalman_smooth(noisy, q=0.1, r=4.0)
    assert smooth.shape == (50,)
    err_noisy = np.abs(noisy - true).mean()
    err_smooth = np.abs(smooth - true).mean()
    assert err_smooth < err_noisy
    # на трендовом ряду адаптивный Калман не отстаёт сильнее шума
    true_ramp = np.linspace(100, 120, 50)
    noisy_ramp = true_ramp + rng.randn(50) * 2.0
    k = kalman_adaptive(noisy_ramp)
    err_k = np.abs(np.asarray(k["smooth"]) - true_ramp).mean()
    assert err_k < np.abs(noisy_ramp - true_ramp).mean()


def test_kalman_adaptive_detects_trend():
    k = kalman_adaptive([100 + i * 0.5 for i in range(40)])
    assert k["trend"] == "up"
    assert k["trend_strength"] > 0
    k2 = kalman_adaptive([100 - i * 0.5 for i in range(40)])
    assert k2["trend"] == "down"


def test_analysis_summary_safe_on_short_data():
    s = analysis_summary([{"close": 100.0, "volume": 1}])
    assert s["bars"] == 1 and "last_close" in s
    s2 = analysis_summary([])
    assert s2["bars"] == 0


def test_bollinger_drawdown_momentum_volume():
    closes = [100, 101, 99, 102, 100] * 8
    bb = bollinger(closes)
    assert bb["upper"] > bb["middle"] > bb["lower"] > 0
    dd = drawdown(closes)
    assert dd["current_dd"] <= 0 and dd["max_dd"] <= 0
    m = momentum(closes)
    assert set(m) == {"chg_1", "chg_5", "chg_20"}
    va = volume_anomaly([100] * 20 + [300])
    assert va["ratio"] == 3.0


# ---------------- стратегии и ансамбль ----------------

def test_strategies_registry_complete():
    assert {"sma_cross", "rsi_extremes", "bollinger_bounce",
            "kalman_trend", "volume_spike"} <= set(STRATEGIES)
    assert {"swing_zscore", "swing_pullback", "swing_breakout"} <= set(STRATEGIES)


def test_rsi_extremes_oversold_buys():
    # серия падений -> перепроданность
    candles = [{"close": max(100 - i * 1.5, 1), "volume": 1000, "ts": str(i)}
               for i in range(30)]
    sig = strategy_rsi_extremes(candles)
    assert sig["action"] == "BUY" and sig["reasons"]


def test_ensemble_vote_shape():
    res = ensemble(_trend_candles(60, up=True))
    assert res["vote"] in ("BUY", "SELL", "HOLD")
    assert -100 <= res["score"] <= 100
    assert 0 <= res["agree"] <= 1
    assert len(res["signals"]) == len(STRATEGIES) - 3   # свинги вне ансамбля
    # каждый сигнал имеет обязательные поля и аргументы-причины
    for s in res["signals"]:
        assert {"strategy", "action", "confidence", "reasons"} <= set(s)
        assert 0 <= s["confidence"] <= 100
        if s["action"] in ("BUY", "SELL"):
            assert s["reasons"], "активный сигнал обязан иметь аргументы"


def test_ensemble_up_trend_tends_buy():
    res = ensemble(_trend_candles(60, up=True))
    assert res["vote"] in ("BUY", "HOLD")
    assert res["score"] > 0


# ---------------- бэктест ----------------

def test_backtest_metrics_and_errors():
    r = run_backtest(_trend_candles(80, up=True), strategy="sma_cross")
    assert "error" not in r
    assert -100 < r["total_return_%"] < 1000
    assert r["bars"] == 80
    assert r["max_drawdown_%"] <= 0
    assert isinstance(r["trades"], int)
    bad = run_backtest(_trend_candles(80), strategy="нет такой")
    assert "error" in bad
    short = run_backtest(_trend_candles(10), strategy="sma_cross")
    assert "error" in short


def test_backtest_strategies_all_run():
    for name in STRATEGIES:
        r = run_backtest(_trend_candles(80, up=False), strategy=name)
        assert "error" not in r, name
        assert r["buy_hold_return_%"] < 0  # нисходящий тренд


# ---------------- скоринг ----------------

def test_instrument_score_cards():
    strong = instrument_score(_trend_candles(60, up=True))
    weak = instrument_score(_trend_candles(60, up=False))
    assert strong["score"] is not None and weak["score"] is not None
    assert 0 <= strong["score"] <= 100 and 0 <= weak["score"] <= 100
    assert strong["score"] > weak["score"], "сильный тренд должен scoring выше"
    assert set(strong["components"]) == {"trend", "rsi", "momentum", "bollinger", "drawdown"}
    short = instrument_score(_trend_candles(10))
    assert short["score"] is None and "мало" in short["verdict"]


# ---------------- клиент v2 ----------------

def test_quotation_to_float():
    assert _quotation_to_float({"units": "123", "nano": 450000000}) == pytest.approx(123.45)
    assert _quotation_to_float({"units": "-1", "nano": 500000000}) == pytest.approx(-1.5)
    assert _quotation_to_float(None) == 0.0
    assert _quotation_to_float(7.5) == 7.5


def test_intervals_mapping():
    assert INTERVALS["day"] == "CANDLE_INTERVAL_DAY"
    assert INTERVALS["15min"] == "CANDLE_INTERVAL_15_MIN"


def test_client_demo_mode_and_order_guard():
    from app.tinkoff_client import TinkoffClient
    c = TinkoffClient(token="", sandbox=False)  # без токена -> DEMO
    assert c.demo is True
    inst = c.get_instrument_by_ticker("SBER")
    assert inst["demo"] and inst["figi"].startswith("DEMO-")
    candles = c.get_candles(inst["figi"], None, None, "day")
    assert len(candles) > 0 and all("close" in x for x in candles)
    # даже в DEMO без токена предохранитель не мешает, но на проде без токена demo
    pf = c.get_portfolio()
    assert pf["demo"] and pf["positions"]


def test_real_account_order_guard():
    from unittest.mock import patch
    from app.tinkoff_client import TinkoffClient
    # имитируем продовый контур (токен есть, sandbox=false): заявки ЗАПРЕЩЕНЫ.
    # ALLOW_REAL_ORDERS форсируем False — тест не должен зависеть от .env владельца.
    with patch.object(TinkoffClient, "__init__",
                      lambda self, token=None, sandbox=None: None), \
         patch("app.config.config.ALLOW_REAL_ORDERS", False):
        c = TinkoffClient()
        c.demo = False
        c.sandbox = False
        with pytest.raises(TinkoffError):
            c.post_market_order("BBG004730N88", 1, "Buy")


def test_demo_figi_deterministic():
    from app.tinkoff_client import _demo_figi, demo_candles_by_figi
    assert _demo_figi("SBER") == _demo_figi("SBER")
    assert _demo_figi("SBER") != _demo_figi("GAZP")
    assert len(demo_candles_by_figi(_demo_figi("SBER"), bars=30)) == 30
    assert len(demo_candles_by_figi("UNKNOWN-FIGI", bars=5)) == 5


def test_math_sanity():
    assert math.isclose(_quotation_to_float({"units": "0", "nano": 1}), 1e-9, rel_tol=1e-6)


# ---------------- фиксы по ревью (22.12–25.12) ----------------

def test_rsi_flat_series_is_neutral():
    """RSI на плоском ряду (0/0) = 50, а не 100 (фикс ревью)."""
    from app.analysis import rsi
    assert rsi([100.0] * 30) == 50.0
    # чистый рост -> 100, чистое падение -> 0, RSI=0 легитимен
    assert rsi([float(x) for x in range(100, 125)]) == 100.0
    assert rsi([float(x) for x in range(125, 100, -1)]) == 0.0
    # score.py: RSI=0 не должен съедаться 'or 50'
    up = _trend_candles(60, up=False)  # падающий ряд: RSI низкий
    card = instrument_score(up)
    assert card["score"] is not None


def test_kalman_adaptive_on_tiny_series():
    """kalman_adaptive на 5 ценах не падает (фикс IndexError ревью)."""
    res = kalman_adaptive([100.0, 101.0, 99.5, 100.5, 100.2])
    assert res["trend"] == "flat"
    assert res["predicted_next"] == pytest.approx(100.2)
    # и на пустом тоже
    assert kalman_adaptive([])["trend"] == "flat"


def test_backtest_pnl_net_of_fee():
    """pnl сделки в бэктесте учитывает комиссию НА ОБЕИХ сторонах (фикс ревью).

    Плоские цены: вход и выход по одной цене -> убыточная сделка ровно на
    размер двойной комиссии: (1-fee)^2 - 1.
    """
    from app.strategies import STRATEGIES

    def stub(candles, **kw):
        if len(candles) < 34:
            return Signal_dummy(action="HOLD")
        return Signal_dummy(action="BUY" if len(candles) < 36 else "SELL")

    STRATEGIES["stub_flat"] = stub
    try:
        flat = []
        for i in range(45):
            flat.append({"ts": f"2026-02-{i:02d}T10:00:00Z", "open": 100.0,
                         "high": 100.5, "low": 99.5, "close": 100.0,
                         "volume": 1000.0})
        res = run_backtest(flat, strategy="stub_flat", fee=0.003, slippage=0.0)
        assert res.get("trades") == 1
        expected = ((1 - 0.003) ** 2 - 1.0) * 100  # ≈ -0.598%
        assert res["trade_list"][0]["pnl_%"] == pytest.approx(expected, abs=0.01)
        assert res["total_return_%"] == pytest.approx(expected, abs=0.05)
    finally:
        STRATEGIES.pop("stub_flat", None)


class Signal_dummy(dict):
    def __init__(self, action):
        super().__init__({"action": action, "confidence": 90.0, "reasons": ["stub"]})


def test_stop_order_type_stop_loss_not_take_profit():
    """Стоп-ордер: без лимитной цены -> STOP_LOSS, с лимитом -> STOP_LIMIT;
    enum направления — СВОЙ для стоп-заявок (STOP_ORDER_DIRECTION_*), accountId
    обязателен (по докам InvestAPI v2; фикс после реального 30019)."""
    from unittest.mock import patch
    from app.tinkoff_client import TinkoffClient

    captured = []

    def fake_request(self, path, body):
        captured.append(body)
        return {"stopOrderId": "TEST-1"}

    with patch.object(TinkoffClient, "__init__",
                      lambda self, token=None, sandbox=None: None), \
         patch.object(TinkoffClient, "_resolve_account", lambda self, x: "ACC-1"):
        c = TinkoffClient()
        c.demo = False
        c.sandbox = True
        with patch.object(TinkoffClient, "_request", fake_request):
            c.post_stop_order("BBG004730N88", 1, 250.0)
            assert captured[-1]["stopOrderType"] == "STOP_ORDER_TYPE_STOP_LOSS"
            assert captured[-1]["direction"] == "STOP_ORDER_DIRECTION_SELL"
            assert captured[-1]["accountId"] == "ACC-1"
            c.post_stop_order("BBG004730N88", 1, 250.0, limit_price=249.0)
            assert captured[-1]["stopOrderType"] == "STOP_ORDER_TYPE_STOP_LIMIT"
            assert captured[-1]["price"] == {"units": "249", "nano": 0}


def test_portfolio_currencies_dict_and_list():
    """availableCurrencies: контракт v2 — список, но обрабатываем и {money: []}
    (фикс ревью)."""
    from unittest.mock import patch
    from app.tinkoff_client import TinkoffClient

    with patch.object(TinkoffClient, "__init__",
                      lambda self, token=None, sandbox=None: None):
        c = TinkoffClient()
        c.demo = False
        c._instruments = {}
        # get_portfolio резолвит счёт: кладём кэш, чтобы _resolve_account не звал API
        c._default_account = "test-account"
        as_list = {"positions": [], "availableCurrencies": [
            {"currency": "rub", "units": "12500", "nano": 500000000}]}
        as_dict = {"positions": [], "availableCurrencies": {"money": [
            {"currency": "rub", "units": "9900", "nano": 0}]}}

        with patch.object(TinkoffClient, "_request",
                          lambda self, p, b: as_list):
            pf = c.get_portfolio()
            assert pf["available_cash_rub"] == pytest.approx(12500.5)

        with patch.object(TinkoffClient, "_request",
                          lambda self, p, b: as_dict):
            pf = c.get_portfolio()
            assert pf["available_cash_rub"] == pytest.approx(9900.0)


# ---------------- риск-менеджер: фиксы ревью ----------------

def _rm_ok_decision(**over):
    d = {"action": "BUY", "ticker": "SBER", "confidence_score": 90,
         "limit_price": 300.0, "stop_loss_price": 280.0,
         "take_profit_price": 340.0, "risk_reward_ratio": 2.0,
         "quantity_lots": 1}
    d.update(over)
    return d


def _rm_portfolio(**over):
    from app.risk_manager import PortfolioState
    p = PortfolioState(total_rub=100_000.0, available_cash_rub=100_000.0,
                       daily_pnl_rub=0.0, positions=[])
    for k, v in over.items():
        setattr(p, k, v)
    return p


def test_risk_manager_quantity_lots_required():
    """quantity_lots=0/None у активной сделки — запрет (фикс ревью)."""
    from app.risk_manager import RiskLimits, TradingPhase, validate
    limits = RiskLimits()
    phase = TradingPhase(is_trading=True, name="TRADING")
    for bad in (0, None):
        ok, reasons = validate(_rm_ok_decision(quantity_lots=bad),
                               _rm_portfolio(), phase, limits)
        assert not ok
        assert any("quantity_lots" in r for r in reasons)


def test_risk_manager_take_profit_side():
    """Тейк-профит на неправильной стороне цены — запрет (фикс ревью)."""
    from app.risk_manager import RiskLimits, TradingPhase, validate
    limits = RiskLimits()
    phase = TradingPhase(is_trading=True, name="TRADING")
    ok, reasons = validate(
        _rm_ok_decision(take_profit_price=290.0),  # <= цены 300 для BUY
        _rm_portfolio(), phase, limits)
    assert not ok
    assert any("Тейк-профит" in r for r in reasons)
    # зеркально SELL
    d = _rm_ok_decision(action="SELL", ticker="LKOH", limit_price=300.0,
                        stop_loss_price=320.0, take_profit_price=310.0)
    ok, reasons = validate(d, _rm_portfolio(
        positions=[{"ticker": "LKOH", "value_rub": 30_000}]), phase, limits)
    assert not ok
    assert any("Тейк-профит" in r for r in reasons)


def test_risk_manager_sell_without_position_blocked():
    """SELL при отсутствии позиции — запрет (шорт без маржи, фикс ревью)."""
    from app.risk_manager import RiskLimits, TradingPhase, validate
    limits = RiskLimits()
    phase = TradingPhase(is_trading=True, name="TRADING")
    d = _rm_ok_decision(action="SELL", ticker="GAZP", stop_loss_price=320.0,
                        take_profit_price=280.0)
    ok, reasons = validate(d, _rm_portfolio(), phase, limits)
    assert not ok
    assert any("позиции нет" in r for r in reasons)
    # с позицией SELL проходит (при прочих равных)
    ok, reasons = validate(d, _rm_portfolio(
        positions=[{"ticker": "GAZP", "value_rub": 30_000}]), phase, limits)
    assert ok, reasons


# ---------------- prompt_builder / database ----------------

def test_prompt_builder_braces_in_template(tmp_path, monkeypatch):
    """Чужие фигурные скобки в шаблоне (JSON-примеры) не роняют сборку промпта."""
    from app import prompt_builder as pb
    tmpl = tmp_path / "USER_PROMPT_TEMPLATE.md"
    tmpl.write_text("Тикер: {ticker}. Пример JSON: {\"action\": \"BUY\"}\n",  # noqa: P103
                    encoding="utf-8")
    monkeypatch.setattr(pb, "load_template", lambda name: tmpl.read_text("utf-8"))
    text = pb.build_user_prompt({"ticker": "SBER"})
    assert "SBER" in text  # вернулось без исключения


def test_database_init_db_none_conn_raises():
    from app.database import init_db
    with pytest.raises(Exception):
        init_db(None)


# ---------------- экономический парсер и глубокий анализ (26.12) ----------------

from datetime import datetime, timedelta, timezone

def test_econ_filter_and_themes():
    """Макро-фильтр: ключевая ставка/нефть/санкции ловятся, бытовуха — нет."""
    from app.news import econ_theme, is_economic
    assert is_economic("ЦБ РФ повысил ключевую ставку до 18%")
    assert is_economic("Нефть Brent подорожала до $85")
    assert not is_economic("Звезда открыла новый ресторан в Москве")
    theme, impact = econ_theme("Банк России повысил ключевую ставку")
    assert theme == "Ставка ЦБ" and "укрепляет рубль" in impact
    theme, _ = econ_theme("Санкции против экспорта металлов расширены")
    assert theme == "Санкции/геополитика"


def test_econ_digest_rule_based(monkeypatch):
    """econ_digest работает без сети и без LLM (fetch_news замокан)."""
    import app.news as news_mod
    fake = [
        {"ts": datetime.now(timezone.utc).isoformat(), "source": "Тест",
         "title": "ЦБ РФ сохранил ключевую ставку", "link": "x"},
        {"ts": datetime.now(timezone.utc).isoformat(), "source": "Тест",
         "title": "Нефть Urals подешевела на фоне санкций", "link": "y"},
        {"ts": datetime.now(timezone.utc).isoformat(), "source": "Тест",
         "title": "Спортсмен выиграл матч", "link": "z"},
    ]
    monkeypatch.setattr(news_mod, "fetch_news", lambda *a, **kw: fake)
    d = news_mod.econ_digest(hours=24)
    assert d["count"] == 2
    assert set(d["themes"]) == {"Ставка ЦБ", "Нефть"}
    assert d["items"][0]["theme"] == "Ставка ЦБ"
    assert "impact" in d["items"][0]


def test_depth_analysis_synthetic():
    """Глубокий анализ на синтетических 3 годах: сезонность, выбросы, коридор."""
    from app.depth import depth_analysis, narrative_text, outliers
    rng = np.random.RandomState(7)
    candles = []
    price = 100.0
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for i in range(1095):
        # сезонность: декабрь +1%, май -1%
        month = int((base + timedelta(days=i)).strftime("%m"))
        drift = 0.01 if month == 12 else (-0.01 if month == 5 else 0.0)
        close = price * (1 + drift + rng.randn() * 0.004)
        candles.append({"ts": (base + timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "open": price, "high": max(price, close) * 1.001,
                        "low": min(price, close) * 0.999, "close": close,
                        "volume": 1000.0})
        price = close
    stats = depth_analysis(candles)
    assert stats["bars"] == 1095
    assert len(stats["seasonality"]) == 12
    dec = next(r for r in stats["seasonality"] if r["month"] == 12)
    may = next(r for r in stats["seasonality"] if r["month"] == 5)
    assert dec["avg_%"] > may["avg_%"]      # сезонность поймана
    assert stats["range_3y"]["position_%"] is not None
    assert "НЕ прогноз" in narrative_text(stats)
    # выбросы на ровном ряду могут отсутствовать — проверяем форму
    assert isinstance(outliers(candles), list)


def test_depth_forecast_and_what_if():
    """Прогнозный конус (тренд+±1σ) и расчёт «а если бы купил» по истории."""
    from app.depth import forecast_cone, what_if
    base = datetime(2026, 12, 27, tzinfo=timezone.utc)
    candles = []
    price = 100.0
    for i in range(400):
        # рост ~0.15%/день + детерминированный шум (иначе vol=0 и конус вырожден)
        close = price * (1 + 0.0015 + (0.002 if i % 2 else -0.002))
        candles.append({"ts": (base - timedelta(days=400 - i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "open": price, "high": max(price, close),
                        "low": min(price, close), "close": close, "volume": 1000.0})
        price = close
    fc = forecast_cone(candles)
    assert fc is not None and fc["trend"] == "up"
    assert len(fc["points"]) == 31
    p = fc["points"][-1]
    assert p["upper"] > p["center"] > p["lower"]
    assert fc["change_30d_%"] > 0
    # даты конуса идут за последнюю свечу
    assert fc["points"][0]["date"] == candles[-1]["ts"][:10]
    # мало истории — прогноз не строим
    assert forecast_cone(candles[:20]) is None

    wi = what_if(candles, amount=100_000.0)
    labels = [r["label"] for r in wi]
    assert "3 года" not in labels          # истории всего 400 дней
    assert "1 год" in labels and "3 месяца" in labels
    w1 = next(r for r in wi if r["label"] == "1 год")
    assert w1["pnl_%"] > 20                # 0.15%/день ≈ +73% годовых минус комиссия
    assert w1["value"] > 100_000.0 and w1["cagr_%"] is not None
    # на падающей бумаге — убыток
    down = [{"ts": c["ts"], "close": 200.0 - i * 0.2} for i, c in enumerate(candles)]
    wd = what_if(down, amount=100_000.0)
    assert all(r["pnl"] < 0 for r in wd)
    # выводы включают прибыль и прогноз
    from app.depth import depth_analysis
    stats = depth_analysis(candles)
    text = " ".join(stats["conclusions"])
    assert "100 000" in text and "Куда пойдёт" in text


def test_collect_history_merges_chunks():
    """collect_history склеивает куски без дублей по ts."""
    from app.depth import collect_history
    calls = []
    def fake_fetch(ticker, days):
        calls.append(days)
        # каждый вызов даёт свои свечи
        base = datetime(2025, 12, 31, tzinfo=timezone.utc) - timedelta(days=sum(calls))
        return [{"ts": (base + timedelta(days=j)).strftime("%Y-%m-%dT00:00:00Z"),
                 "close": float(j)} for j in range(3)], "FAKE"
    candles, src = collect_history(fake_fetch, "SBER", days=700, chunk_days=350)
    assert src == "FAKE"
    ts_list = [c["ts"] for c in candles]
    assert len(ts_list) == len(set(ts_list))
    assert candles == sorted(candles, key=lambda c: c["ts"])


# ---------------- волна 1: ATR-стопы, slippage/LQDT в бэктесте (26.12 вечер) ----------------

def test_atr_and_recommended_stop():
    """ATR(14) считается по true range, стопы 1.5x/2x ниже последней цены."""
    from app.analysis import atr
    candles = _trend_candles(60)
    a = atr(candles)
    close = candles[-1]["close"]
    assert a["atr"] > 0
    assert a["atr_%"] > 0
    assert close - a["stop_long_1_5x"] == pytest.approx(1.5 * a["atr"], abs=0.01)
    assert close - a["stop_long_2x"] == pytest.approx(2.0 * a["atr"], abs=0.01)
    # чем больше множитель ATR, тем дальше стоп от цены
    assert close > a["stop_long_1_5x"] > a["stop_long_2x"]
    # короткий/пустой вход не падает
    assert atr([])["atr"] == 0.0
    assert atr(candles[:1])["atr"] == 0.0
    # ATR попадает в сводку для промпта
    s = analysis_summary(candles)
    assert "atr_14" in s and s["atr_14"]["atr"] > 0


def test_backtest_slippage_worsens_results():
    """Проскальзывание ухудшает доходность: чем больше slip, тем хуже итог."""
    candles = _trend_candles(80)
    base = run_backtest(candles, strategy="sma_cross", slippage=0.0)
    worst = run_backtest(candles, strategy="sma_cross", slippage=0.005)
    assert "slippage_per_trade_%" in base and "annualized_return_%" in base
    if base["trades"] > 0:
        assert worst["total_return_%"] < base["total_return_%"]


def test_backtest_risk_free_alpha():
    """alpha_vs_risk_free считается при заданной безрисковой ставке и меньше alpha_."""
    candles = _trend_candles(80)
    r = run_backtest(candles, strategy="sma_cross", risk_free_annual_pct=15.0)
    assert "risk_free_annual_%" in r
    assert "alpha_vs_risk_free_%" in r
    # за 80 баров (~0.32 года) LQDT даст ~4.6% — итог minus безрисковая база меньше total_return
    assert r["alpha_vs_risk_free_%"] < r["total_return_%"]
    # без ставки поля нет
    r0 = run_backtest(candles, strategy="sma_cross")
    assert "alpha_vs_risk_free_%" not in r0


# ---------------- волна 2: WAL/schema/поводырь/сектор/авто-сверка (26.12 ночь) ----------------

def test_database_wal_and_outcome_migration(tmp_path):
    """create_connection включает busy_timeout; миграция добавляет outcome-колонки."""
    import sqlite3
    from app.database import create_connection, init_db
    db = str(tmp_path / "t.db")
    conn = create_connection(db)
    assert conn is not None
    # v31.01.3: 5с не хватало при скане в ~18 потоков — 9 из 12 кандидатов
    # теряли совет из-за «database is locked»
    assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 30000
    init_db(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(llm_answers)")}
    assert {"outcome", "signal_score", "evaluated_at"} <= cols
    # вторая init_db на уже мигрированной БД не падает
    init_db(conn)
    conn.close()


def test_llm_schema_fallback_on_old_ollama(monkeypatch):
    """Старая Ollama (400 на схему) -> фолбэк на format=json."""
    import httpx
    from app import llm_client as lc

    calls = []

    class FakeResp:
        def __init__(self, code):
            self.status_code = code
            self.text = ""

        def json(self):
            return {"message": {"content": '{"action": "HOLD"}'}}

    def fake_post(self, url, json=None, timeout=None):
        calls.append(json.get("format"))
        return FakeResp(400 if isinstance(json.get("format"), dict) else 200)

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    out = lc.chat("sys", "user", fmt=lc.SIGNAL_JSON_SCHEMA)
    assert out == '{"action": "HOLD"}'
    assert calls[0] is lc.SIGNAL_JSON_SCHEMA   # сначала схема
    assert calls[1] == "json"                  # фолбэк
    # fmt=None — свободный текст: format в payload не уходит вообще
    calls.clear()
    assert lc.chat("sys", "user") == '{"action": "HOLD"}'
    assert calls == [None]
    # required-поля схемы
    assert set(lc.SIGNAL_JSON_SCHEMA["required"]) == {
        "ticker", "action", "quantity_lots", "confidence_score", "reason"}


def test_llm_70_percent_cpu_and_keep_alive(monkeypatch):
    """31.12 (владелец: «проц/оперативку грузи на 70%, решения — быстро»):
    payload несёт num_thread = 70% ядер и keep_alive (модель не выгружается)."""
    from app import llm_client as lc

    captured = {}

    class FakeResp:
        status_code = 200
        text = ""

        def json(self):
            return {"message": {"content": "ok"}}

    def fake_post(self, url, json=None, timeout=None):
        captured.update(json or {})
        return FakeResp()

    monkeypatch.setattr("httpx.Client.post", fake_post)
    lc.chat("sys", "user")

    assert "keep_alive" in captured
    assert captured["keep_alive"].endswith("m")
    threads = captured["options"]["num_thread"]
    cores = os.cpu_count() or 4
    expected = max(1, round(cores * min(100.0, max(1.0, lc.config.LLM_CPU_PERCENT)) / 100.0))
    assert threads == expected
    # 70% по умолчанию: на 8 ядрах это 6 потоков, на 4 — 3 (не всё ядро в 1)
    assert threads == max(1, round(cores * 0.7))
    # keep_alive можно менять из Настроек
    monkeypatch.setattr(lc.config, "LLM_KEEP_ALIVE_MIN", 90)
    lc.chat("sys", "user")
    assert captured["keep_alive"] == "90m"


def test_llm_threads_clamps_to_config_bounds(monkeypatch):
    """_llm_threads: зажим 1..100%, минимум 1 поток."""
    from app import llm_client as lc
    cores = 10
    monkeypatch.setattr(os, "cpu_count", lambda: cores)
    monkeypatch.setattr("os.sched_getaffinity", None, raising=False)
    monkeypatch.setattr(lc.config, "LLM_CPU_PERCENT", 70)
    assert lc._llm_threads() == 7
    monkeypatch.setattr(lc.config, "LLM_CPU_PERCENT", 200)  # >100 — зажим
    assert lc._llm_threads() == 10
    monkeypatch.setattr(lc.config, "LLM_CPU_PERCENT", 0.5)  # <1 — минимум
    assert lc._llm_threads() == 1
    """Композитный режим по большинству трендов + штраф лонгам при down."""
    from app.market_regime import composite_regime, long_penalty_points, trend_from_candles

    up = _trend_candles(60, up=True)
    down = _trend_candles(60, up=False)
    assert trend_from_candles(up) == "up"
    assert trend_from_candles(down) == "down"
    assert composite_regime({"SBER": up, "LKOH": up, "GAZP": down}) == "up"
    assert composite_regime({}) == "flat"
    # ничья — flat
    assert composite_regime({"SBER": up, "GAZP": down}) == "flat"
    assert long_penalty_points("down") == 15.0
    assert long_penalty_points("flat") == 5.0
    assert long_penalty_points(None) == 0.0
    assert long_penalty_points("up") == 0.0
    # штраф реально снижает скоринг
    card_no = instrument_score(_trend_candles(60), market_trend="up")
    card_down = instrument_score(_trend_candles(60), market_trend="down")
    assert card_down["score"] < card_no["score"] - 10
    assert card_down["market_regime"]["penalty_applied"] == 15.0


def test_sector_limit_in_risk_manager():
    """LKOH+ROSN+TATN: по 18% эмитент — ок, сектор 54% — ЗАПРЕЩЕНО."""
    from app.risk_manager import PortfolioState, RiskLimits, TradingPhase, validate

    limits = RiskLimits(max_issuer_percent=20.0, max_sector_percent=35.0)
    phase = TradingPhase()

    def pos(t, v):
        return {"ticker": t, "value_rub": v}

    # LKOH 18% + ROSN 18% = сектор уже 36%; покупка TATN должна быть забракована
    pf = PortfolioState(total_rub=1_000_000.0, available_cash_rub=200_000.0,
                        positions=[pos("LKOH", 180_000), pos("ROSN", 180_000)])
    d = {"ticker": "TATN", "action": "BUY", "confidence_score": 90,
         "limit_price": 700.0, "quantity_lots": 1, "stop_loss_price": 660.0,
         "take_profit_price": 780.0, "risk_reward_ratio": 2.0}
    ok, reasons = validate(d, pf, phase, limits)
    assert not ok
    assert any("сектора" in r for r in reasons)
    # а VEON-R (нефтегаза нет в позиции) — пропускаем по секторному правилу
    pf2 = PortfolioState(total_rub=1_000_000.0, available_cash_rub=200_000.0,
                         positions=[pos("SBER", 150_000)])
    d2 = dict(d, ticker="TATN")
    ok2, reasons2 = validate(d2, pf2, phase, limits)
    assert ok2, reasons2
    # неизвестный тикер — секторальный лимит не применяется
    d3 = dict(d, ticker="UNKX")
    ok3, reasons3 = validate(d3, pf2, phase, limits)
    assert ok3, reasons3


def test_evaluator_win_loss_ambiguous_and_expiry():
    """Авто-сверка: WIN, LOSS, двойной пробой = LOSS (консервативно), EXPIRED."""
    from app.evaluator import _signal_outcome

    def candle(low, high, ts="2026-12-01T10:00:00Z"):
        return {"ts": ts, "low": low, "high": high}

    # BUY: тейк достигнут -> WIN
    assert _signal_outcome("BUY", 95.0, 110.0,
                           [candle(100, 105), candle(101, 111)]) == "WIN"
    # BUY: стоп пробит -> LOSS
    assert _signal_outcome("BUY", 95.0, 110.0, [candle(94, 105)]) == "LOSS"
    # двойной пробой в одной свече -> LOSS (консервативно)
    assert _signal_outcome("BUY", 95.0, 110.0, [candle(94, 112)]) == "LOSS"
    # SELL зеркально: стоп сверху, тейк снизу
    assert _signal_outcome("SELL", 105.0, 90.0, [candle(89, 102)]) == "WIN"
    assert _signal_outcome("SELL", 105.0, 90.0, [candle(96, 106)]) == "LOSS"
    # горизонт исчерпан без пробоев -> EXPIRED
    flat = [candle(99, 101, f"2026-12-{i:02d}T10:00:00Z") for i in range(1, 12)]
    assert _signal_outcome("BUY", 95.0, 110.0, flat) == "EXPIRED"
    # горизонт не исчерпан -> ждём
    assert _signal_outcome("BUY", 95.0, 110.0, flat[:5]) is None


def test_evaluator_full_cycle_on_db(tmp_path):
    """Полный цикл на реальной SQLite: сигнал -> свечи -> outcome + винрейт."""
    import json as _json
    from datetime import datetime, timedelta, timezone
    from app.database import create_connection, init_db, save_llm_answer
    from app.evaluator import evaluate_pending, llm_winrate_summary

    conn = create_connection(str(tmp_path / "t.db"))
    init_db(conn)
    # свечи ПОСЛЕ момента сигнала (сигнал пишется с ts=now): дни +1..+4,
    # low убывает 99..96 — стоп 99 пробивается на второй свече
    base = datetime.now(timezone.utc)
    for i in range(1, 5):
        conn.execute(
            "INSERT INTO candles(ticker, datetime, open, high, low, close, volume, source)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("SBER", (base + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00Z"),
             100.0, 105.0 + i, 100.0 - i, 102.0, 1000, "TEST"))
    conn.commit()
    decision = {"action": "BUY", "stop_loss_price": 99.0, "take_profit_price": 120.0,
                "confidence_score": 80, "quantity_lots": 1}
    save_llm_answer(conn, "SBER", 100.0, "raw", decision, True, [], signal_score=55.0)
    stats = evaluate_pending(conn)
    assert stats["evaluated"] == 1
    row = conn.execute("SELECT outcome FROM llm_answers").fetchone()
    assert row[0] == "LOSS"  # стоп 99 <= low 97 на третьей свече
    # HOLD-сигналы помечаются EXPIRED и не пересматриваются
    save_llm_answer(conn, "SBER", 100.0, "raw", {"action": "HOLD"}, True, [])
    stats2 = evaluate_pending(conn)
    assert stats2["expired"] == 1
    # винрейт: 0 win / 1 loss по скорингу 55 (корзина 50–70)
    summary = llm_winrate_summary(conn)
    assert summary["evaluated"] == 1 and summary["win_rate"] == 0.0
    bucket = next(b for b in summary["by_score_bucket"]
                  if b["score_bucket"] == "50–70")
    assert bucket["losses"] == 1 and bucket["evaluated"] == 1
    conn.close()


# ---------------- Волна 3: дивидендные отсечки (app/dividends.py) ----------------

MOEX_DIVS_JSON = {
    "dividends": {
        "columns": ["secid", "registryclosedate", "declaredodate", "value", "currencyid"],
        "data": [
            ["SBER", "2025-07-10 00:00:00", "2025-04-20", 15.0, "RUB"],   # в прошлом
            ["SBER", "2026-07-10 00:00:00", "2026-04-20", 35.5, "RUB"],   # в будущем
            ["SBER", None, None, 10.0, "RUB"],                             # без даты — пропуск
        ],
    }
}


def test_moex_dividends_parse_and_upcoming():
    """Парсинг MOEX ISS dividends.json: даты, сортировка, ближайшая отсечка."""
    from datetime import datetime, timedelta
    from app.dividends import _moex_parse, upcoming_cutoff

    divs = _moex_parse(MOEX_DIVS_JSON)
    assert len(divs) == 2  # запись без даты отсечена
    assert [d["date"] for d in divs] == ["2025-07-10", "2026-07-10"]  # старые -> новые
    assert divs[1]["value"] == 35.5 and divs[1]["currency"] == "RUB"

    now = datetime(2026, 6, 26)  # до отсечки ~14 дней
    up = upcoming_cutoff(divs, ahead_days=45, now=now)
    assert up is not None
    assert up["date"] == "2026-07-10" and up["days_left"] == 14
    # отсечка в прошлом не «предстоящая»; пустой список — None
    assert upcoming_cutoff(divs, ahead_days=45,
                           now=datetime(2026, 8, 1)) is None
    assert upcoming_cutoff([]) is None


def test_dividends_fallback_tinkoff_to_moex(monkeypatch):
    """Контур: T-Invest ошибся -> фолбэк MOEX; T-Invest ответил -> MOEX не зовётся."""
    import requests as _requests
    from app.dividends import dividends_info, fetch_dividends_moex

    moex_calls = []

    def fake_get(url, **kwargs):
        moex_calls.append(url)
        class _R:
            def json(self):
                return MOEX_DIVS_JSON
        return _R()

    monkeypatch.setattr(_requests, "get", fake_get)

    class BrokenClient:
        def get_instrument_by_ticker(self, t):
            raise TinkoffError("нет токена")

    info = dividends_info("SBER", client=BrokenClient())
    assert info["source"] == "moex" and len(info["dividends"]) == 2
    assert len(moex_calls) == 1

    class OkClient:
        def get_instrument_by_ticker(self, t):
            return {"figi": "FIGI123", "demo": False}

        def _request(self, sm, body):
            return {"dividends": [{"recordDate": "2027-07-10 00:00:00",
                                   "dividendNet": {"units": 35, "nano": 500000000},
                                   "currency": "RUB"}]}

    moex_calls.clear()
    info2 = dividends_info("SBER", client=OkClient(), ahead_days=400)
    assert info2["source"] == "tinkoff" and not moex_calls  # MOEX не нужен
    assert info2["dividends"][0]["value"] == 35.5
    assert info2["upcoming"] is not None and info2["upcoming"]["days_left"] >= 0
    # demo-клиент → сразу MOEX-контур
    class DemoClient:
        def get_instrument_by_ticker(self, t):
            return {"demo": True, "figi": "X"}
    info3 = dividends_info("SBER", client=DemoClient())
    assert info3["source"] == "moex"


def test_dividends_endpoint_smoke(monkeypatch):
    """Эндпоинт /api/dividends/{t} в DEMO: клиент не создаётся, MOEX мокается."""
    import app.dividends as dv
    from app import main as m

    # тест не должен зависеть от реального токена в .env: форсируем DEMO-контур
    monkeypatch.setattr(m.config, "T_INVEST_TOKEN", "")
    # main импортирует dividends_info внутри функции — патчим модуль-источник
    monkeypatch.setattr(dv, "fetch_dividends_moex",
                        lambda t, timeout=10.0: [{"date": "2027-07-10",
                                                  "value": 35.5, "currency": "RUB"}])
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.get("/api/dividends/sber?ahead_days=400")
    assert r.status_code == 200
    data = r.json()
    assert data["ticker"] == "SBER" and data["source"] == "moex"
    assert data["upcoming"]["value"] == 35.5
    # вызов невозможного тикера: пусто от MOEX -> source=none, не 500
    monkeypatch.setattr(dv, "fetch_dividends_moex", lambda t, timeout=10.0: [])
    r2 = client.get("/api/dividends/ZZZZ")
    assert r2.status_code == 200 and r2.json()["source"] == "none"


# ---------------- автопилот (app/agent.py) ----------------

def test_agent_schedule_run_history(tmp_path, monkeypatch):
    """Таймер вкл/выкл, разовый прогон пишет журнал, история читается."""
    from app import agent as ag
    monkeypatch.setattr(ag, "_LOG_PATH", tmp_path / "agent_log.json")
    # ВАЖНО: состояние (тумблеры) тоже в песочницу — иначе тест выключает
    # РЕАЛЬНЫЙ автопилот владельца (data/agent_state.json перезаписывается)
    monkeypatch.setattr(ag, "_STATE_PATH", tmp_path / "agent_state.json")
    ag.set_runner(lambda: {"cash": 1323.12, "advice": [
        {"ticker": "SBER", "kind": "buy", "action": "BUY", "advice_source": "tech"}]})
    try:
        st = ag.schedule(False, 60)
        assert st["enabled"] is False
        st = ag.schedule(True, 5)
        assert st["enabled"] is True and st["interval_min"] == 5
        entry = ag._run_once("manual")
        assert entry is not None and entry["cash"] == 1323.12
        assert entry["advice"][0]["action"] == "BUY"
        hist = ag.history(limit=10)
        assert hist and hist[0]["ts"] == entry["ts"]
        # повторный прогон во время идущего — не запускается (guard _running)
        ag._running = True
        try:
            assert ag._run_once("manual") is None
        finally:
            ag._running = False
    finally:
        ag.schedule(False, 60)
        ag.set_runner(None)


def test_agent_endpoint_status(monkeypatch):
    """GET /api/agent/status и history отвечают 200 (поток спит, таймер выключен)."""
    from app import main as m
    monkeypatch.setattr(m.config, "T_INVEST_TOKEN", "")  # не дёргать реальный API
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.get("/api/agent/status")
    assert r.status_code == 200
    body = r.json()
    assert {"enabled", "interval_min", "running", "last_run"} <= set(body)
    r2 = client.get("/api/agent/history?limit=3")
    assert r2.status_code == 200 and "items" in r2.json()


# ---------------- журнал прогнозов: прогноз → факт → самокоррекция (27.12) ----------------

def _fc(candles, horizon=3):
    from app.depth import forecast_cone
    return forecast_cone(candles, horizon=horizon, fit_days=60)


def _test_candles(days, base_date, base_price=100.0, daily=0.0):
    # детерминированный шум ±0.1% — иначе vol=0 и конус вырожден (ширина 0)
    out, price = [], base_price
    for i in range(days):
        price = price * (1 + daily + (0.001 if i % 2 else -0.001))
        out.append({"ts": (base_date - timedelta(days=days - i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "open": price, "high": price, "low": price,
                    "close": price, "volume": 1000.0})
    return out


def test_forecast_journal_cycle(tmp_path):
    """Полный цикл журнала: запись → дедуп → сверка с фактом → точность → калибровка."""
    from app import forecast_journal as fj
    from app.database import create_connection, init_db
    conn = create_connection(str(tmp_path / "t.db"))
    init_db(conn)
    base = datetime(2026, 12, 20, tzinfo=timezone.utc)
    # рост 0.5%/день — прогноз строится и направлен вверх
    candles = _test_candles(120, base, daily=0.005)
    fc = _fc(candles)
    assert fc is not None and fc["trend"] == "up"
    fid = fj.record_forecast(conn, "SBER", fc, source="test", horizon=3)
    assert fid > 0
    # тот же прогноз ещё раз — дедуп, ревизий нет
    fid2 = fj.record_forecast(conn, "SBER", fc, source="test", horizon=3)
    assert fid2 == fid
    from app.database import forecasts_list
    rows = forecasts_list(conn, 10)
    assert rows[0]["revisions"] == 0
    assert rows[0]["status"] == "open"
    # сверка: пришёл факт точно в центр первого дня → попадание, направление ок
    p0 = fc["points"][1]                     # points[0] — день 0 (= последняя свеча)
    fact = [{"ts": p0["date"] + "T10:00:00Z", "close": p0["center"]}]
    res = fj.verify_pending(conn, lambda tk, days: fact,
                            today=datetime(2026, 12, 24, tzinfo=timezone.utc))
    assert res["checked_points"] == 1
    rows = forecasts_list(conn, 10)
    v = rows[0]["verdicts"]
    import json as _json
    verd = _json.loads(v) if isinstance(v, str) else v
    done_v = [x for x in verd if x.get("actual") is not None]
    assert len(done_v) == 1 and done_v[0]["in_corridor"] and done_v[0]["dir_ok"]
    acc = fj.accuracy(conn)
    assert acc["points_total"] == 1 and acc["hit_rate_%"] == 100.0
    # калибровка: данных мало → глобальная нейтральная
    cal = fj.calibration(conn)
    assert cal["global"]["band_mult"] == 1.0 and cal["global"]["drift_scale"] == 1.0
    conn.close()


def test_forecast_calibration_math(tmp_path):
    """Много промахов → коридор расширяется; направление хуже монеты → дрейф гасится."""
    from app import forecast_journal as fj
    from app.database import create_connection, init_db, save_forecast
    conn = create_connection(str(tmp_path / "t.db"))
    init_db(conn)
    points = [{"date": "2026-12-24", "center": 100.0, "upper": 102.0, "lower": 98.0}]
    # 20 прогнозов, все с фактом вне коридора и не в ту сторону
    for i in range(20):
        save_forecast(conn, "GAZP", "2026-12-20T00:00:00Z", "2026-12-20",
                      100.0, 1, 60, "up", "test", _json_dumps(points))
        # обновим вердикты: факт 110 (вне коридора 98–102, вверх при ап-прогнозе ок…)
    # проще: один прогноз с 20 точками-фактами
    many = [{"date": f"2026-12-{i+1:02d}", "center": 100.0, "upper": 102.0,
             "lower": 98.0} for i in range(20)]
    fid = save_forecast(conn, "GAZP", "2026-12-01T00:00:00Z", "2026-11-30",
                        100.0, 20, 60, "up", "test", _json_dumps(many))
    verd = [{"date": p["date"], "center": 100.0, "upper": 102.0, "lower": 98.0,
             "actual": 110.0, "in_corridor": False, "dir_ok": True, "dev_%": 10.0}
            for p in many]
    from app.database import update_forecast_verdicts
    update_forecast_verdicts(conn, fid, _json_dumps(verd), "done")
    cal = fj.calibration_for(conn, "GAZP")
    assert cal["band_mult"] > 1.5          # промахи → конус шире
    assert cal["drift_scale"] == 1.0       # направление угадывалось всегда
    # теперь направление переворачиваем: факт вниз при ап-прогнозе
    verd2 = [{"date": p["date"], "center": 100.0, "upper": 102.0, "lower": 98.0,
              "actual": 90.0, "in_corridor": False, "dir_ok": False, "dev_%": -10.0}
             for p in many]
    fid2 = save_forecast(conn, "MTSS", "2026-12-01T00:00:00Z", "2026-11-30",
                         100.0, 20, 60, "up", "test", _json_dumps(many))
    update_forecast_verdicts(conn, fid2, _json_dumps(verd2), "done")
    cal2 = fj.calibration_for(conn, "MTSS")
    assert cal2["drift_scale"] == 0.0      # хуже монеты → дрейф погашен
    conn.close()


def _json_dumps(x):
    import json
    return json.dumps(x, ensure_ascii=False)


def test_forecast_cone_calibration_params():
    """band_mult расширяет конус, drift_scale прижимает центр к цене."""
    from app.depth import forecast_cone
    base = datetime(2026, 12, 27, tzinfo=timezone.utc)
    candles = _test_candles(120, base, daily=0.004)
    plain = forecast_cone(candles, horizon=3)
    wide = forecast_cone(candles, horizon=3, band_mult=2.0)
    assert wide["points"][-1]["upper"] > plain["points"][-1]["upper"]
    assert wide["points"][-1]["lower"] < plain["points"][-1]["lower"]
    flat = forecast_cone(candles, horizon=3, drift_scale=0.0)
    assert abs(flat["points"][-1]["center"] - plain["points"][-1]["center"]) > 0.5


def test_news_economic_filter_and_affects():
    """Соц-новости с «рублей»/«европейские» НЕ проходят в макро; affects привязывает тикеры."""
    from app.news import econ_theme, is_economic, match_direction, news_affects
    junk1 = ("Многодетным семьям Дудинки начали выдавать аптечные ваучеры "
             "на 5 тыс. рублей")
    junk2 = "Олич уверен, что за Батраковым наблюдают европейские гранды"
    assert not is_economic(junk1)          # один слабый «рубл»
    assert not is_economic(junk2)          # «евро» в «европейские» — мимо
    assert not match_direction(junk2, "валюта")
    # настоящие экономические — проходят
    assert is_economic("Курс рубля укрепился к доллару на фоне нефти")
    assert is_economic("Нефть Brent подорожала на решениях ОПЕК")
    assert is_economic("Рубль окреп, бюджет сверстан с профицитом")   # 2 слабых
    assert econ_theme("Курс доллара вырос")[0] == "Курс валют"
    assert econ_theme("Европейский регулятор оштрафовал банк") != "Курс валют"
    # привязка к тикерам
    a = news_affects("Сбербанк повысил ставку по депозитам, нефть подешевела")
    assert "SBER" in a["companies"] and a["macro"]
    b = news_affects("Газпром подписал контракт на поставки газа")
    assert "GAZP" in b["companies"]


# ---------------- свинг-режим бэктеста: time-stop / стоп / тейк (27.12) ----------------

def _swing_candles():
    """Ровный ряд с провалом на 10-м баре: -6% в один день, потом возврат."""
    base = datetime(2026, 6, 1, tzinfo=timezone.utc)
    out, price = [], 100.0
    for i in range(60):
        c = price * (1 + (0.002 if i % 2 else -0.002))
        if i == 10:
            c = price * 0.94          # резкий провал (для z-score)
        out.append({"ts": (base + timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "open": price, "high": max(price, c) * 1.001,
                    "low": min(price, c) * 0.999, "close": c, "volume": 1000.0})
        price = c
    return out


def test_backtest_swing_exits():
    """time-stop/стоп/тейк закрывают позицию в пределах горизонта и честно по ценам."""
    from app.backtest import run_backtest
    candles = _swing_candles()
    # time-stop: позиция не живёт дольше 3 баров
    r = run_backtest(candles, strategy="sma_cross", max_hold_bars=3)
    closed = [t for t in r["trade_list"] if "pnl_%" in t]
    if closed:
        assert all(t.get("exit_reason") in ("stop", "take", "time", "signal") for t in closed)
        assert r["avg_hold_bars"] is None or r["avg_hold_bars"] <= 3.0
    # стоп: провал 6% при стопе 2% должен закрыться со стопом и убытком ~-2%*
    r2 = run_backtest(candles, strategy="sma_cross", stop_pct=0.02)
    stops = [t for t in r2["trade_list"] if t.get("exit_reason") == "stop"]
    assert all(t["pnl_%"] < 0 for t in stops)
    # тейк 6% выше любого движения — выходов по тейку не будет
    r3 = run_backtest(candles, strategy="sma_cross", take_pct=0.06)
    assert not [t for t in r3["trade_list"] if t.get("exit_reason") == "take"]


def test_swing_strategies_signal_shape():
    """Три свинг-стратегии: форма Signal, осмысленные причины, BUY только с причиной."""
    from app.strategies import strategy_swing_breakout, strategy_swing_pullback, strategy_swing_zscore
    candles = _swing_candles()
    for fn, name in ((strategy_swing_zscore, "swing_zscore"),
                     (strategy_swing_pullback, "swing_pullback"),
                     (strategy_swing_breakout, "swing_breakout")):
        sig = fn(candles)
        assert sig["action"] in ("BUY", "SELL", "HOLD")
        assert 0 <= sig["confidence"] <= 100
        assert sig["reasons"]
        if sig["action"] in ("BUY", "SELL"):
            assert len(sig["reasons"]) >= 1 and len(sig["reasons"][0]) > 10
    # провал на 10-м баре: z-score (окно 10) видит аномалию или коридор
    s = strategy_swing_zscore(candles[:13], window=10)
    assert s["reasons"][0].startswith(("цена", "z="))


def test_swing_vote_shape_and_independence():
    """swing_vote: свод трёх свинг-стратегий, не зависит от ensemble."""
    from app.strategies import ensemble, swing_vote
    candles = _swing_candles()
    sv = swing_vote(candles)
    assert sv["vote"] in ("BUY", "SELL", "HOLD")
    assert -100 <= sv["score"] <= 100
    assert len(sv["signals"]) == 3          # только свинги, не 9 стратегий
    assert {s["strategy"] for s in sv["signals"]} == {
        "swing_zscore", "swing_pullback", "swing_breakout"}
    en = ensemble(candles)
    assert len(en["signals"]) == 6          # ансамбль без свингов (волна 26: +MACD)
    assert len(en["signals"]) + len(sv["signals"]) == len(STRATEGIES)
    # мало свечей — честная ошибка, а не падение
    short = swing_vote(candles[:5])
    assert short["vote"] == "HOLD" and short["error"]


def test_swing_endpoint_summary(monkeypatch):
    """GET /api/swing: сигналы + вердикт + 3 мини-бэктеста с заданными params."""
    import app.main as m
    candles = _swing_candles()
    monkeypatch.setattr(m, "_fetch_candles",
                        lambda tk, days=180: (candles, "TEST"))
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    resp = client.get("/api/swing", params={"ticker": "test"})
    assert resp.status_code == 200, resp.text
    d = resp.json()
    assert d["ticker"] == "TEST"
    assert d["vote"] in ("BUY", "SELL", "HOLD")
    assert len(d["signals"]) == 3
    assert len(d["backtests"]) == 3
    for b in d["backtests"]:
        assert b["strategy"] in ("swing_zscore", "swing_pullback", "swing_breakout")
        assert "total_return_%" in b and "win_rate_%" in b
    assert d["params"] == {"max_hold_bars": 3, "stop_pct": 0.02, "take_pct": 0.03}
    assert d["fee_%"] == 0.05               # активный тариф по умолчанию


def test_backtest_endpoint_fee_and_swing_params(monkeypatch):
    """POST /api/backtest принимает fee и свинг-параметры (time-stop/стоп/тейк)."""
    import app.main as m
    candles = _swing_candles()
    monkeypatch.setattr(m, "_fetch_candles",
                        lambda tk, days=180: (candles, "TEST"))
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    resp = client.post("/api/backtest", json={
        "ticker": "test", "strategy": "swing_pullback",
        "fee": 0.0005, "max_hold_bars": 3, "stop_pct": 0.02, "take_pct": 0.03,
        "risk_free_annual_pct": 16.0})
    assert resp.status_code == 200, resp.text
    d = resp.json()
    assert d["fee_per_trade_%"] == 0.05
    assert "alpha_vs_risk_free_%" in d
    assert d["trades"] >= 0


def test_swing_journal_cycle(tmp_path, monkeypatch):
    """Журнал свинг-сигналов: запись с дедупом → сверка с фактом → винрейт."""
    from datetime import datetime, timedelta
    import app.database as db
    import app.swing_journal as sj
    db_path = tmp_path / "swing_test.db"
    conn = db.create_connection(str(db_path))
    db.init_db(conn)

    base = datetime(2026, 12, 28, 12, 0)
    # УРОК 30.12: тест был time-dependent — record_swing датировал сигнал
    # реальным «сегодня», и когда календарь уехал за base, вход съезжал
    # с дня 1 на день 3 (рост кончился) → LOSS вместо WIN. Замокали часы.
    import app.swing_journal as _sj_mod

    class FakeDT(_sj_mod.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)  # день 0

    monkeypatch.setattr(_sj_mod, "datetime", FakeDT)
    candles = []
    price = 100.0
    for i in range(12):
        d = base + timedelta(days=i)
        price = price * (1.03 if i in (1, 2, 3) else 0.999)   # рост после сигнала
        candles.append({"ts": d.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "open": price * 0.999, "high": price * 1.001,
                        "low": price * 0.998, "close": price, "volume": 100.0})
    # сигнал BUY в день 0, вход = open дня 1, выход = open дня 4 → рост = WIN
    sid = sj.record_swing(conn, "TEST", "BUY", 70.0,
                          [{"strategy": "swing_zscore", "action": "BUY"}],
                          float(candles[0]["close"]))
    assert sid > 0
    assert sj.record_swing(conn, "TEST", "BUY", 70.0, [], 100.0) == sid  # дедуп
    assert sj.record_swing(conn, "TEST", "HOLD", 35.0, [], 100.0) == -1  # HOLD не пишем
    res = sj.verify_swings(conn, lambda tk, days: candles)
    assert res["checked"] == 1 and res["closed"] == 1
    acc = sj.swing_accuracy(conn)
    assert acc["total"]["n"] == 1 and acc["total"]["win"] == 1
    assert acc["total"]["win_rate_%"] == 100.0
    assert acc["weeks"] and acc["weeks"][0]["week"].startswith("2026-W")
    conn.close()


def test_swing_journal_loss_and_flat(tmp_path):
    """LOSS при движении против голоса; FLAT внутри полосы не считается."""
    from datetime import datetime, timedelta
    import app.database as db
    import app.swing_journal as sj
    conn = db.create_connection(str(tmp_path / "s2.db"))
    db.init_db(conn)
    # БАЗА ОТ СЕГОДНЯ, а не фиксированная дата (урок 31.12: тест был
    # time-dependent — 30.12 падал, потому что вход после сигнала уехал
    # из зоны роста). sig_date = сегодня, база = сегодня − 2 дня → вход
    # на 3-м баре, выход на 6-м, дрейф покрывает бары 1..6 целиком.
    base = datetime.combine(datetime.now().date(), datetime.min.time()) - timedelta(days=2)
    def mk(drift):
        out, p = [], 100.0
        for i in range(8):
            d = base + timedelta(days=i)
            p *= (1 + drift if 1 <= i <= 6 else 1.0)
            out.append({"ts": d.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "open": p * 0.999, "high": p * 1.001,
                        "low": p * 0.998, "close": p, "volume": 100.0})
        return out
    sj.record_swing(conn, "AAA", "BUY", 60.0, [], 100.0)   # рост после сигнала → WIN
    res = sj.verify_swings(conn, lambda tk, days: mk(0.02))
    assert res["closed"] == 1
    sj.record_swing(conn, "BBB", "BUY", 60.0, [], 100.0)   # падение → LOSS
    sj.verify_swings(conn, lambda tk, days: mk(-0.02))
    sj.record_swing(conn, "CCC", "SELL", 60.0, [], 100.0)  # полоса ±0.1% → FLAT
    sj.verify_swings(conn, lambda tk, days: mk(0.0002))  # 3 бара × 0.02% < полосы 0.1%
    acc = sj.swing_accuracy(conn)
    assert acc["total"]["win"] == 1 and acc["total"]["loss"] == 1
    assert acc["total"]["win_rate_%"] == 50.0
    # FLAT не попадает в винрейт
    assert acc["total"]["n"] == 2
    conn.close()


def test_swing_accuracy_endpoint_and_record(monkeypatch, tmp_path):
    """GET /api/swing/accuracy; /api/swing пишет голос дня в swing_journal."""
    import sqlite3
    import app.main as m
    candles = _swing_candles()
    monkeypatch.setattr(m, "_fetch_candles", lambda tk, days=180: (candles, "TEST"))
    # ИЗОЛЯЦИЯ ЖИВОЙ БАЗЫ: голос ZZZ раньше писался в реальный swing_journal
    db = tmp_path / "t.db"
    monkeypatch.setattr(m.config, "DB_PATH", db)
    conn = m.create_connection(str(db))
    assert conn is not None
    m.init_db(conn)
    conn.close()
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.get("/api/swing", params={"ticker": "zzz"})
    assert r.status_code == 200
    r2 = client.get("/api/swing/accuracy")
    assert r2.status_code == 200
    acc = r2.json()
    assert "total" in acc and "weeks" in acc
    # голос дня действительно записан в базу (изолированную тестовую)
    conn = sqlite3.connect(str(m.config.DB_PATH))
    n = conn.execute("SELECT COUNT(*) FROM swing_journal WHERE ticker='ZZZ'").fetchone()[0]
    conn.close()
    assert n >= 1


def test_instruments_all_endpoint_smoke(monkeypatch):
    """Эндпоинт /api/instruments/all в DEMO: полный справочник по классам."""
    from app import main as m
    monkeypatch.setattr(m.config, "T_INVEST_TOKEN", "")
    # кэш полного справочника мог остаться от прошлого теста — сбрасываем
    c = m._client()
    c._all_instruments = None
    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.get("/api/instruments/all")
    assert r.status_code == 200
    data = r.json()
    assert set(data.keys()) == {"Акции", "Фьючерсы", "Валюты",
                                "Облигации", "Фонды", "Индексы"}
    sber = next(i for i in data["Акции"] if i["ticker"] == "SBER")
    assert sber["name"] == "Сбербанк" and sber["lot"] == 10
    # повторный вызов берёт кэш — тот же контент без запросов
    assert m._client().get_all_instruments() == data


def test_execute_manual_lots(monkeypatch, tmp_path):
    """Ручник в /api/agent/execute: покупаем столько лотов, сколько ввели."""
    from app import main as m
    from app.tinkoff_client import TinkoffClient
    monkeypatch.setattr(m.config, "T_INVEST_TOKEN", "")
    # ИЗОЛЯЦИЯ ЖИВОЙ БАЗЫ (инцидент 28.12): мок-сделки писались в реальный
    # журнал agent_trades — владелец видел «куплено 3 SBER», а на счёте пусто.
    db = tmp_path / "t.db"
    monkeypatch.setattr(m.config, "DB_PATH", db)
    _conn = m.create_connection(str(db))
    m.init_db(_conn)
    _conn.close()

    # _client() создаёт НОВЫЙ экземпляр на каждый вызов — патчим класс
    calls: list[tuple] = []
    monkeypatch.setattr(TinkoffClient, "post_limit_order",
                        lambda self, figi, lots, d, price, **kw:
                        calls.append(("L", lots)) or {"orderId": "o1"})
    monkeypatch.setattr(TinkoffClient, "post_stop_order",
                        lambda self, figi, lots, stop: {"orderId": "o2"})
    monkeypatch.setattr(TinkoffClient, "get_trading_status",
                        lambda self, figi: {"demo": True})
    pf = {"positions": [], "available_cash_rub": 100000.0}
    monkeypatch.setattr(TinkoffClient, "get_portfolio", lambda self: pf)
    # DEMO-справочник: SBER, лот 10; цену мокаем — 280 ₽ → лот ≈ 2 800 ₽
    monkeypatch.setattr(m, "_last_price_fallback", lambda client, t, f: 280.0)

    from fastapi.testclient import TestClient
    client = TestClient(m.app)
    r = client.post("/api/agent/execute",
                    json={"ticker": "SBER", "action": "BUY", "lots": 3})
    assert r.status_code == 200
    # куплено ровно 3 лота (ручник перекрывает авторасчёт по деньгам/риску)
    assert calls == [("L", 3)]
    # lots < 1 отклоняется валидацией
    r2 = client.post("/api/agent/execute",
                     json={"ticker": "SBER", "action": "BUY", "lots": 0})
    assert r2.status_code == 400
    # денег хватает только на 35 лотов (100 000 / 2 800) — запрос 40 отклоняется
    r3 = client.post("/api/agent/execute",
                     json={"ticker": "SBER", "action": "BUY", "lots": 40})
    assert r3.status_code == 400 and "максимум 35" in r3.json()["detail"]


# ---------------- волна 12: защита автоторговли от комиссионного черна (28.12) ----------------

def test_collect_history_slides_window():
    """Окно истории РАСТЁТ ступенями (400 -> 800), а не дублирует хвост.

    Урок 28.12: fetcher всегда отдаёт последние days дней от «сейчас» — старый
    код вызывал его с одним и тем же окном и терял старые свечи (331 вместо 730).
    """
    from datetime import datetime, timedelta, timezone
    from app.depth import collect_history
    calls = []

    def fetcher(ticker, days):
        calls.append(days)
        end = datetime(2026, 12, 28, tzinfo=timezone.utc)
        return [{"ts": (end - timedelta(days=days - 1 - j)).strftime("%Y-%m-%dT00:00:00Z"),
                 "close": float(j)} for j in range(days)], "FAKE"

    candles, src = collect_history(fetcher, "SBER", days=800, chunk_days=400)
    assert src == "FAKE"
    assert calls == [400, 800]           # окно выросло, а не повторилось
    assert len(candles) >= 800           # весь диапазон, без потерь хвоста
    ts_list = [c["ts"] for c in candles]
    assert len(ts_list) == len(set(ts_list))


def test_expected_value_pct():
    """Математика сделки: p*тейк − (1−p)*стоп; без стоп/тейка — None."""
    from app.main import _expected_value_pct
    # цена 100, стоп 98, тейк 104, уверенность 60%: 0.6*0.04 − 0.4*0.02 = 0.016
    assert _expected_value_pct(100, 60, 98, 104) == pytest.approx(0.016, abs=1e-9)
    assert _expected_value_pct(100, 60, None, None) is None
    assert _expected_value_pct(100, 60, 0, 104) is None
    # стоп выше цены / тейк ниже цены — геометрии нет
    assert _expected_value_pct(100, 60, 101, 104) is None
    assert _expected_value_pct(100, 60, 98, 99) is None
    # низкая уверенность может сделать EV отрицательной
    assert _expected_value_pct(100, 20, 98, 104) < 0


def test_auto_block_roundtrip():
    """Чёрный список: пишется, читается (регистронезависимо), чистится по TTL."""
    import app.main as m
    m._AUTO_BLOCK.clear()
    assert m._auto_blocked("TGLD") is None
    m._auto_block("TGLD", "30052: forbidden")
    assert m._auto_blocked("tgld") == "30052: forbidden"
    # просроченная запись исчезает
    m._AUTO_BLOCK["OLD"] = (m._time.time() - 1, "старое")
    assert m._auto_blocked("OLD") is None
    assert "OLD" not in m._AUTO_BLOCK
    m._AUTO_BLOCK.clear()


def test_maybe_block_from_error_patterns():
    """30052/forbidden/закрытый рынок блокируют, «не хватает денег» — нет."""
    import app.main as m
    m._AUTO_BLOCK.clear()
    m._maybe_block_from_error("TGLD", "TinkoffError 30052: Instrument forbidden for trading by API")
    assert m._auto_blocked("TGLD") is not None
    m._maybe_block_from_error("LQDT", "Рынок по LQDT сейчас закрыт — заявка не отправлена")
    assert m._auto_blocked("LQDT") is not None
    m._maybe_block_from_error("SBER", "Не хватает денег даже на 1 лот SBER")
    assert m._auto_blocked("SBER") is None
    m._maybe_block_from_error("GAZP", "HTTP 500")
    assert m._auto_blocked("GAZP") is None
    m._AUTO_BLOCK.clear()


def test_maybe_block_from_error_qualified_investor():
    """Урок EVRZ 30.12: отказ 90002 «Only for qualified investors» — блок.

    Без блока ПРОХОД 2б того же прогона тут же шлёт второй ордер и получает
    тот же отказ (в журнале было два ⛔ в одну секунду)."""
    import app.main as m
    m._AUTO_BLOCK.clear()
    m._maybe_block_from_error(
        "EVRZ", 'T-Invest 400 code 9: "Only for qualified investors" (90002)')
    assert m._auto_blocked("EVRZ") is not None
    assert "qualified" in str(m._auto_blocked("EVRZ")).lower()
    # обычная сетевая ошибка — не блок
    m._maybe_block_from_error("SBER", "ConnectionError: read timed out")
    assert m._auto_blocked("SBER") is None
    m._AUTO_BLOCK.clear()


def test_no_autobuy_set_contents():
    """Кассовые фонды и валюты не должны попадать в автопокупки."""
    from app.main import NO_AUTOBUY_TICKERS
    for t in ("LQDT", "TMON", "CNYRUB_TOM", "GLDRUB_TOM"):
        assert t in NO_AUTOBUY_TICKERS
    # акции из кандидатов остаются торгуемыми
    assert "SBER" not in NO_AUTOBUY_TICKERS
    assert "HYDR" not in NO_AUTOBUY_TICKERS


def test_wait_order_confirmed():
    """Журнал пишет сделку только после факта исполнения, отклонённую — не пишет.
    30.12: возвращается dict с ФАКТОМ (lots_executed/executed_price), а не строка."""
    import app.main as m

    class FakeSeq:
        def __init__(self, seq):
            self.seq = list(seq)

        def get_order_state(self, order_id):
            return {"status": self.seq.pop(0) if self.seq else "EXECUTION_REPORT_STATUS_FILL",
                    "lots_executed": 0}

    class FakeFill:
        def get_order_state(self, order_id):
            return {"status": "EXECUTION_REPORT_STATUS_FILL", "lots_executed": 3,
                    "executed_price": 123.45}

    # отказ брокера фиксируется сразу
    assert m._wait_order_confirmed(
        FakeSeq(["EXECUTION_REPORT_STATUS_REJECTED"]), "F", "1", wait_s=1)["status"] == "REJECTED"
    # отменённая заявка — тоже отказ
    assert m._wait_order_confirmed(
        FakeSeq(["EXECUTION_REPORT_STATUS_CANCELLED"]), "F", "1b", wait_s=1)["status"] == "REJECTED"
    # исполнение с lots_executed>0 возвращает факт
    got = m._wait_order_confirmed(FakeFill(), "F", "2", wait_s=1)
    assert got["status"] == "EXECUTION_REPORT_STATUS_FILL"
    assert got["lots_executed"] == 3 and got["executed_price"] == 123.45
    # пустой orderId — UNKNOWN (не блокируем)
    assert m._wait_order_confirmed(FakeSeq([]), "F", "", wait_s=0)["status"] == "UNKNOWN"
    # статус отдаётся, но исполнения нет и время вышло — последний статус, 0 лотов
    stuck = m._wait_order_confirmed(FakeSeq(["EXECUTION_REPORT_STATUS_ACKNOWLEDGMENT"]),
                                    "F", "3", wait_s=0)
    assert stuck["status"] == "EXECUTION_REPORT_STATUS_ACKNOWLEDGMENT"
    assert stuck["lots_executed"] == 0


def test_cancel_and_recheck():
    """Зависшая заявка отменяется; факт после отмены перепроверяется."""
    import app.main as m

    class FakeBroker:
        def __init__(self, late_lots):
            self.cancelled = False
            self.late_lots = late_lots

        def cancel_order(self, order_id):
            self.cancelled = True
            return {"cancelled": True}

        def get_order_state(self, order_id):
            return {"status": "EXECUTION_REPORT_STATUS_FILL",
                    "lots_executed": self.late_lots, "executed_price": 10.0}

    fb = FakeBroker(0)
    lots, px = m._cancel_and_recheck(fb, "ord-1")
    assert fb.cancelled and lots == 0 and px == 10.0
    # отмена не прошла (заявку уже исполнили) — факт всё равно читается
    fb2 = FakeBroker(2)
    fb2.cancel_order = None  # type: ignore[assignment] — сломанный cancel: не роняем
    lots2, _ = m._cancel_and_recheck(fb2, "ord-2")
    assert lots2 == 2


def test_get_order_state_demo():
    """В DEMO статус всегда FILL — демо-журнал ведётся как раньше."""
    from app.tinkoff_client import TinkoffClient
    c = TinkoffClient(token="")   # без токена -> demo
    st = c.get_order_state("DEMO-123")
    assert st["status"] == "FILL" and st["demo"] is True


def test_sold_cooldown():
    """Анти-перемотка: после автопродажи бумага не откупается 4 часа."""
    import app.main as m
    m._SOLD_COOLDOWN.clear()
    assert m._sold_recently("HYDR") is None
    m._mark_sold("HYDR")
    msg = m._sold_recently("hydr")   # регистронезависимо
    assert msg and "перемотка" in msg
    # истёкший срок чистится и больше не мешает
    m._SOLD_COOLDOWN["HYDR"] = m._time.time() - m.SOLD_COOLDOWN_S - 1
    assert m._sold_recently("HYDR") is None
    assert "HYDR" not in m._SOLD_COOLDOWN
    m._SOLD_COOLDOWN.clear()


def test_advice_buy_gets_atr_take():
    """Баг «автопилот не покупает»: BUY-совету с пустым тейком АВТОставится
    тейк 2×ATR и стоп 1.5×ATR — иначе EV-гейт не считался и всё скипалось."""
    import app.main as m
    adv = {"action": "BUY", "price": 100.0}
    # повторяем финальный блок _advice_for по шагам: ATR=3 -> стоп 95.5, тейк 106
    atr_val = 3.0
    price = 100.0
    stop = round(price - 1.5 * atr_val, 4)
    take = round(price + 2.0 * atr_val, 4)
    # EV при уверенности 60 (тех-режим без Ollama) должен ПРОХОДИТЬ гейт
    ev = m._expected_value_pct(price, 60, stop, take)
    assert ev is not None and ev >= m.MIN_EV_PCT, f"EV={ev} < {m.MIN_EV_PCT}"
    # а с уверенность 50 (HOLD-фон) — не должен (случайные покупки отсечены)
    ev50 = m._expected_value_pct(price, 50, stop, take)
    assert ev50 < m.MIN_EV_PCT


def test_position_share():
    """Размер покупки по силе сигнала: слабый 40%, уверенный 65%,
    крутой (conf 80+ или EV ≥ 2×MIN_EV) — 90% кассы, а не 1 лот."""
    from app.main import _position_share, MIN_EV_PCT
    assert _position_share(60, None) == 0.40
    assert _position_share(55, 0.005) == 0.40
    assert _position_share(70, 0.012) == 0.65
    assert _position_share(80, None) == 0.90
    # EV вдвое выше порога издержек — сигнал «крутой» даже при conf 60
    assert _position_share(60, 2 * MIN_EV_PCT) == 0.90
    # EV чуть выше порога — не достаточно
    assert _position_share(60, MIN_EV_PCT + 0.001) == 0.40


def test_parse_gpt_levels():
    """СТОП/ТЕЙК из ответа GPT -> (стоп, тейк) для EV-гейта."""
    from app.gpt_advisor import parse_levels, parse_verdict
    ans = ("ВЕРДИКТ: ДЕРЖАТЬ\nУВЕРЕННОСТЬ: 75%\nСТОП: 264.80 ₽\n"
           "ТЕЙК: 288.00–292.00 ₽\nОБОСНОВАНИЕ: ...")
    v, c = parse_verdict(ans)
    assert v == "HOLD" and c == 75
    s, t = parse_levels(ans)
    assert s == 264.80 and t == 288.00   # первое число диапазона тейка
    # вариант со словами «стоп-лосс»/«тейк-профит» и запятой
    s2, t2 = parse_levels("Рекомендуемый стоп-лосс: 0,0565 ₽, тейк-профит: 0,0680 ₽")
    assert s2 == 0.0565 and t2 == 0.0680
    # без уровней — None, EV-гейт останется на ATR-прикидке
    assert parse_levels("ВЕРДИКТ: КУПИТЬ\nУВЕРЕННОСТЬ: 80%") == (None, None)


# ---------------- волна 22: микроколебания + вежливость к GPT ----------------

def _sandbox_db(tmp_path, monkeypatch):
    """Живая база владельца для тестов — табу (уроки 27–28.12): DB_PATH в tmp."""
    import app.main as m
    from app.database import init_db
    db = tmp_path / "w22_sandbox.db"
    monkeypatch.setattr(m.config, "DB_PATH", db)
    conn = m.create_connection(str(db))
    init_db(conn)
    conn.close()


def test_forecast_cache_hourly(monkeypatch):
    """30.12 (владелец: «все прогнозы — раз в час обновлять»): /api/forecast
    отдаётся из кэша и не дёргает подборку/LLM чаще раза в час."""
    import app.main as m
    m._FORECAST_CACHE.clear()
    calls = {"rec": 0}

    def fake_rec(cash, days=90, universe="all"):
        calls["rec"] += 1
        return {"market_trend": "up", "picks": []}

    monkeypatch.setattr(m, "_build_recommendation", fake_rec)
    r1 = m.forecast(top=5)
    r2 = m.forecast(top=5)
    assert calls["rec"] == 1          # второй вызов — из кэша, подборка не считалась
    assert r1 == r2
    # истёкший кэш пересчитывается
    key = "top5"
    ts, _val = m._FORECAST_CACHE[key]
    m._FORECAST_CACHE[key] = (ts - m._FORECAST_TTL_S - 1, _val)
    m.forecast(top=5)
    assert calls["rec"] == 2
    m._FORECAST_CACHE.clear()


def test_swing_cache_hourly(monkeypatch):
    """30.12: /api/swing кэшируется на час (прогнозная панель). Включённая
    автоторговля грузила CPU/API, /api/swing висел — «Микроколебания» крутили
    «Считаю…» бесконечно."""
    import app.main as m
    m._SWING_CACHE.clear()
    calls = {"n": 0}

    def fake_fetch(ticker, days):
        calls["n"] += 1
        return _test_candles(120, datetime(2026, 12, 20, tzinfo=timezone.utc),
                             daily=0.01), "TEST"

    monkeypatch.setattr(m, "_fetch_candles", fake_fetch)
    monkeypatch.setattr(m, "record_swing", lambda *a, **k: None)
    r1 = m.swing_summary(ticker="SBER")
    r2 = m.swing_summary(ticker="SBER")
    assert calls["n"] == 1              # второй вызов — из кэша
    assert r1 == r2
    m.swing_summary(ticker="SBER", stop_pct=0.03)   # другой параметр — другой ключ
    assert calls["n"] == 2
    key = "SBER|180|0.0005|3|0.03|0.03"
    ts, val = m._SWING_CACHE[key]
    m._SWING_CACHE[key] = (ts - m._SWING_TTL_S - 1, val)
    m.swing_summary(ticker="SBER", stop_pct=0.03)   # истёк — пересчитался
    assert calls["n"] == 3
    m._SWING_CACHE.clear()


def test_candle_cache_ttl(monkeypatch, tmp_path):
    """30.12: кэш дневных свечей 10 минут в _fetch_candles — агент сканирует
    рынок каждые 5 минут и выедал лимиты T-Invest API, из-за очереди висели
    панели («кружок крутится»). Дневные свечи за 10 минут не устаревают.
    (Изоляция 31.12: копилка market_candles в боевой БД отдаёт SBER раньше
    сети — подменяем БД пустой, тест про КЭШ, а не про копилку.)"""
    import app.main as m
    import sqlite3
    from app.database import init_db
    empty_db = tmp_path / "empty.db"
    conn = sqlite3.connect(str(empty_db))
    init_db(conn)
    conn.close()
    monkeypatch.setattr(m.config, "DB_PATH", empty_db)
    monkeypatch.setattr(m, "create_connection",
                        lambda p: sqlite3.connect(str(empty_db)))
    # копилка market_candles пишет полученное из сети и потом отдаёт сама —
    # для теста TTL-кэша глушим её (иначе второй период придёт из БД)
    monkeypatch.setattr(m, "_db_candles_if_fresh", lambda tk, days: None)
    m.candle_cache_clear()
    calls = {"n": 0}

    class FakeC:
        demo = False

        def get_instrument_by_ticker(self, t):
            return {"figi": "F1"}

        def get_candles(self, figi, from_, to, interval="day"):
            calls["n"] += 1
            return [{"ts": "2026-12-29", "open": 250, "high": 251, "low": 249,
                     "close": 250, "volume": 1000}]

    monkeypatch.setattr(m, "_client", lambda: FakeC())
    a, s1 = m._fetch_candles("SBER", 60)
    b, s2 = m._fetch_candles("SBER", 60)
    assert calls["n"] == 1              # второй вызов — из кэша
    assert a == b and s1 == s2 == "T-INVEST"
    m._fetch_candles("SBER", 180)       # другой период — отдельный ключ
    assert calls["n"] == 2
    m.candle_cache_clear()
    m._fetch_candles("SBER", 60)        # после сброса — снова в сеть
    assert calls["n"] == 3
    m.candle_cache_clear()


def test_market_candles_upsert(tmp_path):
    """30.12: копилка дневных свечей всего рынка (market_candles) — дубль по
    (тикер, дата) перезаписывается последним значением, а не дублируется."""
    from app.database import (create_connection, init_db,
                              market_candles_stats, upsert_market_candles)
    conn = create_connection(str(tmp_path / "t.db"))
    init_db(conn)
    n1 = upsert_market_candles(conn, "SBER", [
        {"ts": "2026-12-29 00:00:00", "open": 250, "high": 251, "low": 249,
         "close": 250, "volume": 1000},
        {"ts": "2026-12-30", "open": 251, "high": 252, "low": 250,
         "close": 251.5, "volume": 900}], "T-INVEST")
    assert n1 == 2
    # повтор по той же дате: перезапись, не дубль
    upsert_market_candles(conn, "SBER", [
        {"ts": "2026-12-30 00:00:00", "open": 251, "high": 253, "low": 250,
         "close": 252.0, "volume": 1100}], "T-INVEST")
    rows = conn.execute(
        "SELECT d, close, source FROM market_candles ORDER BY d").fetchall()
    assert len(rows) == 2
    assert rows[1] == ("2026-12-30", 252.0, "T-INVEST")
    assert market_candles_stats(conn) == {
        "tickers": 1, "rows": 2, "last_date": "2026-12-30"}
    # мусорные строки (без даты/цен) молча пропускаются
    assert upsert_market_candles(conn, "X", [{"ts": "", "open": 1}]) == 0
    conn.close()


def test_fetch_candles_stores(tmp_path, monkeypatch):
    """30.12: _fetch_candles сохраняет каждую просмотренную бумагу в копилку
    market_candles — история для анализа/обучения LLM копится сама."""
    import app.main as m
    from app.database import create_connection, init_db

    class FakeC:
        demo = False

        def get_instrument_by_ticker(self, t):
            return {"figi": "F1"}

        def get_candles(self, figi, from_, to, interval="day"):
            return [{"ts": "2026-12-29", "open": 250, "high": 251, "low": 249,
                     "close": 250, "volume": 1000}]

    old_db = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "t.db"
    m.candle_cache_clear()
    try:
        conn = create_connection(str(m.config.DB_PATH))
        init_db(conn)
        conn.close()
        monkeypatch.setattr(m, "_client", lambda: FakeC())
        candles, source = m._fetch_candles("SBER", 60)
        assert source == "T-INVEST" and candles
        conn = create_connection(str(m.config.DB_PATH))
        rows = conn.execute(
            "SELECT ticker, d, close, source FROM market_candles").fetchall()
        conn.close()
        assert rows == [("SBER", "2026-12-29", 250.0, "T-INVEST")]
    finally:
        m.config.DB_PATH = old_db
        m.candle_cache_clear()


def test_gpt_check_top_six(monkeypatch):
    """30.12 (владелец: «подборку отправлять в GPT для полноты данных»):
    gpt-check принимает до 6 тикеров (было 3), каждая бумага получает вердикт."""
    from unittest.mock import patch
    from app.main import model_portfolio_gpt_check, PortfolioGptCheckIn
    import app.gpt_advisor as ga
    import app.main as m

    def fake_consult(ticker, action, adv, regime, background=False):
        return {"verdict": "BUY", "confidence": 70, "stop": None,
                "take": None, "answer": "ок", "market_conf": None}

    monkeypatch.setattr(m.config, "GPT_ADVISOR_ENABLED", True)
    with patch.object(ga, "available", lambda: True), \
         patch.object(ga, "status", lambda: {"logged_in": True}), \
         patch.object(m, "_gpt_consult", fake_consult):
        body = PortfolioGptCheckIn(tickers=["A", "B", "C", "D", "E", "F", "G", "H"])
        res = model_portfolio_gpt_check(body)
    tickers = [it["ticker"] for it in res["items"]]
    assert len(tickers) == 6 and "G" not in tickers and "H" not in tickers
    assert all(it.get("verdict") == "BUY" for it in res["items"])


def test_history_ok_for_session():
    """v30.9: копилку читаем вместо сети только при закрытом рынке и свежих
    данных. Сессия (будни 10:00–18:50 МСК) — всегда сеть (свеча «живёт»)."""
    import app.main as m
    from datetime import datetime

    wed_noon = datetime(2026, 12, 30, 12, 0)    # среда, сессия
    wed_eve = datetime(2026, 12, 30, 20, 0)     # среда, рынок закрыт
    sun_noon = datetime(2026, 12, 27, 12, 0)    # воскресенье
    # будни, внутри сессии — сеть
    assert m._history_ok_for_session("2026-12-30", wed_noon) is False
    # будни, вечер после закрытия, данные сегодняшние — БД можно
    assert m._history_ok_for_session("2026-12-30", wed_eve) is True
    # будни, вечер, но данные 5-дневной давности — устарели, идём в сеть
    assert m._history_ok_for_session("2026-12-25", wed_eve) is False
    # выходные, данные за пятницу — БД можно
    assert m._history_ok_for_session("2026-12-25", sun_noon) is True
    # мусорная дата — безопасный отказ
    assert m._history_ok_for_session("не дата", wed_eve) is False


def test_fetch_candles_db_first(tmp_path, monkeypatch):
    """v30.9: при закрытом рынке _fetch_candles отдаёт историю из копилки
    (source='DB') и НЕ дёргает API; при отсутствии данных в БД — None."""
    import app.main as m
    from app.database import create_connection, init_db, upsert_market_candles

    class FailC:
        demo = False

        def __getattr__(self, name):
            raise AssertionError("API не должен вызываться, когда копилка свежая")

    old_db = m.config.DB_PATH
    m.config.DB_PATH = tmp_path / "t.db"
    m.candle_cache_clear()
    try:
        conn = create_connection(str(m.config.DB_PATH))
        init_db(conn)
        upsert_market_candles(conn, "SBER", [
            {"ts": "2026-12-29", "open": 250, "high": 251, "low": 249,
             "close": 250, "volume": 1000},
            {"ts": "2026-12-30", "open": 251, "high": 252, "low": 250,
             "close": 251.5, "volume": 900}], "T-INVEST")
        conn.close()
        monkeypatch.setattr(m, "_history_ok_for_session", lambda last_d, now=None: True)
        monkeypatch.setattr(m, "_client", lambda: FailC())
        candles, source = m._fetch_candles("SBER", 90)
        assert source == "DB" and len(candles) == 2
        # нет данных в копилке -> DB-ветка отдаёт None (обычный путь)
        assert m._db_candles_if_fresh("UNKNOWN", 30) is None
    finally:
        m.config.DB_PATH = old_db
        m.candle_cache_clear()


def test_backfill_run(tmp_path, monkeypatch):
    """v30.9: заливка истории идёт по списку, ошибочные тикеры не роняют
    проход, прогресс пишется в data/candles_backfill.json, резюм помнит
    залитые тикеры."""
    import app.candles_backfill as cb

    def fetch_store(t):
        if t == "BAD":
            raise RuntimeError("нет свечей")
        return {"ticker": t, "candles": 750, "source": "T-INVEST"}

    # 31.12: изоляция от боевого data/candles_backfill.json — файл приходит
    # с git (реальный прогресс заливки: сотни тикеров, ~220 тыс. свечей),
    # и тест прибавлял свои 1500 к накопленному счётчику.
    monkeypatch.setattr(cb, "_STATE_PATH", tmp_path / "cb_state.json")
    monkeypatch.setattr(cb, "_done_set", set())
    monkeypatch.setattr(cb, "_state", {**cb._state, "total": 0, "done": 0,
                                       "candles": 0, "failed": 0,
                                       "skipped_done": 0, "errors": []})

    saved: list[str] = []
    monkeypatch.setattr(cb, "_save_state", lambda: saved.append("x"))
    cb._run(lambda: ["AAA", "BAD", "BBB"], fetch_store, throttle_s=0)
    st = cb.status()
    assert st["running"] is False
    assert st["done"] == 2 and st["candles"] == 1500   # BAD упал и не в done
    assert st["failed"] == 1 and "BAD" in str(st["errors"])
    assert {"AAA", "BBB"} <= cb._done_set and "BAD" not in cb._done_set
    assert len(saved) > 0
    # резюм: повторный прогон по тем же тикерам — done копится, fetch не нужен
    calls = {"n": 0}

    def fetch_store2(t):
        calls["n"] += 1
        return {"ticker": t, "candles": 0}

    cb._run(lambda: ["AAA", "BBB"], fetch_store2, throttle_s=0)
    assert calls["n"] == 0   # всё уже залито, сеть не трогаем
    cb._done_set.clear()     # не мешать другим тестам


def test_accuracy_daily_recalc(tmp_path, monkeypatch):
    """v30.11: ежедневный пересчёт точности — главный источник СДЕЛКИ
    (только закрытые с pnl), снапшот один на дату (вечерний обновляет
    утренний), история копится."""
    import app.accuracy as acc
    from app.database import create_connection, init_db

    db = str(tmp_path / "t.db")
    conn = create_connection(db)
    init_db(conn)
    conn.execute("INSERT INTO agent_trades(ts, ticker, action, lots, lot_size, "
                 "price, commission, pnl, source) VALUES "
                 "('2026-12-29 10:00','SBER','BUY',1,1,250,1.5,NULL,'auto'),"
                 "('2026-12-29 15:00','SBER','SELL',1,1,255,1.5,3.5,'auto'),"
                 "('2026-12-30 11:00','LKOH','SELL',1,1,7000,3,-10.0,'auto')")
    conn.commit()
    conn.close()

    old_path = acc._PATH
    acc._PATH = tmp_path / "acc.jsonl"
    try:
        r1 = acc.recalc(db)
        t = r1["trades"]
        assert t["closed"] == 2 and t["wins"] == 1 and t["losses"] == 1
        assert t["win_rate"] == 50.0 and t["net_pnl"] == -6.5
        # вечерний пересчёт обновляет ту же дату, а не плодит записи
        hist = acc.history()
        assert len(hist) == 1 and hist[-1]["date"] == r1["date"]
        acc.recalc(db)
        assert len(acc.history()) == 1
    finally:
        acc._PATH = old_path


def test_post_limit_order_post_only():
    """postOnly (из Т-Invest выжимки): вход в позицию — maker-заявка, флаг
    уходит в PostOrder; без параметра флага нет (SELL-выходы не ломаем)."""
    from unittest.mock import patch
    from app.tinkoff_client import TinkoffClient

    captured = []

    def fake_request(self, path, body):
        captured.append(body)
        return {"orderId": "O-1", "executionReportStatus": "New"}

    with patch.object(TinkoffClient, "__init__",
                      lambda self, token=None, sandbox=None: None), \
         patch.object(TinkoffClient, "_resolve_account", lambda self, x: "ACC-1"):
        c = TinkoffClient()
        c.demo = False
        c.sandbox = True
        with patch.object(TinkoffClient, "_request", fake_request):
            c.post_limit_order("F1", 1, "Buy", 250.0, post_only=True)
            assert captured[-1]["postOnly"] is True
            assert captured[-1]["orderType"] == "ORDER_TYPE_LIMIT"
            assert captured[-1]["price"] == {"units": "250", "nano": 0}
            c.post_limit_order("F1", 1, "Sell", 260.0)
            assert "postOnly" not in captured[-1]


def test_forecast_no_fact_is_safe(tmp_path):
    """Сверка прогноза без факта (рынок не торговался) не падает и не закрывает прогноз."""
    from app import forecast_journal as fj
    from app.database import create_connection, init_db
    conn = create_connection(str(tmp_path / "t.db"))
    init_db(conn)
    base = datetime(2026, 12, 20, tzinfo=timezone.utc)
    fc = _fc(_test_candles(120, base, daily=0.005))
    fid = fj.record_forecast(conn, "SBER", fc, source="test", horizon=3)
    assert fid > 0
    res = fj.verify_pending(conn, lambda tk, days: [],
                            today=datetime(2026, 12, 24, tzinfo=timezone.utc))
    assert res["checked_points"] == 0
    from app.database import forecasts_list
    row = forecasts_list(conn, 10)[0]
    assert row["status"] == "open"
    conn.close()


def test_gpt_skip_is_visible(monkeypatch):
    """30.12 (владелец: «вопросы не уходят, в журнале нет нихера»): молчание
    GPT должно быть видимым — каждая причина «почему вопрос не отправлен»
    попадает в ленту GPT. Троттлинг 10 минут на причину."""
    import app.main as m
    from app import gpt_advisor as ga
    m._GPT_SKIP_LOG_TS.clear()
    notes = []
    monkeypatch.setattr(m.config, "GPT_ADVISOR_ENABLED", False)
    monkeypatch.setattr(ga, "log_note", lambda t: notes.append(t))
    monkeypatch.setattr(m.agent, "_log_act", lambda *a, **k: None)
    r = m._gpt_consult("SBER", "BUY", {"confidence": 70}, "up")
    assert r is None and notes and "GPT_ADVISOR_ENABLED" in notes[0]
    m._gpt_consult("SBER", "BUY", {"confidence": 70}, "up")
    assert len(notes) == 1          # повтор сразу — троттлинг, новой записи нет
    m._GPT_SKIP_LOG_TS.clear()


def test_gpt_consult_no_repeat_within_hour(tmp_path, monkeypatch):
    """30.12 вечер (владелец: «задаёт один и тот же вопрос по одной и той же
    акции — что за хрень»): свежий ответ по паре тикер|действие живёт ЧАС —
    заново не спрашиваем, берём сохранённый вердикт. Другая бумага — спросим.
    (Старое правило «всегда спрашивай заново» владелец отменил.)"""
    import app.main as m
    from app import gpt_advisor as ga
    _sandbox_db(tmp_path, monkeypatch)
    m._GPT_ERR_TS.clear()
    m._GPT_ASKED.clear()
    monkeypatch.setattr(m, "_GPT_ASKED_PATH", tmp_path / "gpt_asked.json")
    monkeypatch.setattr(ga, "available", lambda: True)
    monkeypatch.setattr(ga, "status", lambda: {"logged_in": True})
    monkeypatch.setattr(m, "fetch_news", lambda feeds=None, **kw: [])
    monkeypatch.setattr(m, "econ_digest", lambda **kw: {"items": []})
    monkeypatch.setattr(m, "_fetch_candles", lambda t, days=120: ([], "TEST"))
    asks = []

    def fake_ask(question, timeout=240, wait_lock=True):
        asks.append(question)
        return ("ВЕРДИКТ: КУПИТЬ\nУВЕРЕННОСТЬ: 70%\nСТОП: 95 ₽\n"
                "ТЕЙК: 105 ₽\nОБОСНОВАНИЕ: техкарта и новости за покупку.\n"
                "ЧТО ПРОВЕРИТЬ: динамику объёмов за неделю")

    monkeypatch.setattr(ga, "ask", fake_ask)
    adv = {"price": 100.0, "news_tone": 0, "confidence": 55}
    r1 = m._gpt_consult("SBER", "BUY", adv, "flat")
    assert r1 and r1["verdict"] == "BUY" and r1["confidence"] == 70
    assert not r1.get("cached") and len(asks) == 1
    # задание «ЧТО ПРОВЕРИТЬ» достаётся из advisor_qa (переживает рестарт)
    assert m._gpt_task_for("SBER") == "динамику объёмов за неделю"
    # второй вызов по ТОЙ ЖЕ паре в тот же час — заново НЕ спрашиваем,
    # возвращаем сохранённый вердикт (анти-дубль вопросов)
    r2 = m._gpt_consult("SBER", "BUY", adv, "flat")
    assert r2 and r2["verdict"] == "BUY" and r2.get("cached")
    assert len(asks) == 1
    # другая бумага — спрашивается
    r3 = m._gpt_consult("GAZP", "BUY", adv, "flat")
    assert r3 and not r3.get("cached") and len(asks) == 2
    m._GPT_ERR_TS.clear()
    m._GPT_ASKED.clear()


def test_gpt_consult_error_short_retry(tmp_path, monkeypatch):
    """Сбой Merlin не замораживает бумагу на 3 часа (разбор Gemini 29.12):
    после ошибки — короткий ретрай-кулдаун (15 мин), а после успешного
    ответа он снимается и бумага «остывает» по БД на полные 3 часа."""
    import app.main as m
    from app import gpt_advisor as ga
    _sandbox_db(tmp_path, monkeypatch)
    m._GPT_ERR_TS.clear()
    m._GPT_ASKED.clear()
    monkeypatch.setattr(m, "_GPT_ASKED_PATH", tmp_path / "gpt_asked.json")
    monkeypatch.setattr(ga, "available", lambda: True)
    monkeypatch.setattr(ga, "status", lambda: {"logged_in": True})
    monkeypatch.setattr(m, "fetch_news", lambda feeds=None, **kw: [])
    monkeypatch.setattr(m, "econ_digest", lambda **kw: {"items": []})
    monkeypatch.setattr(m, "_fetch_candles", lambda t, days=120: ([], "TEST"))
    asks = []

    def flaky_ask(question, timeout=240, wait_lock=True):
        asks.append(question)
        raise RuntimeError("element not interactable")

    monkeypatch.setattr(ga, "ask", flaky_ask)
    adv = {"price": 100.0, "news_tone": 0, "confidence": 55}
    # попытка №1: обе внутренние попытки (с паузой) падают — ошибка наружу
    monkeypatch.setattr(m._time, "sleep", lambda s: None)
    r1 = m._gpt_consult("SBER", "BUY", adv, "flat")
    assert r1 and r1.get("error")
    # сразу после ошибки — ретрай-кулдаун: Merlin НЕ долбится снова
    r2 = m._gpt_consult("SBER", "BUY", adv, "flat")
    assert r2 is None and len(asks) == 2
    # ошибка «протухла» (сдвигаем штамп назад) — Merlin спрашивается снова
    m._GPT_ERR_TS["SBER|BUY"] -= m.GPT_ERR_COOLDOWN_S + 1
    r3 = m._gpt_consult("SBER", "BUY", adv, "flat")
    assert r3 and r3.get("error") and len(asks) == 4
    m._GPT_ERR_TS.clear()


def test_auto_execute_spawns_background_learning(monkeypatch):
    """Разбор Gemini 29.12: уверенная сделка (conf ≥ 75) не тормозится
    вопросом GPT, но самообучение не отключается — консультация уходит
    ФОНОМ после исполнения (в advisor_qa, с заданием «ЧТО ПРОВЕРИТЬ»)."""
    import app.main as m
    # волна 25: блок поздней сессии зависит от РЕАЛЬНОГО времени — в тесте
    # выключаем, иначе вечером (>18:00 МСК) тест сам себя скипает
    monkeypatch.setattr(m, "_late_session_block_for_mode",
                        lambda *a, **k: None)
    spawned = []

    class _FakeThread:
        def __init__(self, target=None, args=(), daemon=False, name=None):
            self.target, self.args = target, args
            spawned.append((target, args))

        def start(self):
            pass    # фон не запускаем — asserting только спавн

    monkeypatch.setattr(m.threading, "Thread", _FakeThread)
    monkeypatch.setattr(m, "_market_session_now", lambda: (True, "тест"))
    monkeypatch.setattr(m, "_safe_lot", lambda t: 1)
    monkeypatch.setattr(m.config, "MAX_RISK_PER_TRADE_RUB", 10**9)
    consults = []
    monkeypatch.setattr(m, "_gpt_consult",
                        lambda t, a, adv, regime=None, background=False:
                        consults.append((t, a, background)) or None)
    monkeypatch.setattr(m, "_execute_advice",
                        lambda t, a, advice=None, source="auto", lots=None: {"ticker": t,
                                                              "action": a,
                                                              "orders": []})
    entry = {"positions": [], "market_trend": "flat", "cash": 200000.0,
             "advice": [
        # LKOH: уверенная покупка — исполнится сразу, вопрос GPT — фоном
        {"ticker": "LKOH", "kind": "buy", "action": "BUY", "confidence": 82,
         "advice_source": "llm", "price": 7000.0,
         "stop_loss_price": 6600.0, "take_profit_price": 7600.0},
        # GMKN: зона сомнения — боевой (синхронный) консульт
        {"ticker": "GMKN", "kind": "buy", "action": "BUY", "confidence": 65,
         "advice_source": "tech", "price": 130.0,
         "stop_loss_price": 124.0, "take_profit_price": 140.0},
    ]}
    res = m._agent_auto_execute(entry)
    acts = {r["ticker"]: r for r in res}
    # LKOH исполнена без ожидания Merlin: боевого консульта НЕ было
    assert "skipped" not in acts["LKOH"]
    assert not any(t == "LKOH" and not bg for t, a, bg in consults)
    # ...но обучающий вопрос заспавнен фоном (target=_gpt_background_consult)
    bg = [args for tgt, args in spawned
          if tgt is m._gpt_background_consult]
    assert bg and bg[0][0] == "LKOH" and bg[0][1] == "BUY"
    # GMKN — зона сомнения: боевой синхронный консульт, фоновый не нужен
    assert any(t == "GMKN" and not bg for t, a, bg in consults)
    assert not any(t == "GMKN" and bg for t, a, bg in consults)


def test_auto_execute_asks_gpt_only_for_real_trades(monkeypatch):
    """GPT зовут только перед сделкой, которую реально рассматриваем
    (BUY ≥60 / SELL-позиции ≥50); HOLD-советы идут мимо Merlin.
    Волна 23: лимит «1 покупка за прогон» снят — обе BUY исполняются."""
    import app.main as m
    m._GPT_ERR_TS.clear()
    monkeypatch.setattr(m, "_market_session_now", lambda: (True, "тест"))
    monkeypatch.setattr(m, "_late_session_block_for_mode",
                        lambda *a, **k: None)   # волна 25: время в тест не пускаем
    monkeypatch.setattr(m, "_safe_lot", lambda t: 1)
    monkeypatch.setattr(m.config, "MAX_RISK_PER_TRADE_RUB", 10**9)
    asked = []
    monkeypatch.setattr(m, "_gpt_consult",
                        lambda t, a, adv, regime, background=False:
                        asked.append((t, a, background)) or None)
    monkeypatch.setattr(m, "_execute_advice",
                        lambda t, a, advice=None, source="auto", lots=None: {"ticker": t,
                                                              "action": a,
                                                              "orders": []})
    entry = {"positions": [], "market_trend": "flat", "cash": 100000.0,
             "advice": [
        {"ticker": "SBER", "kind": "buy", "action": "HOLD", "confidence": 50,
         "advice_source": "tech"},
        {"ticker": "VTBR", "kind": "buy", "action": "BUY", "confidence": 65,
         "advice_source": "tech", "price": 0.02,
         "stop_loss_price": 0.019, "take_profit_price": 0.022},
        {"ticker": "HYDR", "kind": "have", "action": "SELL", "confidence": 55,
         "advice_source": "tech", "price": 0.5},
        {"ticker": "LKOH", "kind": "buy", "action": "BUY", "confidence": 82,
         "advice_source": "llm", "price": 7000.0},
    ]}
    res = m._agent_auto_execute(entry)
    fg = [x for x in asked if not x[2]]           # синхронные (боевые) вопросы
    assert ("SBER", "HOLD", False) not in asked   # HOLD — без вопроса
    # LKOH уверен ≥75 — боевого вопроса нет (сделка не тормозится),
    # обучающий уходит фоном (спавн проверяет отдельный тест)
    assert ("LKOH", "BUY", False) not in asked
    assert sorted(fg) == [("HYDR", "SELL", False), ("VTBR", "BUY", False)]
    tickers_done = {r["ticker"] for r in res if not r.get("skipped")}
    assert tickers_done == {"VTBR", "HYDR", "LKOH"}   # волна 23: обе BUY
    # у купленных появился индекс ожидаемой выручки (волна 23)
    for t in ("VTBR", "LKOH"):
        r = next(x for x in res if x["ticker"] == t)
        assert r.get("expected_upside_pct") is not None
        assert r.get("profit_score") is not None


def test_wave23_full_cash_allocation_max_profit(monkeypatch):
    """Волна 23: весь бюджет распределяется на максимальную выручку.
    Дорогая бумага с большим upside получает деньги первой (profit_score),
    дешёвая впитывает остаток кэса — «1 покупка за прогон» больше нет."""
    import app.main as m
    spawned = []

    class _FakeThread:
        def __init__(self, target=None, args=(), daemon=False, name=None):
            spawned.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(m.threading, "Thread", _FakeThread)
    monkeypatch.setattr(m, "_market_session_now", lambda: (True, "тест"))
    monkeypatch.setattr(m, "_late_session_block_for_mode",
                        lambda *a, **k: None)   # волна 25: время в тест не пускаем
    monkeypatch.setattr(m, "_safe_lot", lambda t: 1)
    monkeypatch.setattr(m.config, "MAX_RISK_PER_TRADE_RUB", 10**9)
    calls = []
    monkeypatch.setattr(
        m, "_execute_advice",
        lambda t, a, advice=None, source="auto", lots=None: calls.append((t, lots)) or
        {"ticker": t, "action": a, "orders": []})
    entry = {"positions": [], "market_trend": "flat", "cash": 10000.0,
             "advice": [
        # дешёвая: upside 10% → profit_score (10-0.6)*0.8 = 7.52
        {"ticker": "CHEAP", "kind": "buy", "action": "BUY", "confidence": 80,
         "advice_source": "llm", "price": 50.0,
         "stop_loss_price": 47.0, "take_profit_price": 55.0},
        # дорогая: upside 12% → profit_score (12-0.6)*0.8 = 9.12 — приоритет
        {"ticker": "RICH", "kind": "buy", "action": "BUY", "confidence": 80,
         "advice_source": "llm", "price": 5000.0,
         "stop_loss_price": 4800.0, "take_profit_price": 5600.0},
    ]}
    res = m._agent_auto_execute(entry)
    acts = {r["ticker"]: r for r in res}
    # куплены обе — бюджет разделён, а не «1 покупка за прогон»
    assert "skipped" not in acts["CHEAP"] and "skipped" not in acts["RICH"]
    # RICH (выше profit_score) получила деньги ПЕРВОЙ — максимум выручки
    assert calls[0][0] == "RICH" and calls[0][1] >= 1
    # CHEAP впитала остаток кэса пачкой лотов (не по одному): доля по
    # profit_score + добивка прохода 2б — кэш не остаётся не у дел
    cheap_lots = sum(l for t, l in calls if t == "CHEAP")
    assert cheap_lots >= 80
    # потрачено практически ВСЁ: остаток меньше самого дешёвого лота
    spent = (1 * 5000.0 + cheap_lots * 50.0) * 1.003
    assert spent > 9900.0
    # у обеих посчитан индекс ожидаемой выручки
    assert acts["RICH"]["expected_upside_pct"] == 12.0
    assert acts["CHEAP"]["expected_upside_pct"] == 10.0
    assert acts["RICH"]["profit_score"] > acts["CHEAP"]["profit_score"]


def test_auto_execute_market_closed_no_trades(monkeypatch):
    """Часы биржи (жалоба владельца 29.12: купили РусГидро, продать не
    смогли, когда выросли): вне торговой сессии сделок нет вовсе —
    все BUY/SELL скипаются с понятной причиной, брокера не дёргаем."""
    import app.main as m
    monkeypatch.setattr(m, "_market_session_now",
                        lambda: (False, "рынок закрыт — будни 09:50–18:50 МСК"))

    def _boom(*a, **kw):
        raise AssertionError("исполнитель ордеров вызван при закрытом рынке")

    monkeypatch.setattr(m, "_execute_advice", _boom)
    entry = {"positions": [], "market_trend": "flat", "cash": 100000.0,
             "advice": [
        {"ticker": "HYDR", "kind": "have", "action": "SELL", "confidence": 90,
         "advice_source": "tech"},
        {"ticker": "SBER", "kind": "buy", "action": "BUY", "confidence": 90,
         "advice_source": "tech", "price": 300.0},
        {"ticker": "GAZP", "kind": "buy", "action": "HOLD", "confidence": 50,
         "advice_source": "tech"},
    ]}
    res = m._agent_auto_execute(entry)
    acts = {r["ticker"]: r for r in res}
    assert "рынок закрыт" in acts["HYDR"]["skipped"]
    assert "рынок закрыт" in acts["SBER"]["skipped"]
    assert "GAZP" not in acts   # HOLD вне сессии — вообще не запись журнала


def test_recommend_rank_uses_volatility_and_swing(monkeypatch):
    """Ранг микроколебаний: ATR% и свинг-голос в ранге — наверх всплывают
    бумаги, которые реально ходят, а не «твёрдые» мёртвые."""
    import app.main as m
    m._REC_CACHE.clear()
    candles = [{"ts": "2026-01-01T00:00:00Z", "open": 99.0, "close": 100.0,
                "high": 101.0, "low": 98.0, "volume": 1000.0},
               {"ts": "2026-01-02T00:00:00Z", "open": 100.0, "close": 101.0,
                "high": 102.0, "low": 99.0, "volume": 1100.0}]
    monkeypatch.setattr(m, "_fetch_candles", lambda t, days=90: (candles, "TEST"))
    monkeypatch.setattr(m, "instrument_score",
                        lambda raw, market_trend=None: {"score": 60, "verdict": "HOLD"})
    monkeypatch.setattr(m, "ensemble",
                        lambda raw: {"vote": "HOLD", "score": 0, "agree": 0.5})
    monkeypatch.setattr(m, "swing_vote", lambda raw: {"vote": "BUY", "agree": 0.6})
    monkeypatch.setattr(m, "analysis_summary",
                        lambda raw: {"atr_14": {"atr_%": 3.0}})
    monkeypatch.setattr(m, "digest_for_ticker", lambda news, t, hours=24: (None, 0))
    monkeypatch.setattr(m, "_market_regime", lambda days=90: {"trend": "flat"})
    monkeypatch.setattr(m, "fetch_news", lambda feeds=None, **kw: [])
    monkeypatch.setattr(m, "_parse_feeds", lambda: [])

    class FakeClient:
        def get_instrument_by_ticker(self, t):
            return {"lot": 1, "instrument_type": "share"}

    monkeypatch.setattr(m, "_client", lambda: FakeClient())
    try:
        rec = m._build_recommendation(100000.0, days=90, universe="watch")
        row = next(r for r in rec["picks"] if r["ticker"] == "SBER")
        assert row["atr_pct"] == 3.0 and row["swing_vote"] == "BUY"
        # 60 (техскор) + 0 (ансамбль) + 0 (тон) + 3.0*2 (размах) + 3 (свинг BUY)
        assert row["rank"] == 69.0
    finally:
        m._REC_CACHE.clear()


def test_advice_tech_swing_buy(tmp_path, monkeypatch):
    """Свинг-ветка техники: свинг BUY при скромном техскоре — это покупка
    conf 60 (играем на микроколебаниях, а не ждём «идеальный» техскор 65)."""
    import app.main as m
    from app.llm_client import LLMError
    _sandbox_db(tmp_path, monkeypatch)
    candles = [{"ts": f"2026-01-{j % 28 + 1:02d}T00:00:00Z",
                "open": 100.0 + j, "close": 101.0 + j,
                "high": 102.0 + j, "low": 99.0 + j, "volume": 1000.0 + j}
               for j in range(90)]
    monkeypatch.setattr(m, "_fetch_candles", lambda t, days=90: (candles, "TEST"))
    monkeypatch.setattr(m, "instrument_score",
                        lambda raw, market_trend=None: {"score": 52, "verdict": "HOLD"})
    monkeypatch.setattr(m, "ensemble",
                        lambda raw: {"vote": "HOLD", "score": 0, "agree": 0.5})
    monkeypatch.setattr(m, "swing_vote", lambda raw: {"vote": "BUY", "agree": 0.67})
    monkeypatch.setattr(m, "digest_for_ticker", lambda news, t, hours=24: (None, 0))

    class FakeClient:
        def get_instrument_by_ticker(self, t):
            return {}

        def get_candles(self, *a, **kw):
            return []

    monkeypatch.setattr(m, "_client", lambda: FakeClient())
    monkeypatch.setattr(m, "chat", lambda *a, **kw: (_ for _ in ()).throw(LLMError("нет")))
    monkeypatch.setattr(m.gpt_advisor, "available", lambda: False)
    adv = m._advice_for("SBER", "buy", "flat", [], cash=1000.0)
    assert adv["action"] == "BUY" and adv["confidence"] == 60
    assert adv["advice_source"] == "tech" and "свинг BUY" in adv["reason"]
    # стоп/тейк АВТОставятся от ATR — EV-гейт считаем
    assert adv.get("stop_loss_price") and adv.get("take_profit_price")


# ============================ Волна 24 ============================

def test_tax_ndfl_progressive():
    """Прогрессивная шкала НДФЛ: 13% до 2.4 млн, 15% на следующем сегменте."""
    from app.tax import ndfl_rate, ndfl_on_gain, net_after_tax, tax_summary
    assert ndfl_rate(0) == 0.13
    assert ndfl_rate(2_400_000) == 0.13
    assert ndfl_rate(2_400_001) == 0.15
    assert ndfl_rate(5_000_001) == 0.18
    assert ndfl_rate(50_000_001) == 0.22
    assert ndfl_on_gain(1000) == 130.0
    assert ndfl_on_gain(-500) == 0.0          # убыток налога не порождает
    assert net_after_tax(1000) == 870.0


def test_tax_summary_by_year(tmp_path, monkeypatch):
    """Сводка НДФЛ: прибыль SELL по годам, налог = 13% с плюса."""
    import app.main as m
    from app.tax import tax_summary
    _sandbox_db(tmp_path, monkeypatch)
    conn = m.create_connection(str(m.config.DB_PATH))
    try:
        m.add_agent_trade(conn, "2026-01-15 10:00:00", "SBER", "SELL", 10, 1,
                          100.0, 3.0, 500.0, "auto", "s1", "")
        m.add_agent_trade(conn, "2026-02-15 10:00:00", "HYDR", "SELL", 10, 1,
                          50.0, 1.5, -200.0, "auto", "s2", "")
        m.add_agent_trade(conn, "2025-12-01 10:00:00", "LKOH", "SELL", 1, 1,
                          7000.0, 21.0, 1000.0, "auto", "s3", "")
    finally:
        conn.close()
    out = tax_summary([{"ts": "2026-01-15 10:00:00", "action": "SELL", "pnl": 500.0},
                       {"ts": "2026-02-15 10:00:00", "action": "SELL", "pnl": -200.0},
                       {"ts": "2025-12-01 10:00:00", "action": "SELL", "pnl": 1000.0}])
    years = {y["year"]: y for y in out["years"]}
    assert years["2026"]["realized_pnl"] == 300.0
    assert years["2026"]["tax"] == 39.0           # 13% от 300
    assert years["2025"]["realized_pnl"] == 1000.0
    assert out["total"]["tax"] == 169.0


def test_tax_endpoints(tmp_path, monkeypatch):
    """GET /api/tax и POST /api/tax/estimate читают журналы и считают налог."""
    import app.main as m
    _sandbox_db(tmp_path, monkeypatch)
    conn = m.create_connection(str(m.config.DB_PATH))
    try:
        cur_year = datetime.now().strftime("%Y")  # УРОК 31.12: год реальный, не захардкоженный
        m.add_agent_trade(conn, f"{cur_year}-03-01 10:00:00", "SBER", "SELL", 10, 1,
                          100.0, 3.0, 1000.0, "auto", "s1", "")
    finally:
        conn.close()
    out = m.tax_overview()
    assert out["years"][0]["tax"] == 130.0 and out["current_rate"] == 0.13
    est = m.tax_estimate({"gain_rub": 500})
    assert est["tax"] == 65.0 and est["net_after_tax"] == 435.0
    # annual_base из журналов текущего года: 1000 + 500 = 1500 — ставка всё ещё 13%
    est2 = m.tax_estimate({"gain_rub": 100})
    assert est2["annual_base"] == 1000.0 and est2["tax"] == 13.0


def test_git_endpoints(tmp_path, monkeypatch):
    """Git-синк: статус/пул/пуш идут через _git (подменяем fake-исполнителем)."""
    import app.main as m
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    (repo / "data" / "agent_log.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(m, "REPO_DIR", repo)

    calls: list[list[str]] = []

    def fake_git(args, timeout=120.0):
        calls.append(list(args))
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return 0, "main"
        if args[:1] == ["rev-list"]:
            return 0, "1 2"
        if args[:1] == ["log"]:
            return 0, "abc1234 29.12 12:00 тест"
        if args[:1] == ["status"]:
            return 0, " M data/agent_log.json"
        if args[:1] == ["pull"]:
            return 0, "Fast-forward"
        if args[:1] == ["diff"]:
            return 0, "data/agent_log.json"
        if args[:1] == ["commit"]:
            return 0, "[main abc] Журналы"
        if args[:1] == ["push"]:
            return 0, "main -> main"
        if args[:1] == ["add"]:
            return 0, ""
        return 0, ""

    monkeypatch.setattr(m, "_git", fake_git)
    st = m.git_status()
    assert st["ok"] is True and st["branch"] == "main"
    assert st["ahead"] == 1 and st["behind"] == 2
    assert st["dirty"] == ["data/agent_log.json"]
    pl = m.git_pull()
    assert pl["ok"] and "Fast-forward" in pl["log"]
    assert ["pull", "--no-rebase", "--autostash", "-X", "theirs"] in calls
    # волна 25-фикс: грязные журналы СНАЧАЛА коммитим (иначе git отказывает
    # мерджу: «local changes would be overwritten»), свой коммит — обратно
    # на гит после успешного пула
    assert any(a[:1] == ["commit"] for a in calls)
    assert calls.index(["pull", "--no-rebase", "--autostash", "-X", "theirs"]) > next(
        i for i, a in enumerate(calls) if a[:1] == ["commit"])
    assert pl["log"].count("main -> main") >= 1   # коммит журналов уехал назад
    ph = m.git_push()
    assert ph["ok"]
    assert any(a[:1] == ["add"] for a in calls)
    assert any(a[:1] == ["commit"] for a in calls)
    assert any(a[:1] == ["push"] for a in calls)


def test_late_session_block_friday(monkeypatch):
    """Урок HYDR: поздняя пятница и конец сессии — новые BUY закрыты."""
    import app.main as m
    from datetime import datetime, timezone, timedelta
    msk = timezone(timedelta(hours=3))

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 25, 17, 30, tzinfo=msk)   # пятница 17:30

    real_dt = m.datetime
    monkeypatch.setattr(m, "datetime", FakeDT)
    try:
        block = m._late_session_block()
        assert block and "пятниц" in block
        FakeDT.now = classmethod(
            lambda cls, tz=None: cls(2026, 12, 25, 18, 30, tzinfo=msk))
        assert m._late_session_block()   # конец любой сессии тоже блок
        FakeDT.now = classmethod(
            lambda cls, tz=None: cls(2026, 12, 28, 12, 00, tzinfo=msk))
        assert m._late_session_block() is None or "закрытия" in (m._late_session_block() or "")
    finally:
        m.datetime = real_dt


def test_gpt_question_mentions_position_and_news():
    """Вопрос GPT: мнение о позиции + связанные с позицией новости — новый
    формат «НОВОСТИ ПОЗИЦИИ» в ожидаемом ответе."""
    from app.gpt_advisor import build_question
    q = build_question("HYDR", "BUY", {
        "price": 0.55, "position": "2 лот(ов), плавающий PnL -20 ₽",
        "news_items": ["РусГидро отчиталось"], "local_verdict": "BUY",
    })
    assert "мнение о позиции" in q.lower()
    assert "НОВОСТИ ПОЗИЦИИ" in q
    assert "дивиденды" in q.lower()


def test_history_verdict_plain_words(tmp_path, monkeypatch):
    """«Итого простыми словами»: связный абзац с годами, выбросами и ценой."""
    from app.depth import history_verdict
    stats = {
        "range_3y": {"low": 40.0, "high": 100.0, "position_%": 25.0},
        "total_return_%": 12.5, "vol_annual_%": 40.0, "max_dd_%": -35.0,
        "kalman_trend": "up",
        "current_month_stat": {"month": 12, "avg_%": 1.2, "years": 3,
                               "win_rate_%": 66.7},
        "years": [{"year": 2024, "return_%": -15.0, "vol_annual_%": 30.0,
                   "max_dd_%": -20.0},
                  {"year": 2025, "return_%": -5.0, "vol_annual_%": 35.0,
                   "max_dd_%": -25.0},
                  {"year": 2026, "return_%": 30.0, "vol_annual_%": 45.0,
                   "max_dd_%": -18.0}],
        "outliers": [{"date": "2026-03-10", "move_%": -8.5, "z": -4.1},
                     {"date": "2026-06-02", "move_%": 6.2, "z": 3.4}],
    }
    txt = history_verdict(stats)
    assert "Путь за годы" in txt and "2024 -15%" in txt
    assert "восстанавливаются" in txt      # падали → теперь рост
    assert "худший 2026-03-10" in txt
    assert "нижней трети" in txt
    assert "выбросы" in txt.lower()


def test_gpt_corridor_for_extraction(tmp_path, monkeypatch):
    """НОВОСТНОЙ КОРИДОР из advisor_qa доезжает до локальной модели."""
    import app.main as m
    _sandbox_db(tmp_path, monkeypatch)
    conn = m.create_connection(str(m.config.DB_PATH))
    try:
        m.gpt_advisor.save_qa(
            conn, "HYDR", "вопрос",
            "ВЕРДИКТ: ДЕРЖАТЬ\nУВЕРЕННОСТЬ: 70%\n"
            "НОВОСТНОЙ КОРИДОР: 10.03 — санкции по ГЭС, упала 8%; "
            "потом отскок на праймериз.\nЧТО ПРОВЕРИТЬ: дивиденды.",
            "ДЕРЖАТЬ", 70)
    finally:
        conn.close()
    corridor = m._gpt_corridor_for("HYDR")
    assert corridor and "санкции" in corridor and "\n" not in corridor
    assert m._gpt_task_for("HYDR") == "дивиденды."
    assert m._gpt_corridor_for("NOPE") is None


def test_gpt_history_question_format():
    """Вопрос по истории: итог модели + выбросы + новостной коридор в ответе."""
    from app.gpt_advisor import build_history_question
    q = build_history_question("OZON", {
        "price": 4100, "range_3y": {"low": 1500, "high": 4800, "position_%": 72},
        "total_return_%": 55.0, "vol_annual_%": 60.0, "max_dd_%": -40.0,
        "kalman_trend": "up",
        "seasonality": [{"month": 12, "avg_%": 2.1, "years": 3, "win_rate_%": 100}],
        "outliers": [{"date": "2026-11-07", "move_%": -6.0, "z": -3.8}],
        "years": [{"year": 2026, "return_%": 30.0, "vol_annual_%": 50.0,
                   "max_dd_%": -20.0}],
        "history_verdict": "Путь за годы: падали, теперь восстанавливаются.",
        "what_if": [], "forecast": {"points": [{"center": 4200, "lower": 3900,
                                                "upper": 4500}]},
    }, ["Ozon отчитался"], ["ЦБ сохранил ставку"])
    assert "ИТОГ МОДЕЛИ ПРОСТЫМИ СЛОВАМИ" in q
    assert "ВЫБРОСЫ |z|>3" in q and "2026-11-07" in q
    assert "НОВОСТНОЙ КОРИДОР" in q
    assert "ВЕРДИКТ: КУПИТЬ или ПРОДАТЬ или ДЕРЖАТЬ" in q


def test_blacklist_persist_and_remove(tmp_path, monkeypatch):
    """Волна 29 (владелец 30.12): чёрный список персистентный; попадают только
    автоматически (отказ брокера), убирает владелец вручную. После рестарта
    блок живёт — агент не тратит ордер на тот же отказ."""
    import app.main as m
    path = tmp_path / "auto_blacklist.json"
    monkeypatch.setattr(m, "_AUTO_BLOCK_PATH", path)
    m._AUTO_BLOCK.clear()
    try:
        m._maybe_block_from_error("EVRZ", 'T-Invest 400 code 9: "Only for qualified investors" (90002)')
        assert m._auto_blocked("EVRZ") is not None
        # персист: файл записан, после "рестарта" (load) блок жив
        assert path.exists()
        m._AUTO_BLOCK.clear()
        m._auto_block_load()
        assert m._auto_blocked("EVRZ") is not None
        # ручное удаление — единственный способ убрать
        m._AUTO_BLOCK.pop("EVRZ", None)
        m._auto_block_save()
        m._AUTO_BLOCK.clear()
        m._auto_block_load()
        assert m._auto_blocked("EVRZ") is None
        # битый файл — не роняет загрузку
        path.write_text("{{битое", encoding="utf-8")
        m._auto_block_load()
    finally:
        m._AUTO_BLOCK.clear()


def test_api_agent_blacklist(tmp_path, monkeypatch):
    """GET отдаёт активные блоки, POST remove убирает. Добавить вручную нельзя."""
    from app import main as m
    from fastapi.testclient import TestClient
    import pathlib
    monkeypatch.setattr(m, "_AUTO_BLOCK_PATH", tmp_path / "_t29_blacklist.json")
    monkeypatch.setattr(m.config, "T_INVEST_TOKEN", "")
    client = TestClient(m.app)
    m._AUTO_BLOCK.clear()
    try:
        m._auto_block("EVRZ", "Only for qualified investors (90002)")
        r = client.get("/api/agent/blacklist")
        assert r.status_code == 200
        items = r.json()["items"]
        assert [i["ticker"] for i in items] == ["EVRZ"]
        assert "qualified" in items[0]["reason"].lower()
        r2 = client.post("/api/agent/blacklist/remove", json={"ticker": "evrz"})
        assert r2.status_code == 200
        assert client.get("/api/agent/blacklist").json()["items"] == []
    finally:
        m._AUTO_BLOCK.clear()


# ---------------- Самообучение модели (lessons.py, 30.12) ----------------

def test_lessons_self_improve_roundtrip(tmp_path, monkeypatch):
    """Сделки → уроки + меморандум; всё живёт в файле и попадает в промпт."""
    from app import lessons as les
    monkeypatch.setattr(les, "_LESSONS_PATH", tmp_path / "agent_lessons.json")

    def fake_ask(system, user, fmt=None):
        assert "СДЕЛКИ" in user and "SBER" in user
        import json as _json
        return _json.dumps({
            "lessons": ["Продажа в микро-минус съедена комиссией — держи до стопа",
                        "Фьючерсы без истории не анализировать"],
            "memo": "Торгуем только размашистые бумаги ATR%>1.2. Микро-минус — держим."})

    res = les.self_improve(
        [("2026-12-30 10:00", "SBER", "SELL", -12.0, "стоп")], ask=fake_ask)
    assert res["ok"] and res["lessons"] == 2 and res["memo"]
    ls = les.lessons_for("SBER")
    assert any("комиссией" in x for x in ls)
    assert "ATR%>1.2" in les.memo_block()
    # перезапись: trades_seen запомнен — без новых сделок учиться не надо
    assert not les.needs_update(2)
    assert les.needs_update(7)


def test_lessons_llm_down_no_crash(tmp_path, monkeypatch):
    """LLM недоступна — самообучение честно откладывается, агент жив."""
    from app import lessons as les
    from app.llm_client import LLMError
    monkeypatch.setattr(les, "_LESSONS_PATH", tmp_path / "agent_lessons.json")

    def boom(*a, **k):
        raise LLMError("offline")

    res = les.self_improve([("2026-12-30 10:00", "GAZP", "BUY", 5.0, "")], ask=boom)
    assert not res["ok"] and "offline" in res["error"]
    assert les.lessons_for("GAZP") == []


def test_lessons_memo_block_empty(monkeypatch, tmp_path):
    """Без файла блокнота промпт не раздувается — блок пустой."""
    from app import lessons as les
    monkeypatch.setattr(les, "_LESSONS_PATH", tmp_path / "нет_файла.json")
    assert les.memo_block() == ""
    assert les.lessons_for("SBER") == []


# ---------------- Квант-методы поверх OHLCV (quant.py, 30.12) ----------------

def test_quant_yang_zhang_and_parkinson():
    """OHLC-волатильности положительны и в разумном диапазоне на тренде."""
    from app.quant import parkinson, yang_zhang
    candles = _trend_candles(60)
    yz = yang_zhang(candles)
    pk = parkinson(candles)
    assert yz is not None and 1.0 < yz < 400.0
    assert pk is not None and 1.0 < pk < 400.0
    assert parkinson(candles[:10]) is None or parkinson(candles[:10]) > 0


def test_quant_hurst_detects_trend_and_flats():
    """Персистентные доходности H>0.55, антиперсистентные H<0.5, шум ~0.5."""
    from app.quant import hurst_exponent

    def ar1(phi, seed):
        rng = np.random.RandomState(seed)
        out, e = [], 0.0
        for _ in range(1200):
            e = phi * e + rng.randn() * 0.01
            out.append(0.0002 + e)
        return list(100 + np.cumsum(out))

    assert hurst_exponent(ar1(0.6, 11)) > 0.55   # трендовый режим
    assert hurst_exponent(ar1(-0.6, 12)) < 0.5   # возврат к среднему
    assert hurst_exponent(list(100 + np.cumsum(
        np.random.RandomState(9).randn(300)))) < 0.75


def test_quant_vwap_bands_position():
    """VWAP внутри диапазона, sigma_pos растёт к верхней границе."""
    from app.quant import vwap_bands
    candles = [{"open": 100, "high": 101, "low": 99, "close": 100, "volume": 10}
               for _ in range(10)]
    vb = vwap_bands(candles)
    assert vb["vwap"] == 100.0
    assert abs(vb["sigma_pos"]) < 1.0
    # цена улетела вверх — sigma_pos >= 2
    candles2 = candles + [{"open": 100, "high": 110, "low": 109, "close": 110,
                           "volume": 10}]
    vb2 = vwap_bands(candles2)
    assert vb2["sigma_pos"] >= 2.0


def test_quant_profile_text_russian():
    """Сводный профиль даёт русский текст для промпта модели."""
    from app.quant import quant_profile, profile_text
    qp = quant_profile(_trend_candles(60))
    assert "hurst" in qp
    txt = profile_text(qp)
    assert txt and "Цифровой профиль" in txt
    assert profile_text({}) is None


# ---------------- волна v30.21: MAX + прогон новостей через GPT ----------------

def test_news_gpt_classify_parse():
    """Парсер строк «N | ТИКЕРЫ | ЗНАК | СУТЬ»: плюсы/минусы/ПУСТО, тире, мусор."""
    from app.main import _parse_news_gpt_classify
    answer = """Разметка:
1 | SBER, GAZP | + | дивиденды выше прогноза
2 | - | − | ставка вырастет, весь рынок вниз
3 | LKOH |0| ничего нового
4 | - | ПУСТО | реклама банка, рынка не касается
мусорная строка без формата
5 | МТС | ПУСТАЯ | пиар-релиз"""
    parsed = _parse_news_gpt_classify(answer)
    assert parsed[1] == {"tickers": "SBER, GAZP", "sentiment": "pos",
                         "note": "дивиденды выше прогноза"}
    # минус может прийти и юникодным «−», и ASCII «-» — оба в негатив
    assert parsed[2]["sentiment"] == "neg"
    assert parsed[2]["tickers"] == ""
    assert parsed[3]["sentiment"] == "neutral"
    assert parsed[4]["sentiment"] == "empty"
    assert parsed[5]["sentiment"] == "empty"
    assert parsed[5]["tickers"] == "МТС"


def test_news_gpt_tickers_rows(tmp_path, monkeypatch):
    """Красно-зелёная таблица и тон из РАЗМЕТКИ БД: сеть «+»/«−», мусор
    («ПУСТО» и непривязанные) в таблицу не попадает, сила растёт от числа
    новостей, тон карты ±1."""
    import datetime as _dt
    from app import config as cfg
    from app import main
    from app.database import create_connection, init_db, save_news_gpt
    db = tmp_path / "news_tick.db"
    conn = create_connection(str(db))
    init_db(conn)
    # config в main — ЭКЗЕМПЛЯР Config, а не модуль: патчим именно его
    monkeypatch.setattr(cfg.config, "DB_PATH", db, raising=False)
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cases = [
        ("n1", "SBER, GAZP", "pos", "прибыль выше прогноза"),
        ("n2", "SBER", "neg", "башня продаёт пакет"),
        ("n3", "SBER", "pos", "дивиденды"),
        ("n4", "GAZP", "neg", "пошлина"),
        ("n5", "-", "empty", "реклама банка"),
        ("n6", "LKOH", "neutral", "без новостей по сути"),
    ]
    for link, tick, sent, note in cases:
        conn.execute("INSERT INTO news(ts, source, title, link) VALUES(?,?,?,?)",
                     (now, "Тест", "заголовок " + link, link))
        save_news_gpt(conn, link, tick, sent, note)
    conn.commit()
    conn.close()
    rows = {r["ticker"]: r for r in main._gpt_ticker_rows(hours=24)}
    # SBER: 2 «+» против 1 «−» → вверх
    assert rows["SBER"]["dir"] == "up" and rows["SBER"]["pos"] == 2 \
        and rows["SBER"]["neg"] == 1
    # сила растёт: 3 новости ≥ порога
    assert rows["SBER"]["strength"] >= 2
    # GAZP: 1 и 1 → flat; «empty» и «neutral»-без-новостей не ломают
    assert rows["GAZP"]["dir"] == "flat"
    assert "LKOH" in rows and rows["LKOH"]["dir"] == "flat"
    # тон-карта: SBER +1, GAZP 0, LKOH 0
    tm = main._gpt_tone_map(hours=24)
    assert tm.get("SBER") == 1 and tm.get("GAZP", 0) == 0
    assert main._gpt_tone_for_ticker("sber") == 1
    assert main._gpt_tone_for_ticker("VTBR") == 0


def test_max_notify_format_trade():
    """Текст уведомления: покупка без PnL, продажа с PnL, метка источника."""
    from app.max_notify import format_trade
    buy = format_trade("SBER", "BUY", 10, 10, 315.4, None, "auto", "пробой")
    assert "🟢 ПОКУПКА SBER" in buy
    assert "31 540.00" in buy         # 10 л. × 10 шт × 315.4 ₽
    assert "PnL" not in buy
    assert "автопилот" in buy
    sell = format_trade("HYDR", "SELL", 2, 1, 0.5, -12.3, "manual", "")
    assert "🔴 ПРОДАЖА HYDR" in sell
    assert "−12.30" in sell or "-12.30" in sell
    assert "ручник" in sell


def test_max_notify_no_recipient_raises(monkeypatch):
    """Без chat_id/user_id send честно говорит «получатель не задан»."""
    from app import config as cfg
    from app import max_notify
    monkeypatch.setattr(cfg.Config, "MAX_BOT_TOKEN", "tok", raising=False)
    monkeypatch.setattr(cfg.Config, "MAX_CHAT_ID", "", raising=False)
    monkeypatch.setattr(cfg.Config, "MAX_USER_ID", "", raising=False)
    with pytest.raises(RuntimeError, match="Получатель MAX"):
        max_notify.send("тест")


def test_news_unmarked_and_day_pool(tmp_path):
    """Пул классификации: только без вердикта; итог дня — без «пустых»."""
    import datetime as _dt
    from app.database import (create_connection, init_db, news_list_unmarked,
                              news_of_day, save_news_gpt)
    db = tmp_path / "news_pool.db"
    conn = create_connection(str(db))
    init_db(conn)
    today = _dt.date.today().isoformat() + " 10:00:00"
    for link, title in [("u1", "ЦБ поднял ставку"), ("u2", "кот вышел в поле")]:
        conn.execute("INSERT INTO news(ts, source, title, link) VALUES(?,?,?,?)",
                     (today, "Тест", title, link))
    conn.commit()
    # без вердикта — обе в пуле
    assert {i["link"] for i in news_list_unmarked(conn)} == {"u1", "u2"}
    # разметка: u1 позитив, u2 «ПУСТО»
    save_news_gpt(conn, "u1", "SBER", "pos", "ставка")
    save_news_gpt(conn, "u2", "-", "empty", "мусор")
    assert [i["link"] for i in news_list_unmarked(conn)] == []
    # итог дня: пустые выброшены
    day = news_of_day(conn)
    assert [i["link"] for i in day] == ["u1"]
    conn.close()


# ------------- v30.28: конвейер новостей — мусор стирается из БД -------------

def test_news_classify_purges_empty_from_db(tmp_path, monkeypatch):
    """Прогон GPT-классификации: размеченные остаются в БД, «ПУСТО» удаляются
    ФИЗИЧЕСКИ (из ленты И памяти, владелец 31.12)."""
    import datetime as _dt
    from app import config as cfg
    from app import main
    from app.database import create_connection, init_db
    db = tmp_path / "news_purge.db"
    conn = create_connection(str(db))
    init_db(conn)
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for link, title in [("k1", "ЦБ поднял ставку"),
                        ("k2", "Сбербанк повысил дивиденды"),
                        ("k3", "кот вышел в поле")]:
        conn.execute("INSERT INTO news(ts, source, title, link) VALUES(?,?,?,?)",
                     (now, "Тест", title, link))
    conn.commit()
    conn.close()
    monkeypatch.setattr(cfg.config, "DB_PATH", db, raising=False)
    monkeypatch.setattr(main.agent, "_log_act", lambda *a, **k: None)

    class _FakeAdvisor:
        @staticmethod
        def ask(question, timeout=0):
            # пул идёт по id DESC: 1=k3 (мусор), 2=k2 (SBER pos), 3=k1 (RUB neg)
            return ("1 | - | ПУСТО | новость не касается рынка\n"
                    "2 | SBER | + | дивиденды выше прогноза\n"
                    "3 | RUB | - | ставка вверх, рубль под давлением")
    monkeypatch.setattr(main, "gpt_advisor", _FakeAdvisor())

    res = main._run_news_gpt_classify()
    assert res["ok"] and res["total"] == 3 and res["classified"] == 3
    assert res["empty"] == 1 and res["purged"] == 1
    # в БД остались только размеченные; мусор стёрт
    conn = create_connection(str(db))
    try:
        rows = {r[0]: r[1] for r in conn.execute(
            "SELECT link, gpt_sentiment FROM news")}
    finally:
        conn.close()
    assert rows == {"k1": "neg", "k2": "pos"}
    # повторный прогон: пул пуст — все уже размечены
    res2 = main._run_news_gpt_classify()
    assert res2["ok"] and res2["total"] == 0


def test_only_gpt_marked_filter():
    """Выборка направлений: только размеченное GPT (pos/neg/neutral с
    тикерами), неразмеченные и мусор не проходят."""
    from app import main
    items = [
        {"link": "a", "gpt_sentiment": "pos", "gpt_tickers": "SBER"},
        {"link": "b", "gpt_sentiment": "neg", "gpt_tickers": ""},
        {"link": "c", "gpt_sentiment": "neutral"},
        {"link": "d"},                                  # ещё не размечена
        {"link": "e", "gpt_sentiment": "empty"},        # мусор
        {"link": "f", "gpt_sentiment": ""},
    ]
    out = main._only_gpt_marked(items)
    assert [i["link"] for i in out] == ["a", "b", "c"]


def test_classify_question_says_example():
    """Вопрос классификации (пункт 6 владельца 31.12): список тикеров в
    подсказке — ПРИМЕР, GPT не должен ограничиваться им."""
    from app import main
    q = main._news_gpt_classify_question([{"ts": "2026-12-31 10:00", "source": "Ъ",
                                           "title": "Сбербанк повысил ставки"}])
    assert "ПРИМЕР" in q
    assert "не ограничивайся" in q.lower() or "НЕ ограничивайся" in q
    # построчный формат ответа на месте
    assert "N | ТИКЕРЫ | ЗНАК | СУТЬ" in q


def test_news_direction_merges_gpt_pool(tmp_path, monkeypatch):
    """«Направление» собирает и свежий срез RSS, и копилку GPT-разметки из БД
    за 48 ч (владелец 31.12: «тут все новости, уже прошедшие через GPT»),
    показывая только размеченное."""
    import datetime as _dt
    from app import config as cfg
    from app import main
    db = tmp_path / "news_dir.db"
    conn = main.create_connection(str(db))
    main.init_db(conn)
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for link, title, tick, sent in [
            ("d1", "Сбербанк поднял дивиденды", "SBER", "pos"),
            ("d2", "Кот вышел в поле", "-", "pos")]:  # d2 не по банкам
        conn.execute("INSERT INTO news(ts, source, title, link) VALUES(?,?,?,?)",
                     (now, "Тест", title, link))
        main.save_news_gpt(conn, link, tick, sent, "суть")
    conn.commit()
    conn.close()
    monkeypatch.setattr(cfg.config, "DB_PATH", db, raising=False)
    # свежий срез RSS: одна неразмеченная банковская новость (в выборку НЕ попадёт)
    monkeypatch.setattr(
        main, "direction_digest",
        lambda name, hours=24, **kw: {"direction": name, "count": 1, "tone": 0,
                                      "items": [{"ts": now, "source": "РБК",
                                                 "title": "ВТБ отчитался",
                                                 "link": "r1", "theme": "Банки",
                                                 "impact": 5, "tone": 0}]},
        raising=False)
    res = main.news_direction("банки")
    links = [i.get("link") for i in res["items"]]
    assert "d1" in links          # из копилки GPT — в выборке
    assert "d2" not in links      # нерелевантная направлению — нет
    assert "r1" not in links      # неразмеченная RSS — нет (ждёт прогон)
    assert res["count"] == 1
    # v30.30 (владелец: «прогнанные через GPT не подставляются в Направление»):
    # направление-ТИКЕР подхватывает новость из копилки по разметке GPT,
    # даже если заголовок не содержит тикер («Сбербанк…» ≠ «SBER»)
    res_t = main.news_direction("SBER")
    links_t = [i.get("link") for i in res_t["items"]]
    assert "d1" in links_t
    assert "d2" not in links_t


def test_max_user_compose_journal():
    """Сборка журнала: сделки + события, пустой случай, обрезка по лимиту MAX."""
    from app import max_user
    trades = [{"ts": "2026-12-31 12:00:01", "ticker": "SBER", "action": "BUY",
               "lots": 2, "lot_size": 10, "price": 315.4, "pnl": None}]
    activity = [{"ts": "2026-12-31 12:05:00", "kind": "done",
                 "text": "скан биржи: 166 бумаг — советов 0"}]
    text = max_user.compose_journal_text(activity, trades, 3, "2026-12-31 09:00:00")
    assert "Журнал за 3 ч" in text
    assert "SBER" in text and "🟢" in text and "6 308" in text  # 2 л. × 10 × 315.4
    assert "скан биржи" in text
    # пусто — честное «Пусто»
    empty = max_user.compose_journal_text([], [], 3, "")
    assert "Пусто" in empty
    # переполнение — обрезано с пометкой, в лимите MAX
    big = max_user.compose_journal_text(
        [{"ts": "2026-12-31 12:00:00", "kind": "x", "text": "событие" * 200}] * 40,
        [], 3, "")
    assert len(big) <= 3900 and "обрезано" in big


def test_max_user_session_and_status(tmp_path, monkeypatch):
    """session_exists смотрит в data/max_user.db; status отдаёт всё для панели."""
    from app import max_user
    fake = tmp_path / "max_user.db"
    monkeypatch.setattr(max_user, "SESSION", fake, raising=False)
    assert not max_user.session_exists()
    fake.write_text("stub")
    assert max_user.session_exists()
    st = max_user.status()
    assert set(st) >= {"installed", "phone_set", "session", "enabled",
                       "journal_hours", "self_chat_id"}


def test_max_user_resolve_chat_priority(monkeypatch):
    """Куда писать: .env MAX_SELF_CHAT_ID → кэш логин-скрипта → свой id."""
    import asyncio
    from app import max_user

    class _Me:
        id = 777

    class _Client:
        me = _Me()

    monkeypatch.setattr(max_user.config, "MAX_SELF_CHAT_ID", "555", raising=False)
    assert asyncio.run(max_user._resolve_self_chat(_Client())) == 555
    monkeypatch.setattr(max_user.config, "MAX_SELF_CHAT_ID", "", raising=False)
    monkeypatch.setattr(max_user, "SELF_CACHE", max_user.Path("/nonexistent"),
                        raising=False)
    assert asyncio.run(max_user._resolve_self_chat(_Client())) == 777


def test_max_user_login_flow(tmp_path, monkeypatch):
    """31.12: вход в MAX через приложение (вместо МАКС_ВХОД.bat):
    без PyMax/без телефона — честная ошибка; фолбэк на сохранённый телефон;
    повторный start отклоняется; код доставляется провайдеру."""
    import asyncio
    from app import max_user

    def _cleanup():
        max_user._login_state.update(status="idle", phone="", error="",
                                     chat_id=None)
        max_user._login_state.pop("provider", None)

    try:
        # PyMax не установлен — отказ без падения
        monkeypatch.setattr(max_user, "Client", None)
        r = max_user.login_start("+79990000000")
        assert not r["ok"] and "PyMax" in r["error"]
        # дальше — заглушка вместо библиотеки (в этом venv её может не быть)
        monkeypatch.setattr(max_user, "Client", type("_FakeClient", (), {}))

        # ни введённого, ни сохранённого телефона — отказ
        monkeypatch.setattr(max_user.config, "MAX_USER_PHONE", "", raising=False)
        r = max_user.login_start("")
        assert not r["ok"] and "телефон" in r["error"]

        # пустой ввод → фолбэк на сохранённый телефон, поток подменён
        monkeypatch.setattr(max_user.config, "MAX_USER_PHONE",
                            "+79277888318", raising=False)
        started = {}
        monkeypatch.setattr(max_user, "_login_run", lambda p: started.update(p=p))
        r = max_user.login_start("")
        assert r["ok"] and started.get("p") == "+79277888318"
        assert max_user.login_status()["phone"] == "+79277888318"

        # пока вход идёт — второй start отклоняется
        max_user._login_state["status"] = "connecting"
        r = max_user.login_start("+79990000001")
        assert not r["ok"] and "уже идёт" in r["error"]

        # код: без ждущего провайдера — отказ
        r = max_user.login_submit_code("1234")
        assert not r["ok"]

        # код при статусе sms — доставлен провайдеру (trim + новая версия)
        max_user._login_state["status"] = "sms"
        max_user._login_state["provider"] = max_user._UiSmsCode()
        r = max_user.login_submit_code(" 5678 ")
        assert r["ok"]
        prov = max_user._login_state["provider"]
        assert prov._code == "5678" and prov._seq == 1

        # статус наружу не отдаёт provider
        assert "provider" not in max_user.login_status()
        assert set(max_user.login_status()) >= {"status", "phone", "error", "chat_id"}
    finally:
        _cleanup()


def test_max_user_sms_provider_returns_code():
    """Контракт PyMax: async get_code возвращает введённый в UI код.
    После отклонённого кода MAX переспрашивает — ждётся НОВЫЙ ввод."""
    import asyncio
    from app import max_user

    prov = max_user._UiSmsCode()
    prov.submit("2468")
    assert asyncio.run(prov.get_code("+79990000000")) == "2468"

    # второй заход get_code (код MAX отклонил) ждёт новый submit
    async def _second() -> str:
        task = asyncio.get_running_loop().create_task(prov.get_code("+79990000000"))
        await asyncio.sleep(0.05)          # провайдер ушёл в ожидание
        assert max_user.login_status()["status"] == "sms"  # UI снова просит код
        prov.submit("1357")
        return await task

    assert asyncio.run(_second()) == "1357"


def test_max_user_2fa_provider_from_config(monkeypatch):
    """31.12: пароль двойной аутентификации MAX берётся из config (Настройки),
    а не напрямую из env — иначе введённый в UI пароль не подхватывался.
    31.12 вечер: провайдер стал UI-шным (_Ui2faPassword, поле в Настройках),
    фолбэк на .env (MAX_2FA_PASSWORD) сохранён, если в окне ничего не ввели."""
    import asyncio
    from app import max_user

    monkeypatch.setattr(max_user.config, "MAX_2FA_PASSWORD",
                        "пароль-2fa", raising=False)
    try:
        # UI-пароль не введён → фолбэк на сохранённый в .env
        assert asyncio.run(max_user._Ui2faPassword().get_password("подсказка")) == "пароль-2fa"
        # UI-пароль приоритетнее .env
        p = max_user._Ui2faPassword()
        p.submit("пароль-из-окна")
        assert asyncio.run(p.get_password("подсказка")) == "пароль-из-окна"
        st = max_user.status()
        assert "installed" in st  # статус жив; пароль наружу не отдаётся
        assert "пароль-2fa" not in str(st)
    finally:
        # get_password ставит статус «2fa» (MAX запросил пароль) — не тащим
        # его в соседние тесты
        max_user._login_state.update(status="idle", error="")


def test_max_user_login_endpoints(tmp_path, monkeypatch):
    """GET статуса входа + отказ code без запущенного входа (через HTTP)."""
    from fastapi.testclient import TestClient
    import app.main as m
    client = TestClient(m.app)
    st = client.get("/api/settings/max-user-login").json()
    assert st["status"] in ("idle", "connecting", "sms", "ok", "error")
    r = client.post("/api/settings/max-user-login/code",
                    json={"code": "1"}).json()
    assert r["ok"] is False
    r = client.post("/api/settings/max-user-login/start",
                    json={}).json()
    # без PyMax и без телефона — ошибка, но эндпоинт жив
    assert r["ok"] is False and r.get("error")
