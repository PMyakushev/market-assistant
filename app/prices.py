import requests
import sqlite3
from datetime import datetime, timedelta
from app.database import create_connection, create_candle, create_table, sql_create_candles_table
import pandas as pd
import urllib3

# Отключение предупреждения InsecureRequestWarning
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

def fetch_moex_candles(ticker='SBER', interval=24, days=30):
    """Скачивает свечи по тикеру за последние 30 дней и сохраняет их в SQLite базу данных."""
    url = f"https://iss.moex.com/iss/engines/stock/markets/shares/securities/{ticker}/candles.json"
    params = {
        "interval": interval,
        "from": (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d"),
        "till": datetime.now().strftime("%Y-%m-%d")
    }
    
    response = requests.get(url, params=params, verify=False)
    data = response.json()
    
    columns = data['candles']['columns']
    candles_data = data['candles']['data']
    
    df = pd.DataFrame(candles_data, columns=columns)
    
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
