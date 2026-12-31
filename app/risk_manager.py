"""Риск-менеджер для market-assistant — жёсткий код-фильтр.

Валидатор вызывается ПОСЛЕ ответа LLM и ДО отправки ордера.
LLM только советует: даже если она рекомендует BUY, ордер уйдёт только
при прохождении всех проверок ниже. Это защита от галлюцинаций модели.
"""
from dataclasses import dataclass, field


# Сектора эмитентов (Мосбиржа): для секторального лимита портфеля.
# Неизвестный тикер → "прочее" (лимит на прочее не применяется).
TICKER_SECTORS: dict[str, str] = {
    "SBER": "банки", "VTBR": "банки", "MOEX": "банки", "TCSG": "банки",
    "ROSB": "банки", "CBOM": "банки", "MTSS": "телеком",
    "LKOH": "нефтегаз", "ROSN": "нефтегаз", "TATN": "нефтегаз",
    "GAZP": "нефтегаз", "NVTK": "нефтегаз", "SNGS": "нефтегаз", "SNGSP": "нефтегаз",
    "GMKN": "металлургия", "PLZL": "золото", "POLY": "золото", "MAGN": "металлургия",
    "NLMK": "металлургия", "CHMF": "металлургия", "ALRS": "алмазы",
    "YDEX": "тех", "OZON": "тех", "VKCO": "тех", "RUAL": "тех", "HHRU": "тех",
    "MGNT": "ритейл", "X5": "ритейл", "FIVE": "ритейл", "OKEY": "ритейл",
    "RTKM": "телеком", "PHOR": "химия", "TATNP": "нефтегаз", "SBERP": "банки",
    "LSRG": "стройка", "PIKK": "стройка", "IRAO": "энергетика", "FEES": "энергетика",
    "HYDR": "энергетика", "AFLT": "транспорт", "TRNFP": "транспорт", "MTLR": "металлургия",
    "AFKS": "холдинги", "SMLT": "холдинги", "LQDT": "фонд ликвидности",
}


@dataclass
class RiskLimits:
    """Лимиты риска (дефолты из .env, переопределяются настройками в БД)."""
    min_confidence: int = 75
    min_risk_reward: float = 1.5
    max_risk_per_trade_rub: float = 15000.0
    max_issuer_percent: float = 20.0
    daily_max_loss_percent: float = 3.0
    max_sector_percent: float = 35.0


@dataclass
class TradingPhase:
    """Фаза торгов по инструменту."""
    is_trading: bool = True
    name: str = "TRADING"


@dataclass
class PortfolioState:
    """Минимальный срез состояния портфеля для проверок."""
    total_rub: float = 0.0
    available_cash_rub: float = 0.0
    daily_pnl_rub: float = 0.0
    # позиции: [{ticker, value_rub, ...}]
    positions: list = field(default_factory=list)


def _position_value(portfolio: PortfolioState, ticker: str) -> float:
    for p in portfolio.positions:
        if p.get("ticker") == ticker:
            return float(p.get("value_rub", 0) or 0)
    return 0.0


