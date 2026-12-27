import pytest
import sqlite3
from app.prices import fetch_moex_candles

def test_fetch_moex_candles():
    # Тестирование получения свечей для тикера SBER за последние 30 дней
    ticker = "SBER"
    interval = 24
    days = 30
    
    # Вызов функции для получения свечей
    fetch_moex_candles(ticker, interval, days)
    
    # Проверка наличия базы данных и таблицы candles
    database = "market_assistant.db"
    conn = sqlite3.connect(database)
    cursor = conn.cursor()
    
    # Проверка наличия таблицы candles
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='candles';")
    table_exists = cursor.fetchone()
    assert table_exists is not None, "Таблица candles не существует"
    
    # Проверка наличия записей в таблице candles
    cursor.execute("SELECT COUNT(*) FROM candles WHERE ticker=?;", (ticker,))
    record_count = cursor.fetchone()[0]
    assert record_count > 0, "Нет записей в таблице candles"
    
    conn.close()
