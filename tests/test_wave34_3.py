"""Волна v31.01.5 (01.01.2027): корзина новостей не копится + ход прогона.

(1) Владелец: «новости всегда копятся, попадаются сводки старого формата —
    дропнуть, должно быть пусто или мало». Причины найдены по трейсам:
    разборщик падал (NoneType.get, теперь с traceback в трейсе), а старые
    неразмеченные записи вечно занимали очередь. Чистка: дайджесты и
    устаревшие (>48 ч) неразмеченные — удаляются.
(2) Владелец: «добавь линейку этапов автоторговли — этап такой-то,
    готовность 50% из 100%, чтобы было видно, что работает, а не висит».
    agent.stage_* + progress_status() в /api/agent/status.
"""
import json
import sqlite3

from app.database import init_db, news_purge_stale
from app import agent


def _db():
    conn = sqlite3.connect(":memory:")
    init_db(conn)
    return conn


def _ins(conn, title, ts="2027-01-01 10:00:00", marked=None):
    cur = conn.execute("INSERT INTO news (ts, source, title, link) VALUES (?,?,?,?)",
                       (ts, "Ъ", title, f"l-{title}-{ts}"))
    nid = cur.lastrowid
    if marked:
        conn.execute("UPDATE news SET gpt_sentiment=? WHERE id=?",
                     (marked, nid))
    return nid


def test_purge_stale_drops_digests_and_old_unmarked():
    """Дайджесты старого формата и неразмеченные старше 48 ч — долой;
    свежие неразмеченные и РАЗМЕЧЕННЫЕ остаются."""
    conn = _db()
    _ins(conn, "Сводка новостей за час", ts="2027-01-01 09:00:00")          # дайджест → вон
    _ins(conn, "Итог дня по рынку", ts="2026-12-30 09:00:00")               # дайджест → вон
    _ins(conn, "Газпром отчитался о прибыли", ts="2026-12-25 09:00:00")     # старьё → вон
    fresh = _ins(conn, "Сбербанк поднял ставку по вкладам")                 # свежая → остаётся
    marked_old = _ins(conn, "Лукойл продал актив", ts="2026-12-20 09:00:00",
                      marked="neg")                                         # размеченная старая → остаётся
    conn.commit()
    res = news_purge_stale(conn)
    assert res["digests"] == 2 and res["stale"] == 1
    left = {r[0] for r in conn.execute("SELECT id FROM news")}
    assert left == {fresh, marked_old}


def test_purge_stale_bounded_age():
    """Граница возраста: 47-часовая неразмеченная живёт, 49-часовая — нет."""
    from datetime import datetime, timedelta
    conn = _db()
    fmt = "%Y-%m-%d %H:%M:%S"
    t47 = (datetime.now() - timedelta(hours=47)).strftime(fmt)
    t49 = (datetime.now() - timedelta(hours=49)).strftime(fmt)
    _ins(conn, "Новости компании X длинный заголовок", ts=t47)
    _ins(conn, "Новости компании Y длинный заголовок", ts=t49)
    conn.commit()
    res = news_purge_stale(conn, hours=48)
    assert res["stale"] == 1
    assert conn.execute("SELECT COUNT(*) FROM news").fetchone()[0] == 1


def test_progress_stages_and_percent():
    """Линейка этапов: сброс = все 'wait', отметки done дают процент,
    идущий этап виден как 'run' с секундами в status()."""
    agent.stage_reset()
    pr = agent.progress_status()
    assert pr["percent"] == 0 and not pr["running"]
    assert [s["key"] for s in pr["stages"]] == \
        [k for k, _ in agent.STAGES]
    assert all(s["status"] == "wait" for s in pr["stages"])
    agent.stage_start("wallet")
    agent.stage_done("wallet", "касса 1000 ₽")
    agent.stage_start("scan")
    pr = agent.progress_status()
    assert pr["running"] and pr["percent"] == round(100 / len(agent.STAGES))
    wallet = next(s for s in pr["stages"] if s["key"] == "wallet")
    scan = next(s for s in pr["stages"] if s["key"] == "scan")
    assert wallet["status"] == "done" and "касса" in wallet["note"]
    assert scan["status"] == "run" and scan["started"]
    # финал: все done → 100%
    for k, _ in agent.STAGES:
        agent.stage_done(k)
    pr = agent.progress_status()
    assert pr["percent"] == 100 and not pr["running"]