def validate(decision: dict, portfolio: PortfolioState,
             trading_phase: TradingPhase, limits: RiskLimits) -> tuple[bool, list[str]]:
    """Проверяет решение LLM по всем жёстким правилам.

    Возвращает (ok, reasons) — ok=False означает запрет ордера,
    reasons — человекочитаемый список причин запрета.
    """
    reasons: list[str] = []
    action = str(decision.get("action", "HOLD")).upper()

    # HOLD / отказ от сделки — проверять нечего, разрешаем (ордер не отправляется)
    if action in ("HOLD", "NONE", ""):
        return True, []

    # 1. Порог уверенности
    confidence = decision.get("confidence_score")
    try:
        confidence = int(confidence)
    except (TypeError, ValueError):
        reasons.append("confidence_score отсутствует или не число")
        confidence = -1
    if confidence < limits.min_confidence:
        reasons.append(
            f"Уверенность {confidence} ниже порога {limits.min_confidence}")

    # 2. Фаза торгов
    if not trading_phase.is_trading:
        reasons.append(f"Торги закрыты (фаза: {trading_phase.name}), ордера не отправляются")

    # 3. Риск/доходность (для покупок и продаж с расчётным стопом)
    price = decision.get("limit_price") or decision.get("_current_price")
    stop = decision.get("stop_loss_price")
    target = decision.get("take_profit_price")
    rr = decision.get("risk_reward_ratio")
    if action in ("BUY", "SELL"):
        if rr is None:
            reasons.append("risk_reward_ratio не рассчитан")
        else:
            try:
                if float(rr) < limits.min_risk_reward:
                    reasons.append(
                        f"Risk/Reward {rr} меньше минимального {limits.min_risk_reward}")
            except (TypeError, ValueError):
                reasons.append("risk_reward_ratio не число")
        # остановка обязательна
        if stop is None and action in ("BUY", "SELL"):
            reasons.append("stop_loss_price не задан — сделка без стоп-лосса запрещена")
        if target is None:
            reasons.append("take_profit_price не задан")
        # стоп и цель должны быть на «правильной» стороне цены
        if stop is not None and price is not None:
            try:
                stop_f, price_f = float(stop), float(price)
                if action == "BUY" and stop_f >= price_f:
                    reasons.append("Стоп-лосс выше текущей цены для BUY")
                if action == "SELL" and stop_f <= price_f:
                    reasons.append("Стоп-лосс ниже текущей цены для SELL")
            except (TypeError, ValueError):
                reasons.append("stop_loss_price / limit_price не числа")
        if target is not None and price is not None:
            try:
                target_f, price_f = float(target), float(price)
                if action == "BUY" and target_f <= price_f:
                    reasons.append("Тейк-профит не выше текущей цены для BUY — цели нет")
                if action == "SELL" and target_f >= price_f:
                    reasons.append("Тейк-профит не ниже текущей цены для SELL — цели нет")
            except (TypeError, ValueError):
                reasons.append("take_profit_price / limit_price не числа")

    # 4. Риск на сделку в рублях (убыток при стопе)
    lots = decision.get("quantity_lots")
    try:
        lots = int(lots or 0)
    except (TypeError, ValueError):
        reasons.append("quantity_lots не число")
        lots = 0
    if action in ("BUY", "SELL") and lots <= 0:
        reasons.append("quantity_lots не задан или 0 — размер сделки обязателен")
    if action in ("BUY", "SELL") and lots > 0:
        # 31.12: цена — ЗА ШТУКУ, quantity_lots — в ЛОТАХ. Без множителя
        # размера лота (SBER = 10 шт./лот) риск и стоимость занижались в
        # lot_size раз — лимиты пропускали сделки в 10 раз жирнее дозволенного.
        try:
            lot_size = int(decision.get("lot_size") or 1)
        except (TypeError, ValueError):
            lot_size = 1
        lot_size = max(1, lot_size)
        if price is None:
            reasons.append("Не удалось определить цену сделки — риск на сделку не проверить")
        elif stop is not None:
            try:
                risk_rub = abs(float(price) - float(stop)) * lots * lot_size
                if risk_rub > limits.max_risk_per_trade_rub:
                    reasons.append(
                        f"Риск на сделку {risk_rub:.0f} руб превышает лимит "
                        f"{limits.max_risk_per_trade_rub:.0f} руб")
            except (TypeError, ValueError):
                reasons.append("Ошибка расчёта риска на сделку")
        # денег должно хватать
        if action == "BUY" and price is not None:
            try:
                cost = float(price) * lots * lot_size
                if cost > portfolio.available_cash_rub:
                    reasons.append(
                        f"Стоимость сделки {cost:.0f} руб превышает свободные средства "
                        f"{portfolio.available_cash_rub:.0f} руб")
            except (TypeError, ValueError):
                pass

    # 5. Дневная просадка — блокируем новые ПОКУПКИ
    if action == "BUY" and portfolio.total_rub > 0:
        loss_pct = -portfolio.daily_pnl_rub / portfolio.total_rub * 100.0
        if loss_pct >= limits.daily_max_loss_percent:
            reasons.append(
                f"Дневная просадка {loss_pct:.1f}% достигла лимита "
                f"{limits.daily_max_loss_percent}% — новые покупки заблокированы")

    # 6. Лимит на одного эмитента
    if action == "BUY" and portfolio.total_rub > 0:
        ticker = str(decision.get("ticker", "")).upper()
        position_value = _position_value(portfolio, ticker)
        order_value = 0.0
        if price is not None and lots > 0:
            try:
                order_value = float(price) * lots * lot_size
            except (TypeError, ValueError):
                pass
        current_pct = position_value / portfolio.total_rub * 100.0
        new_pct = (position_value + order_value) / portfolio.total_rub * 100.0
        if new_pct > limits.max_issuer_percent:
            reasons.append(
                f"Доля эмитента {ticker} после сделки {new_pct:.1f}% превысит лимит "
                f"{limits.max_issuer_percent}% (сейчас {current_pct:.1f}%)")

    # 7. SELL только при наличии позиции (шорт без маржи запрещён)
    if action == "SELL":
        ticker = str(decision.get("ticker", "")).upper()
        if _position_value(portfolio, ticker) <= 0:
            reasons.append(
                f"SELL по {ticker}: позиции нет в портфеле — "
                f"шорт без маржи запрещён (закрывайте только свои позиции)")

    # 8. Секторальный лимит: LKOH+ROSN+TATN по 18% каждый формально проходят
    #    лимит эмитента, но 54% в одном секторе — недиверсифицированный портфель
    if action == "BUY" and portfolio.total_rub > 0:
        ticker = str(decision.get("ticker", "")).upper()
        sector = TICKER_SECTORS.get(ticker)
        if sector:
            order_value = 0.0
            if price is not None and lots > 0:
                try:
                    order_value = float(price) * lots * lot_size
                except (TypeError, ValueError):
                    pass
            sector_value = order_value
            for p in portfolio.positions:
                p_ticker = str(p.get("ticker", "")).upper()
                if TICKER_SECTORS.get(p_ticker) == sector:
                    sector_value += float(p.get("value_rub", 0) or 0)
            sector_pct = sector_value / portfolio.total_rub * 100.0
            if sector_pct > limits.max_sector_percent:
                reasons.append(
                    f"Доля сектора «{sector}» после сделки {sector_pct:.1f}% превысит "
                    f"лимит {limits.max_sector_percent}% — нужна диверсификация")

    return (len(reasons) == 0), reasons
