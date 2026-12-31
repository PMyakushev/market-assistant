"""Конфигурация market-assistant — чтение .env и значения по умолчанию.

Секреты (токен T-Invest) хранятся ТОЛЬКО в .env в корне проекта.
.env в git не попадает (.gitignore). Токен можно ввести через веб-интерфейс
(вкладка «Настройки») — POST /api/settings запишет его в .env сам.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

# Корень проекта (папка выше app/) — там лежат .env и prompts/
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Загружаем .env при импорте модуля
for candidate in (PROJECT_ROOT / ".env", Path(__file__).resolve().parent / ".env"):
    if candidate.is_file():
        load_dotenv(candidate, override=False)


def _env_bool(name: str, default: bool) -> bool:
    """Читает булеву переменную окружения ('true'/'1'/'yes' = True)."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "да")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


class Config:
    """Все настройки приложения. Секреты хранятся ТОЛЬКО в .env."""

    # --- T-Invest ---
    T_INVEST_TOKEN: str = os.getenv("T_INVEST_TOKEN", "").strip()
    # Явный accountId (v30.23, урок 31.12): если у токена несколько счетов,
    # «первый» из GetAccounts может оказаться не тем, что вы видите в
    # приложении (кассы не сходились, ордера падали 30049). Закрепляется
    # в Настройках; пусто = вести себя по-старому (первый счёт).
    T_INVEST_ACCOUNT_ID: str = os.getenv("T_INVEST_ACCOUNT_ID", "").strip()
    # 27.12.2026: песочница по умолчанию ВЫКЛЮЧЕНА (владелец работает на боевом
    # счёте; вернуть можно T_INVEST_SANDBOX=1 в .env)
    SANDBOX: bool = _env_bool("T_INVEST_SANDBOX", False)
    # Полуавтомат: клик «Исполнить» по совету агента на РЕАЛЬНОМ счёте.
    # По умолчанию ВЫКЛЮЧЕНО (прод-ордера запрещены). Включается осознанно:
    # ALLOW_REAL_ORDERS=1 в .env + перезапуск. Решение о сделке всегда за человеком.
    ALLOW_REAL_ORDERS: bool = _env_bool("ALLOW_REAL_ORDERS", False)

    # --- Ollama (локальная LLM; ПК: RTX 5060 Ti 16 ГБ + 48 ГБ ОЗУ) ---
    OLLAMA_URL: str = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/")
    # Модель пользователя, уже установленная в Ollama (контекст 32k)
    LLM_MODEL: str = os.getenv("LLM_MODEL", "qwen-coder-32k")
    LLM_TIMEOUT: int = int(_env_float("LLM_TIMEOUT", 300))
    # Контекст Ollama: 32k — влезает и промпт с новостями, и трёхлетняя история
    LLM_NUM_CTX: int = int(_env_float("LLM_NUM_CTX", 32768))
    # 31.12 (владелец: «проц/оперативку/видеопамять грузи на 70%, чтобы решения
    # принимались быстро и оперативно»): 70% логических ядер на поток LLM —
    # Ollama быстрее отвечает и не душит систему целиком. Видеопамятью Ollama
    # управляет сама (процента не существует), ускорение даёт keep_alive:
    # модель живёт в VRAM/ОЗУ между запросами и не перезагружается.
    LLM_CPU_PERCENT: float = _env_float("LLM_CPU_PERCENT", 70)
    LLM_KEEP_ALIVE_MIN: int = int(_env_float("LLM_KEEP_ALIVE_MIN", 30))

    # --- Переключатель движка анализа: ollama | claude ---
    # ollama  — локальная модель на этом ПК (дефолт);
    # claude  — API Anthropic: впишите СВОЙ ключ (console.anthropic.com)
    #           в ANTHROPIC_API_KEY в .env. Ключ хранится только в .env.
    LLM_ENGINE: str = os.getenv("LLM_ENGINE", "ollama").strip().lower()
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "").strip()
    ANTHROPIC_MODEL: str = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5").strip()

    # --- Платный GPT-советник (getmerlin.in через Selenium) ---
    # 27.12.2026: ответ внешнего GPT считается «60% правды» (вес 0.6 против
    # 0.4 у локальной модели) и подмешивается в промпт локальной — она учится.
    # Креды ТОЛЬКО в .env (MERLIN_LOGIN / MERLIN_PASSWORD), в git не попадают.
    GPT_ADVISOR_ENABLED: bool = _env_bool("GPT_ADVISOR_ENABLED", True)
    MERLIN_LOGIN: str = os.getenv("MERLIN_LOGIN", "").strip()
    MERLIN_PASSWORD: str = os.getenv("MERLIN_PASSWORD", "").strip()

    # --- MAX (мессенджер max.ru): уведомления о сделках через Bot API ---
    # 31.12.2026: о каждой ФАКТИЧЕСКОЙ сделке (журнал agent_trades) бот
    # присылает сообщение владельцу. Токен бота — ТОЛЬКО в .env
    # (MAX_BOT_TOKEN), получатель — MAX_CHAT_ID (диалог «бот ↔ владелец»,
    # ловится кнопкой «Найти чат» в Настройках), MAX_USER_ID — запасной
    # адресат, MAX_NOTIFY_ENABLED — выключатель.
    MAX_BOT_TOKEN: str = os.getenv("MAX_BOT_TOKEN", "").strip()
    MAX_CHAT_ID: str = os.getenv("MAX_CHAT_ID", "").strip()
    MAX_USER_ID: str = os.getenv("MAX_USER_ID", "").strip()
    MAX_NOTIFY_ENABLED: bool = _env_bool("MAX_NOTIFY_ENABLED", True)
    # 31.12.2026 (волна v30.23): второй канал — «от своего имени» через PyMax
    # (юзербот): события сделок себе в личку + журнал раз в N часов. Телефон —
    # в .env; сессия (data/max_user.db) создаётся один раз скриптом
    # МАКС_ВХОД.bat (SMS-код). Неофициальный API — выключатель под рукой.
    MAX_USER_PHONE: str = os.getenv("MAX_USER_PHONE", "").strip()
    # 31.12 (владелец: «может, надо пароль вводить, двойная аутентификация?»):
    # если в MAX включён пароль (2FA), PyMax спросит его при первом входе.
    # Задаётся в Настройках, хранится ТОЛЬКО в .env, в git не попадает.
    MAX_2FA_PASSWORD: str = os.getenv("MAX_2FA_PASSWORD", "").strip()
    MAX_SELF_ENABLED: bool = _env_bool("MAX_SELF_ENABLED", False)
    MAX_JOURNAL_HOURS: int = int(_env_float("MAX_JOURNAL_HOURS", 3))
    # id чата/канала-получателя (владелец создал канал «Traider»); пусто =
    # берётся выбор из МАКС_ВХОД.bat (кэш) или чат «с самим собой»
    MAX_SELF_CHAT_ID: str = os.getenv("MAX_SELF_CHAT_ID", "").strip()
    # Авто-прогон всех накопленных новостей через GPT (разметка
    # тикеры/настроение/пусто) каждые N часов; 0 = выключить (ручник остаётся)
    NEWS_GPT_CLASSIFY_HOURS: int = int(_env_float("NEWS_GPT_CLASSIFY_HOURS", 4))

    # --- Риск-лимиты (дефолты; совпадают с RiskLimits в risk_manager.py) ---
    MAX_RISK_PER_TRADE_RUB: float = _env_float("MAX_RISK_PER_TRADE_RUB", 15000)
    MAX_ISSUER_PERCENT: float = _env_float("MAX_ISSUER_PERCENT", 20)
    # секторальный лимит: LKOH+ROSN+TATN по 18% — формально ок по эмитенту,
    # но 54% в одном секторе недопустимы
    MAX_SECTOR_EXPOSURE_PCT: float = _env_float("MAX_SECTOR_EXPOSURE_PCT", 35)
    DAILY_MAX_LOSS_PERCENT: float = _env_float("DAILY_MAX_LOSS_PERCENT", 3)
    MIN_CONFIDENCE: int = int(_env_float("MIN_CONFIDENCE", 75))
    MIN_RISK_REWARD: float = _env_float("MIN_RISK_REWARD", 1.5)

    # --- Сервис ---
    API_PORT: int = int(_env_float("API_PORT", 8920))

    # --- Накопление данных (фоновый сборщик) ---
    COLLECT_INTERVAL_MIN: int = int(_env_float("COLLECT_INTERVAL_MIN", 30))
    # Тикеры для фонового сбора свечей (через запятую)
    WATCHLIST: str = os.getenv("WATCHLIST", "SBER,GAZP,LKOH,GMKN").strip()

    # --- Новости (RSS, без ключей) ---
    RSS_FEEDS: str = os.getenv("RSS_FEEDS", "").strip()   # "Источник|url,Источник|url"

    # --- Пути ---
    PROJECT_ROOT: Path = PROJECT_ROOT
    # БД SQLite: market_assistant.db в корне проекта (путь можно переопределить в .env)
    _db_raw = os.getenv("DB_PATH", "").strip()
    DB_PATH: Path = (Path(_db_raw) if Path(_db_raw).is_absolute()
                     else PROJECT_ROOT / _db_raw) if _db_raw \
        else PROJECT_ROOT / "market_assistant.db"
    PROMPTS_DIR: Path = PROJECT_ROOT / "prompts"

    # --- Безопасность ---
    @classmethod
    def demo_mode(cls) -> bool:
        """DEMO-режим: токена нет — работаем на синтетических данных."""
        return not cls.T_INVEST_TOKEN

    @classmethod
    def as_dict(cls) -> dict:
        """Словарь настроек для отдачи в веб-интерфейс. Токен не отдаём."""
        return {
            "tinkoff_token_set": bool(cls.T_INVEST_TOKEN),
            "t_invest_account_id": cls.T_INVEST_ACCOUNT_ID,
            "sandbox": cls.SANDBOX,
            "allow_real_orders": cls.ALLOW_REAL_ORDERS,
            "demo_mode": cls.demo_mode(),
            "ollama_url": cls.OLLAMA_URL,
            "llm_model": cls.LLM_MODEL,
            "llm_engine": cls.LLM_ENGINE,
            "claude_key_set": bool(cls.ANTHROPIC_API_KEY),
            # креды Merlin не отдаём — только факт «заданы/нет»
            "merlin_login_set": bool(cls.MERLIN_LOGIN),
            "merlin_password_set": bool(cls.MERLIN_PASSWORD),
            "gpt_advisor_enabled": cls.GPT_ADVISOR_ENABLED,
            # MAX: токен не отдаём — только факт «задан/нет»
            "max_token_set": bool(cls.MAX_BOT_TOKEN),
            "max_chat_id": cls.MAX_CHAT_ID,
            "max_user_id": cls.MAX_USER_ID,
            "max_notify_enabled": cls.MAX_NOTIFY_ENABLED,
            "max_user_phone_set": bool(cls.MAX_USER_PHONE),
            "max_2fa_password_set": bool(cls.MAX_2FA_PASSWORD),
            "max_self_enabled": cls.MAX_SELF_ENABLED,
            "max_journal_hours": cls.MAX_JOURNAL_HOURS,
            "llm_timeout": cls.LLM_TIMEOUT,
            "llm_cpu_percent": cls.LLM_CPU_PERCENT,
            "llm_keep_alive_min": cls.LLM_KEEP_ALIVE_MIN,
            "max_risk_per_trade_rub": cls.MAX_RISK_PER_TRADE_RUB,
            "max_issuer_percent": cls.MAX_ISSUER_PERCENT,
            "daily_max_loss_percent": cls.DAILY_MAX_LOSS_PERCENT,
            "min_confidence": cls.MIN_CONFIDENCE,
            "min_risk_reward": cls.MIN_RISK_REWARD,
            "api_port": cls.API_PORT,
        }


config = Config()
