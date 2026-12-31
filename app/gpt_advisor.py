"""Платный GPT-советник: getmerlin.in через Selenium (владелец платит за подписку).

Зачем: локальная Ollama слабее платной модели. Владелец сказал: «ответу GPT
можно верить как 60% правды». Поэтому:
  • вес ответа внешнего GPT = 0.6, локальной модели = 0.4 (см. blend в main.py);
  • каждый ответ GPT сохраняется в БД (advisor_qa) и подмешивается в промпт
    локальной модели — она учится на чужих сильных вердиктах.

Как работает окно: Chrome остаётся ОТКРЫТЫМ всё время работы приложения.
Логин: сперва автозаполнение из .env (MERLIN_LOGIN / MERLIN_PASSWORD), если
не вышло — окно остаётся открытым и владелец входит руками, после чего жмёт
«Я вошёл» (confirm_login) — никаких таймеров, момент входа регулирует
человек. Сессия живёт в браузере, повторных логинов не нужно.

Креды ТОЛЬКО из .env (в git не попадает). Не логируем пароль.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

from .config import config

log = logging.getLogger("market_assistant.gpt_advisor")

MERLIN_URL = "https://www.getmerlin.in/ru/chat"
LOGIN_URL = "https://www.getmerlin.in/ru/login"
# вес ответа внешнего GPT в финальной уверенности (владелец: «60% правды»)
GPT_WEIGHT = 0.6

# --- Эмуляция живого пользователя (Cloudflare отсекает «голый» Selenium) ---
# Сайт под Cloudflare-турникетом: без маскировки navigator.webdriver и
# правдоподобного юзер-агента получаем «Проверка безопасности соединения».
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || { runtime: {}, loadTimes: () => {}, csi: () => {} };
Object.defineProperty(navigator, 'languages', {get: () => ['ru-RU', 'ru', 'en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
const origQuery = window.navigator.permissions && window.navigator.permissions.query;
if (origQuery) {
  window.navigator.permissions.query = (p) => (
    p && p.name === 'notifications'
      ? Promise.resolve({state: Notification.permission})
      : origQuery(p));
}
"""

_state_lock = threading.Lock()
_state: dict = {"driver": None, "logged_in": False, "error": None, "opening": False}


def _get_state() -> dict:
    with _state_lock:
        return _state


# --- Лента событий «что GPT делает прямо сейчас» (вкладка «🧠 GPT») ---
# Владелец 28.12: «хочу видеть, что ответы GPT действительно забираются
# и анализируются». Пишем каждое событие: вопрос отправлен, ответ забран
# (сколько символов, превью), ошибка. ПОСТОЯННО (просьба 28.12: «вкладка GPT
# должна фиксировать все вопросы с GPT»): журнал в data/gpt_events.jsonl
# переживает рестарт, хранятся последние 500 событий.
_events: list[dict] = []
_events_lock = threading.Lock()
_EVENTS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "gpt_events.jsonl")


def _load_events() -> None:
    """Подхватить журнал прошлых сессий (переживает рестарт приложения)."""
    try:
        with open(_EVENTS_PATH, encoding="utf-8") as f:
            lines = f.read().splitlines()
        evs = []
        for line in lines[-500:]:
            try:
                evs.append(json.loads(line))
            except Exception:  # noqa: BLE001 — битая строка не роняет журнал
                continue
        evs.reverse()
        _events.extend(evs)
    except Exception:  # noqa: BLE001 — нет файла/прав — начинаем с чистого
        pass


_load_events()


def _log_event(kind: str, **kw) -> None:
    ev = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, **kw}
    with _events_lock:
        _events.insert(0, ev)
        del _events[500:]
    try:
        with open(_EVENTS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — журнал не блокирует торговлю
        pass


def events() -> list[dict]:
    """Последние события советника — для живой ленты на вкладке «🧠 GPT»."""
    with _events_lock:
        return list(_events)


def log_note(text: str) -> None:
    """Заметка в ленту GPT БЕЗ вопроса — каждая причина «почему вопрос не
    отправлен» (жалоба владельца 30.12: «в журнале нет нихера, вопросы не
    уходят — и непонятно почему»). Молчание должно быть видимым."""
    _log_event("error", text=text, how="вопрос не отправлен")


def available() -> bool:
    """Selenium установлен и есть браузер? (без запуска браузера)"""
    try:
        import selenium  # noqa: F401
        return True
    except ImportError:
        return False


def status() -> dict:
    st = _get_state()
    drv = st.get("driver")
    return {
        "available": available(),
        "browser_open": drv is not None,
        "logged_in": bool(st.get("logged_in")),
        "error": st.get("error"),
        "weight": GPT_WEIGHT,
        "enabled": bool(config.GPT_ADVISOR_ENABLED),
    }


def _new_driver():
    """Chrome (или Edge — в Windows он есть всегда), окно НЕ закрываем.

    Сразу после запуска в каждую страницу внедряется STEALTH_JS: сайт видит
    браузер живого пользователя (navigator.webdriver скрыт, живой UA и языки)
    — иначе Cloudflare не пускает («Проверка безопасности соединения»).
    """
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options as ChromeOpts

    opts = ChromeOpts()
    opts.add_argument("--start-maximized")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--lang=ru-RU")
    # ПОСТОЯННЫЙ профиль: сессия Merlin (куки/JWT) переживает перезапуск
    # приложения — не нужно входить заново после каждого рестарта бэкенда
    profile_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "data", "gpt_chrome_profile")
    try:
        os.makedirs(profile_dir, exist_ok=True)
        opts.add_argument(f"--user-data-dir={profile_dir}")
    except OSError:  # noqa: BLE001 — нет профиля, вход будет по new-сессии
        pass
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    try:
        drv = webdriver.Chrome(options=opts)
    except Exception as exc:  # noqa: BLE001 — Chrome может не стоять
        log.warning("Chrome не запустился (%s) — пробуем Edge", exc)
        from selenium import webdriver as wd
        from selenium.webdriver.edge.options import Options as EdgeOpts
        eopts = EdgeOpts()
        eopts.add_argument("--start-maximized")
        eopts.add_argument(f"--user-data-dir={profile_dir}")
        drv = wd.Edge(options=eopts)
    try:
        drv.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                            {"source": STEALTH_JS})
    except Exception as exc:  # noqa: BLE001 — маскировка не критична
        log.warning("stealth-инъекция не применилась: %s", exc)
    return drv


