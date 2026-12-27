"""Сборка user-промпта по шаблону из prompts/USER_PROMPT_TEMPLATE.md.

Шаблон лежит файлом на диске — его можно править без изменения кода.
"""
import logging
import os
import re
from pathlib import Path

from .config import config

log = logging.getLogger("market-assistant.prompt")


def load_template(filename: str) -> str:
    """Читает шаблон промпта с диска (простое чтение без кэша)."""
    path: Path = config.PROMPTS_DIR / filename
    if not path.is_file():
        raise FileNotFoundError(f"Шаблон промпта не найден: {path}")
    return path.read_text(encoding="utf-8")


def load_system_prompt(context: dict | None = None) -> str:
    """Системный промпт трейдера. Имя файла можно переопределить через env
    SYSTEM_PROMPT_FILE — например, SYSTEM_PROMPT_8B.md (упрощённый для слабой
    локальной модели: пошаговый алгоритм + пример ответа).

    context — необязательные значения для подстановки в {плейсхолдеры}
    (например {"min_confidence": 75}); при ошибке подстановки возвращается
    сырой текст."""
    name = os.environ.get("SYSTEM_PROMPT_FILE") or "SYSTEM_PROMPT.md"
    text = load_template(name)
    if context:
        try:
            text = text.format(**context)
        except (KeyError, ValueError, IndexError):
            pass  # сырой текст лучше падающего сервера
    return text


def _fmt(value) -> str:
    """Форматирование значения для вставки в шаблон (None -> '—')."""
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.4g}"
    if isinstance(value, list):
        return ", ".join(_fmt(v) for v in value) if value else "—"
    return str(value)


def build_user_prompt(context: dict) -> str:
    """Подставляет {плейсхолдеры} в шаблон USER_PROMPT_TEMPLATE.md.

    context — словарь значений; отсутствующие ключи вставляются как '—'.
    """
    template = load_template("USER_PROMPT_TEMPLATE.md")
    keys = set()
    for m in re.finditer(r"\{([a-z_0-9]+)\}", template):
        keys.add(m.group(1))
    filled = {k: _fmt(context.get(k)) for k in keys}
    try:
        return template.format(**filled)
    except (KeyError, ValueError, IndexError):
        # чужие фигурные скобки в шаблоне (JSON-примеры, литералы) ломают
        # str.format — подставляем значения простым поиском {ключ},
        # остальное оставляем как есть; сервер не падает
        log.warning("Ошибка format() шаблона USER_PROMPT_TEMPLATE.md — "
                    "подставляю плейсхолдеры поиском (проверьте фигурные скобки)")
        out = template
        for k, v in filled.items():
            out = out.replace("{" + k + "}", v)
        return out
