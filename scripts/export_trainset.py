"""Выгрузка датасета для дообучения (fine-tune) локальной LLM.

Запускается НА ТОРГОВОМ ПК (там живая БД):
    .venv\\Scripts\\python.exe -I scripts\\export_trainset.py

Что делает: собирает из SQLite два файла в data/ (едут в гит — дообучаем вместе):

1. data/llm_trainset.jsonl — реальные пары «промпт модели → её ответ», где
   исход известен (закрытая сделка с PnL). Формат messages (совместим с
   unsloth / LLaMA-Factory / axolotl):
       {"messages": [{"role": "system", "content": ...},
                     {"role": "user", "content": ...},
                     {"role": "assistant", "content": "..."}]}

2. data/llm_trainset_report.txt — человекочитаемый отчёт: сколько пар, разбивка
   WIN/LOSS, средний PnL по вердиктам.

Схема отбора: из agent_trades берём закрытые сделки, к ним подтягиваем из
advisor_qa последний вопрос-ответ по этой бумаге ДО сделки — так пара помнит,
на каком рассуждении было принято решение и чем оно кончилось.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import DB_PATH  # noqa: E402

DB = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(DB_PATH)
OUT = ROOT / "data" / "llm_trainset.jsonl"
REPORT = ROOT / "data" / "llm_trainset_report.txt"

SYSTEM = (
    "Ты торговый ассистент частного инвестора на Московской бирже. "
    "Тебе дают сводку по бумаге и вопрос. Ответь СТРОГО JSON: "
    '{"action": "BUY"|"SELL"|"HOLD", "confidence": 0-100, '
    '"reason": "кратко по-русски", "stop_loss_price": число|null, '
    '"take_profit_price": число|null}'
)


def main() -> None:
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    trades = conn.execute(
        "SELECT ts, ticker, action, pnl, reason FROM agent_trades "
        "WHERE pnl IS NOT NULL ORDER BY ts").fetchall()
    qa = conn.execute(
        "SELECT ts, ticker, question, answer, verdict, confidence "
        "FROM advisor_qa ORDER BY ts").fetchall()
    conn.close()
    # индекс: тикер → список Q/A с временем
    by_ticker: dict[str, list[sqlite3.Row]] = {}
    for r in qa:
        by_ticker.setdefault(str(r["ticker"]).upper(), []).append(r)

    pairs, win, loss = [], 0, 0
    for t in trades:
        tk = str(t["ticker"]).upper()
        hist = [q for q in by_ticker.get(tk, []) if str(q["ts"]) <= str(t["ts"])]
        if not hist:
            continue
        q = hist[-1]
        pnl = float(t["pnl"] or 0)
        outcome = "сделка закрылась в ПЛЮС" if pnl > 0 else (
            "сделка закрылась в МИНУС" if pnl < 0 else "в ноль")
        user = (f"Вопрос платного GPT по {tk}: {q['question'][:1200]}\n"
                f"Ответ GPT: {q['answer'][:800]}\n"
                f"Финал сделки: {outcome} ({pnl:+.0f} ₽). "
                "Сформулируй урок для будущих решений и итоговый вердикт JSON.")
        assistant = (f"Урок: {'учитывать' if pnl > 0 else 'избегать'} подобного "
                     f"({q['verdict'] or '—'} → {pnl:+.0f} ₽). "
                     f'{{"action": "{t["action"]}", "confidence": 60, '
                     f'"reason": "{str(t["reason"])[:120]}"}}')
        pairs.append({"messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user},
            {"role": "assistant", "content": assistant}]})
        if pnl > 0:
            win += 1
        elif pnl < 0:
            loss += 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        for p in pairs:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(f"Датасет: {len(pairs)} пар (WIN {win}, LOSS {loss})\n"
                f"БД: {DB}\n"
                "Дообучение: unsloth/LLaMA-Factory, формат messages, "
                "рекомендуемый LoRA r=16, 3 эпохи на qwen3:14b.\n")
    print(f"OK: {len(pairs)} пар → {OUT}")


if __name__ == "__main__":
    main()
