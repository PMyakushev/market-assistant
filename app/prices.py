import requests
import sqlite3
from datetime import datetime, timedelta
from app.database import create_connection, create_candle, create_table, sql_create_candles_table
import pandas as pd
import urllib3

# Отключение предупреждения InsecureRequestWarning
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

def fetch_moex_candles(ticker='SBER', interval=24, days=30):
    """Скачивает свечи по тикеру с MOEX ISS и сохраняет их в SQLite базу.

    MOEX отдаёт максимум 500 свечей за запрос — идём пагинацией по start.
    Таймаут обязателен: без него висящий MOEX-запрос намертво занимает
    поток FastAPI (симптом «приложение зависло и вылетело»).
    """
    url = f"https://iss.moex.com/iss/engines/stock/markets/shares/securities/{ticker}/candles.json"
    base_params = {
        "interval": interval,
        "from": (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d"),
        "till": datetime.now().strftime("%Y-%m-%d")
    }

    rows: list = []
    columns: list = []
    start = 0
    while True:
        params = dict(base_params, start=start)
        response = requests.get(url, params=params, verify=False, timeout=15)
        response.raise_for_status()
        data = response.json()

        columns = data['candles']['columns']
        batch = data['candles']['data']
        rows.extend(batch)
        if len(batch) < 500:      # последняя страница
            break
        start += 500

    df = pd.DataFrame(rows, columns=columns)
    
    database = "market_assistant.db"
    conn = create_connection(database)
    create_table(conn, sql_create_candles_table)
    
    for index, row in df.iterrows():
        candle_data = (
            ticker,
            str(row['begin']),  # datetime
            row['open'],
            row['high'],
            row['low'],
            row['close'],
            row['value'] if 'value' in row else row['volume'],  # volume or value
            "MOEX"      # source
        )
        create_candle(conn, candle_data)

    conn.close()
    return df

if __name__ == '__main__':
    fetch_moex_candles()  # По умолчанию: ticker='SBER', interval=24, days=30