def _wait_cloudflare(driver, timeout: int = 120) -> bool:
    """Дождаться готовой страницы: Cloudflare-турникет пропускает, ошибка SPA
    («Connection lost» / «Something went wrong») лечится кнопкой Try again.
    Готовность = два подряд «чистых» замера (турникет мигает туда-сюда)."""
    end = time.time() + timeout
    clean = 0
    while time.time() < end:
        try:
            body = driver.find_element("css selector", "body").text
        except Exception:  # noqa: BLE001 — страница ещё грузится
            clean = 0
            time.sleep(2)
            continue
        low = body.lower()
        if "cloudflare" in low or "проверка безопасности" in low or "ray id" in low:
            clean = 0
        elif ("connection lost" in low or "something went wrong" in low
              or "нет подключения" in low):
            clean = 0
            for b in driver.find_elements("css selector", "button"):
                if (b.is_displayed() and b.text.strip().lower()
                        in ("try again", "повторить", "попробовать снова")):
                    try:
                        b.click()
                    except Exception:  # noqa: BLE001
                        pass
                    break
        else:
            clean += 1
            if clean >= 2:
                return True
        time.sleep(3)
    return False


def _dismiss_cookies(driver) -> None:
    """Баннер куки («Accept all» / «Принять все»), если вылез — он перекрывает форму."""
    try:
        for b in driver.find_elements("css selector", "button"):
            if b.is_displayed() and b.text.strip().lower() in (
                    "accept all", "принять все", "accept"):
                b.click()
                time.sleep(1)
                return
    except Exception:  # noqa: BLE001 — баннер не критичен
        pass


def _find_input(driver):
    """Поле ввода чата: textarea или contenteditable."""
    from selenium.webdriver.common.by import By
    sels = ["textarea", "[contenteditable='true']", "div[role='textbox']"]
    end = time.time() + 20
    while time.time() < end:
        for s in sels:
            try:
                el = driver.find_element(By.CSS_SELECTOR, s)
                if el.is_displayed():
                    return el
            except Exception:  # noqa: BLE001
                continue
        time.sleep(0.7)
    raise RuntimeError("Не нашёл поле ввода чата — войди вручную и повтори")


def _read_bubbles(driver) -> list[str]:
    """Тексты сообщений чата (последний — последний ответ)."""
    from selenium.webdriver.common.by import By
    sels = ["[data-message-role='assistant']", ".markdown", "[class*='message']"]
    out: list[str] = []
    for s in sels:
        try:
            els = driver.find_elements(By.CSS_SELECTOR, s)
            texts = [e.text.strip() for e in els if e.text.strip()]
            if texts:
                out = texts
                break
        except Exception:  # noqa: BLE001
            continue
    return out


def _set_text(driver, inp, text: str) -> None:
    """Вставить ВЕСЬ промпт ОДНИМ действием, без единого Enter.

    Баг 28.12: send_keys с переносами строк отправлял сообщение после
    ПЕРВОЙ строки (Merlin шлёт по Enter) — GPT отвечал на огрызок
    «Ты опытный трейдер…», а остальной текст печатался уже следующим
    сообщением. Теперь: textarea — value + input-событие; contenteditable —
    execCommand('insertText') (вставляет мультистроку как один блок).
    """
    driver.execute_script(
        "arguments[0].focus();", inp)
    time.sleep(0.2)
    if inp.tag_name.lower() == "textarea":
        driver.execute_script(
            "arguments[0].value = arguments[1];"
            "arguments[0].dispatchEvent(new Event('input', {bubbles:true}));",
            inp, text)
    else:
        driver.execute_script(
            "document.execCommand('insertText', false, arguments[0]);",
            text)


def _click_send(driver) -> bool:
    """Нажать кнопку отправки (надёжнее, чем Enter — который в чате шлёт
    недопечатанное). False — кнопки не нашли, останется RETURN-фолбэк."""
    from selenium.webdriver.common.by import By
    sels = ["button[type='submit']", "form button",
            "button[aria-label*='Send']", "button[aria-label*='send']",
            "button[aria-label*='отправ']", "button[class*='send' i]",
            "button[data-testid*='send']"]
    for s in sels:
        try:
            for b in driver.find_elements(By.CSS_SELECTOR, s):
                try:
                    if b.is_displayed() and b.is_enabled():
                        try:
                            b.click()
                        except Exception:  # noqa: BLE001 — перекрыт оверлеем?
                            driver.execute_script("arguments[0].click();", b)
                        return True
                except Exception:  # noqa: BLE001 — кнопка могла смениться
                    continue
        except Exception:  # noqa: BLE001 — селектор не подошёл
            continue
    return False


def _send_enter_js(driver, inp) -> None:
    """Enter БЕЗ send_keys: «element not interactable» (владелец 31.12,
    автопрогон перестал спрашивать GPT) — send_keys по невидимому/перекрытому
    полю падает. JS-событие keydown/keyup доходит до React-обработчика чата
    независимо от геометрии элемента."""
    driver.execute_script(
        "const ev = (t) => new KeyboardEvent(t, {key: 'Enter', code: 'Enter',"
        " keyCode: 13, which: 13, bubbles: true, cancelable: true});"
        "arguments[0].dispatchEvent(ev('keydown'));"
        "arguments[0].dispatchEvent(ev('keyup'));", inp)


