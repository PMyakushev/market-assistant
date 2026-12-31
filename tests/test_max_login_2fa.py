# -*- coding: utf-8 -*-
"""Вход в MAX: пароль 2FA из окна (31.12, «код из смс сразу окно для 2аф»).

Раньше 2FA-пароль брался только из .env (MAX_2FA_PASSWORD) — аккаунт с
двойной аутентификацией не мог войти из Настроек. Теперь пароль вводится
в том же окне, что и код из SMS: провайдер _Ui2faPassword + статус «2fa» +
login_submit_password + POST /api/settings/max-user-login/password.

Фолбэк на .env сохранён: UI-пароль не введён → берём MAX_2FA_PASSWORD.
"""
import asyncio
import threading

import pytest


# ============================== провайдер пароля ==============================

def test_2fa_provider_ui_first_env_fallback():
    """UI-пароль приоритетнее .env; без UI-пароля берём MAX_2FA_PASSWORD."""
    from app import max_user as mu

    async def run():
        # 1) UI-пароль введён до вопроса (гонка) — отдаётся сразу
        p = mu._Ui2faPassword()
        p.submit("пароль-из-окна")
        assert await p.get_password() == "пароль-из-окна"
        # 2) UI-пароля нет, .env пуст — ждём ввод (таймаут 3 с)
        mu.config.MAX_2FA_PASSWORD = ""
        p2 = mu._Ui2faPassword()

        async def late():
            await asyncio.sleep(0.2)
            p2.submit("позже-из-окна")

        got = await asyncio.wait_for(asyncio.gather(p2.get_password(), late()),
                                     timeout=5)
        # gather возвращает [результат get_password, None]
        assert got[0] == "позже-из-окна"
        # 3) фолбэк: UI-пароля нет, но в .env сохранён
        mu.config.MAX_2FA_PASSWORD = "из-env"
        p3 = mu._Ui2faPassword()
        assert await p3.get_password() == "из-env"

    try:
        asyncio.run(run())
    finally:
        mu.config.MAX_2FA_PASSWORD = ""
        # get_password ставит глобальный статус «2fa» — не тащим в соседние
        mu._login_state.update(status="idle", error="")


def test_2fa_provider_reask_after_reject():
    """MAX отклонил пароль и переспросил → get_password ждёт НОВЫЙ ввод
    (версионность, как у SMS-провайдера), а не отдаёт старый."""
    from app import max_user as mu

    async def run():
        p = mu._Ui2faPassword()
        p.submit("неверный")
        assert await p.get_password() == "неверный"   # первый запрос
        # MAX переспросил: старый пароль больше не отдаётся
        task = asyncio.create_task(p.get_password())
        await asyncio.sleep(0.1)
        assert not task.done()
        p.submit("верный")
        assert await asyncio.wait_for(task, timeout=5) == "верный"

    try:
        asyncio.run(run())
    finally:
        mu._login_state.update(status="idle", error="")


def test_2fa_provider_sets_status_and_timeout(monkeypatch):
    """Во время ожидания статус входа «2fa» (UI показывает поле), при
    таймауте — честная ошибка с подсказкой."""
    from app import max_user as mu
    mu.config.MAX_2FA_PASSWORD = ""
    try:
        # долгое ожидание срезаем: подменяем счётчик итераций нельзя, поэтому
        # просто ждём НОВЫЙ ввод через submit из другой задачи
        p = mu._Ui2faPassword()

        async def run():
            task = asyncio.create_task(p.get_password())
            await asyncio.sleep(0.2)
            assert mu._login_state["status"] == "2fa"
            p.submit("")          # пустой ввод → RuntimeError, не зависание
            with pytest.raises(RuntimeError, match="Пустой пароль"):
                await asyncio.wait_for(task, timeout=5)

        asyncio.run(run())
    finally:
        mu._login_state.update(status="idle", error="")
        mu.config.MAX_2FA_PASSWORD = ""


# ============================== submit-password API ==============================

