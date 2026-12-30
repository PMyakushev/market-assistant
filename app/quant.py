"""Квант-методы поверх OHLCV (консилиум Gemini 30.12, владелец: «чтобы работа
была более прогнозированна»).

Что добавляем к существующему (Калман и z-score объёма уже есть в analysis.py):

- Yang-Zhang / Parkinson — волатильность из Open/High/Low/Close: ловит сжатие
  и взрыв размаха ЗА 20 дней, а не только колебания close. Для микроколебаний
  это главный апгрейд: ATR по close видит 70% размаха, Yang-Zhang — весь.
- Хёрст (H) — характер ряда: H<0.5 возврат к среднему (работают отскоки от
  границ), H>0.5 трендовый (работают пробои). Решает, какому свинг-сигналу
  верить в этой бумаге.
- VWAP с полосами ±σ — справедливая цена дня по объёму: цена у +2σ в «коридоре»
  = кандидат на отскок, пробой +1σ в «импульсе» = кандидат по тренду.
"""
from __future__ import annotations

from typing import Iterable

import numpy as np


def _ohlc_arrays(candles: list[dict]) -> tuple[np.ndarray, ...]:
    o = np.array([float(c["open"]) for c in candles])
    h = np.array([float(c["high"]) for c in candles])
    l = np.array([float(c["low"]) for c in candles])
    cl = np.array([float(c["close"]) for c in candles])
    return o, h, l, cl