def _generation_busy(driver) -> bool:
    """GPT прямо сейчас печатает ответ? Ищем кнопку «стоп генерации».

    Баг 31.12 (владелец: «разметил 1 из 100 новостей»): во время генерации
    длинного ответа _send_ready считала готовым ЛЮБОЙ застывший кусок —
    ловушка возвращала первые 1–2 строки ответа (16-секундные «прогоны
    100 новостей» в журнале). Пока виден стоп-генерацию — ответ точно
    ещё пишется, каким бы «застывшим» ни казался текст."""
    from selenium.webdriver.common.by import By
    for s in ("button[aria-label*='стоп']", "button[aria-label*='Stop']",
              "button[aria-label*='stop']", "button[class*='stop']",
              "button[title*='стоп']", "button[title*='Stop']"):
        try:
            for b in driver.find_elements(By.CSS_SELECTOR, s):
                try:
                    if b.is_displayed():
                        return True
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            continue
    return False


def _send_ready(driver) -> bool:
    """Кнопка отправки снова на месте? НЕ кликает — только смотрит.

    Пока GPT печатает ответ, на месте кнопки «отправить» висит кнопка «стоп»
    генерации. Когда генерация закончилась, «отправить» возвращается — это
    самый надёжный признак конца ответа (длинные ответы GPT идут с паузами,
    на «тишине в 4 секунды» ловушка отхватывала кусок)."""
    from selenium.webdriver.common.by import By
    if _generation_busy(driver):
        return False   # ответ ещё печатается — кнопка «отправить» вернётся позже
    for s in ("button[type='submit']", "form button"):
        try:
            for b in driver.find_elements(By.CSS_SELECTOR, s):
                try:
                    if b.is_displayed() and b.is_enabled():
                        return True
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            continue
    return False


def _try_login(driver) -> bool:
    """Автологин по .env. False — не вышло (окно остаётся, вход руками)."""
    from selenium.webdriver.common.by import By
    login = (config.MERLIN_LOGIN or "").strip()
    password = (config.MERLIN_PASSWORD or "").strip()
    if not login or not password:
        return False
    try:
        driver.get(LOGIN_URL)
        _wait_cloudflare(driver)   # турникет Cloudflare + ретраи «Try again»
        _dismiss_cookies(driver)   # баннер куки перекрывает форму
        # страница логина: email → password → кнопка (SPA — ждём элементов;
        # поле email у Merlin type='text' с name='email')
        end = time.time() + 25
        email = pwd = None
        while time.time() < end and (email is None or pwd is None):
            try:
                email = email or driver.find_element(
                    By.CSS_SELECTOR, "input[name='email'], input[type='email']")
                if not email.is_displayed():
                    email = None
            except Exception:  # noqa: BLE001
                pass
            try:
                pwd = pwd or driver.find_element(
                    By.CSS_SELECTOR, "input[type='password']")
                if not pwd.is_displayed():
                    pwd = None
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1)
        if email is None or pwd is None:
            return False   # другой вид логина (OAuth) — войдёт руками
        email.clear()
        email.send_keys(login)
        pwd.clear()
        pwd.send_keys(password)
        for sel in ("button[type='submit']", "button"):
            try:
                btns = driver.find_elements(By.CSS_SELECTOR, sel)
                for b in btns:
                    if b.is_displayed() and b.is_enabled():
                        b.click()
                        break
                break
            except Exception:  # noqa: BLE001
                continue
        # ждём признак входа: появилось поле чата
        end = time.time() + 30
        while time.time() < end:
            try:
                _find_input(driver)
                return True
            except Exception:  # noqa: BLE001
                time.sleep(1)
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("Автологин не удался: %s", exc)
        return False


def _looks_logged_in(driver) -> bool | None:
    """Определяем, вошёл ли пользователь, по localStorage: после логина там
    появляются email/JWT (у Merlin: «status authenticated»). None — не знаем."""
    try:
        v = driver.execute_script(
            "var s=''; for (var i=0;i<localStorage.length;i++){"
            " s+=(localStorage.getItem(localStorage.key(i))||'');}"
            " return (s.indexOf('@')>=0 || /eyJ[A-Za-z0-9_-]{20,}/.test(s))"
            " ? 'yes' : 'no';")
        return v == "yes"
    except Exception:  # noqa: BLE001 — сайт чужой, может не дать
        return None


_last_reconnect = 0.0
_RECONNECT_COOLDOWN_S = 10 * 60.0


def ensure_connected(force: bool = False) -> bool:
    """Тихо вернуть сессию, если она слетела (владелец 31.12: «автотрейдер
    не видит подключённый GPT, хотя тест ушёл»).

    Сценарий: владелец подключил GPT, потом бэкенд перезапустился
    («⤓ Обновить») — состояние в памяти умерло, logged_in=False, и автопрогон
    молча переставал задавать вопросы, хотя окно Chrome с живой сессией
    открывалось кнопкой теста. Здесь: не чаще раза в 10 минут открываем окно
    заново — если вход живёт в профиле Chrome, _looks_logged_in сразу ставит
    logged_in=True без участия человека. True — можно спрашивать."""
    global _last_reconnect
    if not config.GPT_ADVISOR_ENABLED or not available():
        return False
    st = _get_state()
    if st.get("logged_in") or st.get("opening"):
        return bool(st.get("logged_in"))
    now = time.time()
    if not force and now - _last_reconnect < _RECONNECT_COOLDOWN_S:
        return False
    _last_reconnect = now
    _log_event("ask", text="сессия GPT не активна — тихо переподключаю окно "
                           "(профиль Chrome хранит вход)")
    try:
        start(manual_ok=False)
    except Exception as exc:  # noqa: BLE001 — не роняем вызывающий прогон
        _log_event("error", text=f"переподключение GPT не удалось: {exc}")
        return False
    return bool(_get_state().get("logged_in"))


