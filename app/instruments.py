"""Полный справочник торгуемых инструментов T-Invest (акции/фонды/валюты/фьючерсы).

Подборка «что купить» раньше ходила по фиксированному списку из ~20 тикеров
(CANDIDATE_UNIVERSE). Теперь вселенная берётся из InstrumentsService целиком:
Shares / Etf / Currencies / Futures с instrumentStatus=INSTRUMENT_STATUS_BASE
(базовый список биржи — те самые ~1900 акций / ~280 фондов / ~14 валют).

v31.01.2 (владелец: «в выборке 235, должно быть больше»): БЫЛО — из BASE-списка
ещё и выкидывали бумаги с apiTradeAvailableFlag=False / forQualInvestorFlag=True
и не-рубли, вселенная сжималась до ~235 бумаг. ТЕПЕРЬ — они остаются в справочнике
с метками api_trade / for_qi: скан и журнал точности ходят по ВСЕМУ рынку, а
автопилот отсеивает неторгуемые на этапе подбора (причина видна в воронке).

Кэш: в памяти на время жизни процесса + JSON-файл data/universe_cache_v3.json
(TTL 24 ч), чтобы рестарт бэкенда не перечитывал справочник заново. Имя файла
сменили (было universe_cache.json → v2), чтобы старый урезанный кэш (~235/
~377 бумаг) не кормил новый код ещё сутки.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "universe_cache_v3.json"
CACHE_TTL_SEC = 24 * 3600

# Срезы InstrumentsService, которые собираем в единую вселенную
# (проверено на живом API 27.12: множественные имена — Etfs/Futures/Bonds)
_METHODS: dict[str, str] = {
    "share": "Shares",
    "etf": "Etfs",
    "currency": "Currencies",
    "future": "Futures",
    "bond": "Bonds",
}
RU_TYPE = {
    "share": "акция",
    "etf": "фонд",
    "currency": "валюта",
    "future": "фьючерс",
    "bond": "облигация",
}

_cache: dict[str, Any] | None = None


def _fetch(client) -> list[dict]:
    """Тянет все четыре среза InstrumentsService и складывает в один список."""
    out: list[dict] = []
    for itype, method in _METHODS.items():
        data = client._request(                       # noqa: SLF001 — свой клиент
            f"InstrumentsService/{method}",
            {"instrumentStatus": "INSTRUMENT_STATUS_BASE"},
        )
        for ins in data.get("instruments", []):
            # 30.12 (урок EVRZ): неквал-бумаги (forQualInvestorFlag) брокер не
            # даст купить счёту без статуса. v31.01.2: БЫЛО — такие выбрасывались
            # из вселенной вместе с apiTradeAvailableFlag=False (235 бумаг вместо
            # всего рынка); ТЕПЕРЬ — остаёмся с метками, автопилот сам отсеет
            # (см. _api_trade_skip в main.py), а скан/точность идут по всем.
            api_trade = bool(ins.get("apiTradeAvailableFlag"))
            for_qi = bool(ins.get("forQualInvestorFlag"))
            # v31.01.3: БЫЛО — не-рублёвые выбрасывались (~1500 иностранных
            # акций в USD/EUR не доезжали до скана, вселенная 377 вместо ~2200);
            # ТЕПЕРЬ — остаёмся с полем currency, а рублёвый счёт их не купит —
            # это отсекает _api_trade_skip в main.py (скан/точность — по всем)
            currency = (ins.get("currency") or "").lower()
            ticker = (ins.get("ticker") or "").upper().strip()
            if not ticker:
                continue
            out.append({
                "ticker": ticker,
                "figi": ins.get("figi") or "",
                "name": ins.get("name") or "",
                "class_code": ins.get("classCode") or "",
                "type": itype,
                "type_ru": RU_TYPE[itype],
                "lot": int(ins.get("lot") or 1),
                "api_trade": api_trade,
                "for_qi": for_qi,
                "currency": currency or "rub",
            })
    # один тикер может прийти в нескольких режимах торгов — оставляем первый,
    # но предпочитаем торгуемый через API (у него и свечи живее)
    uniq: dict[str, dict] = {}
    for ins in out:
        prev = uniq.get(ins["ticker"])
        if prev is None or (ins["api_trade"] and not prev["api_trade"]):
            uniq[ins["ticker"]] = ins
    return list(uniq.values())


def _demo_universe(client) -> list[dict]:
    """В DEMO-режиме вселенная = локальный DEMO-справочник."""
    out = []
    for t, info in sorted(getattr(client, "DEMO_INSTRUMENTS", {}).items()):
        out.append({
            "ticker": t, "figi": "", "name": info.get("name", t),
            "class_code": "DEMO", "type": "share", "type_ru": "акция",
            "lot": int(info.get("lot") or 1),
            "api_trade": True, "for_qi": False, "currency": "rub",
        })
    return out


def get_universe(client, force: bool = False) -> list[dict]:
    """Список всех торгуемых инструментов (акции/фонды/валюты/фьючерсы).

    Порядок ответа: сначала память, потом файл-кэш, в последнюю очередь — API.
    """
    global _cache
    now = time.time()
    if not force and _cache and now - _cache["ts"] < CACHE_TTL_SEC:
        return _cache["items"]
    if not force and CACHE_FILE.exists():
        try:
            data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if now - data.get("ts", 0) < CACHE_TTL_SEC and data.get("items"):
                _cache = data
                return data["items"]
        except Exception:  # noqa: BLE001 — битый кэш не должен ломать подборку
            pass
    if getattr(client, "demo", False):
        items = _demo_universe(client)
    else:
        items = _fetch(client)
    _cache = {"ts": now, "items": items}
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(
            json.dumps(_cache, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001 — нет файла, работаем из памяти
        pass
    return items


def liquidity_order(items: list[dict], extra_limit: int = 60,
                    first: list[str] | None = None) -> list[str]:
    """Порядок обхода вселенной для подборки.

    Идея: InstrumentsService BASE и так отдаёт базовый ликвидный список,
    поэтому обходим его в порядке классов (акции → фонды → валюты → фьючерсы →
    облигации), всегда наверх ставя тикеры ватчлиста и голубого списка.
    Внутри класса — квоты (CAPS): полный скан не должен идти вечно, а без квоты
    599 фьючерсов съели бы весь лимит, не пустив облигации и валюты.
    """
    head = list(first or [])
    class_rank = {"share": 0, "etf": 1, "currency": 2, "future": 3, "bond": 4}
    rest = [i for i in items if i["ticker"] not in head]
    rest.sort(key=lambda i: (class_rank.get(i["type"], 9), i["ticker"]))
    # v30.33.2 (владелец 01.01: «у нас акций 1901, валют 14, фондов 277 —
    # это в любом случае не 260, сделай нормальное количество для выборки»):
    # квоты подняты до ПОЛНОГО покрытия торговых классов автопилота.
    # Фьючерсы/облигации по-прежнему 0 (AUTO_TYPES их не пускает).
    caps = {"share": 2000, "etf": 300, "currency": 20, "future": 0, "bond": 0}
    used: dict[str, int] = {}
    picked: list[str] = []
    for i in rest:
        t = i["type"]
        if used.get(t, 0) >= caps.get(t, 5):
            continue
        used[t] = used.get(t, 0) + 1
        picked.append(i["ticker"])
        if len(picked) >= extra_limit:
            break
    return head + picked
