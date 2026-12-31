"""Клиент Ollama: /api/chat с форматом JSON.

Локальная LLM только СОВЕТУЕТ — она возвращает JSON-решение, которое затем
проходит жёсткий риск-фильтр в risk_manager.py и не отправляет ордера сама.
"""
import json
import logging
import os
from typing import Any

import httpx

from .config import config

log = logging.getLogger("market-assistant.llm")


class LLMError(Exception):
    """Ошибка взаимодействия с Ollama / некорректный ответ модели."""


# Строгая схема торгового сигнала: передаётся в Ollama как format=<schema>
# (Structured Outputs) — модель физически не может вернуть не-JSON или пропустить
# обязательные поля. Схема выровнена по фактическому формату из
# prompts/SYSTEM_PROMPT.md (поля order_type/time_horizon/sentiment_score там
# НЕ используются — не выдумываем то, что модель не должна отдавать).
SIGNAL_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ticker": {"type": "string"},
        "action": {"type": "string", "enum": ["BUY", "SELL", "HOLD"]},
        "limit_price": {"type": ["number", "null"]},
        "quantity_lots": {"type": "integer"},
        "stop_loss_price": {"type": ["number", "null"]},
        "take_profit_price": {"type": ["number", "null"]},
        "risk_reward_ratio": {"type": ["number", "null"]},
        "confidence_score": {"type": "integer", "minimum": 0, "maximum": 100},
        "reason": {"type": "string"},
    },
    "required": ["ticker", "action", "quantity_lots", "confidence_score", "reason"],
}


def build_messages(system_prompt: str, user_prompt: str) -> list[dict[str, str]]:
    """Собирает массив сообщений для /api/chat."""
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _post_chat(payload: dict, url: str) -> httpx.Response:
    with httpx.Client(timeout=config.LLM_TIMEOUT) as client:
        return client.post(url, json=payload)


def _chat_claude(system_prompt: str, user_prompt: str) -> str:
    """Движок «claude»: API Anthropic (Messages API) с ключом владельца из .env.

    Ключ — только собственный ключ владельца (console.anthropic.com), хранится
    в .env (ANTHROPIC_API_KEY), не логируется. JSON-режим: модель просят вернуть
    JSON — далее стандартный extract_json.
    """
    headers = {
        "x-api-key": config.ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    payload = {
        "model": config.ANTHROPIC_MODEL,
        "max_tokens": 2048,
        "temperature": 0.1,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
    }
    try:
        resp = httpx.post("https://api.anthropic.com/v1/messages",
                          headers=headers, json=payload,
                          timeout=config.LLM_TIMEOUT)
    except httpx.HTTPError as exc:
        raise LLMError(f"Claude API недоступен: {exc}") from exc
    if resp.status_code == 401:
        raise LLMError("Claude API: ключ отклонён (401) — проверьте ANTHROPIC_API_KEY в .env")
    if resp.status_code != 200:
        raise LLMError(f"Claude API: HTTP {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    blocks = data.get("content", [])
    text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
    if not text.strip():
        raise LLMError("Claude API: пустой ответ")
    return text


def chat(system_prompt: str, user_prompt: str, fmt: dict | None = None) -> str:
    """Запрос к выбранному движку анализа (config.LLM_ENGINE).

    'claude'  — API Anthropic с личным ключом владельца (см. _chat_claude);
    'ollama'  — локальная Ollama (дефолт): Structured Outputs с фолбэком на
                format="json". Если Ollama недоступна — понятная ошибка.
    fmt — JSON-схема ответа (Structured Outputs). None — свободный текст
    (нарративы, обзоры). КАЖДОМУ типу запроса — СВОЯ схема: общая схема
    торгового сигнала физически не давала модели вернуть {"items":[...]}
    или {"summary": "..."}.
    """
    if config.LLM_ENGINE == "claude" and config.ANTHROPIC_API_KEY:
        return _chat_claude(system_prompt, user_prompt)
    return _chat_ollama(system_prompt, user_prompt, fmt)


# Схемы ответов по типам задач (слабая модель лучше держит маленькую схему)
AGENT_SIGNAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["BUY", "SELL", "HOLD"]},
        "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
        "reason": {"type": "string"},
        "stop_loss_price": {"type": ["number", "null"]},
        "take_profit_price": {"type": ["number", "null"]},
    },
    "required": ["action", "confidence", "reason"],
}
FORECAST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string"},
                    "change_pct_5d": {"type": "number"},
                    "change_pct_15d": {"type": "number"},
                    "comment": {"type": "string"},
                },
                "required": ["ticker", "change_pct_5d", "change_pct_15d"],
            },
        },
    },
    "required": ["items"],
}
SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
}