def start(manual_ok: bool = True) -> dict:
    """Открыть окно Chrome с Merlin. Возвращает status().

    Владелец входит САМ и жмёт «Я вошёл» (POST /api/advisor/confirm) — никаких
    таймеров: анонимный «ограниченный» чат Merlin выглядит как обычный, и
    гадать по таймеру нельзя. Фоновый поток лишь подхватывает готовую сессию
    (localStorage с email/JWT), если вход уже был сделан раньше.

    ВАЖНО (урок 28.12): блокировка состояния НЕ держится во время навигации.
    Раньше start() держал _state_lock всё ожидание Cloudflare (до 2 минут) —
    и «Я вошёл», статус, повторное подключение зависали в очереди навсегда.
    """
    if not available():
        st = _get_state()
        st["error"] = "Selenium не установлен: pip install selenium"
        return status()
    with _state_lock:
        if _state.get("opening"):
            return status()          # старт уже идёт в другом потоке — не дублируем
        drv = _state["driver"]
        _state["opening"] = True
    try:
        if drv is None:
            drv = _new_driver()
            with _state_lock:
                _state["driver"] = drv
        try:
            drv.get(MERLIN_URL)
            _wait_cloudflare(drv)
            logged = _looks_logged_in(drv) is True
            if not logged:
                logged = bool(_try_login(drv))
        except Exception as exc:  # noqa: BLE001 — окно могло закрыть/зависнуть
            with _state_lock:
                _state["error"] = str(exc)
            return status()
        with _state_lock:
            if logged:
                _state["logged_in"] = True
                _state["error"] = None
            elif manual_ok:
                _state["error"] = ("Окно открыто — войди руками, затем нажми "
                                   "«Я вошёл» (в Настройках или в карточке GPT)")
            else:
                _state["error"] = "Не удалось войти автоматически"
    finally:
        with _state_lock:
            _state["opening"] = False
    return status()


def confirm_login() -> dict:
    """Владелец сказал «я вошёл»: заново открываем ссылку чата и ищем поле.

    После ручного входа Merlin иногда оставляет SPA на /login или промежуточной
    странице — без повторного drv.get(MERLIN_URL) поле чата не находится и
    «Я вошёл» висит (баг 28.12). Ссылка обновляется, поле ждём до 30 с.
    """
    st = _get_state()
    drv = st.get("driver")
    if drv is None:
        st["error"] = "Браузер не открыт — сначала нажми «Подключить GPT»"
        return status()
    try:
        try:
            drv.get(MERLIN_URL)   # перечитываем URL чата после ручного входа
        except Exception:  # noqa: BLE001 — URL мог уже смениться, это не фатально
            pass
        _find_input(drv)   # до 30 с ждём поле чата (SPA перезагружается)
        with _state_lock:
            _state["logged_in"] = True
            _state["error"] = None
    except Exception as exc:  # noqa: BLE001
        st["error"] = f"Похоже, вход не завершён: {exc}"
    return status()


def stop() -> dict:
    with _state_lock:
        drv = _state.get("driver")
        if drv is not None:
            try:
                drv.quit()
            except Exception:  # noqa: BLE001
                pass
        _state.update({"driver": None, "logged_in": False, "error": None})
    return status()


def refresh_page() -> bool:
    """Перезагрузить страницу чата в открытом окне («чат отхлебнул»).

    Merlin иногда подвисает: поле ввода пропадает, стрим не растёт, ответы
    не появляются. Перезагрузка страницы (F5) чинит — сессия живёт в профиле
    Chrome, логин не слетает. False — окна нет."""
    st = _get_state()
    drv = st.get("driver")
    if drv is None:
        return False
    try:
        drv.get(MERLIN_URL)
        time.sleep(3)
        _log_event("ask", text="страница чата перезагружена (чат подвис)")
        return True
    except Exception as exc:  # noqa: BLE001 — не роняем вызывающий код
        _log_event("error", text=f"перезагрузка чата не удалась: {exc}")
        return False


# ОДИН ВОПРОС В ОКНО ЗА РАЗ: Selenium-драйвер не потокобезопасен, а с волны
# «фоновое самообучение» в окно могут тянуться и боевой консульт автопилота,
# и обучалка по уже исполненной сделке. Боевой (wait_lock=True) ждёт очереди;
# фоновый (wait_lock=False) вежливо уходит — повторится в следующем прогоне.
_ask_lock = threading.Lock()


def ask(question: str, timeout: int = 240, wait_lock: bool = True) -> str:
    """Задать вопрос платному GPT в открытом окне и дождаться ответа.

    wait_lock=False (фоновое обучение): если окно занято боевым вопросом,
    сразу бросает RuntimeError(«GPT занят...») вместо ожидания в очереди.

    Баги 28.12 (исправлены): 1) send_keys посылал промпт по строкам — GPT
    отвечал на первую строку; 2) «свежим» считалось эхо нашего же вопроса —
    приложение возвращало ВОПРОС как ответ (в нём есть шаблон «КУПИТЬ или
    ПРОДАТЬ», парсер вытаскивал мусорный вердикт). Теперь: промпт вставляется
    целиком одним действием + кнопка «отправить»; из «свежих» реплик
    исключается всё, что является частью вопроса.
    """
    if wait_lock:
        with _ask_lock:
            return _ask_impl(question, timeout=timeout)
    if not _ask_lock.acquire(blocking=False):
        raise RuntimeError("GPT занят другим вопросом — обучалка уйдёт в следующий прогон")
    try:
        return _ask_impl(question, timeout=timeout)
    finally:
        _ask_lock.release()