def parkinson(candles: list[dict], window: int = 20) -> float | None:
    """Волатильность Паркинсона: размах High-Low внутри дня (годовые %)."""
    if len(candles) < max(3, window // 2):
        return None
    _, h, l, _ = _ohlc_arrays(candles[-window:])
    hl = np.log(np.maximum(h, 1e-9) / np.maximum(l, 1e-9)) ** 2
    return round(float(np.sqrt(hl.mean() / (4.0 * np.log(2.0))) * np.sqrt(250)) * 100, 2)


def yang_zhang(candles: list[dict], window: int = 20) -> float | None:
    """Волатильность Янга—Чжана: Open/High/Low/Close + гэпы (годовые %).

    Лучший из однобарных оценщиков: видит и размах внутри дня, и ночныные
    гэпы — сжатие перед взрывом замечает на 2-3 дня раньше close-σ.
    """
    if len(candles) < max(4, window):
        return None
    o, h, l, cl = _ohlc_arrays(candles[-(window + 1):])
    co = np.log(np.maximum(o[1:], 1e-9) / np.maximum(o[:-1], 1e-9))   # overnight
    ho = np.log(np.maximum(h, 1e-9) / np.maximum(o, 1e-9))
    lo = np.log(np.maximum(l, 1e-9) / np.maximum(o, 1e-9))
    co_cl = np.log(np.maximum(cl, 1e-9) / np.maximum(o, 1e-9))
    oc = np.log(np.maximum(o[1:], 1e-9) / np.maximum(cl[:-1], 1e-9))
    v_o = oc.var()
    v_c = float(np.mean((co_cl - ho) * (co_cl - lo)))
    k = 0.34 / (1.34 + (window + 1) / (window - 1))
    v_yz = float(v_o) + k * v_c + (1 - k) * float(np.mean(ho * ho + lo * lo)) / 2.0
    return round(float(np.sqrt(max(v_yz, 0.0)) * np.sqrt(250)) * 100, 2)


def hurst_exponent(closes: Iterable[float], min_n: int = 10) -> float | None:
    """Экспонента Хёрста (R/S-анализ): <0.5 возврат к среднему, ~0.5 шум,
    >0.5 тренд (персистентность)."""
    px = np.asarray(list(closes), dtype=float)
    if len(px) < min_n * 4:
        return None
    ret = np.diff(np.log(np.maximum(px, 1e-9)))
    n_total = len(ret)
    sizes: list[int] = []
    n = min_n
    while n <= n_total // 2:
        sizes.append(n)
        n = int(n * 1.6) + 1
    if len(sizes) < 3:
        return None
    log_rs, log_n = [], []
    for size in sizes:
        chunks = n_total // size
        rs: list[float] = []
        for c in range(chunks):
            seg = ret[c * size:(c + 1) * size]
            s = float(seg.std())
            if s <= 1e-12:
                continue
            dev = np.cumsum(seg - seg.mean())
            rs.append((float(dev.max()) - float(dev.min())) / s)
        if len(rs) >= 2:
            log_rs.append(np.log(np.mean(rs)))
            log_n.append(np.log(size))
    if len(log_rs) < 3:
        return None
    poly = np.polyfit(np.array(log_n), np.array(log_rs), 1)
    return round(float(min(max(poly[0], 0.0), 1.0)), 2)


def vwap_bands(candles: list[dict]) -> dict:
    """VWAP дня и полосы ±1σ/±2σ (по цене типа (H+L+C)/3, объёмно-взвешенно).

    Подходит для ВНУТРИДНЕВНЫХ свечей (5-мин из _advice_for). Для дневок
    возвращает позицию close относительно дневного VWAP той же логикой.
    """
    if len(candles) < 3:
        return {}
    tp = np.array([(float(c["high"]) + float(c["low"]) + float(c["close"])) / 3.0
                   for c in candles])
    vol = np.array([float(c.get("volume") or 0.0) for c in candles])
    if vol.sum() <= 0:
        vol = np.ones_like(vol)
    vwap = float((tp * vol).sum() / vol.sum())
    sd = float(tp.std())
    price = float(candles[-1]["close"])
    pos = ((price - vwap) / sd) if sd > 1e-9 else 0.0
    return {"vwap": round(vwap, 4),
            "sd": round(sd, 4),
            "sigma_pos": round(float(pos), 2),   # где цена в полосах: +2σ сверху
            "bands": {"-2s": round(vwap - 2 * sd, 4),
                      "-1s": round(vwap - sd, 4),
                      "+1s": round(vwap + sd, 4),
                      "+2s": round(vwap + 2 * sd, 4)}}


def quant_profile(candles_daily: list[dict], candles_micro: list[dict] | None = None) -> dict:
    """Сводный цифровой профиль бумаги — уходит в промпт модели и вопрос GPT."""
    out: dict = {}
    yz = yang_zhang(candles_daily)
    pk = parkinson(candles_daily)
    if yz:
        out["vol_yz_pct"] = yz
    if pk:
        out["vol_parkinson_pct"] = pk
    hs = hurst_exponent([c["close"] for c in candles_daily])
    if hs is not None:
        if hs < 0.45:
            mode = "возврат к среднему — верь отскокам от границ, пробои чаще ложные"
        elif hs > 0.55:
            mode = "трендовый — верь пробоям, отскоки чаще затяжной ход"
        else:
            mode = "случайное блуждание — сигналы слабые, нужны новости/объём"
        out["hurst"] = hs
        out["hurst_mode"] = mode
    if candles_micro:
        vb = vwap_bands(candles_micro)
        if vb:
            out["vwap"] = vb
    return out


def profile_text(qp: dict) -> str | None:
    """Человекочитаемый блок для промпта модели."""
    if not qp:
        return None
    parts: list[str] = []
    if qp.get("vol_yz_pct") is not None:
        parts.append(f"волатильность Янга-Чжана {qp['vol_yz_pct']}% годовых")
    if qp.get("hurst") is not None:
        parts.append(f"Хёрст {qp['hurst']} ({qp.get('hurst_mode', '')})")
    vb = qp.get("vwap") or {}
    if vb:
        sp = vb.get("sigma_pos")
        where = ("у +2σ — растянута вверх, в коридоре жди отскок вниз"
                 if sp is not None and sp >= 2 else
                 "у −2σ — растянута вниз, в коридоре жди отскок вверх"
                 if sp is not None and sp <= -2 else
                 f"в пределах полос ({sp}σ от VWAP)" if sp is not None else "")
        parts.append(f"цена {where}; VWAP {vb.get('vwap')}, полосы {vb.get('bands')}")
    return "Цифровой профиль: " + "; ".join(parts) + "."


# --- ШПАРГАЛКА ДЛЯ ВЛАДЕЛЬЦА («я не так силен в математике») --------------
# Каждая цифра из анализа — что она значит СТРОГО по-человечески. Показывается
# во вкладке «📖 Шпаргалка» фронта; не для модели, для человека.
RU_EXPLAIN: list[dict] = [
    {"term": "Техскор (0–100)",
     "what": "Общий балл бумаги по технике: тренд, положение к поддержкам, импульс.",
     "read": "≥65 — техника «за» покупку, ≤35 — «против». 50 — неопределённость."},
    {"term": "Стратегии (ансамбль)",
     "what": "Голосование нескольких независимых стратегий (RSI, MACD, пробои…).",
     "read": "BUY при согласии — стратегии дружно видят рост; расходятся — шум."},
    {"term": "Свинг-сигнал 1–3 дня",
     "what": "Где бумага внутри своего колебания: у нижней границы (BUY — ждём отскок) или у верхней (SELL — колебание отработало).",
     "read": "Главный сигнал для микроколебаний."},
    {"term": "ATR%",
     "what": "Средний дневной ход бумаги в % от цены.",
     "read": "<0.8% — ход меньше комиссии, не торгуем. 1–5% — «живая» бумага."},
    {"term": "Волатильность Янга-Чжана (годовых %)",
     "what": "Размах свечей за последние 20 дней, посчитанный по Open/High/Low/Close сразу — видит и ночные гэпы, и внутридневной размах (обычная σ смотрит только на close).",
     "read": "Падает несколько дней подряд = рынок «сжимается», скоро рванёт; растёт = жди размаха. Ходить в сделку лучше, когда она ВЫСОКАЯ для этой бумаги."},
    {"term": "Хёрст (0–1)",
     "what": "Характер бумаги: возвращается ли она к своей средней цене или ходит трендами.",
     "read": "H<0.5 — «резинка»: отбилась от границы — тянется назад (верь отскокам). H>0.55 — «течение»: пошла вниз — идёт дальше (верь пробоям). ~0.5 — бросок кубика, без новостей не лезть."},
    {"term": "VWAP и полосы σ",
     "what": "Средняя цена дня с весом по объёму («справедливая цена») и коридоры ±1σ, ±2σ вокруг неё.",
     "read": "Цена у +2σ — растянута вверх, в боковике обычно откатывает вниз; у −2σ — растянута вниз, ждёт отскок вверх. Пробой полосы НА объёме — не отскок, а импульс."},
    {"term": "Z-score объёма",
     "what": "На сколько «норм» нынешний объём выше обычного.",
     "read": ">2 — в бумагу пришли реальные деньги, сигнал весит; <1 — движение пустое, часто откат."},
    {"term": "EV (ожидаемая ценность, %)",
     "what": "Средний результат сделки с учётом вероятности дойти до тейка, комиссии и НДФЛ.",
     "read": "Минимум 1.1% — иначе в среднем теряем. EV<0 = сделка математически убыточна, даже если кажется красивой."},
    {"term": "Уверенность (0–100)",
     "what": "Насколько модель уверена в своём вердикте.",
     "read": "Ниже порога режима (60 для микроколебаний) — сделка не открывается; 60–75 — зона сомнения, там GPT судья."},
    {"term": "Стоп / тейк",
     "what": "Цена выхода с убытком и с прибылью.",
     "read": "В дневном режиме: стоп 1.2 ATR, тейк 3 ATR — один удачный тейк покрывает 2+ стопа и комиссию."},
    {"term": "Реализованный PnL / Чистыми",
     "what": "Прибыль по закрытым сделкам / она же минус комиссии и налог.",
     "read": "Смотри «Чистыми» — только она деньги."},
    {"term": "Фантом (в сверке)",
     "what": "Лоты в журнале, которых на счёте брокера нет (след старого счёта или неисполненной заявки).",
     "read": "Кнопка «🧹 Зачистить фантомы» добавляет компенсирующую запись — сверка сходится, история не трогается."},
]

