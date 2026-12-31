import pandas as pd
import numpy as np
from app.database import create_connection

def calculate_indicators(df):
    if df.empty or 'close' not in df.columns:
        return df
    df['sma_10'] = df['close'].rolling(window=10).mean()
    df['ema_10'] = df['close'].ewm(span=10, adjust=False).mean()
    
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / loss
    df['rsi_14'] = 100 - (100 / (1 + rs))
    
    return df

def get_candles_with_indicators(ticker='SBER', database='market_assistant.db'):
    conn = create_connection(database)
    query = f"SELECT * FROM candles WHERE ticker = '{ticker}'"
    df = pd.read_sql_query(query, conn)
    conn.close()
    
    return calculate_indicators(df)