def _ask_impl(question: str, timeout: int = 240) -> str:
    """Тело ask() — вызывать ТОЛЬКО держа _ask_lock (окно Merlin одно)."""
    global _last_question
    st = _get_state()
    drv = st.get("driver")
    if drv is None:
        raise RuntimeError("Браузер не открыт — нажми «Подключить GPT»")
    if not st.get("logged_in"):
        raise RuntimeError("GPT не залогинен — войди в открытом окне и повтори")
    from selenium.webdriver.common.keys import Keys

    _log_event("ask", text=question[:160])
    try:
        try:
            inp = _find_input(drv)
        except Exception:
            # «Чат отхлебнул»: поле ввода пропало — перезагружаем страницу
            # (сессия в профиле Chrome, логин не слетает) и пробуем снова
            _log_event("error", text="поле ввода чата не найдено — перезагружаю страницу")
            if not refresh_page():
                raise RuntimeError("Браузер закрыт — нажми «Подключить GPT»")
            inp = _find_input(drv)
        before = set(_read_bubbles(drv))
        _set_text(drv, inp, question)
        _last_question = question
        time.sleep(0.4)
        if not _click_send(drv):
            try:
                inp.send_keys(Keys.RETURN)   # фолбэк: кнопки не нашлось
            except Exception:  # noqa: BLE001 — «element not interactable»
                _send_enter_js(drv, inp)   # Enter событием, без фокуса
        # ДИАЛОГ АВТОМАТОМ (правка владельца 28.12: «ты должен сам считывать,
        # что он печатает»): следим за стримом — последний «чужой» текст растёт.
        # Ответ готов, когда текст НЕ меняется несколько замеров подряд И
        # кнопка отправки вернулась (признак конца генерации — см. _send_ready).
        # Кнопка «📥 Забрать ответ» остаётся ручником на крайний случай
        # (владелец задал свои вопросики в том же окне).
        end = time.time() + timeout
        stable = ""
        stable_n = 0
        quiet_since = time.time()   # сторожевой таймер тишины чата
        refreshed = False           # одна авто-перезагрузка за вопрос
        while time.time() < end:
            time.sleep(2)
            bubbles = _read_bubbles(drv)
            fresh = [b for b in bubbles
                     if b not in before and b not in question]
            cur = fresh[-1] if fresh else ""
            if not cur and time.time() - quiet_since > 60 and not refreshed:
                # 60 секунд ни символа — Merlin подвис: перезагружаем страницу
                # и повторяем вопрос (журнал видно на вкладке «🧠 GPT»)
                _log_event("error", text="60 c ответа нет — чат подвис, "
                                         "перезагружаю страницу и повторяю вопрос")
                if refresh_page():
                    refreshed = True
                    inp2 = _find_input(drv)
                    before = set(_read_bubbles(drv))
                    _set_text(drv, inp2, question)
                    if not _click_send(drv):
                        try:
                            inp2.send_keys(Keys.RETURN)
                        except Exception:  # noqa: BLE001
                            _send_enter_js(drv, inp2)
                    quiet_since = time.time()
                    continue
            if cur:
                quiet_since = time.time()
            if cur and cur == stable:
                stable_n += 1
                ready = _send_ready(drv)
                # Готово, если: (а) кнопка отправки вернулась и текст не растёт
                # пару замеров — ЛЮБОЙ длины (раньше короткие ответы вида
                # «связь есть» игнорировались и ловушка висела весь таймаут);
                # или (б) длинный текст замер надолго даже без кнопки (страховка
                # от кривых DOM, где _send_ready не находит кнопку).
                # 31.12 (баг «разметил 1 из 100»): застывших замеров нужно
                # БОЛЬШЕ — генерация длинного ответа часто паузится на 4–8 с,
                # и старый порог (2 замера ≈ 6 с) отхватывал первые строки.
                if (stable_n >= 4 and ready) or (len(stable) > 20 and stable_n >= 10):
                    _log_event("answer", chars=len(stable), text=stable[:160],
                               how="стрим дочитан автоматом")
                    return stable   # стрим закончился — текст не растёт
            elif cur:
                stable = cur
                stable_n = 0
        if len(stable) > 100:
            _log_event("answer", chars=len(stable), text=stable[:160],
                       how="таймаут — забран частичный ответ")
            return stable   # таймаут, но ответ уже содержательный — отдаём что есть
        if stable:
            _log_event("answer", chars=len(stable), text=stable[:160],
                       how="таймаут — забран короткий ответ")
            return stable   # короткий, но осмысленный — тоже отдаём
        _log_event("error", text="GPT не ответил за отведённое время")
        raise RuntimeError("GPT не ответил за отведённое время (окно занято или капча?)"
                           " — можно нажать «📥 Забрать ответ», когда он допечатает")
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        # Урок 28.12: «element not interactable» и прочие капризы Selenium НЕ
        # означают, что сессия протухла — раньше здесь срывали logged_in и
        # автопилот переставал ходить в GPT до ручного «Я вошёл». Просто
        # фиксируем ошибку: сессию проверяет _looks_logged_in / «Я вошёл».
        with _state_lock:
            _state["error"] = str(exc)
        raise RuntimeError(f"Ошибка Selenium: {exc}") from exc


_last_question: str | None = None


def last_question() -> str | None:
    """Последний вопрос, отправленный в окно GPT (для кнопки «Забрать ответ»)."""
    return _last_question


def fetch_answer() -> str:
    """Прочитать ПОСЛЕДНЮЮ реплику из открытого окна GPT (кнопка «📥 Забрать
    ответ»): если авто-ловушка не дождалась/капризнула — владелец забирает
    ответ руками, история всё равно фиксируется."""
    st = _get_state()
    drv = st.get("driver")
    if drv is None:
        raise RuntimeError("Браузер не открыт — сначала «Подключить GPT»")
    bubbles = _read_bubbles(drv)
    if not bubbles:
        raise RuntimeError("В окне GPT нет сообщений — задай вопрос сначала")
    ans = bubbles[-1]
    _log_event("answer", chars=len(ans), text=ans[:160], how="забран кнопкой (ручник)")
    return ans