def _llm_threads() -> int:
    """70% логических ядер на поток модели (владелец 31.12: «грузи на 70%,
    чтобы решения принимались быстро и оперативно»). Быстрее ответ и системе
    остаётся воздух на торговые запросы."""
    try:
        cores = len(os.sched_getaffinity(0))  # Windows — нет такой функции
    except (AttributeError, TypeError):
        cores = os.cpu_count() or 4
    return max(1, round(cores * min(100.0, max(1.0, config.LLM_CPU_PERCENT)) / 100.0))


def _chat_ollama(system_prompt: str, user_prompt: str, fmt: dict | None = None) -> str:
    """Отправляет запрос в Ollama /api/chat, возвращает «сырой» текст ответа.

    Сначала пробуем Structured Outputs (format=JSON-схема): старые версии
    Ollama на неё отвечают 400 — тогда фолбэк на format="json" + extract_json.
    fmt=None — свободный текст без format вообще.
    """
    base_payload: dict[str, Any] = {
        "model": config.LLM_MODEL,
        "messages": build_messages(system_prompt, user_prompt),
        "stream": False,
        # keep_alive: модель живёт в памяти между запросами — первые ответы
        # больше не ждут перезагрузки весов (главный источник «медленно»)
        "keep_alive": f"{max(1, int(config.LLM_KEEP_ALIVE_MIN))}m",
        "options": {
            "temperature": 0.1,
            "num_ctx": config.LLM_NUM_CTX,   # 32k: промпт + новости + история
            "num_thread": _llm_threads(),    # 70% ядер (см. config.LLM_CPU_PERCENT)
        },
    }
    if fmt is not None:
        base_payload["format"] = fmt
    url = config.OLLAMA_URL + "/api/chat"

    try:
        resp = _post_chat(base_payload, url)
    except httpx.HTTPError as exc:
        raise LLMError(
            f"Ollama недоступна по адресу {config.OLLAMA_URL}. "
            f"Проверьте, что Ollama запущена (команда: ollama serve). Ошибка: {exc}"
        ) from exc
    if fmt is not None and resp.status_code in (400, 404, 422):
        # старая Ollama не понимает схему в format — фолбэк на простой JSON-режим
        log.warning("llm: structured outputs отклонены (%s) — фолбэк на format=json",
                    resp.status_code)
        resp = _post_chat(dict(base_payload, format="json"), url)
    if resp.status_code >= 400:
        raise LLMError(f"Ollama вернула {resp.status_code}: {resp.text[:500]}")
    data = resp.json()
    content = data.get("message", {}).get("content", "")
    if not content:
        raise LLMError(f"Пустой ответ от модели {config.LLM_MODEL}")
    return content


def extract_json(text: str) -> dict[str, Any]:
    """Устойчивый разбор JSON из ответа LLM.

    Модели иногда оборачивают JSON в markdown-код или добавляют текст до/после —
    отрезаем всё до первой '{' и после последней '}'.
    """
    text = text.strip()
    # убираем возможные ```json ... ```
    if "```" in text:
        parts = [p for p in text.split("```") if "{" in p and "}" in p]
        if parts:
            text = parts[0]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise LLMError(f"{text[:300]}")
    raw = text[start:end + 1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError(f"Ответ модели — не валидный JSON: {raw[:300]}") from exc
