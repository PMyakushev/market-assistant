"""Самообучение модели: уроки по сделкам + собственный меморандум правил.

Владелец 30.12: «ЛЛМ учится? Промты и инструкцию для себя пишет, оптимизирует?
Как сделать, чтобы она работала над собой?» — теперь модель ПОСЛЕ закрытых
сделок сама пишет уроки (что поняла о бумагах/своих ошибках) и раз в сутки
обновляет свой меморандум правил, который подмешивается в её системный промпт.
Это обучение КОНТЕКСТОМ (память), не весами — но именно так торговец-человек
и учится: записал вывод в блокнот, прочитал перед следующей сделкой.

Файлы: data/agent_lessons.json (уроки + меморандум), переживает рестарт,
едет в гит — разбираем вместе.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable

from .llm_client import chat, extract_json, LLMError

_LESSONS_PATH = Path(__file__).resolve().parent.parent / "data" / "agent_lessons.json"
_MEMO_TTL_H = 20          # обновлять меморандум раз в ~сутки
_MAX_LESSONS = 24         # держим последние, старые вытесняются
_LESSON_LEN = 160         # урок — одна короткая мысль
_MEMO_LEN = 700           # меморандум — короткий, промпт не раздуваем

_LEARN_SCHEMA = {
    "type": "object",
    "properties": {
        "lessons": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 5,
            "description": "Каждый урок — одна мысль до 140 знаков: что понял "
                           "о своих ошибках или о поведении конкретных бумаг",
        },
        "memo": {"type": "string",
                 "description": "Меморандум правил торговли до 600 знаков — "
                                "чем ты будешь руководствоваться дальше"},
    },
    "required": ["lessons", "memo"],
}


def _load() -> dict:
    try:
        j = json.loads(_LESSONS_PATH.read_text(encoding="utf-8"))
        if isinstance(j, dict):
            j.setdefault("lessons", [])
            j.setdefault("memo", "")
            j.setdefault("memo_ts", 0.0)
            j.setdefault("trades_seen", 0)
            return j
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    return {"lessons": [], "memo": "", "memo_ts": 0.0, "trades_seen": 0}


def _save(st: dict) -> None:
    try:
        _LESSONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _LESSONS_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
    except OSError:
        pass  # самообучение не роняет агента


def lessons_for(ticker: str | None = None, limit: int = 4) -> list[str]:
    """Уроки для промпта: по этой бумаге + общие (самые свежие)."""
    st = _load()
    tk = str(ticker or "").upper()
    mine = [l["text"] for l in st["lessons"]
            if tk and l.get("ticker") == tk]
    general = [l["text"] for l in st["lessons"] if not l.get("ticker")]
    return (mine + general)[:max(1, limit)]


def memo_text() -> str:
    """Текущий меморандум правил (пишется моделью самой, ≤600 знаков)."""
    return str(_load().get("memo") or "")


def memo_block() -> str:
    """Блок для системного промпта: правила, по которым модель торгует."""
    m = memo_text().strip()
    return f"\n\nТВОИ ПРАВИЛА (меморандум, сам себя перечитывай):\n{m}" if m else ""


def needs_update(closed_trades: int) -> bool:
    """Пора учиться: сутки прошли ИЛИ появилось ≥5 новых закрытых сделок."""
    st = _load()
    seen = int(st.get("trades_seen") or 0)
    stale = time.time() - float(st.get("memo_ts") or 0) > _MEMO_TTL_H * 3600
    if stale and closed_trades != seen:
        return True
    return closed_trades - seen >= 5


def self_improve(closed_trades_rows: list[tuple], ask: Callable[..., str] = chat) -> dict:
    """Один акт самообучения: сделки → уроки → обновлённый меморандум.

    closed_trades_rows: последние закрытые сделки
        (ts, ticker, action, pnl, reason) — pnl реализованный, не None.
    """
    st = _load()
    prev_lessons = [l.get("text", "") for l in st["lessons"][-8:]]
    trades_txt = "\n".join(
        f"{ts} {tk} {act} PnL {pnl:+.0f}₽ — {str(rs)[:110]}"
        for ts, tk, act, pnl, rs in closed_trades_rows[:40])
    prompt = (
        "Ты торговый агент, ведёшь свой блокнот самосовершенствования.\n"
        "Ниже твои последние закрытые сделки и твои прошлые уроки.\n"
        "1) Напиши 3–5 НОВЫХ уроков (одна мысль до 140 знаков каждый): "
        "что ты понял о своих ошибках или о поведении конкретных бумаг. "
        "Не повторяй прошлые уроки другими словами.\n"
        "2) Обнови свой меморандум правил торговли (до 600 знаков) — "
        "им руководствуются твои будущие решения. Учитывай уроки, "
        "включая прошлые: что оставить, что переформулировать.\n\n"
        f"ПРОШЛЫЕ УРОКИ:\n" + ("\n".join(prev_lessons) or "—") +
        "\n\nСДЕЛКИ:\n" + (trades_txt or "закрытых сделок пока нет"))
    try:
        raw = ask("Ты дисциплинированный торговый агент.", prompt,
                  fmt=_LEARN_SCHEMA)
        dec = extract_json(raw)
    except LLMError as exc:
        return {"ok": False, "error": f"LLM недоступна ({exc}) — попробует позже"}
    except Exception as exc:  # noqa: BLE001 — кривой ответ не роняет агента
        return {"ok": False, "error": str(exc)[:120]}
    new_lessons: list[dict] = []
    for txt in (dec.get("lessons") or [])[:5]:
        t = str(txt).strip()
        if 10 <= len(t) <= _LESSON_LEN:
            new_lessons.append({"ts": time.strftime("%Y-%m-%d %H:%M"),
                                "ticker": "", "text": t})
    memo = str(dec.get("memo") or "").strip()[:_MEMO_LEN]
    if not new_lessons and not memo:
        return {"ok": False, "error": "модель вернула пустой разбор"}
    st["lessons"] = (st["lessons"] + new_lessons)[-_MAX_LESSONS:]
    if memo:
        st["memo"] = memo
        st["memo_ts"] = time.time()
    st["trades_seen"] = len(closed_trades_rows)
    st["updated"] = time.strftime("%Y-%m-%d %H:%M")
    _save(st)
    return {"ok": True, "lessons": len(new_lessons),
            "memo": bool(memo)}
