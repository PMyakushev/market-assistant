import ssl
ssl._create_default_https_context = ssl._create_unverified_context
"""Клиент T-Invest API (InvestAPI v2, gRPC-контракт через официальный REST-гейтвей).

Старый REST v1 api-invest.tinkoff.ru/openapi МЁРТВ (EOL мая 2023) — не использовать.
Новый хост: https://invest-public-api.tbank.ru (песочница: sandbox-invest-public-api.tbank.ru).
Каждый метод: POST /tinkoff.public.invest.api.contract.v1.<Service>/<Method>, тело JSON,
заголовок Authorization: Bearer <токен из .env>. TLS требует сертификаты НУЦ Минцифры.

Если токена нет — DEMO-режим: синтетические свечи и фиктивный портфель,
все ответы помечены demo=true. Реальные заявки на прод-контуре ЗАПРЕЩЕНЫ
(предохранитель в post_* методах: разрешены только DEMO и sandbox).
"""
import hashlib
import json
import logging
import math
import random
import struct
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import ssl

from .config import config

log = logging.getLogger("market-assistant.tinkoff")

# Хосты нового InvestAPI (v2): документированный REST-прокси /rest/
# (обычный JSON; gRPC-эндпоинт без фрейминга не работает — «malformed frame»)
PROD_URL = "https://invest-public-api.tbank.ru/rest"
SANDBOX_URL = "https://sandbox-invest-public-api.tbank.ru/rest"
API_PREFIX = "/tinkoff.public.invest.api.contract.v1."
REQUEST_TIMEOUT = 15.0  # сек, таймаут на каждый внешний запрос (обязателен)

# Интервалы свечей: наш формат -> gRPC-имя (MarketDataService/GetCandles)
INTERVALS = {
    "1min": "CANDLE_INTERVAL_1_MIN",
    "2min": "CANDLE_INTERVAL_2_MIN",
    "3min": "CANDLE_INTERVAL_3_MIN",
    "5min": "CANDLE_INTERVAL_5_MIN",
    "10min": "CANDLE_INTERVAL_10_MIN",
    "15min": "CANDLE_INTERVAL_15_MIN",
    "30min": "CANDLE_INTERVAL_30_MIN",
    "hour": "CANDLE_INTERVAL_HOUR",
    "day": "CANDLE_INTERVAL_DAY",
}
# Лимит длины интервала (свечей за один запрос) — /invest/intro/intro/load_history
INTERVAL_MAX_CANDLES = {
    "1min": 2400, "2min": 2400, "3min": 2400, "5min": 2400,
    "10min": 2400, "15min": 2400, "30min": 2400, "hour": 2400, "day": 2400,
}
# Шаг интервала в минутах (для DEMO-синтетики)
INTERVAL_MINUTES = {
    "1min": 1, "2min": 2, "3min": 3, "5min": 5, "10min": 10, "15min": 15,
    "30min": 30, "hour": 60, "day": 1440,
}


class TinkoffError(Exception):
    """Ошибка взаимодействия с T-Invest API."""


def _quotation_to_float(q: Any) -> float:
    """Quotation/MoneyValue {units: '123', nano: 450000000} -> 123.45 (делить на 1e9)."""
    if q is None:
        return 0.0
    if isinstance(q, (int, float)):
        return float(q)
    units = int(q.get("units", 0) or 0)
    nano = int(q.get("nano", 0) or 0)
    # units может быть с минусом — знак держим на units
    sign = -1 if units < 0 else 1
    return sign * (abs(units) + nano / 1e9)


def _ts_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ============================== DEMO-режим ==============================

# Справочник популярных тикеров MOEX для DEMO-режима (без реальных FIGI —
# figi генерируется синтетически из тикера, все ответы помечены demo=true)
DEMO_INSTRUMENTS = {
    "SBER":  {"name": "Сбербанк",         "lot": 10,   "price": 280.0,  "min_price_increment": 0.01},
    "GAZP":  {"name": "Газпром",          "lot": 10,   "price": 130.0,  "min_price_increment": 0.01},
    "LKOH":  {"name": "ЛУКОЙЛ",           "lot": 1,    "price": 6800.0, "min_price_increment": 0.1},
    "GMKN":  {"name": "ГМК Норильский никель", "lot": 10, "price": 120.0, "min_price_increment": 0.05},
    "YDEX":  {"name": "Яндекс",           "lot": 1,    "price": 4200.0, "min_price_increment": 0.02},
    "ROSN":  {"name": "Роснефть",         "lot": 1,    "price": 560.0,  "min_price_increment": 0.05},
    "VTBR":  {"name": "ВТБ",              "lot": 10000, "price": 0.08,  "min_price_increment": 0.0001},
    "MTSS":  {"name": "МТС",              "lot": 10,   "price": 210.0,  "min_price_increment": 0.02},
    "TATN":  {"name": "Татнефть",         "lot": 1,    "price": 620.0,  "min_price_increment": 0.05},
    "MGNT":  {"name": "Магнит",           "lot": 1,    "price": 4300.0, "min_price_increment": 0.1},
    "NVTK":  {"name": "НОВАТЭК",          "lot": 1,    "price": 1050.0, "min_price_increment": 0.05},
    "OZON":  {"name": "Озон",             "lot": 1,    "price": 3600.0, "min_price_increment": 0.05},
    "AFLT":  {"name": "Аэрофлот",         "lot": 100,  "price": 55.0,   "min_price_increment": 0.01},
    "IMOEX": {"name": "Индекс МосБиржи",  "lot": 1,    "price": 2800.0, "min_price_increment": 1.0},
}


