"""Шкала рисков автоторговли — один слайдер 0..100 (владелец 31.12).

Просьба владельца: «шкалу рисков сделай слайдером. Подумай, что он будет
значить в середине. Минимум — торговля с самыми жёсткими рамками, максимум —
вообще пофиг, на риске нет ни лимитов, ни ограничений».

ТРИ ЯКОРЯ (числа интерполируются линейно между ними):
  0    🛡 СТРОГИЙ   — торговля в жёстких рамках: выше порог уверенности,
                     меньше позиций, скромнее доля кассы, строже математика
                     (EV), длиннее «перемотка», вечерние покупки закрыты.
  50   ⚖️ БАЛАНС   — сегодняшнее поведение автопилота (все предохранители
                     волн 12–25 как есть). Середина слайдера = «как было».
  100  🎲 БЕЗ РАМОК — предохранители сняты: порог ниже, лимит позиций и
                     сделок снят, EV-гейт и GPT-вето выключены, вечерние
                     покупки разрешены, перемотки нет, риск на сделку ×3.

Профиль — ЧИСТАЯ функция от уровня: ни состояния, ни сети, легко тестировать.
Автопилот (main._agent_auto_execute) читает только этот словарь.
"""
from __future__ import annotations

# --- якоря: level -> значения (см. докстринг модуля) ---
_ANCHORS: dict[int, dict] = {
    0: {
        "conf_min_shift": 12,
        "max_positions": 3,
        "max_sells_per_run": 2,
        "max_buys_per_run": 4,
        "share_cap_single": 0.75,
        "share_cap_two": 0.45,
        "share_cap_many": 0.30,
        "ev_gate": True,
        "ev_min_pct": 0.030,
        "ev_conf_floor": 85,
        "gpt_veto": True,
        "late_session_block": True,
        "sold_cooldown_hours": 8.0,
        "risk_per_trade_mult": 0.6,
    },
    50: {
        "conf_min_shift": 0,
        "max_positions": 5,
        "max_sells_per_run": 3,
        "max_buys_per_run": 6,
        "share_cap_single": 0.90,
        "share_cap_two": 0.55,
        "share_cap_many": 0.40,
        "ev_gate": True,
        "ev_min_pct": 0.015,
        "ev_conf_floor": 75,
        "gpt_veto": True,
        "late_session_block": True,
        "sold_cooldown_hours": 4.0,
        "risk_per_trade_mult": 1.0,
    },
    100: {
        "conf_min_shift": -12,
        "max_positions": None,        # без лимита позиций
        "max_sells_per_run": 15,
        "max_buys_per_run": 30,
        "share_cap_single": 1.00,
        "share_cap_two": 0.85,
        "share_cap_many": 0.70,
        "ev_gate": False,             # математика сделки не проверяется
        "ev_min_pct": 0.0,
        "ev_conf_floor": 0,           # стоп/тейк не заданы — всё равно купим
        "gpt_veto": False,            # платный GPT не имеет права вето
        "late_session_block": False,  # вечерние/пятничные покупки разрешены
        "sold_cooldown_hours": 0.0,   # «перемотка комиссий» не ждём
        "risk_per_trade_mult": 3.0,
    },
}

# пороги выключения предохранителей по ходу слайдера
_EV_GATE_OFF = 80       # правее — EV-гейт снят
_GPT_VETO_OFF = 85      # правее — GPT не вето
_LATE_OFF = 70          # правее — вечерние покупки разрешены
_COOLDOWN_ZERO = 90     # правее — анти-перемотка снята

# НЕ гейтится ничем: чёрный список (отказы брокера), NO_AUTOBUY (кассовые),
# часы биржи (вне сессии сделки невозможны физически), SELL только своего,
# обязательный стоп-ордер при покупке. Это механика, а не «рамки настроения».