VERDICT_RE = re.compile(r"(КУПИТЬ|ПРОДАТЬ|ДЕРЖАТЬ|BUY|SELL|HOLD)", re.IGNORECASE)
# 31.12: раньше первая альтернатива матчит ЛЮБОЕ «число%» — если GPT написал
# что-то до строки «УВЕРЕННОСТЬ: 75%» («рынок упал на 3%…»), уверенность
# подменялась этим числом и ломала гейты. Ищем только строку «УВЕРЕННОСТЬ».
CONF_RE = re.compile(r"уверенност[ья][^\d\n]{0,20}?(\d{1,3})", re.IGNORECASE)
# английский вариант метки уверенности (GPT отвечает и по-английски)
CONF_RE_EN = re.compile(r"confidence[^\d\n]{0,20}?(\d{1,3})", re.IGNORECASE)
# фолбэк: последний «N%» в ответе — формат «ДЕРЖАТЬ (70 %)» без метки
_PCT_RE = re.compile(r"(\d{1,3})\s*%")


def parse_verdict(answer: str) -> tuple[str | None, int | None]:
    """Из текста ответа: (верdict RU, уверенность 0..100)."""
    m = VERDICT_RE.search(answer or "")
    verdict = None
    if m:
        v = m.group(1).upper()
        verdict = {"BUY": "BUY", "SELL": "SELL", "HOLD": "HOLD",
                   "КУПИТЬ": "BUY", "ПРОДАТЬ": "SELL", "ДЕРЖАТЬ": "HOLD"}.get(v)
    c = CONF_RE.search(answer or "") or CONF_RE_EN.search(answer or "")
    if not c:
        # метки нет — берём последний «N%» в тексте; первое число НЕ берём:
        # «рынок упал на 3%… УВЕРЕННОСТЬ: 75%» не должен съесть тройку
        last = None
        for last_m in _PCT_RE.finditer(answer or ""):
            last = last_m
        c = last
    conf = None
    if c:
        conf = max(0, min(100, int(c.group(1))))
    return verdict, conf


# «СТОП: 264.80 ₽» / «Рекомендуемый стоп-лосс: 0.0565» / «стоп — 50,8»
_STOP_RE = re.compile(r"стоп(?:[-\s]*лосс)?[^0-9\n]{0,24}?(\d+(?:[.,]\d+)?)", re.IGNORECASE)
# «ТЕЙК: 288.00–292.00 ₽» / «тейк-профит 0.0660» — берём ПЕРВОЕ число диапазона
_TAKE_RE = re.compile(r"тейк(?:[-\s]*профит)?[^0-9\n]{0,24}?(\d+(?:[.,]\d+)?)", re.IGNORECASE)


def parse_levels(answer: str) -> tuple[float | None, float | None]:
    """Достать из ответа GPT уровни (стоп, тейк) — они идут в EV-гейт."""
    ans = answer or ""
    def _num(m):
        if not m:
            return None
        try:
            v = float(m.group(1).replace(",", ".").replace(" ", ""))
            return v if v > 0 else None
        except (ValueError, IndexError):
            return None
    return _num(_STOP_RE.search(ans)), _num(_TAKE_RE.search(ans))


def save_qa(conn, ticker: str, question: str, answer: str,
            verdict: str | None, confidence: int | None) -> None:
    # ЭХО-ФИЛЬТР (дефект 28.12): в обучалку попадали «ответы», которые были
    # нашим же вопросом (ловушка стрима схватила эхо в окне Merlin) — такие
    # записи портили «прошлые мнения» в следующих промптах («2026-12-28: — (—%)
    # — Ты опытный трейдер...»). Не сохраняем ответ, совпадающий с вопросом.
    a = (answer or "").strip()
    q = (question or "").strip()
    if a and q and (a[:80] == q[:80] or a in q):
        return
    conn.execute(
        "INSERT INTO advisor_qa (ts, ticker, question, answer, verdict, confidence) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (datetime.now(timezone.utc).isoformat(), ticker.upper(), question,
         answer, verdict, confidence))
    conn.commit()


def recent_opinions(conn, ticker: str, limit: int = 3) -> list[dict]:
    """Последние мнения GPT по тикеру — для обучения локальной модели."""
    rows = conn.execute(
        "SELECT ts, question, answer, verdict, confidence FROM advisor_qa "
        "WHERE ticker = ? ORDER BY ts DESC LIMIT ?",
        (ticker.upper(), limit)).fetchall()
    return [{"ts": r[0], "question": r[1], "answer": r[2][:400],
             "verdict": r[3], "confidence": r[4]} for r in rows]


