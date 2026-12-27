"""Тесты риск-менеджера: жёсткий фильтр между LLM и ордером."""
from app.risk_manager import PortfolioState, RiskLimits, TradingPhase, validate

LIMITS = RiskLimits(min_confidence=75, min_risk_reward=1.5,
                    max_risk_per_trade_rub=15000, max_issuer_percent=20,
                    daily_max_loss_percent=3)

PHASE_OK = TradingPhase(is_trading=True, name="TRADING")
PHASE_CLOSED = TradingPhase(is_trading=False, name="CLOSED")

PORTFOLIO = PortfolioState(
    total_rub=200000, available_cash_rub=50000, daily_pnl_rub=-2000,
    positions=[{"ticker": "SBER", "value_rub": 20000}],
)


def _decision(**overrides):
    """Базовый корректный BUY-решение с возможными переопределениями."""
    base = {
        "action": "BUY", "ticker": "GAZP", "_current_price": 130.0,
        "quantity_lots": 10, "stop_loss_price": 120.0, "take_profit_price": 155.0,
        "risk_reward_ratio": 2.5, "confidence_score": 85,
    }
    base.update(overrides)
    return base


def test_ok_case():
    ok, reasons = validate(_decision(), PORTFOLIO, PHASE_OK, LIMITS)
    assert ok, reasons


def test_hold_always_ok():
    ok, reasons = validate({"action": "HOLD"}, PORTFOLIO, PHASE_OK, LIMITS)
    assert ok


def test_low_confidence():
    ok, reasons = validate(_decision(confidence_score=60), PORTFOLIO, PHASE_OK, LIMITS)
    assert not ok
    assert any("уверенность" in r.lower() for r in reasons)


def test_low_risk_reward():
    ok, reasons = validate(_decision(risk_reward_ratio=1.2), PORTFOLIO, PHASE_OK, LIMITS)
    assert not ok
    assert any("risk/reward" in r.lower() for r in reasons)


def test_risk_per_trade_exceeded():
    # риск = (130-120)*100 = 1000... берём много лотов: (130-120)*2000 = 20000 > 15000
    ok, reasons = validate(_decision(quantity_lots=2000), PORTFOLIO, PHASE_OK, LIMITS)
    assert not ok
    assert any("риск на сделку" in r.lower() for r in reasons)


def test_daily_loss_blocks_buy():
    # просадка 5% > лимита 3% (-10000 от 200000)
    portfolio = PortfolioState(total_rub=200000, available_cash_rub=50000,
                               daily_pnl_rub=-10000, positions=[])
    ok, reasons = validate(_decision(), portfolio, PHASE_OK, LIMITS)
    assert not ok
    assert any("просадка" in r.lower() for r in reasons)


def test_daily_loss_does_not_block_sell():
    # просадка 5% блокирует только ПОКУПКИ; продажа (стоп выше цены) разрешена
    portfolio = PortfolioState(total_rub=200000, available_cash_rub=50000,
                               daily_pnl_rub=-10000,
                               positions=[{"ticker": "GAZP", "value_rub": 10000}])
    ok, reasons = validate(
        _decision(action="SELL", stop_loss_price=140.0, take_profit_price=110.0),
        portfolio, PHASE_OK, LIMITS)
    assert ok, reasons
    # ...а покупка на том же портфеле — заблокирована
    ok_buy, _ = validate(_decision(), portfolio, PHASE_OK, LIMITS)
    assert not ok_buy


def test_issuer_limit():
    # покупка GAZP на 130*10=1300 руб при доле SBER 20000 (10%) — ок;
    # а вот 130 * 100 лотов = 13000 + существующая позиция... проверим на крупной доле:
    portfolio = PortfolioState(
        total_rub=100000, available_cash_rub=90000, daily_pnl_rub=0,
        positions=[{"ticker": "GAZP", "value_rub": 15000}])  # уже 15%
    # после покупки 130*50=6500 -> 21.5% > 20%
    ok, reasons = validate(_decision(quantity_lots=50), portfolio, PHASE_OK, LIMITS)
    assert not ok
    assert any("доля эмитента" in r.lower() for r in reasons)


def test_market_closed():
    ok, reasons = validate(_decision(), PORTFOLIO, PHASE_CLOSED, LIMITS)
    assert not ok
    assert any("торги закрыты" in r.lower() for r in reasons)


def test_missing_stop_loss():
    ok, reasons = validate(_decision(stop_loss_price=None), PORTFOLIO, PHASE_OK, LIMITS)
    assert not ok
    assert any("стоп-лосс" in r.lower() for r in reasons)


def test_wrong_stop_side():
    # для BUY стоп не может быть выше цены
    ok, reasons = validate(_decision(stop_loss_price=140.0), PORTFOLIO, PHASE_OK, LIMITS)
    assert not ok
    assert any("стоп" in r.lower() for r in reasons)


def test_not_enough_cash():
    portfolio = PortfolioState(total_rub=200000, available_cash_rub=500, daily_pnl_rub=0, positions=[])
    ok, reasons = validate(_decision(quantity_lots=10), portfolio, PHASE_OK, LIMITS)
    assert not ok
    assert any("свободные средства" in r.lower() for r in reasons)
