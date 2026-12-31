"""Полный справочник торгуемых инструментов T-Invest (акции/фонды/валюты/фьючерсы).

Подборка «что купить» раньше ходила по фиксированному списку из ~20 тикеров
(CANDIDATE_UNIVERSE). Теперь вселенная берётся из InstrumentsService целиком:
Shares / Etf / Currencies / Futures с instrumentStatus=INSTRUMENT_STATUS_BASE
(базовый список ликвидных) и фильтром apiTradeAvailableFlag — то есть всё,
чем реально можно торговать через API.

Кэш: в памяти на время жизни процесса + JSON-файл data/universe_cache.json
(TTL 24 ч), чтобы рестарт бэкенда не перечитывал справочник заново.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "universe_cache.json"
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
            if not ins.get("apiTradeAvailableFlag"):
                continue
            # 30.12 (урок EVRZ): неквал-бумаги (forQualInvestorFlag) брокер не
            # даст купить счёту без статуса — не тащим их во вселенную вовсе,
            # чтобы автопилот не тратил прогон и ордер на отказ 90002
            if ins.get("forQualInvestorFlag"):
                continue
            # для всего, кроме фьючерсов, торгуем только за рубли
            if itype != "future" and (ins.get("currency") or "").lower() != "rub":
                continue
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
            })
    # один тикер может прийти в нескольких режимах торгов — оставляем первый
    uniq: dict[str, dict] = {}
    for ins in out:
        uniq.setdefault(ins["ticker"], ins)
    return list(uniq.values())


def _demo_universe(client) -> list[dict]:
    """В DEMO-режиме вселенная = локальный DEMO-справочник."""
    out = []
    for t, info in sorted(getattr(client, "DEMO_INSTRUMENTS", {}).items()):
        out.append({
            "ticker": t, "figi": "", "name": info.get("name", t),
            "class_code": "DEMO", "type": "share", "type_ru": "акция",
            "lot": int(info.get("lot") or 1),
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
    # v30.30 (владелец 31.12: «пытается покупать дорогие акции, а не
    # анализирует весь рынок»): автопилот фильтрует вселенную до
    # акций/фондов/валют (AUTO_TYPES), а старые квоты отдавали 40 слотов
    # фьючерсам и облигациям, которые выкидывались сразу после — в скан
    # попадало ~126 бумаг вместо сотен. Квоты подняты под реальный рынок,
    # мёртвые классы обнулены.
    caps = {"share": 260, "etf": 60, "currency": 20, "future": 0, "bond": 0}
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