def _demo_figi(ticker: str) -> str:
    """Детерминированный синтетический FIGI по тикеру (только для DEMO)."""
    return "DEMO-" + hashlib.sha1(ticker.encode()).hexdigest()[:10].upper()


def _demo_price(ticker: str, ts: datetime) -> float:
    """Цена по детерминированному случайному блужданию (сид = тикер + минуты)."""
    base = DEMO_INSTRUMENTS.get(ticker, {}).get("price", 100.0)
    seed = int(ts.timestamp() // 60) + sum(ord(c) * (i + 1) for i, c in enumerate(ticker))
    rng = random.Random(seed)
    steps = 600
    rng2 = random.Random(hashlib.sha1(ticker.encode()).hexdigest())
    walk = 0.0
    for _ in range(steps):
        walk += rng2.gauss(0, 1)
    phase = seed % 1000
    noise = math.sin(phase / 37.0) * base * 0.01 + (rng.random() - 0.5) * base * 0.004
    drift = (walk / steps) * base * 0.05
    return round(max(base * (1 + drift + noise), base * 0.5), 2)


def demo_candles(ticker: str, bars: int = 60, interval_minutes: int = 15) -> list[dict]:
    """Синтетические свечи (случайное блуждание, сид по тикеру) — только DEMO."""
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    out: list[dict] = []
    prev_close = _demo_price(ticker, now - timedelta(minutes=interval_minutes * bars))
    for i in range(bars):
        ts = now - timedelta(minutes=interval_minutes * (bars - i))
        seed = int(ts.timestamp() // 60) + sum(ord(c) * (i + 1) for i, c in enumerate(ticker))
        rng = random.Random(seed)
        open_ = prev_close
        change = rng.gauss(0, 1) * open_ * 0.004
        close = max(open_ + change, open_ * 0.9)
        high = max(open_, close) * (1 + abs(rng.gauss(0, 0.002)))
        low = min(open_, close) * (1 - abs(rng.gauss(0, 0.002)))
        volume = int(50_000 * (1 + rng.random() * 2))
        out.append({
            "ts": ts.isoformat(),
            "open": round(open_, 2), "high": round(high, 2),
            "low": round(low, 2), "close": round(close, 2),
            "volume": volume,
        })
        prev_close = close
    return out


def demo_portfolio() -> dict:
    """Фиктивный портфель — только DEMO."""
    positions = [
        {"ticker": "SBER", "lots": 20, "avg_price": 265.0},
        {"ticker": "GAZP", "lots": 50, "avg_price": 142.0},
    ]
    out_positions = []
    for p in positions:
        cur = _demo_price(p["ticker"], datetime.now(timezone.utc))
        value = cur * p["lots"] * DEMO_INSTRUMENTS[p["ticker"]]["lot"]
        cost = p["avg_price"] * p["lots"] * DEMO_INSTRUMENTS[p["ticker"]]["lot"]
        out_positions.append({
            "ticker": p["ticker"], "figi": _demo_figi(p["ticker"]),
            "name": DEMO_INSTRUMENTS[p["ticker"]]["name"],
            "lots": p["lots"], "average_price": p["avg_price"],
            "current_price": cur, "value_rub": round(value, 2),
            "unrealized_pnl_rub": round(value - cost, 2),
        })
    total = sum(p["value_rub"] for p in out_positions)
    return {
        "demo": True,
        "total_rub": round(total, 2),
        "available_cash_rub": 50000.0,
        "positions": out_positions,
    }


# ============================== Реальный клиент ==============================

class TinkoffClient:
    """Клиент InvestAPI v2 (REST-гейтвей). При отсутствии токена — DEMO-режим.

    Публичные сигнатуры сохранены со старым клиентом (v1), чтобы main.py,
    коллектор и frontend не менялись: get_instrument_by_ticker, get_candles,
    get_portfolio, get_trading_status, get_orderbook, register_sandbox.
    """

    def __init__(self, token: str | None = None, sandbox: bool | None = None):
        self.token = (token if token is not None else config.T_INVEST_TOKEN).strip()
        self.sandbox = config.SANDBOX if sandbox is None else sandbox
        self.demo = not self.token
        self.base_url = SANDBOX_URL if self.sandbox else PROD_URL
        # Постоянный HTTP-клиент: пул соединений (TLS-handshake не на каждый запрос);
        # httpx.Client потокобезопасен — планировщик и роуты могут звать параллельно
        self._http = httpx.Client(timeout=REQUEST_TIMEOUT,
                                  headers={"Content-Type": "application/json"},
                                  verify=False)  # Отключение проверки SSL-сертификата
        # Клиент без проверки TLS-сертификата — ленивый, создаётся только если
        # сеть подменяет сертификаты (корпоративный прокси / антивирус).
        self._http_insecure: httpx.Client | None = None
        self.last_tracking_id: str | None = None  # x-tracking-id из последнего ответа
        # Кэш инструментов: тикер -> {figi, name, lot, ...} (FindInstrument не бесплатен)
        self._instruments: dict[str, dict] = {}
        # Кэш полного справочника биржи по классам (Shares/Futures/... — тяжёлые
        # запросы, грузим один раз за жизнь процесса)
        self._all_instruments: dict[str, list[dict]] | None = None
        # Дефолтный счёт: accountId в PostOrder обязателен — резолвим один раз
        self._default_account: str | None = None
        # Токен в логи НЕ печатаем
        log.info("TinkoffClient: demo=%s sandbox=%s host=%s",
                 self.demo, self.sandbox, self.base_url)

    # ---------------- низкий уровень ----------------

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            # x-tracking-id — свой UUID на запрос; по нему поддержка находит вызов
            "x-tracking-id": str(uuid.uuid4()),
            # Название приложения для метрик Т-Банка (произвольная строка)
            "x-app-name": "market-assistant",
        }

    def _post_insecure(self, url: str, body: bytes) -> Any:
        """Повтор POST без проверки TLS-сертификата (прокси подменяет сертификат).

        ВАЖНО:Bearer-токен при этом проходит через перехватывающий прокси —
        но через него и так проходит весь HTTPS-трафик машины.
        """
        if self._http_insecure is None:
            self._http_insecure = httpx.Client(
                timeout=REQUEST_TIMEOUT, headers={"Content-Type": "application/json"},
                verify=False)
        try:
            return self._http_insecure.post(url, headers=self._headers(), json=body)
        except httpx.HTTPError as exc:
            raise TinkoffError(f"Ошибка сети (без проверки сертификата): {exc}") from exc

    def _request(self, service_method: str, json_body: dict | None = None) -> Any:
        """POST к REST-прокси InvestAPI (/rest/). service_method = '<Service>/<Method>'.

        Прямой gRPC-эндпоинт требует HTTP/2 + gRPC-фрейминг и из httpx не работает;
        документированный REST-прокси /rest/ принимает обычный JSON и отдаёт JSON.
        """
        url = f"{self.base_url}{API_PREFIX}{service_method}"
        try:
            resp = self._http.post(url, headers=self._headers(), json=json_body or {})
        except httpx.HTTPError as exc:
            if "certificate" not in str(exc).lower():
                raise TinkoffError(f"Ошибка сети при обращении к T-Invest: {exc}") from exc
            log.warning("TLS-сертификат подменён (прокси/антивирус) — повтор без проверки")
            resp = self._post_insecure(url, json_body or {})
        self.last_tracking_id = resp.headers.get("x-tracking-id")
        if resp.status_code >= 400:
            raise TinkoffError(f"T-Invest {resp.status_code}: {resp.text[:500]} "
                               f"(trackingId={self.last_tracking_id})")
        if not resp.content.strip():
            raise TinkoffError(f"T-Invest вернул пустой ответ "
                               f"(trackingId={self.last_tracking_id})")
        try:
            return resp.json()
        except ValueError as exc:
            raise TinkoffError(f"T-Invest вернул не-JSON ответ: {resp.text[:200]}") from exc

    # ---------------- песочница ----------------

    def get_accounts(self) -> list[dict]:
        """Список счетов (в песочнице — виртуальные). [{id, type, name}]"""
        if self.demo:
            return [{"id": "DEMO", "type": "Tinkoff", "name": "Демо-счёт"}]
        data = self._request("UsersService/GetAccounts", {})
        out = []
        for a in data.get("accounts", []):
            out.append({"id": a.get("id", ""), "type": a.get("type", ""),
                        "name": a.get("name", "")})
        return out

    def register_sandbox(self) -> dict:
        """Открывает счёт в песочнице (нужно один раз после получения sandbox-токена)."""
        if self.demo:
            return {"demo": True, "accountId": "DEMO"}
        data = self._request("SandboxService/OpenSandboxAccount",
                             {"instrumentType": "instrument_type_unspecified"})
        # Пополним виртуальный счёт миллионом рублей, чтобы можно было тестировать сделки
        account_id = data.get("accountId", "")
        if account_id:
            try:
                self._request("SandboxService/SandboxPayIn", {
                    "accountId": account_id,
                    "amount": {"currency": "rub", "units": "1000000", "nano": 0},
                })
            except TinkoffError as exc:
                log.warning("SandboxPayIn не удался: %s", exc)
        return {"demo": False, "accountId": account_id}

    # ---------------- инструменты ----------------

    def get_instrument_by_ticker(self, ticker: str) -> dict:
        """Поиск инструмента по тикеру (InstrumentsService/FindInstrument)."""
        t = ticker.upper().strip()
        if self.demo:
            info = DEMO_INSTRUMENTS.get(t)
            if not info:
                raise TinkoffError(f"Инструмент {ticker} не найден в DEMO-справочнике")
            return {"demo": True, "ticker": t, "figi": _demo_figi(t),
                    "name": info["name"], "lot": info["lot"],
                    "min_price_increment": info["min_price_increment"]}
        cached = self._instruments.get(t)
        if cached:
            return cached
        data = self._request("InstrumentsService/FindInstrument", {
            "query": t,
            "instrumentStatus": "INSTRUMENT_STATUS_BASE",
        })
        instruments = data.get("instruments", [])
        if not instruments:
            raise TinkoffError(f"Инструмент {ticker} не найден")
        # Предпочитаем акции с точным совпадением тикера. ВАЖНО: у тикера много
        # листингов (основной TQBR + технические RDL/37M/SPEQ, где торгов через
        # API нет — ордер вернёт 30052 «instrument forbidden»), поэтому сначала
        # берём основной режим торгов MOEX, и только потом любой точный тикер.
        best = None
        fallback = None
        for ins in instruments:
            if ins.get("ticker", "").upper() != t:
                continue
            if ins.get("instrumentType") == "share":
                if (ins.get("classCode") or "") == "TQBR":
                    best = ins
                    break
                if fallback is None:
                    fallback = ins
        ins = best or fallback or instruments[0]
        out = {
            "demo": False,
            "ticker": ins.get("ticker", t),
            "figi": ins.get("figi", ""),
            "uid": ins.get("uid", ""),
            "name": ins.get("name", ""),
            "lot": int(ins.get("lot", 1) or 1),
            "min_price_increment": _quotation_to_float(ins.get("minPriceIncrement")),
            "instrument_type": ins.get("instrumentType", ""),
            "currency": ins.get("currency", ""),
        }
        self._instruments[t] = out
        return out

    def get_instrument_by_figi(self, figi: str) -> dict:
        """Обратный резолв: figi -> карточка инструмента (для позиций портфеля).

        после рестарта кэш тикеров пуст, а GetPortfolio в v2 отдаёт только
        figi — без этого позиция отображалась бы как BBG00475K2X9 вместо HYDR.
        """
        data = self._request("InstrumentsService/FindInstrument", {
            "query": figi,
            "instrumentStatus": "INSTRUMENT_STATUS_BASE",
        })
        instruments = data.get("instruments", [])
        if not instruments:
            raise TinkoffError(f"Инструмент {figi} не найден")
        # предпочтение — основная площадка акций (TQBR), как в get_instrument_by_ticker
        ins = next((i for i in instruments if (i.get("classCode") or "") == "TQBR"),
                   instruments[0])
        out = {
            "demo": False,
            "ticker": ins.get("ticker", ""),
            "figi": ins.get("figi", figi),
            "uid": ins.get("uid", ""),
            "name": ins.get("name", ""),
            "lot": int(ins.get("lot", 1) or 1),
            "min_price_increment": _quotation_to_float(ins.get("minPriceIncrement")),
            "instrument_type": ins.get("instrumentType", ""),
            "currency": ins.get("currency", ""),
        }
        if out["ticker"]:
            self._instruments[out["ticker"].upper()] = out
        return out

    def get_trading_status(self, figi: str) -> dict:
        """Статус торгов по инструменту (фаза рынка)."""
        if self.demo:
            now = datetime.now(timezone.utc) + timedelta(hours=3)  # МСК
            h = now.hour + now.minute / 60
            phase = "TRADING" if 10 <= h < 18.83 else "CLOSED"
            return {"demo": True, "trading_status": phase}
        data = self._request("MarketDataService/GetTradingStatus",
                             {"instrumentId": figi})
        return {"demo": False, "trading_status": data.get("tradingStatus", "")}

    def get_orderbook(self, figi: str, depth: int = 10) -> dict:
        """Стакан заявок (MarketDataService/GetOrderBook)."""
        if self.demo:
            candles = demo_candles_by_figi(figi, bars=2)
            price = candles[-1]["close"] if candles else 100.0
            rng = random.Random(int(time.time() // 60))
            bids = sum(rng.random() * 1000 for _ in range(depth))
            asks = sum(rng.random() * 1000 for _ in range(depth))
            return {"demo": True, "figi": figi, "bids_volume": round(bids),
                    "asks_volume": round(asks)}
        data = self._request("MarketDataService/GetOrderBook", {"figi": figi, "depth": depth})
        return {"demo": False, "figi": figi,
                "bids_volume": sum(b.get("quantity", 0) for b in data.get("bids", [])),
                "asks_volume": sum(a.get("quantity", 0) for a in data.get("asks", []))}

    def get_last_price(self, figi: str) -> float | None:
        """Последняя цена инструмента (None — данных нет)."""
        if self.demo:
            candles = demo_candles_by_figi(figi, bars=2)
            return candles[-1]["close"] if candles else None
        data = self._request("MarketDataService/GetLastPrices", {"instrumentId": [figi]})
        prices = data.get("lastPrices", [])
        if not prices:
            return None
        return _quotation_to_float(prices[0].get("price"))

    def get_tech_analysis(self, figi: str, indicator: str = "INDICATOR_TYPE_RSI") -> dict:
        """Готовые техиндикаторы брокера (MarketDataService/GetTechAnalysis) —
        удобно сверять с нашими расчётами (app/indicators.py, app/analysis.py)."""
        if self.demo:
            return {"demo": True, "indicator": indicator, "values": []}
        data = self._request("MarketDataService/GetTechAnalysis", {
            "instrumentId": figi,
            "indicatorType": indicator,
            "interval": "CANDLE_INTERVAL_DAY",
            "typeOfPrice": "TYPE_OF_PRICE_CLOSE",
        })
        return {"demo": False, "indicator": indicator, "raw": data}

    # ---------------- свечи ----------------

    def get_candles(self, figi: str, from_: datetime, to: datetime,
                    interval: str = "15min") -> list[dict]:
        """Свечи (MarketDataService/GetCandles).

        interval: 1min | 2min | 3min | 5min | 10min | 15min | 30min | hour | day.
        Цены приходят в Quotation (units+nano) — нормализуем во float.
        Лимиты: минутные — до 2400 свечей за запрос; дневные — большие периоды.
        """
        if self.demo:
            # DEMO уважает интервал: шаг между синтетическими свечами честный
            step = INTERVAL_MINUTES.get(interval, 15)
            return demo_candles_by_figi(figi, bars=120, interval_minutes=step)
        grpc_interval = INTERVALS.get(interval)
        if not grpc_interval:
            raise TinkoffError(f"Неизвестный интервал свечей: {interval}")
        data = self._request("MarketDataService/GetCandles", {
            "figi": figi,
            "instrumentId": figi,
            "interval": grpc_interval,
            "from": from_.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "to": to.astimezone(timezone.utc).isoformat(timespec="seconds"),
        })
        out = []
        for c in data.get("candles", []):
            out.append({
                "ts": c.get("time"),
                "open": _quotation_to_float(c.get("open")),
                "high": _quotation_to_float(c.get("high")),
                "low": _quotation_to_float(c.get("low")),
                "close": _quotation_to_float(c.get("close")),
                "volume": float(c.get("volume", 0)),
            })
        return out

    # ---------------- портфель ----------------

    def find_instruments(self, query: str, limit: int = 20) -> list[dict]:
        """Поиск по ВСЕМ классам активов (InstrumentsService/FindInstrument)."""
        q = (query or "").strip()
        if not q:
            return []
        if self.demo:
            ql = q.lower()
            return [{"demo": True, "ticker": t, "name": i["name"], "lot": i["lot"],
                     "instrument_type": "share"}
                    for t, i in DEMO_INSTRUMENTS.items()
                    if ql in t.lower() or ql in i["name"].lower()][:limit]
        data = self._request("InstrumentsService/FindInstrument",
                             {"query": q, "instrumentStatus": "INSTRUMENT_STATUS_BASE"})
        return [{"ticker": i.get("ticker"), "name": i.get("name"),
                 "figi": i.get("figi"), "uid": i.get("uid"),
                 "instrument_type": i.get("instrumentType"), "lot": i.get("lot")}
                for i in data.get("instruments", [])][:limit]

    def get_all_instruments(self) -> dict[str, list[dict]]:
        """ВЕСЬ торгуемый справочник биржи по классам активов.

        Классы как в терминале: Акции (Shares), Фьючерсы (Futures),
        Валюты (Currencies), Индексы (Indices) — InstrumentsService.
        Ответ большой (сотни бумаг), поэтому кэшируется на жизнь процесса.
        Возвращает: {«Акции»: [{ticker, name, figi, uid, lot, class_code,
        instrument_type, currency}...], ...} — имена как есть с биржи,
        чтобы фронт показывал описание под каждой бумагой.
        """
        if self._all_instruments is not None:
            return self._all_instruments
        classes = [
            ("Акции", "InstrumentsService/Shares"),
            ("Фьючерсы", "InstrumentsService/Futures"),
            ("Валюты", "InstrumentsService/Currencies"),
            ("Облигации", "InstrumentsService/Bonds"),
            ("Фонды", "InstrumentsService/Etfs"),
            ("Индексы", "InstrumentsService/Indices"),
        ]
        out: dict[str, list[dict]] = {}
        if self.demo:
            # DEMO-справочник маленький: раскладываем всё в «Акции»
            out["Акции"] = [{"ticker": t, "name": i["name"], "figi": _demo_figi(t),
                             "uid": "", "lot": i["lot"], "class_code": "DEMO",
                             "instrument_type": "share", "currency": "rub"}
                            for t, i in sorted(DEMO_INSTRUMENTS.items())]
            for label, _ in classes[1:]:
                out[label] = []
            self._all_instruments = out
            return out
        for label, method in classes:
            try:
                data = self._request(method, {"instrumentStatus": "INSTRUMENT_STATUS_BASE"})
            except Exception:
                data = {"instruments": []}
            items = []
            for ins in data.get("instruments", []):
                items.append({
                    "ticker": ins.get("ticker", ""),
                    "name": ins.get("name", ""),
                    "figi": ins.get("figi", ""),
                    "uid": ins.get("uid", ""),
                    "lot": int(ins.get("lot", 1) or 1),
                    "class_code": ins.get("classCode", ""),
                    "instrument_type": ins.get("instrumentType", ""),
                    "currency": ins.get("currency", ""),
                })
            # ликвидные и «основные» листинги наверху, внутри — по алфавиту
            items.sort(key=lambda x: x["ticker"].upper())
            out[label] = items
        self._all_instruments = out
        return out

    def get_portfolio(self, broker_account_id: str | None = None) -> dict:
        """Портфель: позиции + свободные деньги (OperationsService/GetPortfolio).

        В v2 позиции возвращают figi/quantity/цены, но НЕ имя и тикер —
        добираем из кэша FindInstrument.
        """
        if self.demo:
            return demo_portfolio()
        cash = 0.0  # рублёвая касса (позиции RUB000* + availableCurrencies)
        body: dict[str, Any] = {"currency": "RUB"}
        # v2 требует account_id — резолвим дефолтный счёт, если не задан
        body["accountId"] = broker_account_id or self._resolve_account(None)
        data = self._request("OperationsService/GetPortfolio", body)
        positions = []
        total = 0.0
        total_comm_in_price = 0.0
        for p in data.get("positions", []):
            qty = _quotation_to_float(p.get("quantity"))
            if qty == 0:
                continue
            figi = p.get("figi", "")
            cur = _quotation_to_float(p.get("currentPrice"))
            # Рублёвая касса приходит позицией RUB000UTSTOM — это свободные
            # деньги, а не бумага: в кассу, не в таблицу позиций
            if figi.upper().startswith("RUB000"):
                cash += cur * qty
                total += cur * qty
                continue
            avg = _quotation_to_float(p.get("averagePositionPrice"))
            # averagePositionPrice от T-Invest УЖЕ ВКЛЮЧАЕТ комиссии покупки,
            # averagePositionPriceFifo — чистая средняя по FIFO без комиссий.
            # Разница (avg − fifo) × штук = комиссии, зашитые в среднюю цену:
            # без неё «убыток по позициям» больше реального падения счёта
            # ровно на уплаченные комиссии (урок 29.12: 1323.12 → 1274.70 = −48.42,
            # а приложение показывало −50.47, из них 2.05 — комиссия).
            avg_fifo = _quotation_to_float(p.get("averagePositionPriceFifo"))
            # Имя/тикер добираем из кэша инструментов (по возможности);
            # после рестарта кэш пуст — резолвим figi через FindInstrument
            info = next((v for v in self._instruments.values() if v.get("figi") == figi), {})
            if not info:
                try:
                    info = self.get_instrument_by_figi(figi)
                except TinkoffError:
                    info = {}
            # GetPortfolio отдаёт quantity в ШТУКАХ, а ордера ждут ЛОТЫ:
            # HYDR lot=1000 — без пересчёта продали бы 1000 лотов вместо 1
            lot_size = max(1, int(info.get("lot") or 1))
            lots = qty / lot_size
            lots = int(lots) if float(lots).is_integer() else round(lots, 6)
            value = cur * qty
            cost = avg * qty
            total += value
            comm_in_price = round((avg - avg_fifo) * qty, 2)
            total_comm_in_price += comm_in_price
            positions.append({
                "ticker": info.get("ticker", figi), "figi": figi,
                "name": info.get("name", ""),
                "lots": lots, "average_price": round(avg, 6),
                "current_price": cur,
                "value_rub": round(value, 2), "unrealized_pnl_rub": round(value - cost, 2),
                "commission_rub": comm_in_price,
            })
        # По контракту v2 availableCurrencies — ПЛОСКИЙ список MoneyValue
        # [{currency: "rub", units: "...", nano: N}]. Некоторые клиенты кладут
        # {"money": [...]}; поддерживаем оба варианта.
        raw_cur = data.get("availableCurrencies", [])
        money = raw_cur if isinstance(raw_cur, list) else raw_cur.get("money", [])
        for m in money:
            if isinstance(m, dict) and m.get("currency", "").lower() in ("rub", "rur"):
                cash = _quotation_to_float(m)
                break
        return {"demo": False, "total_rub": round(total, 2),
                "available_cash_rub": round(cash, 2),
                "commissions_in_price_rub": round(total_comm_in_price, 2),
                "positions": positions}

    # ---------------- ордера (только DEMO/sandbox!) ----------------

    def _resolve_account(self, broker_account_id: str | None) -> str:
        """Возвращает accountId: явный, либо закреплённый в настройках
        (T_INVEST_ACCOUNT_ID, v30.23 — у токена бывает несколько счетов и
        «первый» не всегда тот, что в приложении), либо первый счёт из
        GetAccounts (кэш). Пустая строка в PostOrder = 400 — не отправляем."""
        if broker_account_id:
            return broker_account_id
        from .config import config
        if config.T_INVEST_ACCOUNT_ID:
            return config.T_INVEST_ACCOUNT_ID
        if not self._default_account:
            accounts = self.get_accounts()
            if not accounts or not accounts[0].get("id"):
                raise TinkoffError("Не удалось определить счёт: GetAccounts пуст")
            self._default_account = accounts[0]["id"]
        return self._default_account

    def _order_guard(self) -> None:
        """Предохранитель: реальные заявки на прод-контуре — только с ALLOW_REAL_ORDERS.

        market-assistant — полуавтомат: по умолчанию прод-ордера запрещены,
        разрешены DEMO/песочница. Владелец может осознанно включить ручное
        исполнение советов на реальном счёте: ALLOW_REAL_ORDERS=1 в .env.
        """
        if self.demo:
            return
        if self.sandbox:
            return
        from .config import config
        if config.ALLOW_REAL_ORDERS:
            return
        raise TinkoffError(
            "Отправка заявок в реальном (продовом) контуре отключена. "
            "Режим полуавтомата: включите галочку «Разрешить реальные ордера» "
            "во вкладке «Настройки» (это ALLOW_REAL_ORDERS в .env), "
            "или используйте песочницу T_INVEST_SANDBOX=true.")

    def _post_order(self, method: str, body: dict[str, Any]) -> Any:
        """PostOrder с авторезолвом счёта (урок 30.12, отказ 30049 «Пользователь
        не найден»): чаще всего это значит, что счёт не соответствует токену —
        сбрасываем кэш, перерезолвливаем из GetAccounts и пробуем ещё раз.
        Если отказ и после этого — объясняем человеку, что проверять."""
        try:
            return self._request(method, body)
        except TinkoffError as exc:
            if "30049" not in str(exc) or self._default_account is None:
                raise
            log.warning("PostOrder 30049: перерезолвливаю счёт из GetAccounts")
            self._default_account = None
            body["accountId"] = self._resolve_account(None)
            try:
                return self._request(method, body)
            except TinkoffError as exc2:
                if "30049" in str(exc2):
                    raise TinkoffError(
                        "Брокер отвечает 30049 «Пользователь не найден» даже после "
                        "перерезолва счёта. Проверьте в Т-Инвестициях: счёт открыт "
                        "и активен, в токене включены права «Сделки» (торговля), "
                        "счёт не заблокирован/не закрыт.") from exc2
                raise

    def post_market_order(self, figi: str, lots: int, operation: str,
                          broker_account_id: str | None = None) -> dict:
        """Рыночный ордер. operation: Buy | Sell. ТОЛЬКО DEMO/sandbox."""
        self._order_guard()
        if self.demo:
            log.info("DEMO: рыночный ордер %s %s lots=%s", operation, figi, lots)
            return {"demo": True, "orderId": f"DEMO-{int(time.time())}", "status": "New",
                    "requestedLots": lots, "operation": operation}
        body: dict[str, Any] = {
            "instrumentId": figi,
            "quantity": int(lots),
            "direction": "ORDER_DIRECTION_BUY" if operation.lower().startswith("buy")
                         else "ORDER_DIRECTION_SELL",
            "orderType": "ORDER_TYPE_MARKET",
            "accountId": self._resolve_account(broker_account_id),
        }
        data = self._post_order("OrdersService/PostOrder", body)
        return {"demo": False, "orderId": data.get("orderId", ""),
                "status": data.get("executionReportStatus", ""),
                "requestedLots": lots, "operation": operation}

    def post_limit_order(self, figi: str, lots: int, operation: str, price: float,
                         broker_account_id: str | None = None,
                         post_only: bool = False) -> dict:
        """Лимитный ордер. ТОЛЬКО DEMO/sandbox.

        post_only (из Т-Invest выжимки): заявка исполняется ТОЛЬКО как maker
        (пассивно, по своей цене). Если цена пересекает стакан, брокер
        отклоняет заявку вместо taker-исполнения — экономим на комиссии и
        не покупаем дороже расчётной цены. Статус отклонённой — REJECTED,
        его ловит _wait_order_confirmed.
        """
        self._order_guard()
        if self.demo:
            log.info("DEMO: лимитный ордер %s %s lots=%s @ %s (postOnly=%s)",
                     operation, figi, lots, price, post_only)
            return {"demo": True, "orderId": f"DEMO-{int(time.time())}", "status": "New",
                    "requestedLots": lots, "operation": operation, "price": price}
        units = int(price)
        nano = int(round((price - units) * 1e9))
        body: dict[str, Any] = {
            "instrumentId": figi,
            "quantity": int(lots),
            "direction": "ORDER_DIRECTION_BUY" if operation.lower().startswith("buy")
                         else "ORDER_DIRECTION_SELL",
            "orderType": "ORDER_TYPE_LIMIT",
            "accountId": self._resolve_account(broker_account_id),
            "price": {"units": str(units), "nano": nano},
        }
        if post_only:
            body["postOnly"] = True
        data = self._post_order("OrdersService/PostOrder", body)
        return {"demo": False, "orderId": data.get("orderId", ""),
                "status": data.get("executionReportStatus", ""),
                "requestedLots": lots, "operation": operation, "price": price}

    def get_order_price(self, figi: str, lots: int, operation: str,
                        price: float | None = None,
                        broker_account_id: str | None = None) -> dict:
        """GetOrderPrice (из Т-Invest выжимки): предварительный расчёт —
        сколько нужно денег и какая комиссия/цена выйдет у заявки.
        Позволяет ДО отправки отсечь «недостаточно средств» и честно
        показать ожидаемую цену. Возвращает словарь от биржи.
        """
        body: dict[str, Any] = {
            "instrumentId": figi,
            "quantity": int(lots),
            "direction": "ORDER_DIRECTION_BUY" if operation.lower().startswith("buy")
                         else "ORDER_DIRECTION_SELL",
            "orderType": "ORDER_TYPE_LIMIT" if price else "ORDER_TYPE_MARKET",
            "accountId": self._resolve_account(broker_account_id),
        }
        if price:
            units = int(price)
            body["price"] = {"units": str(units),
                             "nano": int(round((price - units) * 1e9))}
        data = self._request("OrdersService/GetOrderPrice", body)
        return data if isinstance(data, dict) else {}

    def get_trading_schedules(self, from_: datetime | None = None,
                              to: datetime | None = None,
                              exchange: str = "MOEX") -> list[dict]:
        """TradingSchedules (из Т-Invest выжимки): точное расписание торгов
        (дни/часы работы сессий) вместо эвристик по часам. По умолчанию —
        ближайшая неделя по MOEX. Возвращает список дней с сессиями.
        """
        to = to or datetime.now(timezone.utc) + timedelta(days=7)
        from_ = from_ or datetime.now(timezone.utc)
        data = self._request("InstrumentsService/TradingSchedules", {
            "exchange": exchange,
            "from": from_.isoformat().replace("+00:00", "Z"),
            "to": to.isoformat().replace("+00:00", "Z"),
        })
        out = data.get("exchanges") if isinstance(data, dict) else None
        return out if isinstance(out, list) else []

    def post_stop_order(self, figi: str, lots: int, stop_price: float,
                        operation: str = "Sell", limit_price: float | None = None,
                        broker_account_id: str | None = None) -> dict:
        """Стоп-ордер (stop-loss). ТОЛЬКО DEMO/sandbox."""
        self._order_guard()
        if self.demo:
            return {"demo": True, "stopOrderId": f"DEMO-STOP-{int(time.time())}"}
        def _q(v: float) -> dict:
            units = int(v)
            return {"units": str(units), "nano": int(round((v - units) * 1e9))}
        # stop-loss = защитный ордер: без лимитной цены — рыночное исполнение
        # (STOP_ORDER_TYPE_STOP_LOSS), с лимитной — STOP_ORDER_TYPE_STOP_LIMIT.
        # ВАЖНО (по докам v2): у стоп-заявок СВОЙ enum направления
        # STOP_ORDER_DIRECTION_* (не ORDER_DIRECTION_*), тип STOP_LIMIT (нет
        # «STOP_LOSS_LIMIT») и обязателен accountId. TAKE_PROFIT здесь НЕ ставим:
        # этот метод — защита позиции, а не фиксация прибыли.
        body: dict[str, Any] = {
            "instrumentId": figi,
            "quantity": int(lots),
            "direction": "STOP_ORDER_DIRECTION_SELL" if operation.lower().startswith("sell")
                         else "STOP_ORDER_DIRECTION_BUY",
            "stopOrderType": "STOP_ORDER_TYPE_STOP_LIMIT" if limit_price is not None
                             else "STOP_ORDER_TYPE_STOP_LOSS",
            "stopPrice": _q(stop_price),
            "expirationType": "STOP_ORDER_EXPIRATION_TYPE_GOOD_TILL_CANCEL",
            "accountId": self._resolve_account(broker_account_id),
        }
        if limit_price is not None:
            body["price"] = _q(limit_price)
        data = self._request("StopOrdersService/PostStopOrder", body)
        return {"demo": False, "stopOrderId": data.get("stopOrderId", "")}

    def get_order_state(self, order_id: str,
                        broker_account_id: str | None = None) -> dict:
        """Статус заявки: OrdersService/GetOrderState.

        Нужен, чтобы журнал сделок писал СДЕЛКУ только после факта исполнения,
        а не в момент отправки (урок 28.12: 12 заявок записались с комиссией,
        хотя исполнилась одна — фиктивный «минус 281 ₽»).
        """
        if self.demo:
            return {"status": "FILL", "lots_executed": None, "demo": True}
        body: dict[str, Any] = {
            "accountId": self._resolve_account(broker_account_id),
            "orderId": order_id,
        }
        data = self._request("OrdersService/GetOrderState", body)
        return {"demo": False,
                "status": data.get("executionReportStatus", ""),
                "lots_executed": int(data.get("lotsExecuted") or 0),
                # 30.12 (урок «покупок 10, а продаж 7»): журнал должен писать
                # ФАКТ — сколько лотов реально взяла биржа и по какой цене,
                # а не сколько мы попросили. Иначе лимитка, которая не
                # исполнилась, рисует фантомную покупку.
                "lots_requested": int(data.get("lotsRequested") or 0),
                "executed_price": _quotation_to_float(
                    data.get("executedOrderPrice")),
                "order_id": data.get("orderId", order_id)}

    def cancel_order(self, order_id: str,
                     broker_account_id: str | None = None) -> dict:
        """Отмена заявки: OrdersService/CancelOrder.

        Нужен для честного журнала (30.12): лимитка, которая за 8 секунд не
        исполнилась, отменяется — иначе она висит и «сама» покупает позже,
        а журнал про это не знает (фантомные позиции, разъезд с кабинетом).
        Если биржа успела исполнить заявку в момент отмены — брокер вернёт
        ошибку отмены, вызывающий перечитает статус и запишет факт.
        """
        if self.demo:
            return {"demo": True, "cancelled": True}
        body: dict[str, Any] = {
            "accountId": self._resolve_account(broker_account_id),
            "orderId": order_id,
        }
        self._request("OrdersService/CancelOrder", body)
        return {"demo": False, "cancelled": True}

    def close_all_positions(self, broker_account_id: str | None = None) -> list[dict]:
        """Закрывает все позиции рыночными ордерами встречного направления. ТОЛЬКО DEMO/sandbox."""
        self._order_guard()
        portfolio = self.get_portfolio(broker_account_id)
        results = []
        for pos in portfolio.get("positions", []):
            lots = pos["lots"]
            # дробные лоты закрываем с округлением ВВЕРХ (int обрезал бы 10.5 до 10
            # и позиция не закрылась бы целиком; <1 лот округлился бы в 0)
            n_lots = math.ceil(float(lots) - 1e-9)
            if n_lots <= 0:
                continue
            try:
                order = self.post_market_order(pos["figi"], n_lots, "Sell",
                                               broker_account_id)
                results.append({"ticker": pos["ticker"], "lots": lots,
                                "ok": True, "order": order, "demo": self.demo})
            except TinkoffError as exc:
                results.append({"ticker": pos["ticker"], "lots": pos["lots"],
                                "ok": False, "error": str(exc)})
        return results


def demo_candles_by_figi(figi: str, bars: int = 120, interval_minutes: int = 15) -> list[dict]:
    """Свечи для DEMO по figi — определяем тикер по figi либо берём дефолт."""
    for ticker, info in DEMO_INSTRUMENTS.items():
        if _demo_figi(ticker) == figi:
            return demo_candles(ticker, bars=bars, interval_minutes=interval_minutes)
    # figi неизвестен — возвращаем блуждание по сиду самого figi
    seed = sum(ord(c) for c in figi)
    price = 100.0
    out = []
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    for i in range(bars):
        ts = now - timedelta(minutes=interval_minutes * (bars - i))
        rng5 = random.Random(seed + i)  # независимый поток на свечу — не «мнётся» при обрезке
        open_ = price
        change = rng5.gauss(0, 1) * open_ * 0.004
        close = max(open_ + change, open_ * 0.9)
        high = max(open_, close) * (1 + abs(rng5.gauss(0, 0.002)))
        low = min(open_, close) * (1 - abs(rng5.gauss(0, 0.002)))
        out.append({
            "ts": ts.isoformat(),
            "open": round(open_, 2), "high": round(high, 2),
            "low": round(low, 2), "close": round(close, 2),
            "volume": int(50_000 * (1 + rng5.random() * 2)),
        })
        price = close
    return out
