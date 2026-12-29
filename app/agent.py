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

_stop = threading.Event()
_wake = threading.Event()
_enable = threading.Event()
_thread: threading.Thread | None = None

# --- Журнал действий «что агент делает прямо сейчас» (просьба владельца
# 28.12: «чтобы я понимал, что она работает — нашла позицию, жду покупки,
# ожидаю что-то»). Постоянный: data/agent_activity.jsonl, последние 300. ---
_activity: list[dict] = []
_act_lock = threading.Lock()


def _log_act(kind: str, text: str) -> None:
    ev = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind,
          "text": text}
    with _act_lock:
        _activity.insert(0, ev)
        del _activity[_MAX_ACT:]
    try:
        with open(_ACT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except OSError:
        pass  # журнал не роняет агент


def _load_act() -> None:
    try:
        lines = _ACT_PATH.read_text(encoding="utf-8").splitlines()
        evs = []
        for line in lines[-_MAX_ACT:]:
            try:
                evs.append(json.loads(line))
            except (json.JSONDecodeError, ValueError):
                continue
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
    _auto = bool(enabled)
    _save_state()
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
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # журнал/состояние не должны ронять агент


def _restore_state() -> None:
    """При старте поднять сохранённые тумблеры (если файл есть)."""
    global _enabled, _interval_min, _auto
    try:
        if not _STATE_PATH.exists():
            return
        st = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        _enabled = bool(st.get("enabled"))
        _interval_min = max(0, int(st.get("interval_min") or 0))
        _auto = bool(st.get("auto"))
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
        _LOG_PATH.write_text(
            json.dumps(entries[:_MAX_ENTRIES], ensure_ascii=False, indent=1),
            encoding="utf-8")
    except OSError:
        pass  # журнал не должен ронять агент


def _run_once(trigger: str) -> dict | None:
    """Один прогон: вызывает runner и пишет результат в журнал."""
    global _running, _last_run, _last_error
    with _lock:
        if _running or _runner is None:
            return None
        _running = True
    entry: dict = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
                   "trigger": trigger, "advice": []}
    _log_act("run", f"прогон начался ({'автоторговля' if trigger == 'auto' else 'таймер' if trigger == 'timer' else 'вручную'}) — сканирую счёт, стратегии и новости")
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
            _log_act("done", f"счёт просмотрен: {len(advs)} бумаг — "
                             f"КУПИТЬ {n_buy}, ПРОДАТЬ {n_sell}, ДЕРЖАТЬ {n_hold}")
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
    """Интервал (мин), который агент выбирает сам — по часам МСК.

    Открытый рынок (будни 10:00–18:40 МСК)  — 5 мин: свечи и новости живые.
    Вокруг открытия/закрытия (09:00–10:00 и 18:40–19:30) — 15 мин.
    Вечер/ночь/выходные — 60 мин: рынок закрыт, экономим прогон.
    """
    msk = datetime.now(timezone.utc) + timedelta(hours=3)
    wd, hm = msk.weekday(), msk.hour * 100 + msk.minute
    if wd >= 5:                       # сб/вс
        return 60
    if 1000 <= hm < 1840:             # торговая сессия
        return 5
    if 900 <= hm < 1930:              # утро перед открытием / вечер после
        return 15
    return 60


def _effective_interval() -> int:
    """Сколько минут реально ждать до следующего прогона."""
    if _auto:
        return 5
    if _interval_min == 0:            # 0 = «сам определяет»
        return _adaptive_interval()
    return max(1, _interval_min)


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
        _run_once("auto" if _auto else "timer")
        # в автоторговле смотрим рынок чаще: каждые 5 минут;
        # interval_min=0 — агент сам выбирает интервал по активности рынка
        interval = _effective_interval()
        nxt = (datetime.now() + timedelta(minutes=interval)).strftime("%H:%M")
        _log_act("wait", f"⏳ всё посчитано, жду {interval} мин — следующий прогон ~{nxt} МСК")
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
    _interval_min = max(0, int(interval_min)) if interval_min > 0 else 0
    _enabled = bool(enabled)
    _save_state()
    _log_act("switch", "⏱ таймер включён (адаптивный интервал: сессия 5 мин, ночь 60 мин)"
             if _enabled else "⏸ таймер выключен")
    if _enabled:
        _enable.set()  # разбудить цикл, чтобы прогон начался сразу
    return status()


def status() -> dict:
    return {
        "enabled": _enabled,
        "interval_min": _interval_min,
        "adaptive": _interval_min == 0,
        "effective_interval_min": _effective_interval(),
        "running": _running,
        "auto": _auto,
        "last_run": _last_run,
        "last_error": _last_error,
    }


def history(limit: int = 20) -> list:
    try:
        if _LOG_PATH.exists():
            entries = json.loads(_LOG_PATH.read_text(encoding="utf-8"))
            return entries[:max(1, limit)]
    except (json.JSONDecodeError, OSError):
        pass
    return []


def clear_history() -> dict:
    """Очистить журнал прогонов (сделки в БД не трогаем)."""
    try:
        _LOG_PATH.unlink(missing_ok=True)
        return {"ok": True}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
