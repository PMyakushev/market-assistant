"""Точка входа market-assistant API: python run.py

Порт берётся из .env (API_PORT), по умолчанию 8920
(у TradePilot занят 8900 — не пересекаемся).
"""
import os

import uvicorn

from app.config import config

if __name__ == "__main__":
    port = int(os.getenv("API_PORT", config.API_PORT))
    print(f"* market-assistant API: http://127.0.0.1:{port}")
    print(f"* DEMO-режим (без токена T-Invest): {config.demo_mode()}")
    print(f"* Ollama: {config.OLLAMA_URL} (модель {config.LLM_MODEL})")
    uvicorn.run("app.main:app", host="127.0.0.1", port=port, reload=False)
