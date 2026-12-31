"""MAX «от своего имени» (юзербот PyMax): события сделок + журнал раз в N часов.

Владелец 31.12: «хочу свой кабинет зайти и в своем чате себе писать события
сделок и журнал отправлять раз в 3 часа». Бот-канал (max_notify.py) остаётся;
здесь — второй канал: вход ЛИЧНЫМ аккаунтом через неофициальную библиотеку
PyMax (пакет maxapi-python, импорт pymax).

Как это работает (проверено по docs.pymax.org, декабрь 2026):
- первый вход — интерактивный: скрипт scripts/max_user_login.py (или
  МАКС_ВХОД.bat) спрашивает телефон и код из SMS в консоли ОДИН раз,
  сессия сохраняется в data/max_user.db;
- дальше — без SMS: сессия хранит token + sync-маркеры;
- разовая отправка: client.connect() → send_message → client.close()
  (connect() не поднимает вечный reconnect-цикл — идеален для «отправил и вышел»);
- свой чат: id = собственный user id (кэш в data/max_user_self.json,
  заполняет логин-скрипт).

ВНИМАНИЕ: API неофициальный и может измениться — теоретический риск
ограничений аккаунта; держим выключатель MAX_SELF_ENABLED.

Отправка уведомления идёт из отдельного потока и молча: сбой мессенджера
не должен ни тормозить, ни ронять сделку.
"""
import asyncio
import json
import logging
import threading
import time
from pathlib import Path

from .config import config

log = logging.getLogger("uvicorn.error")

try:  # зависимость опциональная: без неё остальное приложение работает
    from pymax import Client
except Exception:  # noqa: BLE001 — ImportError и любые сюрпризы сборки
    Client = None

DATA_DIR = Path(config.DB_PATH).parent
SESSION = DATA_DIR / "max_user.db"
SELF_CACHE = DATA_DIR / "max_user_self.json"
JOURNAL_STATE = DATA_DIR / "max_user_journal_state.json"


def session_exists() -> bool:
    return SESSION.exists()


def status() -> dict:
    """Состояние канала «от своего имени» для панели настроек."""
    chat_id = None
    try:
        if SELF_CACHE.exists():
            chat_id = json.loads(SELF_CACHE.read_text(encoding="utf-8")).get("chat_id")
    except Exception:  # noqa: BLE001
        pass
    return {
        "installed": Client is not None,
        "phone_set": bool(config.MAX_USER_PHONE),
        "session": session_exists(),
        "self_chat_id": chat_id,
        "enabled": bool(config.MAX_SELF_ENABLED),
        "journal_hours": config.MAX_JOURNAL_HOURS,
    }


def _read_self_chat_id() -> int | None:
    try:
        if SELF_CACHE.exists():
            data = json.loads(SELF_CACHE.read_text(encoding="utf-8"))
            return int(data.get("chat_id")) if data.get("chat_id") else None
    except Exception:  # noqa: BLE001
        pass
    return None


def _own_id(client) -> int | None:
    me = getattr(client, "me", None)
    if me is None:
        return None
    return (getattr(getattr(me, "contact", None), "id", None)
            or getattr(me, "id", None))


async def _resolve_self_chat(client) -> int:
    """Куда писать: 1) MAX_SELF_CHAT_ID из .env (владелец создал канал
    «Traider»), 2) кэш логин-скрипта data/max_user_self.json, 3) чат
    «с самим собой» (собственный id)."""
    if config.MAX_SELF_CHAT_ID:
        return int(config.MAX_SELF_CHAT_ID)
    cached = _read_self_chat_id()
    if cached:
        return cached
    own = _own_id(client)
    if own is None:
        raise RuntimeError(
            "Не нашли свой чат MAX: запустите МАКС_ВХОД.bat ещё раз (он "
            "определит ID и запишет его в data/max_user_self.json)")
    return own


