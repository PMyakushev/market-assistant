"""Заливка истории свечей за 3 года по ВСЕЙ бирже в копилку market_candles.

Просьба владельца 30.12: «Давай все таки всю историю скачаем за 3 года по
каждому тикеру и будем её всё анализировать при прогоне». Один тикер ≈ 750
дневных свечей, ~2500 тикеров ≈ 1.9 млн строк (150–200 МБ) — в 2 ГБ влезает
с запасом, как владелец и прикинул.

Как работает:
- фоновый поток идёт по списку тикеров (весь ликвидный рынок) и через
  collect_history (куски по 350 дней) тянет историю, складывая в копилку;
- ход медленный и вежливый: пауза между тикерами, чтобы не выесть лимиты
  T-Invest API на торговых запросах;
- ДОЛИВАЕТ, а не переписывает: upsert по (тикер, дата) — дублей нет, а
  прерванная заливка продолжается с места (прогресс в
  data/candles_backfill.json, переживает рестарт);
- при ошибке по тикеру — в errors и дальше, заливка не падает.

Запуск: POST /api/candles/backfill/start (кнопка в Настройках → «Накопление
данных»), статус: GET /api/candles/backfill, стоп: POST .../stop.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

_STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "candles_backfill.json"

_lock = threading.Lock()
_stop = threading.Event()
_thread: threading.Thread | None = None
_state: dict = {
    "running": False, "total": 0, "done": 0, "candles": 0, "failed": 0,
    "current": "", "started": "", "finished": "", "errors": [],
    "skipped_done": 0,
}
# тикеры, залитые в прошлые прогоны (резюм): читаем/пишем в файл состояния
_done_set: set[str] = set()


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _save_state() -> None:
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            payload = {"state": {k: v for k, v in _state.items() if k != "running"},
                       "done": sorted(_done_set)}
        _STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # прогресс-файл не должен ронять заливку


def _load_state() -> None:
    """Прогресс прошлых прогонов: тикеры, уже залитые до конца, не тянем заново."""
    global _done_set
    try:
        if not _STATE_PATH.exists():
            return
        data = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        _done_set = {str(t).upper() for t in (data.get("done") or [])}
        st = data.get("state") or {}
        _state["candles"] = int(st.get("candles") or 0)
    except (json.JSONDecodeError, OSError, ValueError, AttributeError):
        pass  # битый файл — начинаем с чистого листа, это безопасно


_load_state()


def status() -> dict:
    with _lock:
        return dict(_state)


def stop() -> dict:
    """Остановить заливку (мягко: текущий тикер допишется, следующие нет)."""
    _stop.set()
    return status()


def start(get_tickers: Callable[[], list[str]],
          fetch_store: Callable[[str], dict],
          throttle_s: float = 0.3) -> dict:
    """Запустить заливку в фоне. get_tickers() — весь рынок; fetch_store(t)
    — залить один тикер в копилку (в main.py). Повторный запуск, пока идёт,
    игнорируется."""
    global _thread
    with _lock:
        if _state["running"]:
            return {**_state, "started": False, "reason": "заливка уже идёт"}
        _state["running"] = True
        _state.update(total=0, done=0, failed=0, current="",
                      started=_now_str(), finished="", errors=[],
                      skipped_done=len(_done_set))
    _stop.clear()
    _thread = threading.Thread(target=_run, name="candles-backfill",
                               args=(get_tickers, fetch_store, throttle_s),
                               daemon=True)
    _thread.start()
    return {**_state, "started": True}


def _run(get_tickers: Callable[[], list[str]],
         fetch_store: Callable[[str], dict],
         throttle_s: float) -> None:
    try:
        try:
            tickers = [t.upper().strip() for t in (get_tickers() or []) if t.strip()]
        except Exception as exc:  # noqa: BLE001 — справочник мог не ответить
            with _lock:
                _state["errors"].append(f"справочник: {exc}")
                _state["errors"] = _state["errors"][-20:]
            tickers = []
        with _lock:
            _state["total"] = len(tickers)
        for i, t in enumerate(tickers):
            if _stop.is_set():
                break
            if t in _done_set:          # резюм: уже залит в прошлый раз
                with _lock:
                    _state["done"] += 1
                    _state["skipped_done"] += 1
                continue
            with _lock:
                _state["current"] = f"{t} ({i + 1}/{len(tickers)})"
            try:
                res = fetch_store(t) or {}
                n = int(res.get("candles") or 0)
                with _lock:
                    _state["done"] += 1
                    _state["candles"] += n
                if n > 0:
                    _done_set.add(t)
            except Exception as exc:  # noqa: BLE001 — тикер не роняет заливку
                with _lock:
                    _state["failed"] += 1
                    _state["errors"].append(f"{t}: {str(exc)[:120]}")
                    _state["errors"] = _state["errors"][-20:]
            if i % 10 == 0:
                _save_state()
            if not _stop.wait(throttle_s):
                continue
            break
    finally:
        with _lock:
            _state["running"] = False
            _state["finished"] = _now_str()
            _state["current"] = ""
        _save_state()