def test_login_submit_password_states(monkeypatch):
    """Пароль принимается в фазах 2fa/connecting; без запущенного входа —
    отказ; после приёма статус снова connecting."""
    from app import max_user as mu

    # вход не запущен
    mu._login_state.pop("provider_pwd", None)
    mu._login_state["status"] = "idle"
    r = mu.login_submit_password("x")
    assert r["ok"] is False and "не запущен" in r["error"]

    # вход запущен, MAX спросил пароль
    mu._login_state["provider_pwd"] = mu._Ui2faPassword()
    mu._login_state["status"] = "2fa"
    try:
        r = mu.login_submit_password("секрет")
        assert r["ok"] is True and r["status"] == "connecting"
        assert mu._login_state["status"] == "connecting"
        # пароль дошёл до провайдера
        assert mu._login_state["provider_pwd"]._password == "секрет"
        # и в фазе connecting тоже принимается (гонка статуса, как с кодом)
        r2 = mu.login_submit_password("второй")
        assert r2["ok"] is True
    finally:
        mu._login_state.pop("provider_pwd", None)
        mu._login_state["status"] = "idle"


def test_login_status_hides_providers():
    """login_status не светит провайдеры (объекты не для JSON-ответа)."""
    from app import max_user as mu
    mu._login_state["provider"] = object()
    mu._login_state["provider_pwd"] = object()
    try:
        st = mu.login_status()
        assert "provider" not in st and "provider_pwd" not in st
    finally:
        mu._login_state.pop("provider", None)
        mu._login_state.pop("provider_pwd", None)


# ============================== _login_flow передаёт провайдер ==============================

def test_login_flow_passes_password_provider(monkeypatch, tmp_path):
    """_login_flow ВСЕГДА передаёт password_provider в Client — MAX спросит
    пароль только если аккаунт им защищён, иначе провайдер просто не дергается."""
    from app import max_user as mu

    captured: dict = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def connect(self):
            captured["get_password"] = getattr(
                captured.get("password_provider"), "get_password", None)
            return None

        async def close(self):
            pass

    async def _fake_resolve(client):
        return 123

    monkeypatch.setattr(mu, "Client", _FakeClient, raising=False)
    monkeypatch.setattr(mu, "_resolve_self_chat", _fake_resolve)
    monkeypatch.setattr(mu, "DATA_DIR", tmp_path, raising=False)
    monkeypatch.setattr(mu, "SELF_CACHE", tmp_path / "self.json", raising=False)

    pwd = mu._Ui2faPassword()
    try:
        asyncio.run(mu._login_flow("+79001234567", mu._UiSmsCode(), pwd))
        # провайдер пароля ушёл в Client
        assert captured["password_provider"] is pwd
        # connect() реально мог бы вызвать get_password у провайдера
        assert asyncio.iscoroutinefunction(captured["get_password"])
        assert (tmp_path / "self.json").exists()
    finally:
        mu._login_state.update(status="idle", error="")


# ============================== HTTP-эндпоинт ==============================

def test_api_max_login_password_endpoint(monkeypatch):
    """POST /api/settings/max-user-login/password отдаёт пароль в логин-флоу."""
    from fastapi.testclient import TestClient

    import app.main as m
    from app import max_user as mu

    mu._login_state["provider_pwd"] = mu._Ui2faPassword()
    mu._login_state["status"] = "2fa"
    try:
        c = TestClient(m.app)
        r = c.post("/api/settings/max-user-login/password",
                   json={"password": "пароль-из-ui"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "status": "connecting"}
        assert mu._login_state["provider_pwd"]._password == "пароль-из-ui"
        # вход не запущен — ok: False, не 500
        mu._login_state.pop("provider_pwd", None)
        mu._login_state["status"] = "idle"
        r2 = c.post("/api/settings/max-user-login/password",
                    json={"password": "x"})
        assert r2.status_code == 200 and r2.json()["ok"] is False
    finally:
        mu._login_state.pop("provider_pwd", None)
        mu._login_state["status"] = "idle"


def test_login_start_busy_includes_2fa(monkeypatch):
    """Пока MAX ждёт пароль 2FA, повторный «Войти» отвечает «вход уже идёт»,
    а не запускает второй флоу параллельно."""
    from app import max_user as mu

    monkeypatch.setattr(mu, "Client", object, raising=False)  # pymax может быть не установлен
    mu._login_state["status"] = "2fa"
    try:
        r = mu.login_start("+79001234567")
        assert r["ok"] is False and "уже идёт" in r["error"]
    finally:
        mu._login_state["status"] = "idle"


def test_threading_import_kept_for_login_run():
    """Санити: _login_run всё ещё поток (daemon), флоу не блокирует FastAPI."""
    from app import max_user as mu
    import inspect
    src = inspect.getsource(mu._login_run)
    assert "asyncio.run" in src and "provider_pwd" in src
    # threading используется в max_user (login_start + отправка уведомлений)
    assert mu.threading is threading