def test_progress_fail_marks_error():
    """Упавший этап помечается error и не роняет прогресс."""
    agent.stage_reset()
    agent.stage_fail("wallet", "портфель: connection refused")
    pr = agent.progress_status()
    wallet = next(s for s in pr["stages"] if s["key"] == "wallet")
    assert wallet["status"] == "error" and "connection" in wallet["note"]


# ===== v31.01.6: этап новостей/GPT на линейке + ошибки из журнала =====

def test_stage_note_appends_to_finished_stage():
    """stage_note дописывает деталь к завершённому этапу (хвост прогона —
    разбор новостей) и не меняет процент."""
    agent.stage_reset()
    agent.stage_done("finish", "советов всего 3")
    agent.stage_note("finish", "📰 новости после прогона: разметил 3/4")
    pr = agent.progress_status()
    fin = next(s for s in pr["stages"] if s["key"] == "finish")
    assert "советов" in fin["note"] and "📰" in fin["note"]
    assert fin["status"] == "done"


def test_news_stage_in_lineup():
    """Этап «Новости и GPT-тон» есть в линейке между счётом и сканом."""
    agent.stage_reset()
    pr = agent.progress_status()
    keys = [s["key"] for s in pr["stages"]]
    assert "news" in keys and keys.index("wallet") < keys.index("news") < keys.index("scan")


def test_errors_leave_activity_journal(tmp_path, monkeypatch):
    """⛔-строки и GPT-отказы НЕ попадают в журнал действий (владелец:
    «эксепшены из журнала — не мазолили глаза») — уходят в agent_errors.jsonl.
    _load_act вычищает старые эксепшен-строки из файла с переездом в ошибки."""
    import app.agent as ag
    act = tmp_path / "agent_activity.jsonl"
    err = tmp_path / "agent_errors.jsonl"
    monkeypatch.setattr(ag, "_ACT_PATH", act)
    monkeypatch.setattr(ag, "_ERR_PATH", err)
    monkeypatch.setattr(ag, "_activity", [])
    ag._log_act("error", "⛔ прогон упал: бум-бум")
    ag._log_act("gpt", "🧠 GPT: Merlin отказал по SBER BUY — пауза 15 минут")
    ag._log_act("done", "скан биржи: 2200 бумаг")
    assert act.exists() and "бум-бум" not in act.read_text(encoding="utf-8")
    assert "Merlin" not in act.read_text(encoding="utf-8")
    assert "2200" in act.read_text(encoding="utf-8")          # обычные — на месте
    err_text = err.read_text(encoding="utf-8")
    assert "бум-бум" in err_text and "Merlin" in err_text     # ошибки — в свой файл
    # старый журнал с эксепшенами: _load_act вычищает их с переездом
    act.write_text(json.dumps({"ts": "t", "kind": "error", "text": "старый ⛔"}, ensure_ascii=False) + "\n"
                   + json.dumps({"ts": "t", "kind": "exec", "text": "✅ SBER BUY"}, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    monkeypatch.setattr(ag, "_activity", [])
    ag._load_act()
    body = act.read_text(encoding="utf-8")
    assert "старый" not in body and "SBER BUY" in body
    assert "старый" in err.read_text(encoding="utf-8")        # переехал, не потерялся


def test_api_trade_skip_currency_variant_hint():
    """Отсев валютной бумаги сразу показывает вариант-цепочку: для юаня —
    «купить CNYRUB_TOM → вложиться», для USD — честно «пары нет, конвертация
    у брокера» (панель 💱 Валютные цепочки)."""
    from app.main import _api_trade_skip
    r_cny = {"api_trade": True, "for_qi": False, "currency": "cny"}
    s1 = _api_trade_skip(r_cny)
    assert "валюте" in s1 and "CNYRUB_TOM" in s1 and "вложиться" in s1
    r_usd = {"api_trade": True, "for_qi": False, "currency": "usd"}
    s2 = _api_trade_skip(r_usd)
    assert "валюте" in s2 and "у брокера" in s2 and "06.2024" in s2