MIN_LEVEL, MAX_LEVEL = 0, 100


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def zone(level: int) -> dict:
    """Зона слайдера: заголовок + человеческое описание (для UI и журнала)."""
    if level <= 29:
        return {
            "key": "strict",
            "title": "🛡 Строгий",
            "short": "жёсткие рамки",
            "desc": ("Торговля с самыми жёсткими рамками: порог уверенности "
                     "повышен, максимум 3 позиции, доля кассы скромная, "
                     "математика сделки (EV) строже, после продажи бумага "
                     "отдыхает 8 часов, вечерние покупки закрыты. Сделок "
                     "мало, но каждая — с большим запасом прочности."),
        }
    if level <= 69:
        return {
            "key": "balanced",
            "title": "⚖️ Баланс",
            "short": "как было",
            "desc": ("Середина шкалы = сегодняшнее поведение автопилота: "
                     "все предохранители на местах (порог режима, EV-гейт, "
                     "GPT-вето в зоне сомнения, до 5 позиций, максимум 6 "
                     "покупок за прогон, вечерние покупки закрыты). "
                     "Ни строже, ни свободнее."),
        }
    if level <= 84:
        return {
            "key": "brave",
            "title": "🎲 Смелый",
            "short": "предохранители снимаются",
            "desc": ("Рамки ослаблены: вечерние покупки разрешены, EV-гейт "
                     "и GPT-вето скоро отключатся, лимиты позиций растут. "
                     "Сделок заметно больше, запас прочности меньше."),
        }
    return {
        "key": "wild",
        "title": "🔥 Без рамок",
        "short": "пофиг на риске",
        "desc": ("Максимум шкалы: лимитов и ограничений по риску нет — "
                 "порог уверенности снижен, число позиций и сделок не "
                 "ограничено, EV-гейт и GPT-вето выключены, вечерние "
                 "покупки разрешены, перемотки после продажи нет, риск на "
                 "сделку ×3. Агент торгует по максимуму. Остаются только "
                 "физические законы: часы биржи, чёрный список брокерских "
                 "отказов и запрет шорта."),
    }


def profile(level: int) -> dict:
    """Эффективные параметры автопилота для уровня 0..100.

    Числа интерполируются между якорями 0/50/100; выключатели
    (ev_gate/gpt_veto/late_session_block) снимаются по порогам.
    """
    lvl = max(MIN_LEVEL, min(MAX_LEVEL, int(level)))
    if lvl <= 50:
        a, b, t = _ANCHORS[0], _ANCHORS[50], lvl / 50.0
    else:
        a, b, t = _ANCHORS[50], _ANCHORS[100], (lvl - 50) / 50.0

    mp_a, mp_b = a["max_positions"], b["max_positions"]
    if mp_b is None:
        # правый якорь «без лимита»: численно растём к 12, на самом краю (100)
        # лимит снимается совсем
        mp_b = 12.0
    max_pos = _lerp(mp_a, mp_b, t)
    out = {
        "level": lvl,
        "conf_min_shift": int(round(_lerp(a["conf_min_shift"],
                                          b["conf_min_shift"], t))),
        "max_positions": (None if lvl >= MAX_LEVEL
                          else int(round(max_pos))),
        "max_sells_per_run": int(round(_lerp(a["max_sells_per_run"],
                                             b["max_sells_per_run"], t))),
        "max_buys_per_run": int(round(_lerp(a["max_buys_per_run"],
                                            b["max_buys_per_run"], t))),
        "share_cap_single": round(_lerp(a["share_cap_single"],
                                        b["share_cap_single"], t), 3),
        "share_cap_two": round(_lerp(a["share_cap_two"],
                                     b["share_cap_two"], t), 3),
        "share_cap_many": round(_lerp(a["share_cap_many"],
                                      b["share_cap_many"], t), 3),
        "ev_gate": lvl < _EV_GATE_OFF,
        "ev_min_pct": round(_lerp(a["ev_min_pct"], b["ev_min_pct"], t), 5),
        "ev_conf_floor": int(round(_lerp(a["ev_conf_floor"],
                                         b["ev_conf_floor"], t))),
        "gpt_veto": lvl < _GPT_VETO_OFF,
        "late_session_block": lvl < _LATE_OFF,
        # перемотка интерполируется к нулю, а с 90 снята совсем (порог)
        "sold_cooldown_hours": (0.0 if lvl >= _COOLDOWN_ZERO else
                                round(_lerp(a["sold_cooldown_hours"],
                                            b["sold_cooldown_hours"], t), 2)),
        "risk_per_trade_mult": round(_lerp(a["risk_per_trade_mult"],
                                           b["risk_per_trade_mult"], t), 3),
    }
    out.update(zone(lvl))
    return out