def send(text: str) -> dict:
    """Одна отправка «себе в личку»: connect → send → close (без SMS)."""
    if Client is None:
        raise RuntimeError("PyMax не установлен: pip install maxapi-python")
    if not config.MAX_USER_PHONE:
        raise RuntimeError("Не задан телефон MAX (Настройки → MAX → «От своего имени»)")
    if not session_exists():
        raise RuntimeError(
            "Сессия MAX не создана: запустите один раз МАКС_ВХОД.bat "
            "(спросит код из SMS) — дальше работает без кода")

    async def _one_shot() -> dict:
        client = Client(phone=config.MAX_USER_PHONE,
                        work_dir=str(DATA_DIR), session_name=SESSION.name)
        try:
            await client.connect()
            chat_id = await _resolve_self_chat(client)
            await client.send_message(chat_id=chat_id, text=text[:4000])
            return {"chat_id": chat_id}
        finally:
            # 31.12: connect() был вне try — при сетевом сбое transport
            # оставался недозакрытым (утечка соединений при сбоях MAX)
            try:
                await client.close()
            except Exception:  # noqa: BLE001 — уже закрыт/не открывался
                pass

    # 31.12 (владелец: «отправляю себе тест — 0 реакции»): без таймаута
    # зависший connect() вешал HTTP-запрос навсегда — UI показывал «тест
    # уходит» бесконечно. Теперь 90 секунд и честная ошибка.
    try:
        return asyncio.run(asyncio.wait_for(_one_shot(), timeout=90))
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            "MAX не ответил за 90 секунд (сеть/сессия) — попробуй ещё раз "
            "через пару минут") from exc


