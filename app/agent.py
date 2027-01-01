"""Автопилот: фоновый цикл, который сам сканирует счёт и рынок и пишет советы.

Логика прогона (runner) регистрируется из main.py через set_runner() — модуль
не импортирует main (нет циклического импорта). Журнал прогонов —
data/agent_log.json (последние 100 записей), его читает UI.

Поток живёт всегда, но пока enabled=False — спит. Включается из UI
(POST /api/agent/schedule) или разовый прогон POST /api/agent/run.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

_LOG_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_log.json"
_ARCHIVE_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_log_archive.jsonl"
_STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_state.json"
_ACT_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_activity.jsonl"
_MAX_ENTRIES = 100
_MAX_ACT = 300

_lock = threading.Lock()
_runner: Callable[[], dict] | None = None
_auto_exec: Callable[[dict], list] | None = None   # исполнение советов (из main)
_auto = False                                       # режим автоторговли
_enabled = False
_interval_min = 60
_running = False
_last_run: str | None = None
_last_error: str | None = None
_was_alive = False                                  # для журнала: логируем только переходы
_mode = "day"                                       # торговый режим (волна 25)
_risk_level = 50                                    # шкала рисков 0..100 (31.12)

# --- ТРИ ТОРГОВЫХ РЕЖИМА (волна 25, просьба владельца 29.12: «1 — быстрый
# на микро-колебаниях дня, 2 — недельный, 3 — месячный строй»; переключаю
# сам в зависимости от задачи). Весь функционал один, меняются ПОРЯДКИ:
# как часто сканируем счёт, порог уверенности, сколько держим позицию и
# какие покупки блокируем по времени недели. ---
MODES: dict[str, dict] = {
    "day": {
        "title": "⚡ Микроколебания дня",
        "desc": "быстрые сделки на микро-движениях: купил — свеча или полчаса-четыре "
                "часа — продал (владелец 30.12: «сделки у нас от 5 минут до 4 часов, "
                "быстрые на микро колебаниях»)",
        "interval": {"session": 5, "around": 15, "off": 60},   # мин между прогонами
        # КОНВЕЙЕР (владелец 01.01: «большой прогон каждые 5 минут, закончил —
        # и снова большой прогон; между прогонами 1 минута отдыха»): каждый
        # прогон автоторговли = ПОЛНЫЙ скан всей биржи (изменения подтягиваются
        # сразу), после прогона пауза до 5-минутного такта, но не меньше 1 мин.
        "rest_min": 1,
        "period_min": 5,
        "full_scan_every_run": True,
        "conf_min": 60,          # порог уверенности для BUY
        "max_holding_hours": 4,  # дневная сделка — не дольше 4 часов (владелец 30.12)
        "no_friday_buy": False,  # пятница ок до поздней сессии
        "late_session_block": True,   # вечерние покупки закрыты (урок HYDR)
        # Р/Р 2.5 (разбор Gemini 30.12: «комиссии съели +14.5 ₽ грязного
        # плюса»): один тейк с запасом покрывает стоп + комиссию в обе стороны
        "stop_atr": 1.2, "take_atr": 3.0,
    },
    "week": {
        "title": "📆 Недельный свинг",
        "desc": "купили в понедельник — ждём роста к среде-четвергу-пятнице; "
                "пятничных покупок нет, чтобы не держать через выходные",
        "interval": {"session": 30, "around": 60, "off": 120},
        "conf_min": 65,          # неделя — больше терпения, строже порог
        "max_holding_hours": 24 * 5,   # неделя: до 5 торговых дней
        "no_friday_buy": True,   # пятница — день продаж, не покупок
        "late_session_block": True,
        "stop_atr": 2.5, "take_atr": 4.0,   # широкие цели под размах недели
    },
    "month": {
        "title": "🏗 Месячный строй",
        "desc": "долгая позиция на месяц: смотрим на тренд и фундамент, "
                "шумом дня не реагируем, сканируем счёт редко",
        "interval": {"session": 120, "around": 240, "off": 360},
        "conf_min": 70,          # месячная позиция — решение самое серьёзное
        "max_holding_hours": 24 * 31,  # месяц
        "no_friday_buy": False,  # день недели не важен, важен месяц
        "late_session_block": False,   # тейку не надо успеть «сегодня»
        "stop_atr": 3.5, "take_atr": 6.0,   # трендовые цели, не колебания
    },
}


def current_mode() -> str:
    return _mode


def mode_params() -> dict:
    """Параметры активного режима (для main.py: пороги, интервалы, лимиты)."""
    return MODES.get(_mode, MODES["day"])


def set_mode(mode: str) -> dict:
    """Переключить торговый режим (переживает рестарт, пишем в журнал)."""
    global _mode
    if mode not in MODES:
        raise ValueError(f"неизвестный режим: {mode}")
    _mode = mode
    _save_state()
    m = MODES[mode]
    _log_act("switch", f"🎚 режим торговли: {m['title']} — {m['desc']}; "
                       f"порог уверенности {m['conf_min']}, прогон раз в "
                       f"{m['interval']['session']} мин на сессии")
    _enable.set()   # разбудить цикл — новый интервал и параметры сразу
    return status()

_stop = threading.Event()
_wake = threading.Event()
_enable = threading.Event()
_thread: threading.Thread | None = None


def current_risk_level() -> int:
    return _risk_level


def set_risk_level(level: int) -> dict:
    """Сдвинуть шкалу рисков 0..100 (слайдер, переживает рестарт)."""
    global _risk_level
    from . import risk_profile
    lvl = max(risk_profile.MIN_LEVEL, min(risk_profile.MAX_LEVEL, int(level)))
    changed = lvl != _risk_level
    _risk_level = lvl
    _save_state()
    if changed:
        rp = risk_profile.profile(lvl)
        _log_act("switch", f"🎚 шкала рисков → {lvl}/100 «{rp['title']}»: "
                           f"{rp['short']}; порог {rp['conf_min_shift']:+d} к "
                           f"режиму, позиций ≤ {rp['max_positions'] or '∞'}, "
                           f"риск/сделка ×{rp['risk_per_trade_mult']}")
        _enable.set()
    return status()

# --- Журнал действий «что агент делает прямо сейчас» (просьба владельца
# 28.12: «чтобы я понимал, что она работает — нашла позицию, жду покупки,
# ожидаю что-то»). Постоянный: data/agent_activity.jsonl, последние 300. ---
_activity: list[dict] = []
_act_lock = threading.Lock()

# ОШИБКИ — ОТДЕЛЬНЫЙ ЖУРНАЛ (владелец 01.01: «всё, что эксепшен, удали из
# журнала, чтобы не мазолили глаза; сбор и анализ — чёткие и
# структурированные»): ⛔-строки не попадают в журнал действий, копятся
# в data/agent_errors.jsonl (диагностика не теряется — просто не мешает).
_ERR_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_errors.jsonl"


def _is_error_line(kind: str, text: str) -> bool:
    if kind == "error":
        return True
    # GPT-отказы («Merlin упал», «отказал», «не отправляется») — тоже
    # эксепшен-шум, а не действие агента
    return kind == "gpt" and ("упал" in text or "отказал" in text
                              or "не отправляется" in text)


def _log_act(kind: str, text: str) -> None:
    ev = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind,
          "text": text}
    if _is_error_line(kind, text):
        try:
            with open(_ERR_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except OSError:
            pass
        return                    # в журнал действий эксепшены не идут
    with _act_lock:
        _activity.insert(0, ev)
        del _activity[_MAX_ACT:]
    try:
        with open(_ACT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except OSError:
        pass  # журнал не роняет агент


def _load_act() -> None:
    """Загрузить журнал действий; заодно ВЫЧИСТИТЬ старые эксепшен-строки
    (владелец 01.01: «удали из журнала, чтобы не мазолили глаза») —
    они переезжают в agent_errors.jsonl, история не теряется."""
    try:
        lines = _ACT_PATH.read_text(encoding="utf-8").splitlines()
        evs = []
        keep_lines: list[str] = []
        for line in lines[-_MAX_ACT:]:
            try:
                ev = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if _is_error_line(str(ev.get("kind")), str(ev.get("text"))):
                try:   # переезд в файл ошибок — диагностика не теряется
                    with open(_ERR_PATH, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except OSError:
                    pass
                continue
            evs.append(ev)
            keep_lines.append(line)
        if len(keep_lines) != len(lines):
            try:
                _ACT_PATH.write_text(
                    "\n".join(keep_lines) + ("\n" if keep_lines else ""),
                    encoding="utf-8")
            except OSError:
                pass
        evs.reverse()
        with _act_lock:
            _activity.extend(evs)
    except OSError:
        pass


def activity(limit: int = 50) -> list:
    """Последние действия агента — для панели «Журнал действий»."""
    with _act_lock:
        return list(_activity[:max(1, limit)])


_load_act()  # поднять прошлую ленту при старте бэкенда


def set_runner(fn: Callable[[], dict]) -> None:
    """Регистрирует функцию прогона (определена в main.py)."""
    global _runner
    with _lock:
        _runner = fn


def set_auto_executor(fn: Callable[[dict], list]) -> None:
    """Регистрирует исполнителя советов (ордерная логика из main.py)."""
    global _auto_exec
    with _lock:
        _auto_exec = fn


def set_auto(enabled: bool) -> None:
    """Включить/выключить автоторговлю: агент сам исполняет свои советы."""
    global _auto
    changed = _auto != bool(enabled)
    _auto = bool(enabled)
    _save_state()
    # урок 30.12: шесть «ВКЛЮЧЕНА» подряд от повторных кликов мусорят журнал —
    # пишем только реальную смену состояния
    if changed:
        _log_act("switch", "⚡ автоторговля ВКЛЮЧЕНА — советы сами станут ордерами"
                 if _auto else "🛑 автоторговля выключена — агент только советует")
    if _auto:
        _enable.set()  # разбудить цикл, чтобы прогон начался сразу


def _save_state() -> None:
    """Сохранить тумблеры автопилота на диск — переживают рестарт бэкенда.

    Урок 28.12: состояние жило только в памяти, каждый рестарт (допилили
    код — перезапустили) выключал автоторговлю, и владелец замечал это
    только по затихшему журналу."""
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATE_PATH.write_text(json.dumps({
            "enabled": _enabled, "interval_min": _interval_min, "auto": _auto,
            "mode": _mode, "risk_level": _risk_level,
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # журнал/состояние не должны ронять агент


def _restore_state() -> None:
    """При старте поднять сохранённые тумблеры и режим (если файл есть)."""
    global _enabled, _interval_min, _auto, _mode, _risk_level
    try:
        if not _STATE_PATH.exists():
            return
        st = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        _enabled = bool(st.get("enabled"))
        _interval_min = max(0, int(st.get("interval_min") or 0))
        _auto = bool(st.get("auto"))
        m = str(st.get("mode") or "day")
        _mode = m if m in MODES else "day"
        if st.get("risk_level") is None:
            _risk_level = 50
        else:
            _risk_level = max(0, min(100, int(st.get("risk_level"))))
    except (json.JSONDecodeError, OSError, ValueError):
        pass  # битое состояние — стартуем выключенными, это безопасно


def _append_entry(entry: dict) -> None:
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entries: list = []
        if _LOG_PATH.exists():
            try:
                entries = json.loads(_LOG_PATH.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                entries = []
        entries.insert(0, entry)
        # 30.12 (урок владельца: «логи делаем для обучения, копим
        # информацию»): всё, что вылетает из окна 100 записей, НЕ
        # выбрасываем, а складываем в вечный append-архив
        evicted = entries[_MAX_ENTRIES:]
        if evicted:
            with open(_ARCHIVE_PATH, "a", encoding="utf-8") as f:
                for e in reversed(evicted):   # хронологический порядок
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
        _LOG_PATH.write_text(
            json.dumps(entries[:_MAX_ENTRIES], ensure_ascii=False, indent=1),
            encoding="utf-8")
    except OSError:
        pass  # журнал не должен ронять агент


def _ver() -> str:
    """Версия кода для журнала прогонов: берём из main.APP_VERSION без
    циклического импорта (main импортирует agent)."""
    try:
        from .main import APP_VERSION
        return str(APP_VERSION).split(" ")[0]
    except Exception:  # noqa: BLE001 — версия не должна ломать прогон
        return "?"


def _run_once(trigger: str) -> dict | None:
    """Один прогон: вызывает runner и пишет результат в журнал."""
    global _running, _last_run, _last_error
    with _lock:
        if _running or _runner is None:
            return None
        _running = True
    entry: dict = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
                   "trigger": trigger, "advice": [],
                   # ВЕРСИЯ КОДА (30.12, владелец гонял вечер по старой версии
                   # и получал «счёт просмотрен: 3 бумаг» — теперь по журналу
                   # сразу видно, каким кодом написана запись)
                   "ver": _ver()}
    _log_act("run", f"прогон начался ({'автоторговля' if trigger == 'auto' else 'таймер' if trigger == 'timer' else 'вручную'}, "
                    f"{_ver()}) — сканирую счёт, стратегии и новости")
    try:
        result = _runner()
        if isinstance(result, dict):
            entry.update(result)
            # автоторговля: исполняем советы сразу после прогона
            if _auto and _auto_exec is not None and not result.get("error"):
                try:
                    entry["executions"] = _auto_exec(result)
                except Exception as exc:  # noqa: BLE001
                    entry["executions"] = [{"error": str(exc)}]
            # человеческое резюме прогона — в журнал действий
            advs = result.get("advice") or []
            n_buy = sum(1 for a in advs if str(a.get("action", "")).upper() == "BUY")
            n_sell = sum(1 for a in advs if str(a.get("action", "")).upper() == "SELL")
            n_hold = sum(1 for a in advs if str(a.get("action", "")).upper() == "HOLD")
            scan = result.get("scan") or {}
            if scan.get("scanned"):
                _log_act("done", f"скан биржи: {scan['scanned']} бумаг, "
                                 f"по кассе {scan['fit']} — советов {len(advs)}: "
                                 f"КУПИТЬ {n_buy}, ПРОДАТЬ {n_sell}, ДЕРЖАТЬ {n_hold}")
            else:
                _log_act("done", f"счёт просмотрен: {len(advs)} бумаг — "
                                 f"КУПИТЬ {n_buy}, ПРОДАТЬ {n_sell}, ДЕРЖАТЬ {n_hold}")
            # СТАТУС GPT (30.12: «вопросы не уходят, в журнале пусто») —
            # в каждом прогоне видно, подключён ли GPT и почему молчит
            gs = str(result.get("gpt") or "")
            if gs:
                _log_act("gpt", f"🧠 GPT: {gs}")
            cn = str(result.get("cost_note") or "")
            if cn:
                _log_act("skip", f"💡 {cn}")
            # ПОЯСНЕНИЕ ЖУРНАЛА (владелец 30.12: «журнал показывает КУПИТЬ,
            # а Мой счёт пуст — дурит»): совет ≠ покупка. Если активные советы
            # есть, а автоторговля выключена — скажем об этом прямо, чтобы
            # не было ощущения «думает, но молчит».
            if (n_buy or n_sell) and not _auto:
                _log_act("skip", f"⚠ активных советов {n_buy + n_sell}, но автоторговля "
                                 f"ВЫКЛЮЧЕНА — сделки НЕ отправляю (тумблер в шапке)")
            # «ХОЧУ КУПИТЬ» ЯВНО (30.12, владелец: «почему не пишет — хочу
            # купить такую-то акцию и не купил, потому то»): каждая идея
            # BUY из прогона — отдельной строкой с причиной отказа.
            for a in advs:
                if str(a.get("action", "")).upper() != "BUY":
                    continue
                t = str(a.get("ticker") or "?")
                conf = a.get("confidence")
                if _auto:
                    continue   # при включённой автоторговле причину скажет exec-строка
                _log_act("want", f"💡 хочу купить {t} (уверенность {conf}%) — "
                                 f"НЕ куплю: автоторговля выключена")
            # каждая попытка исполнения — отдельной строкой журнала
            for ex in (entry.get("executions") or []):
                t = str(ex.get("ticker") or "")
                a = str(ex.get("action") or "")
                if ex.get("skipped"):
                    _log_act("skip", f"⏭ {t} {a}: предохранитель — {ex['skipped']}")
                elif ex.get("error"):
                    _log_act("error", f"⛔ {t} {a}: ошибка — {ex['error']}")
                elif ex.get("orders"):
                    orders = ex["orders"]
                    _log_act("exec", f"✅ {t} {a}: заявка отправлена ({len(orders)} шт.)")
        _last_error = None
    except Exception as exc:  # noqa: BLE001 — ошибка прогона не убивает цикл
        entry["error"] = str(exc)
        _last_error = str(exc)
        _log_act("error", f"⛔ прогон упал: {exc}")
    finally:
        with _lock:
            _running = False
            _last_run = entry["ts"]
    _append_entry(entry)
    return entry


def _adaptive_interval() -> int:
    """Интервал (мин), который агент выбирает сам — по часам МСК и режиму.

    База (режим day): открытый рынок (будни 10:00–18:40 МСК) — 5 мин,
    вокруг открытия/закрытия — 15 мин, вечер/ночь/выходные — 60 мин.
    Режимы week/month сканируют счёт реже (см. MODES[..]['interval']):
    недельному свингу и месячному строю шум 5-минутных прогонов не нужен.
    """
    msk = datetime.now(timezone.utc) + timedelta(hours=3)
    wd, hm = msk.weekday(), msk.hour * 100 + msk.minute
    iv = mode_params()["interval"]
    if wd >= 5:                       # сб/вс
        return iv["off"]
    if 1000 <= hm < 1840:             # торговая сессия
        return iv["session"]
    if 900 <= hm < 1930:              # утро перед открытием / вечер после
        return iv["around"]
    return iv["off"]


def _effective_interval() -> int:
    """Сколько минут реально ждать до следующего прогона.

    Ручной интервал (interval_min>0) сильнее режима; по умолчанию —
    адаптивный по режиму. В автоторговле раньше был жёсткий 5 мин —
    теперь интервал диктует режим (day=5, week=30, month=120 на сессии).
    Исключение — конвейер day-режима в автоторговле: большой прогон каждый
    раз, после него отдых rest_min (владелец 01.01).
    """
    if _interval_min > 0:
        return max(1, _interval_min)
    if _auto and mode_params().get("full_scan_every_run"):
        return max(1, int(mode_params().get("rest_min") or 1))
    return _adaptive_interval()


def auto_enabled() -> bool:
    """Включена ли автоторговля (для main._agent_cycle: конвейер day-режима)."""
    return _auto


def _loop() -> None:
    global _was_alive
    while not _stop.is_set():
        # пока выключен (ни таймер, ни автоторговля) — спим на коротком таймауте
        if not _enabled and not _auto:
            if _was_alive:
                _was_alive = False
                _log_act("stop", "😴 тумблеры выключены — агент спит (сделок не будет)")
            if _enable.wait(timeout=1.0):
                _enable.clear()
            continue
        if not _was_alive:
            _was_alive = True
            _log_act("start", "▶ агент проснулся — тумблеры включены, начинаю работу")
        is_auto = _auto
        t0 = time.time()
        _run_once("auto" if is_auto else "timer")
        duration = time.time() - t0
        # КОНВЕЙЕР day-режима (владелец 01.01: «большой прогон каждые 5 минут,
        # закончил — и снова большой прогон; между прогонами 1 минута отдыха»):
        # такт 5 минут от СТАРТА прогона, но не меньше rest_min после его конца
        mp = mode_params()
        if is_auto and mp.get("full_scan_every_run"):
            rest = max(int(mp.get("rest_min") or 1), 1)
            interval = max(rest, int(mp.get("period_min") or 5)
                           - int(duration // 60))
        else:
            # в автоторговле смотрим рынок чаще: каждые 5 минут;
            # interval_min=0 — агент сам выбирает интервал по активности рынка
            interval = _effective_interval()
        nxt = (datetime.now() + timedelta(minutes=interval)).strftime("%H:%M")
        _log_act("wait", f"⏳ всё посчитано, жду {interval} мин — следующий "
                         f"{'большой ' if is_auto and mp.get('full_scan_every_run') else ''}"
                         f"прогон ~{nxt} МСК")
        deadline = time.time() + interval * 60
        while not _stop.is_set() and time.time() < deadline and not _wake.is_set():
            time.sleep(1.0)
        _wake.clear()


def start() -> None:
    """Запустить фоновый поток (идемпотентно). Поднимает сохранённые тумблеры."""
    global _thread
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _restore_state()
        _thread = threading.Thread(target=_loop, name="agent-loop", daemon=True)
        _thread.start()


def stop() -> None:
    _stop.set()
    _wake.set()
    _enable.set()


def run_now() -> dict:
    """Разовый прогон: если цикл спит — будим, иначе отдельный поток."""
    if _running:
        return {"started": False, "reason": "прогон уже идёт"}
    if _thread is not None and _thread.is_alive() and (_enabled or _auto):
        _wake.set()
        _log_act("wake", "👆 разовый прогон по кнопке — не жду таймера")
        return {"started": True, "reason": "таймер"}
    _log_act("wake", "👆 разовый прогон по кнопке (цикл спит)")
    threading.Thread(target=_run_once, args=("manual",),
                     name="agent-once", daemon=True).start()
    return {"started": True, "reason": "manual"}


def schedule(enabled: bool, interval_min: int = 0) -> dict:
    """Включить/выключить таймер.

    interval_min=0 (по умолчанию) — агент сам определяет интервал по активности
    рынка (чаще на сессии, реже ночью). Положительное число — фиксированный.
    """
    global _enabled, _interval_min
    prev = (_enabled, _interval_min)
    _interval_min = max(0, int(interval_min)) if interval_min > 0 else 0
    _enabled = bool(enabled)
    _save_state()
    if (_enabled, _interval_min) != prev:   # лог только при реальной смене
        _log_act("switch", "⏱ таймер включён (адаптивный интервал: сессия 5 мин, ночь 60 мин)"
                 if _enabled else "⏸ таймер выключен")
    if _enabled:
        _enable.set()  # разбудить цикл, чтобы прогон начался сразу
    return status()


# ===== ХОД ПРОГОНА ПО ЭТАПАМ (01.01, владелец: «этап такой-то, готовность
# 50% из 100% — чтобы было видно, что работает, а не висит») =====
# Линейка этапов одного прогона: runner (main._agent_cycle) отмечает
# начало/конец каждого, status() отдаёт текущее состояние фронту.
STAGES: list[tuple[str, str]] = [
    ("wallet", "Счёт и рынок"),      # портфель, режим рынка
    ("news", "Новости и GPT-тон"),   # ленты новостей, тон рынка от GPT
    ("scan", "Скан биржи"),          # весь рынок, конус по каждой бумаге
    ("funnel", "Сборка воронки"),    # кандидаты по карману, отсеяные с причинами
    ("advice", "Анализ кандидатов"), # свечи+новости+LLM+GPT по каждому
    ("positions", "Анализ позиций"), # что уже в портфеле — держать/продать
    ("finish", "Журнал и трейс"),    # запись прогона, разбор новостей в фоне
]

_progress: dict = {}                # {"ts", "stages": {key: {...}}}
_progress_lock = threading.Lock()


def stage_reset() -> None:
    with _progress_lock:
        _progress.clear()
        _progress["ts"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _progress["stages"] = {k: {"title": t, "status": "wait", "note": "",
                                   "started": None, "done": None}
                               for k, t in STAGES}


def _stage_set(key: str, st: str, note: str = "") -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with _progress_lock:
        stages = _progress.setdefault(
            "stages", {k: {"title": t, "status": "wait", "note": "",
                           "started": None, "done": None} for k, t in STAGES})
        if not _progress.get("ts"):
            _progress["ts"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        row = stages.setdefault(key, {"title": dict(STAGES).get(key, key),
                                      "status": "wait", "note": "",
                                      "started": None, "done": None})
        row["status"] = st
        if note:
            row["note"] = note[:160]
        if st == "run" and not row.get("started"):
            row["started"] = now
        if st in ("done", "error"):
            row["done"] = now


def stage_start(key: str, note: str = "") -> None:
    _stage_set(key, "run", note)


def stage_done(key: str, note: str = "") -> None:
    _stage_set(key, "done", note)


def stage_fail(key: str, note: str = "") -> None:
    _stage_set(key, "error", note)


def stage_note(key: str, note: str) -> None:
    """Дописать деталь к уже завершённому этапу (статус не меняется):
    так фоновые хвосты прогона (разбор новостей) видны на своей строке."""
    with _progress_lock:
        prev = (_progress.get("stages") or {}).get(key, {}).get("note", "")
    merged = f"{prev} · {note}" if prev and prev != note else note
    st = (( _progress.get("stages") or {}).get(key) or {}).get("status") or "done"
    _stage_set(key, st if st != "wait" else "done", merged)


def progress_status() -> dict:
    """Снимок хода прогона: список этапов со статусами + % готовности.

    Готовность = доля ЗАВЕРШЁННЫХ этапов; идущий этап не добирает проценты,
    зато виден с секундами — «Анализ кандидатов: идёт, 43 с»."""
    with _progress_lock:
        stages = [dict(_progress["stages"][k], key=k)
                  for k, _ in STAGES if k in _progress.get("stages", {})]
        ts = _progress.get("ts", "")
    if not stages:
        return {"ts": "", "percent": 0, "running": False, "stages": []}
    done_n = sum(1 for s in stages if s["status"] == "done")
    running = any(s["status"] == "run" for s in stages)
    return {"ts": ts, "percent": round(done_n * 100.0 / len(stages)),
            "running": running, "stages": stages}


def status() -> dict:
    mp = MODES.get(_mode, MODES["day"])
    from . import risk_profile
    out = {
        "enabled": _enabled,
        "interval_min": _interval_min,
        "adaptive": _interval_min == 0,
        "effective_interval_min": _effective_interval(),
        "running": _running,
        "auto": _auto,
        "last_run": _last_run,
        "last_error": _last_error,
        "mode": _mode,
        "mode_title": mp["title"],
        "mode_desc": mp["desc"],
        "mode_conf_min": mp["conf_min"],
        "mode_max_holding_hours": mp["max_holding_hours"],
        "modes": {k: {"title": v["title"], "desc": v["desc"],
                      "conf_min": v["conf_min"],
                      "session_interval": v["interval"]["session"],
                      "max_holding_hours": v["max_holding_hours"]}
                  for k, v in MODES.items()},
    }
    # ХОД ПРОГОНА (01.01, владелец: «чтобы было видно, что работает,
    # а не висит»): этапы воронки с процентом готовности
    out["progress"] = progress_status()
    # ШКАЛА РИСКОВ (31.12): слайдер 0..100 + эффективный профиль предохранителей
    try:
        out["risk_level"] = _risk_level
        out["risk"] = risk_profile.profile(_risk_level)
    except Exception:  # noqa: BLE001 — статус не должен падать на шкале
        pass
    return out


def history(limit: int = 20) -> list:
    try:
        if _LOG_PATH.exists():
            entries = json.loads(_LOG_PATH.read_text(encoding="utf-8"))
            return entries[:max(1, limit)]
    except (json.JSONDecodeError, OSError):
        pass
    return []


def clear_history() -> dict:
    """Очистить журнал прогонов (сделки в БД не трогаем).

    30.12: НЕ unlink — сначала всё содержимое уходит в вечный архив
    agent_log_archive.jsonl («логи для обучения, копим информацию»)."""
    try:
        if _LOG_PATH.exists():
            try:
                entries = json.loads(_LOG_PATH.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                entries = []
            if entries:
                with open(_ARCHIVE_PATH, "a", encoding="utf-8") as f:
                    for e in reversed(entries):   # хронологический порядок
                        f.write(json.dumps(e, ensure_ascii=False) + "\n")
        _LOG_PATH.write_text("[]", encoding="utf-8")
        return {"ok": True}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
