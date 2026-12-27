"""Дивидендные отсечки для market-assistant.

Зачем: перед отсечкой реестра бумага часто падает примерно на размер
дивиденда («дивидендный гэп»), после — отыгрывает. Модель должна видеть
ближайшую отсечку, чтобы не покупать лонг накануне гэпа и помнить про
«модель опыта» (продать до гэпа ≠ получить дивиденд).

Двойной контур:
1. T-Invest InstrumentsService/GetDividends — точные данные брокера
   (нужен токен; при его отсутствии или ошибке — шаг 2).
2. MOEX ISS https://iss.moex.com/iss/securities/{TICKER}/dividends.json —
   открытый бесплатный эндпоинт, токен НЕ нужен (история + отсечки).
3. DEMO / нет сети → пустой список с source="none" (не ломаем анализ).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

log = logging.getLogger("market-assistant.dividends")

MOEX_DIVIDENDS_URL = (
    "https://iss.moex.com/iss/securities/{ticker}/dividends.json"
)

# Окно предупреждения: отсечки ближе N дней считаются «предстоящими»
DEFAULT_AHEAD_DAYS = 45


def _moex_parse(data: dict) -> list[dict]:
    """Разбор ответа MOEX ISS dividends.json → [{date, value, currency}].

    Колонки: secid, registryclosedate, declareddate, value, currencyid.
    Сортировка старые -> новые; записи без даты отсечки пропускаем.
    """
    div = data.get("dividends") or {}
    cols = div.get("columns") or []
    rows = div.get("data") or []
    try:
        i_date = cols.index("registryclosedate")
        i_value = cols.index("value")
        i_cur = cols.index("currencyid")
    except ValueError:
        return []
    out: list[dict] = []
    for r in rows:
        date, value, cur = r[i_date], r[i_value], r[i_cur]
        if not date:
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        # registryclosedate приходит 'YYYY-MM-DD' или 'YYYY-MM-DD HH:MM:SS'
        out.append({"date": str(date)[:10], "value": value,
                    "currency": str(cur or "RUB")})
    out.sort(key=lambda d: d["date"])
    return out


def fetch_dividends_moex(ticker: str, timeout: float = 10.0) -> list[dict]:
    """Дивиденды через MOEX ISS (открытый эндпоинт, без токена).

    Возвращает [] при любой ошибке — дивиденды не должны ломать анализ.
    """
    import requests
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    url = MOEX_DIVIDENDS_URL.format(ticker=ticker.upper().strip())
    try:
        resp = requests.get(url, verify=False, timeout=timeout)
        return _moex_parse(resp.json())
    except Exception as exc:  # noqa: BLE001 — справка, не критичный путь
        log.warning("moex dividends %s: %s", ticker, exc)
        return []


def get_dividends_tinkoff(client: Any, ticker: str) -> list[dict]:
    """Дивиденды через T-Invest InstrumentsService/GetDividends.

    Возвращает [{date, value, currency}] или [] (ошибки глушим — есть фолбэк).
    """
    try:
        ins = client.get_instrument_by_ticker(ticker)
        figi = ins.get("figi", "")
        if not figi or ins.get("demo"):
            return []
        data = client._request("InstrumentsService/GetDividends", {"figi": figi})
        out: list[dict] = []
        for d in data.get("dividends", []):
            date = str(d.get("recordDate") or "")[:10]
            if not date:
                continue
            net = d.get("dividendNet") or {}
            units = int(net.get("units", 0) or 0)
            nano = int(net.get("nano", 0) or 0)
            out.append({"date": date, "value": units + nano / 1e9,
                        "currency": str(d.get("currency") or "RUB")})
        out.sort(key=lambda x: x["date"])
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("tinkoff dividends %s: %s", ticker, exc)
        return []


def upcoming_cutoff(dividends: list[dict],
                    ahead_days: int = DEFAULT_AHEAD_DAYS,
                    now: datetime | None = None) -> dict | None:
    """Ближайшая предстоящая отсечка в окне ahead_days (или None).

    Дивиденды с датой отсечки в прошлом НЕ показываем (история лежит
    в списке dividends, но «предстоящей» она быть не может).
    """
    now = now or datetime.now()
    limit = (now + timedelta(days=ahead_days)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")
    for d in dividends:
        date = str(d.get("date", ""))[:10]
        if today <= date <= limit and d.get("value"):
            return dict(d, days_left=(datetime.strptime(date, "%Y-%m-%d")
                                      - now).days)
    return None


def dividends_info(ticker: str, client: Any = None,
                   ahead_days: int = DEFAULT_AHEAD_DAYS) -> dict:
    """Сводка по дивидендам: контур T-Invest → MOEX ISS → none.

    26.12.2026: MOEX ISS dividends.json стал отдавать пусто на ВСЕХ тикерах
    (эндпоинт фактически закрыт) — контур оставлен как фолбэк, но рабочие
    дивиденды в DEMO недоступны по объективной причине. После вставки токена
    T-Invest данные придут через GetDividends (первый контур).

    Возвращает {"ticker", "dividends" (история, старые->новые),
    "upcoming" (ближайшая отсечка или None), "source": "tinkoff|moex|none",
    "note": человекочитаемый статус}.
    """
    ticker = ticker.upper().strip()
    divs: list[dict] = []
    source = "none"
    if client is not None:
        divs = get_dividends_tinkoff(client, ticker)
        if divs:
            source = "tinkoff"
    if not divs:
        divs = fetch_dividends_moex(ticker)
        if divs:
            source = "moex"
    if source == "none":
        note = ("Дивиденды недоступны: MOEX ISS отдаёт пусто (эндпоинт закрыт), "
                "а токен T-Invest не задан — вставьте токен во вкладке «Настройки», "
                "и отсечки придут через GetDividends.")
    elif source == "moex":
        note = "Источник: открытые данные MOEX ISS (токен не требуется)."
    else:
        note = "Источник: T-Invest GetDividends."
    return {
        "ticker": ticker,
        "dividends": divs,
        "upcoming": upcoming_cutoff(divs, ahead_days=ahead_days),
        "source": source,
        "note": note,
    }


def gap_warning_text(upcoming: dict | None) -> str:
    """Человекочитаемое предупреждение для промпта/интерфейса (или '')."""
    if not upcoming:
        return ""
    return (f"До отсечки реестра {upcoming['date']} ({upcoming['days_left']} дн.) "
            f"— дивиденд {upcoming['value']:.2f} {upcoming['currency']}: "
            "возможен дивидендный гэп вниз.")