def send_trade_async(text: str) -> None:
    """Событие сделки — из отдельного потока, молча."""
    def _run() -> None:
        try:
            send(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("MAX self notify: %s", exc)

    threading.Thread(target=_run, daemon=True, name="max-user-notify").start()


# ------------------------------ журнал раз в N часов ------------------------------

def compose_journal_text(activity: list[dict], trades: list[dict],
                         hours: int, since: str) -> str:
    """Чистая функция сборки текста журнала (тестируется без сети).

    activity — записи data/agent_activity.jsonl новее since ({ts, kind, text});
    trades — строки agent_trades новее since ({ts, ticker, action, lots,
    lot_size, price, pnl}).
    """
    lines = [f"📒 Журнал за {hours} ч (с {since})"]
    if trades:
        lines.append("")
        lines.append("Сделки:")
        for t in trades:
            try:
                amount = float(t["price"]) * int(t["lots"]) * int(t.get("lot_size") or 1)
                lines.append(f"  {t['ts'][11:16]} {'🟢' if str(t['action']).upper() == 'BUY' else '🔴'} "
                             f"{t['ticker']}: {t['lots']} л. × {float(t['price']):.2f} ₽ "
                             f"= {amount:,.2f} ₽".replace(",", " "))
            except (TypeError, ValueError, KeyError):
                lines.append(f"  {t.get('ts', '?')} {t.get('ticker', '?')} {t.get('action', '?')}")
    if activity:
        lines.append("")
        lines.append("Прогоны автопилота:")
        for a in activity[-30:]:   # хвост важнее: последние 30 событий
            lines.append(f"  {a.get('ts', '?')[11:16]} {a.get('text', '')}")
    if len(lines) <= 1:
        lines.append("")
        lines.append("Пусто: сделок и событий не было.")
    text = "\n".join(lines)
    if len(text) > 3900:   # лимит MAX ~4000
        text = text[:3850] + "\n…(обрезано)"
    return text


def _read_jsonl_since(path: Path, since: str, limit: int = 200) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if str(rec.get("ts", "")) > since:
                out.append(rec)
    except Exception as exc:  # noqa: BLE001
        log.warning("MAX journal: чтение %s: %s", path.name, exc)
    return out[-limit:]


def _trades_since(since: str, limit: int = 20) -> list[dict]:
    try:
        from .database import create_connection
        conn = create_connection(str(config.DB_PATH))
        try:
            rows = conn.execute(
                "SELECT ts, ticker, action, lots, lot_size, price, pnl "
                "FROM agent_trades WHERE ts > ? ORDER BY ts LIMIT ?",
                (since, limit)).fetchall()
        finally:
            conn.close()
        return [dict(zip(["ts", "ticker", "action", "lots", "lot_size",
                          "price", "pnl"], r)) for r in rows]
    except Exception as exc:  # noqa: BLE001
        log.warning("MAX journal: сделки из БД: %s", exc)
        return []


def _journal_since() -> str:
    """С какой метки копим журнал (после успешной отправки — сдвигаем)."""
    try:
        if JOURNAL_STATE.exists():
            data = json.loads(JOURNAL_STATE.read_text(encoding="utf-8"))
            return str(data.get("since", ""))
    except Exception:  # noqa: BLE001
        pass
    return ""


def _save_journal_since(ts: str) -> None:
    try:
        JOURNAL_STATE.write_text(json.dumps({"since": ts}), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log.warning("MAX journal: метка: %s", exc)


def build_and_send_journal(hours: int) -> bool:
    """Собирает журнал с последней отправки и шлёт себе. True = отправлено."""
    since = _journal_since()
    activity = _read_jsonl_since(DATA_DIR / "agent_activity.jsonl", since)
    trades = _trades_since(since)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    text = compose_journal_text(activity, trades, hours, since or "старта")
    send(text)
    _save_journal_since(now)
    return True


def journal_loop() -> None:
    """Каждые MAX_JOURNAL_HOURS часов — журнал себе в MAX (владелец 31.12:
    «журнал отправлять раз в 3 часа»). Первый — через 3 минуты после старта.
    Сбой цикла не роняет поток; выключенный канал просто пропускает тик."""
    while True:
        hours = max(1, int(config.MAX_JOURNAL_HOURS or 0))
        time.sleep(180)
        try:
            if config.MAX_SELF_ENABLED and session_exists() and config.MAX_USER_PHONE:
                build_and_send_journal(hours)
        except Exception as exc:  # noqa: BLE001
            log.warning("MAX journal loop: %s", exc)
        time.sleep(hours * 3600 - 180 if hours * 3600 > 180 else 60)


# ------------------- вход через приложение (31.12, вместо МАКС_ВХОД.bat) -------------------
#
# Владелец: «хочу через приложение входить в макс, а не через МАКС_ВХОД.bat».
# Контракт PyMax (docs.pymax.org/auth.html): при первом connect() без сессии
# библиотека вызывает async get_code(phone) у sms_code_provider и ждёт строку
# с кодом. Значит: кнопка «Войти» в Настройках запускает connect в фоновом
# потоке, владелец вводит код из SMS прямо в окне, провайдер его отдаёт.

_login_lock = threading.Lock()
_login_state: dict = {"status": "idle", "phone": "", "error": "", "chat_id": None}


class _UiSmsCode:
    """Провайдер SMS-кода: connect() ждёт, пока код не введут в Настройках.

    31.12 (владелец: «неверный код, verify.code wrong»): если MAX отклонил
    код, он может ПЕРЕСПРОСИТЬ код у провайдера — раньше провайдер был
    одноразовым (Event), и повторного ввода не было. Теперь каждый вызов
    get_code ждёт НОВЫЙ код (счётчик версий), а UI снова показывает поле.
    """

    def __init__(self) -> None:
        self._code = ""
        self._seq = 0            # сколько кодов уже ввели (версия)
        self._served = False     # первый код уже отдан в PyMax?

    def submit(self, code: str) -> None:
        self._code = (code or "").strip()
        self._seq += 1           # будит ждущий get_code

    async def get_code(self, phone: str) -> str:
        _login_state["status"] = "sms"          # UI показывает поле кода
        # ВАЖНО (гонка): код мог быть введён ДО того, как PyMax спросил
        # (владелец быстрый, а connect() ещё ставил соединение). Первый
        # запрос отдаёт уже введённый код; повторный (MAX отклонил код и
        # переспросил) — ждёт НОВЫЙ ввод.
        if not self._served and self._code:
            self._served = True
            return self._code
        self._served = True
        seq0 = self._seq
        for _ in range(600):                    # ждём код не дольше 10 минут
            if self._seq != seq0:
                if not self._code:
                    raise RuntimeError("Пустой код — введите код из SMS")
                return self._code
            await asyncio.sleep(1.0)            # не держим loop занятым
        raise RuntimeError("Код из SMS не введён за 10 минут — запустите вход заново")


class _Ui2faPassword:
    """Пароль 2FA: connect() ждёт, пока пароль не введут в Настройках.

    31.12 (владелец: «код из смс сразу окно для 2аф»): раньше 2FA-пароль
    брали только из .env (MAX_2FA_PASSWORD) — если аккаунт защищён паролем,
    вход падал без внятной причины. Теперь пароль вводится в том же окне,
    что и код из SMS. Провайдер версионный, как _UiSmsCode: если MAX
    отклонил пароль и переспросил — ждём НОВЫЙ ввод.

    Фолбэк: UI-пароль не введён, но MAX_2FA_PASSWORD сохранён в .env —
    берём его (старое поведение не ломается).
    """

    def __init__(self) -> None:
        self._password = ""
        self._seq = 0            # сколько паролей уже ввели (версия)
        self._served = False     # первый пароль уже отдан в PyMax?

    def submit(self, password: str) -> None:
        self._password = (password or "").strip()
        self._seq += 1           # будит ждущий get_password

    async def get_password(self, hint: str | None = None) -> str:
        _login_state["status"] = "2fa"          # UI показывает поле пароля
        # ВАЖНО (гонка): пароль мог быть введён ДО того, как PyMax спросил.
        # Первый запрос отдаёт уже введённый пароль; повторный (MAX отклонил
        # и переспросил) — ждёт НОВЫЙ ввод.
        if not self._served and self._password:
            self._served = True
            return self._password
        # фолбэк на .env: UI-пароля нет, но пароль сохранён в настройках
        if not self._password and config.MAX_2FA_PASSWORD:
            self._served = True
            return config.MAX_2FA_PASSWORD
        self._served = True
        seq0 = self._seq
        for _ in range(600):                    # ждём пароль не дольше 10 минут
            if self._seq != seq0:
                if not self._password:
                    raise RuntimeError("Пустой пароль 2FA — введите пароль аккаунта MAX")
                return self._password
            await asyncio.sleep(1.0)            # не держим loop занятым
        raise RuntimeError("Пароль 2FA не введён за 10 минут — запустите вход заново")


def login_status() -> dict:
    """Статус входа для UI: idle/connecting/sms/2fa/ok/error."""
    return {k: v for k, v in _login_state.items()
            if k not in ("provider", "provider_pwd")}


def login_start(phone: str) -> dict:
    """Запустить вход в фоне. Если сессия уже есть — просто переподключение."""
    if Client is None:
        return {"ok": False,
                "error": "PyMax не установлен: .venv\\Scripts\\pip install maxapi-python"}
    phone = (phone or "").strip() or config.MAX_USER_PHONE  # пусто — сохранённый
    if not phone:
        return {"ok": False, "error": "Введите телефон (+7XXXXXXXXXX) и сохраните его"}
    with _login_lock:
        if _login_state["status"] in ("connecting", "sms", "2fa"):
            return {"ok": False, "error": "Вход уже идёт — введите код из SMS"}
        _login_state.update(status="connecting", phone=phone, error="", chat_id=None)
    threading.Thread(target=_login_run, args=(phone,), daemon=True,
                     name="max-user-login").start()
    return {"ok": True, "status": "connecting"}


def _login_run(phone: str) -> None:
    provider = _UiSmsCode()
    pwd_provider = _Ui2faPassword()
    _login_state["provider"] = provider      # код из UI попадёт сюда
    _login_state["provider_pwd"] = pwd_provider  # пароль 2FA из UI — сюда
    try:
        asyncio.run(_login_flow(phone, provider, pwd_provider))
    except Exception as exc:  # noqa: BLE001 — показываем владельцу в UI
        err = str(exc)[:200]
        low = err.lower()
        if "wrong" in low or "verify" in low or "invalid code" in low:
            err = ("MAX отклонил код («неверный код»). Введи код из САМОЙ "
                   "СВЕЖЕЙ SMS — каждый клик «Войти» гасит старые коды. "
                   "Если снова не подойдёт — нажми «Войти (SMS)» заново.")
        elif isinstance(exc, asyncio.TimeoutError) or "timeout" in low:
            err = ("MAX не подтвердил вход за 3 минуты — сессия не создана. "
                   "Нажми «Войти (SMS)» заново и введи код из свежей SMS.")
        _login_state.update(status="error", error=err)
    else:
        # страховка: поток закончился, а статус так и остался «подключаюсь»
        if _login_state.get("status") == "connecting":
            _login_state.update(
                status="error",
                error="Вход не завершился — MAX не подтвердил сессию. Запусти вход заново.")
    finally:
        _login_state.pop("provider", None)
        _login_state.pop("provider_pwd", None)


async def _login_flow(phone: str, provider: _UiSmsCode,
                      pwd_provider: _Ui2faPassword | None = None) -> None:
    # провайдер 2FA передаём ВСЕГДА: MAX спросит пароль только если аккаунт
    # им защищён; без пароля в .env провайдер дождётся ввода в окне
    # (31.12, владелец: «код из смс сразу окно для 2аф»)
    client = Client(phone=phone, work_dir=str(DATA_DIR),
                    session_name=SESSION.name, sms_code_provider=provider,
                    password_provider=pwd_provider)
    try:
        # 31.12 (владелец: «ввёл код — уже 10 минут подключается»): если MAX
        # не подтверждает вход, connect() висел вечно и UI показывал
        # «подключаюсь…» зелёным бесконечно. 3 минуты на весь вход, дальше
        # честная ошибка в панели.
        await asyncio.wait_for(client.connect(), timeout=180)
        chat_id = await asyncio.wait_for(_resolve_self_chat(client), timeout=30)
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass
    SELF_CACHE.write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")
    _login_state.update(status="ok", chat_id=chat_id, error="")


def login_submit_code(code: str) -> dict:
    """Код из SMS, введённый в Настройках, — провайдеру ждущего connect().

    31.12 (владелец: «вход уже идёт — введите код из SMS», и поле кода не
    принимало): код принимаем и в фазе connecting — MAX мог отклонить
    первый код и переспросить, а UI на секунду показывал «подключаюсь…».
    Провайдер версионный: свежий код подхватится следующим get_code().
    """
    provider = _login_state.get("provider")
    if provider is None or _login_state["status"] not in ("sms", "connecting"):
        return {"ok": False,
                "error": "Вход не запущен или код уже не ждётся — начните заново"}
    provider.submit(code)
    _login_state["status"] = "connecting"    # ждём завершения connect
    return {"ok": True, "status": "connecting"}


def login_submit_password(password: str) -> dict:
    """Пароль 2FA, введённый в Настройках, — провайдеру ждущего connect().

    Симметрично login_submit_code: MAX запросил пароль (статус «2fa»,
    владелец видит поле) → ввод из окна уходит в провайдер.
    """
    provider = _login_state.get("provider_pwd")
    if provider is None or _login_state["status"] not in ("2fa", "connecting"):
        return {"ok": False,
                "error": "Вход не запущен или пароль 2FA уже не ждётся — начните заново"}
    provider.submit(password)
    _login_state["status"] = "connecting"    # ждём завершения connect
    return {"ok": True, "status": "connecting"}