def build_question(ticker: str, action: str, local_ctx: dict) -> str:
    """МНОГОГРАННЫЙ вопрос GPT (просьба владельца 28.12: «не сухой вопрос по
    цифрам, а интересуйся новостями, как компания справляется, чтобы ответ
    был пищей для размышлений локальной модели»). Контекст: тех-карта +
    позиция + новости + сезонность + прогноз + прошлые вердикты GPT.
    Ответ строго в фиксированной форме — парсится и падает в базу (advisor_qa),
    откуда локальная модель учится и видит задания из поля «ЧТО ПРОВЕРИТЬ»."""
    act = {"BUY": "покупки", "SELL": "продажи"}.get(action, "оценки позиции")
    g = lambda k, d="—": local_ctx.get(k) or d  # noqa: E731
    lines = [
        "Ты опытный трейдер российского рынка (МосБиржа). Локальная модель "
        f"собрала весь контекст по бумаге {ticker} и спрашивает твоего "
        "экспертного мнения. Оцени не только цифры, но и НОВОСТНОЙ ФОН, "
        "сезонность и то, как компания справляется. Реши, как дальше быть "
        f"с {act} этой бумаги.",
        "",
        "ТЕХ-КАРТА (числа за тобой, но подкрепи вывод логикой):",
        f"• Цена сейчас: {g('price')} ₽ · за день {g('day_change')}% · "
        f"за месяц {g('month_change')}%",
        f"• Объём за день: {g('volume')} · MA10: {g('ma10')} ₽",
        f"• RSI14: {g('rsi')} "
        f"{'(перекуплен)' if _rsi_zone(g('rsi')) == 'over' else ''}"
        f"{'(перепродан)' if _rsi_zone(g('rsi')) == 'under' else ''}",
        f"• Тренд рынка (IMOEX-поводырь): {g('regime')}",
        f"• Режим торговли (владелец переключает сам): {g('mode')} — "
        f"{g('mode_desc')}. Горизонт сделки и ширина целей должны "
        f"соответствовать этому режиму.",
    ]
    if local_ctx.get("season"):
        lines += [f"• Сезонность (3 года): {local_ctx['season']}"]
    if local_ctx.get("depth3y"):
        # ВОЛНА 27: 3-летний контекст ДО сделки (владелец 30.12) — коридор,
        # положение цены, доходность по годам, макс. просадка
        lines += [
            "",
            "ИСТОРИЯ 3 ГОДА (глубокий анализ, реши сам, как это меняет решение):",
            f"• {local_ctx['depth3y']}",
        ]
    if local_ctx.get("forecast"):
        lines += [f"• Прогнозный конус на 3 дня: {local_ctx['forecast']}"]
    lines += [
        "",
        "ПОЗИЦИЯ В ПОРТФЕЛЕ:",
        f"• {g('position')}",
        "",
        f"НОВОСТИ ЗА СУТКИ (общий тон: {g('news_tone')}):",
    ]
    news = local_ctx.get("news_items") or ["(новостей за сутки по бумаге нет)"]
    lines += [f"• {n[:200]}" for n in news[:6]]
    world = local_ctx.get("world_news") or []
    if world:
        # КАРТИНА МИРА (владелец 29.12: «GPT должен сам подумать —
        # проанализировать новости в мире»): макро/мировая лента, GPT сам
        # взвешивает, что из этого двигает бумагу
        lines += [
            "",
            "КАРТИНА МИРА ЗА СУТКИ (макро и мировые события — оцени сам, "
            "что из этого двигает эту бумагу и когда отыграется):",
        ]
        lines += [f"• {w[:200]}" for w in world[:8]]
    lines += [
        "",
        "МНЕНИЕ ЛОКАЛЬНОЙ МОДЕЛИ:",
        f"• Вердикт: {g('local_verdict')} (уверенность {g('local_conf')}/100)",
    ]
    if local_ctx.get("local_reason"):
        lines += [f"• Её логика: {str(local_ctx['local_reason'])[:300]}"]
    if local_ctx.get("gpt_opinions"):
        lines += ["ТВОИ ПРОШЛЫЕ ВЕРДИКТЫ ПО ЭТОЙ БУМАГЕ (помни их, не противоречь "
                  "без причины — если поменял мнение, объясни что изменилось):"]
        lines += [f"• {o}" for o in local_ctx["gpt_opinions"][:3]]
    # Вопрос про ПОЗИЦИЮ (владелец 29.12: «проанализировать ситуацию с этой
    # позицией»): если бумага в портфеле — спрос решения по позиции, а не
    # абстрактное «покупать ли»
    has_pos = "позиции в портфеле нет" not in str(g("position"))
    lines += [
        "",
        "Вопрос (ответь как эксперт человеку, который держит эти деньги):",
        ("1. Что делать с позицией: держать, продать или усреднить — и почему?"
         if has_pos else
         f"1. {act.capitalize()} {ticker} сейчас — да/нет и почему?"),
        "1а. Твоё мнение о позиции в целом: по какой логике она открыта, "
        "хорош ли средний ценой входа, что бы ты сделал на нашем месте?",
        "1б. Какие новости/события связаны с этой позицией ПРЯМО СЕЙЧАС "
        "(дивиденды, отчёт, ставка ЦБ, санкции, отраслевые драйверы) — назови "
        "2-3 конкретных и за чем следить в ближайшие дни?",
        "2. НОВОСТНОЙ РАЗБОР (самостоятельный — это главное): пройдись по "
        "лентам выше и скажи, какие 2-3 новости РЕАЛЬНО двигают эту бумагу "
        "сейчас, какие катализаторы в ближайшие 1-3 дня, насколько это уже "
        "вшито в цену, и как компания/отрасль справляется?",
        "3. Куда поставить стоп и тейк, сколько дней держать?",
        "4. Что в мировой и макро-повестке (ставки, нефть, геополитика, "
        "курс рубля) может двинуть эту бумагу в ближайшие дни — и в какую "
        "сторону?",
        "5. Главный риск, который может убить сделку.",
        "6. Что ещё стоит проверить (твоё задание локальной модели — что "
        "мы упустили, где цифры могут врать)?",
        "",
        "Ответь СТРОГО в этом формате (все строки, цены в рублях):",
        "ВЕРДИКТ: КУПИТЬ или ПРОДАТЬ или ДЕРЖАТЬ",
        "УВЕРЕННОСТЬ: <число 0-100>%",
        "СТОП: <цена> ₽",
        "ТЕЙК: <цена> ₽",
        "ГОРИЗОНТ: <дней 1-10>",
        "КЛЮЧЕВОЙ ФАКТОР: одна строка — что решает сделку",
        "НОВОСТИ ПОЗИЦИИ: 1-2 строки — 2-3 события, связанные с позицией "
        "(дивиденды/отчёт/ставка/отрасль), и за чем следить",
        "НОВОСТНОЙ ФОН: 1-2 строки — что в новостях и как это влияет",
        "РИСКИ: 1-2 строки — главный риск и что может пойти не так",
        "ЧТО ПРОВЕРИТЬ: 1-2 строки — задание локальной модели, что упущено",
        "ОБОСНОВАНИЕ: 3-5 строк — связная логика: тренд + новости + сезонность.",
        "Никакого текста до строки ВЕРДИКТ и после обоснования.",
    ]
    return "\n".join(lines)


