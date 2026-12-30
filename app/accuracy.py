"""Ежедневный пересчёт «точность модели» (30.12, владелец: «точность модели
и журнал прогонов пересчитывай каждый день… или лучше от сделок — подумай
как лучше обновлять, чтобы картина была точнее»).

Решение — картина собирается из ТРЁХ источников, у каждого своя роль:
- СДЕЛКИ (agent_trades) — истина в последней инстанции. Только реально
  закрытые сделки (pnl посчитан) дают честный винрейт: комиссии и
  проскальзывание там уже вычтены. Это главная метрика.
- СОВЕТЫ (llm_answers) — гипотетический винрейт: как сработали бы советы,
  до сделки не дошедшие (агент выключен, предохранитель, GPT-гейт).
- ПРОГНОЗЫ (forecast_journal) — точность прогнозных панелей 5/15 дней.

Пересчёт: автоматически КАЖДЫЙ ДЕНЬ в 09:40 МСК (до открытия сессии) и один
раз при старте бэкенда. Снапшот за дату — один: вечерние прогоны обновляют
сегодняшнюю запись (как выжимка в проекте 16), история копится в
data/accuracy_daily.jsonl и доступна через GET /api/accuracy.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .database import agent_trades_summary
from .evaluator import llm_winrate_summary

_PATH = Path(__file__).resolve().parent.parent / "data" / "accuracy_daily.jsonl"
_MSK = timezone(timedelta(hours=3))
_RECALC_AT = "09:40"   # каждый день до открытия сессии

_lock = threading.Lock()
_thread: threading.Thread | None = None


def _today() -> str:
    return datetime.now(_MSK).strftime("%Y-%m-%d")


def recalc(db_path: str, conn_factory: Callable[[str], object] | None = None) -> dict:
    """Пересчитать картину точности и обновить снапшот за сегодня.

    conn_factory — как открыть соединение (в main.py это create_connection);
    по умолчанию app.database.create_connection. Ошибка одного источника не
    роняет пересчёт — поле просто не заполнится.
    """
    if conn_factory is None:
        from .database import create_connection as conn_factory
    record: dict = {"date": _today(), "ts": datetime.now(_MSK).strftime("%H:%M:%S")}
    try:
        conn = conn_factory(db_path)
        if conn is not None:
            try:
                # 1) СДЕЛКИ — главная метрика: только закрытые (pnl != None)
                cur = conn.execute(
                    "SELECT COUNT(*), "
                    "COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), 0), "
                    "COALESCE(SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END), 0), "
                    "COALESCE(SUM(pnl), 0), COALESCE(SUM(commission), 0) "
                    "FROM agent_trades WHERE pnl IS NOT NULL")
                n, w, l, pnl, comm = cur.fetchone() or (0, 0, 0, 0.0, 0.0)
                w, l = int(w), int(l)
                record["trades"] = {
                    "closed": int(n), "wins": w, "losses": l,
                    "win_rate": round(w / (w + l) * 100, 1) if w + l else None,
                    "net_pnl": round(float(pnl or 0), 2),
                    "commissions": round(float(comm or 0), 2),
                }
                # 2) СОВЕТЫ LLM — гипотетический винрейт разметенных сигналов
                try:
                    record["advice"] = llm_winrate_summary(conn)
                except Exception:  # noqa: BLE001
                    record["advice"] = {}
                # 3) ПРОГНОЗЫ 5/15 дней — точность журнала прогнозов
                try:
                    from .forecast_journal import accuracy
                    record["forecast"] = accuracy(conn)
                except Exception:  # noqa: BLE001
                    record["forecast"] = {}
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 — пересчёт не должен ронять бэкенд
        record["error"] = str(exc)[:200]
    _upsert_today(record)
    return record


def _upsert_today(record: dict) -> None:
    """Снапшот один на дату: вечерние пересчёты ОБНОВЛЯЮТ сегодняшнюю запись."""
    with _lock:
        lines: list[dict] = []
        try:
            if _PATH.exists():
                for ln in _PATH.read_text(encoding="utf-8").splitlines():
                    try:
                        lines.append(json.loads(ln))
                    except (json.JSONDecodeError, ValueError):
                        continue
        except OSError:
            pass
        lines = [r for r in lines if r.get("date") != record.get("date")]
        lines.append(record)
        lines.sort(key=lambda r: str(r.get("date")))
        try:
            _PATH.parent.mkdir(parents=True, exist_ok=True)
            _PATH.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in lines) + "\n",
                encoding="utf-8")
        except OSError:
            pass  # снапшот не должен ронять бэкенд


def history(limit: int = 60) -> list[dict]:
    """История снапшотов по дням (старые -> новые)."""
    with _lock:
        try:
            if not _PATH.exists():
                return []
            lines = _PATH.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
    out: list[dict] = []
    for ln in lines[-max(1, limit):]:
        try:
            out.append(json.loads(ln))
        except (json.JSONDecodeError, ValueError):
            continue
    return out


def _seconds_until_next_recalc() -> float:
    """Сколько ждать до ближайшего 09:40 МСК."""
    now = datetime.now(_MSK)
    h, m = (int(x) for x in _RECALC_AT.split(":"))
    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(5.0, (target - now).total_seconds())


def _loop(db_path_getter: Callable[[], str]) -> None:
    while True:
        time.sleep(_seconds_until_next_recalc())
        try:
            recalc(db_path_getter())
        except Exception:  # noqa: BLE001 — поток живёт вечно
            continue


def start(db_path_getter: Callable[[], str]) -> None:
    """Запустить дневной поток пересчёта (идемпотентно) + сразу пересчитать."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _thread = threading.Thread(target=_loop, name="accuracy-daily",
                               args=(db_path_getter,), daemon=True)
    _thread.start()
