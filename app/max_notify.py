"""Уведомления о сделках в MAX (max.ru) через Bot API.

Особенности API (проверено по dev.max.ru, декабрь 2026):
- база: https://platform-api2.max.ru (не platform-api.max.ru);
- токен — ТОЛЬКО заголовком `Authorization: <token>` (query-параметр
  больше не поддерживается);
- часть ошибок приходит с HTTP 200 и `"success": false` — проверяем тело;
- GET /chats удалён (июнь 2026) — chat_id достаём из GET /updates
  (long polling): владелец пишет боту любое сообщение, мы ловим
  message_created и берём chat_id из message.recipient.

Отправка уведомления о сделке идёт из отдельного потока и молча:
сбой мессенджера не должен ни тормозить, ни ронять сделку.
"""
import logging
import threading

import httpx

from .config import config

log = logging.getLogger("uvicorn.error")

API = "https://platform-api2.max.ru"


def _headers() -> dict:
    return {"Authorization": config.MAX_BOT_TOKEN}


def _check(resp: httpx.Response) -> dict:
    """MAX отвечает ошибкой и статусом 200 ("success": false) — ловим оба случая."""
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code != 200 or data.get("success") is False:
        raise RuntimeError(
            f"MAX API {resp.status_code}: {data.get('code') or ''} "
            f"{data.get('message') or resp.text[:200]}".strip())
    return data


def me() -> dict:
    """Проверка токена: GET /me → данные бота (имя, username)."""
    with httpx.Client(timeout=10) as http:
        resp = http.get(f"{API}/me", headers=_headers())
    return _check(resp)


def find_chats(wait_s: int = 25) -> list[dict]:
    """Ждём сообщение владельца боту и вытаскиваем чат(ы).

    Порядок подключения: владелец жмёт «Найти чат» и В ТЕЧЕНИЕ wait_s секунд
    пишет боту любое сообщение («старт»). GET /updates с types=message_created
    держит соединение (long polling, максимум 90 с) и возвращает обновления;
    chat_id берём из message.recipient, имя написавшего — из message.sender.
    """
    wait_s = max(0, min(90, int(wait_s)))
    with httpx.Client(timeout=wait_s + 15) as http:
        resp = http.get(
            f"{API}/updates",
            headers=_headers(),
            params={"timeout": wait_s, "types": "message_created", "limit": 20},
        )
    data = _check(resp)
    chats: dict[int, dict] = {}
    for upd in data.get("updates", []):
        msg = upd.get("message") or {}
        rec = msg.get("recipient") or {}
        chat_id = rec.get("chat_id")
        if chat_id is None:
            continue
        sender = msg.get("sender") or {}
        chats[int(chat_id)] = {
            "chat_id": int(chat_id),
            "chat_type": rec.get("chat_type") or "",
            "user_id": rec.get("user_id"),
            "sender": " ".join(filter(None, [sender.get("first_name"),
                                             sender.get("last_name")])).strip(),
            "text": str((msg.get("body") or {}).get("text") or "")[:80],
        }
    return sorted(chats.values(), key=lambda c: -c["chat_id"])


def send(text: str) -> dict:
    """Отправка сообщения владельцу: POST /messages?chat_id=... (или user_id)."""
    if not (config.MAX_CHAT_ID or config.MAX_USER_ID):
        raise RuntimeError("Получатель MAX не задан: нажмите «Найти чат» в Настройках")
    params: dict = {}
    if config.MAX_CHAT_ID:
        params["chat_id"] = config.MAX_CHAT_ID
    else:
        params["user_id"] = config.MAX_USER_ID
    with httpx.Client(timeout=10) as http:
        resp = http.post(
            f"{API}/messages",
            headers={**_headers(), "Content-Type": "application/json"},
            params=params,
            json={"text": text[:4000]},   # лимит API — 4000 символов
        )
    return _check(resp)


def format_trade(ticker: str, action: str, lots: int, lot_size: int,
                 price: float, pnl: float | None, source: str,
                 reason: str = "") -> str:
    """Текст уведомления о фактической сделке (журнал agent_trades)."""
    icon = "🟢 ПОКУПКА" if str(action).upper() == "BUY" else "🔴 ПРОДАЖА"
    try:
        amount = float(price) * int(lots) * int(lot_size or 1)
        size = f"{int(lots)} л. × {price:.2f} ₽ = {amount:,.2f} ₽".replace(",", " ")
    except (TypeError, ValueError):
        size = f"{lots} л. × {price} ₽"
    lines = [f"{icon} {ticker}", size]
    if pnl is not None:
        try:
            lines.append(f"PnL: {float(pnl):+,.2f} ₽".replace(",", " "))
        except (TypeError, ValueError):
            pass
    lines.append("источник: " + ("автопилот" if str(source) != "manual" else "ручник"))
    if reason:
        lines.append(f"причина: {str(reason)[:160]}")
    return "\n".join(lines)


def send_trade_async(text: str) -> None:
    """Уведомление из отдельного потока: MAX не тормозит и не роняет сделку."""

    def _run() -> None:
        try:
            send(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("MAX notify: %s", exc)

    threading.Thread(target=_run, daemon=True, name="max-notify").start()