def _rsi_zone(rsi) -> str:
    """over / under / '' — для пометки перекупленности в промпте."""
    try:
        v = float(rsi)
        return "over" if v >= 70 else ("under" if v <= 30 else "")
    except (TypeError, ValueError):
        return ""


def build_history_question(ticker: str, stats: dict, news_items: list[str],
                            world_news: list[str]) -> str:
    """Вопрос GPT по ИСТОРИИ бумаги за 3 года (запрос владельца 29.12:
    «отдать всё это в GPT и спросить мнения структурировано, с учётом его
    мозгов, новостей и анализа; форму сделать так, чтобы локальной модели
    было проще анализировать»). Ответ строго фиксированной формы — падает в
    advisor_qa, поля КАРТИНА/ВЫБРОСЫ/СЕЗОННОСТЬ/ЗАДАНИЕ читает локальная модель.
    """
    g = lambda k, d="—": stats.get(k) or d  # noqa: E731
    seas = "; ".join(
        f"мес{r.get('month')}: {r.get('avg_%')}% (лет {r.get('years')}, "
        f"плюс в {r.get('win_rate_%')}%)"
        for r in (stats.get("seasonality") or []) if r.get("avg_%") is not None)
    outs = "; ".join(
        f"{o.get('date')}: {o.get('move_%'):+.1f}% (z={o.get('z')})"
        for o in (stats.get("outliers") or [])[:5])
    yrs = "; ".join(
        f"{y.get('year')}: {y.get('return_%'):+.1f}% (вол {y.get('vol_annual_%')}%, "
        f"просадка {y.get('max_dd_%')}%)"
        for y in (stats.get("years") or []))
    wi = "; ".join(f"{r.get('label')}: {r.get('value'):,.0f} ₽ ({r.get('pnl_%'):+.1f}%)"
                   for r in (stats.get("what_if") or [])).replace(",", " ")
    fc = stats.get("forecast") or {}
    fcp = (fc.get("points") or [{}])[-1]
    lines = [
        "Ты опытный трейдер российского рынка. Локальная модель собрала "
        f"полную историю бумаги {ticker} за 3 года и просит твоего "
        "структурированного мнения: что говорит история, что значат выбросы, "
        "чем это опасно или интересно прямо сейчас. Сначала сам оцени "
        "новости, потом историю.",
        "",
        f"ТЕКУЩАЯ ЦЕНА: {g('price')} ₽",
    ]
    if stats.get("history_verdict"):
        lines += [f"ИТОГ МОДЕЛИ ПРОСТЫМИ СЛОВАМИ: {stats['history_verdict']}"]
    lines += [
        f"КОРИДОР 3 ГОДА: {stats.get('range_3y')}",
        f"ИТОГ ЗА ПЕРИОД: {g('total_return_%')}%, волатильность "
        f"{g('vol_annual_%')}% годовых, макс. просадка {g('max_dd_%')}%, "
        f"тренд по Калману: {g('kalman_trend')}",
        f"ПО ГОДАМ: {yrs or 'нет данных'}",
        f"СЕЗОННОСТЬ (средняя доходность месяца за годы): {seas or 'нет данных'}",
        f"ВЫБРОСЫ |z|>3 (дни, когда движение было экстремальным — такое "
        f"бывает реже 1 раза на ~700 торговых дней): {outs or 'не было'}",
        f"А ЕСЛИ БЫ КУПИЛ (100 000 ₽): {wi or 'нет данных'}",
        f"ПРОГНОЗНЫЙ КОНУС модели на месяц: центр {fcp.get('center', '—')} ₽, "
        f"коридор [{fcp.get('lower', '—')} … {fcp.get('upper', '—')}]",
        "",
        "НОВОСТИ ПО БУМАГЕ ЗА СУТКИ:",
    ]
    lines += [f"• {n[:200]}" for n in (news_items or ["(новостей нет)"])[:4]]
    if world_news:
        lines += ["КАРТИНА МИРА (оцени сам, что из этого двигает бумагу):"]
        lines += [f"• {w[:200]}" for w in world_news[:5]]
    lines += [
        "",
        "Ответь СТРОГО в этом формате (это прочитает локальная модель — "
        "короткие конкретные строки, без воды):",
        "ВЕРДИКТ: КУПИТЬ или ПРОДАТЬ или ДЕРЖАТЬ (отношение к бумаге сейчас)",
        "УВЕРЕННОСТЬ: <число 0-100>%",
        "КАРТИНА ИСТОРИИ: 2-3 строки простыми словами — что история говорит "
        "частному инвестору (где цена в коридоре, какой характер у бумаги)",
        "ВЫБРОСЫ: 1-2 строки — чем были вызваны резкие дни и чего ждать",
        "НОВОСТНОЙ КОРИДОР: 2-3 строки — по датам выбросов: какая новость/"
        "событие могла вызвать каждое движение и почему так могло сыграть "
        "(это пойдёт в журнал анализа — свяжи математику с новостями)",
        "СЕЗОННОСТЬ: 1-2 строки — текущий месяц исторически сильный/слабый?",
        "НОВОСТНОЙ ВЕС: 1-2 строки — перевешивают ли новости историю",
        "РИСКИ: 1-2 строки — главный риск и стоп, где страховка",
        "ЧТО ПРОВЕРИТЬ: 1-2 строки — задание локальной модели, что упущено",
        "ОБОСНОВАНИЕ: 3-4 строки — связная логика: история + новости + сезонность.",
        "Никакого текста до строки ВЕРДИКТ и после обоснования.",
    ]
    return "\n".join(lines)
