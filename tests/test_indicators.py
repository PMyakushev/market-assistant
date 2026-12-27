import pandas as pd
import numpy as np
from app.indicators import calculate_indicators

def test_calculate_indicators():
    data = {
        'close': np.random.rand(20)
    }
    df = pd.DataFrame(data)
    df = calculate_indicators(df)
    
    assert 'sma_10' in df.columns
    assert 'ema_10' in df.columns
    assert 'rsi_14' in df.columns
    
    assert pd.notna(df['sma_10'].iloc[-1])
    assert pd.notna(df['ema_10'].iloc[-1])
    assert pd.notna(df['rsi_14'].iloc[-1])
