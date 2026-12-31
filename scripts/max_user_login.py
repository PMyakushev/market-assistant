"""Первый вход в MAX «от своего имени» (PyMax) — ОДИН раз, из консоли.

Что делает:
1. Спрашивает телефон (+7...) и код из SMS (PyMax спрашивает сам, в консоли).
2. Показывает список ваших чатов/каналов (id + название).
3. Ищет канал «Traider» (владелец создал его для уведомлений) — если нашёл,
   предлагает его; иначе выберите номер чата из списка.
4. Сохраняет выбор в data/max_user_self.json и отправляет тестовое сообщение.

Запуск: МАКС_ВХОД.bat (Windows) или: python scripts/max_user_login.py
Повторный запуск не требует SMS — сессия уже в data/max_user.db; нужен,
если хотите СМЕНИТЬ чат, куда приходят уведомления.
"""
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from pymax import Client
except Exception:  # noqa: BLE001
    print("PyMax не установлен. Выполните в консоли проекта:")
    print("  .venv\\Scripts\\python.exe -m pip install maxapi-python")
    raise SystemExit(1)

DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
CACHE = DATA / "max_user_self.json"

phone = input("Телефон MAX (+7XXXXXXXXXX): ").strip()
client = Client(phone=phone, work_dir=str(DATA), session_name="max_user.db")


def _own_id() -> int | None:
    me = getattr(client, "me", None)
    if me is None:
        return None
    return (getattr(getattr(me, "contact", None), "id", None)
            or getattr(me, "id", None))


async def main() -> None:
    await client.connect()
    try:
        own = _own_id()
        print("\nВход выполнен. Ваш ID:", own)
        try:
            await client.fetch_chats()
        except Exception as exc:  # noqa: BLE001
            print("Список чатов не догрузился:", exc)
        chats = [c for c in (getattr(client, "chats", None) or [])
                 if getattr(c, "id", None) is not None]
        print("\nВаши чаты/каналы:")
        for i, c in enumerate(chats, 1):
            title = str(getattr(c, "title", "") or "(без названия)")
            mark = "  <- ваш личный чат" if getattr(c, "id", None) == own else ""
            print(f"  {i:2d}. [{getattr(c, 'id', None)}] {title}{mark}")

        chosen = None
        traider = [c for c in chats
                   if "traider" in str(getattr(c, "title", "")).lower()]
        if traider:
            t = traider[0]
            ans = input(f"\nНашёл канал «{t.title}». Отправлять туда? "
                        f"[Y/n]: ").strip().lower()
            if ans in ("", "y", "yes", "д", "да"):
                chosen = t.id
        while chosen is None:
            raw = input("\nНомер чата из списка (Enter = личный чат «себе»): ").strip()
            if not raw:
                chosen = own
                break
            try:
                chosen = chats[int(raw) - 1].id
                break
            except (ValueError, IndexError):
                print("Нет такого номера, попробуйте ещё раз")
        if chosen is None:
            print("Не удалось определить чат — напишите себе сообщение в MAX и повторите")
            return

        CACHE.write_text(json.dumps({"chat_id": chosen, "me": own}),
                         encoding="utf-8")
        where = ("личный чат «себе»" if chosen == own else f"чат {chosen}")
        print(f"\nВыбор сохранён: {where} (data/max_user_self.json)")
        # телефон — сразу в .env: без него бэкенд откажет «Не задан телефон
        # MAX» (урок 31.12: bat отправляет, а приложение — нет)
        try:
            env_path = ROOT / ".env"
            old = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
            lines = [ln for ln in old.splitlines()
                     if not ln.strip().upper().startswith("MAX_USER_PHONE=")]
            lines.append(f"MAX_USER_PHONE={phone}")
            env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            print(f"Телефон прописан в .env (MAX_USER_PHONE) — приложение теперь тоже сможет слать")
        except Exception as exc:  # noqa: BLE001
            print(f"Не записал телефон в .env: {exc} — впиши вручную в Настройках")
        try:
            await client.send_message(
                chat_id=chosen,
                text="✅ market-assistant подключён от вашего имени. "
                     "Сюда будут приходить события сделок и журнал автопилота.")
            print("Тестовое сообщение отправлено ✔")
        except Exception as exc:  # noqa: BLE001
            print("Тест не отправился (не страшно):", exc)
    finally:
        await client.close()


asyncio.run(main())
