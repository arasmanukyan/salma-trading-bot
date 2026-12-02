"""
Technical Indicators Module
Contains SALMA v3.0 (Smooth and Lazy Moving Average), Twin Range Filter,
RSI, RVOL, and ATR implementations.
"""

import numpy as np
import pandas as pd
from typing import Tuple, Optional


def wma(series: pd.Series, length: int) -> pd.Series:
    """Weighted Moving Average"""
    weights = np.arange(1, length + 1)
    return series.rolling(length).apply(lambda x: np.dot(x, weights) / weights.sum(), raw=True)


def ema(series: pd.Series, length: int) -> pd.Series:
    """Exponential Moving Average"""
    return series.ewm(span=length, adjust=False).mean()


def rma(series: pd.Series, length: int) -> pd.Series:
    """Rolling Moving Average (Wilder's Smoothing)"""
    return series.ewm(alpha=1/length, adjust=False).mean()


def sma(series: pd.Series, length: int) -> pd.Series:
    """Simple Moving Average"""
    return series.rolling(length).mean()


def stdev(series: pd.Series, length: int) -> pd.Series:
    """Standard Deviation"""
    return series.rolling(length).std(ddof=0)


def rsi(series: pd.Series, length: int = 14) -> pd.Series:
    """
    Relative Strength Index (RSI)

    Parameters:
    - series: Price series (typically close)
    - length: RSI period (default 14)

    Returns:
    - RSI values (0-100)
    """
    delta = series.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)

    avg_gain = rma(gain, length)
    avg_loss = rma(loss, length)

    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi_values = 100 - (100 / (1 + rs))
    return rsi_values.fillna(50)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, length: int = 14) -> pd.Series:
    """
    Average True Range (ATR) - Wilder's smoothing

    Parameters:
    - high: High price series
    - low: Low price series
    - close: Close price series
    - length: ATR period (default 14)

    Returns:
    - ATR values
    """
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()

    true_range = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr_values = rma(true_range, length)
    return atr_values


def rvol(volume: pd.Series, length: int = 20) -> pd.Series:
    """
    Relative Volume (RVOL) - current volume vs average volume over lookback period

    Parameters:
    - volume: Volume series
    - length: Lookback period for average volume (default 20)

    Returns:
    - RVOL ratio (current volume / average volume)
    """
    avg_volume = sma(volume, length)
    rvol_values = volume / avg_volume.replace(0, np.nan)
    return rvol_values.fillna(1.0)


def salma_v3(
    close: pd.Series,
    length: int = 45,
    extra_smooth: int = 1,
    sd_width: float = 0.3,
    sd_length: int = 5,
    **kwargs
) -> Tuple[pd.Series, pd.Series]:
    """
    SALMA v3.0 - Smooth and Lazy Moving Average

    Parameters:
    - close: Close price series
    - length: Main smoothing length (default 45)
    - extra_smooth: Additional smoothing factor (default 1)
    - sd_width: Standard deviation width multiplier (default 0.3)
    - sd_length: Standard deviation calculation length (default 5)

    Returns:
    - salma_line: The SALMA line values
    - salma_color: 1 for green (rising), -1 for red (falling), 0 for neutral
    """
    # First smoothing pass - Weighted Moving Average
    wma1 = wma(close, length)

    # Second smoothing pass - EMA on WMA
    ema1 = ema(wma1, length)

    # Third smoothing pass - RMA (Wilder's) on EMA
    rma1 = rma(ema1, length)

    # Extra smoothing if specified
    if extra_smooth > 0:
        for _ in range(extra_smooth):
            rma1 = rma(rma1, length)

    salma_line = rma1.copy()

    # Determine color based on SALMA slope (NumPy loop)
    vals = salma_line.to_numpy(dtype=float)
    n = len(vals)
    colors = np.zeros(n, dtype=int)
    for i in range(1, n):
        a, b = vals[i], vals[i - 1]
        if np.isnan(a) or np.isnan(b):
            colors[i] = 0
        elif a > b:
            colors[i] = 1
        elif a < b:
            colors[i] = -1
        else:
            colors[i] = colors[i - 1]
    if n > 1:
        colors[0] = 1 if vals[1] > vals[0] else -1

    salma_color = pd.Series(colors, index=close.index, dtype=int)
    return salma_line, salma_color


def twin_range_filter(
    close: pd.Series,
    fast_period: int = 12,
    fast_range: float = 1.0,
    slow_period: int = 4,
    slow_range: float = 2.0,
    **kwargs
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """
    Twin Range Filter

    Parameters:
    - close: Close price series
    - fast_period: Fast filter period (default 12)
    - fast_range: Fast filter range multiplier (default 1.0)
    - slow_period: Slow filter period (default 4)
    - slow_range: Slow filter range multiplier (default 2.0)

    Returns:
    - trf_fast: Fast filter line
    - trf_slow: Slow filter line
    - trf_signal: 1 for Long, -1 for Short, 0 for Neutral
    """
    # Calculate True Range for both periods
    high_low = close.rolling(2).max() - close.rolling(2).min()
    close_np = close.to_numpy(dtype=float)
    n = len(close_np)

    # Fast filter
    fast_range_val = (high_low.rolling(fast_period).mean() * fast_range).to_numpy()
    trf_fast = np.empty(n, dtype=float)
    trf_fast[0] = close_np[0]
    fast_dir = np.zeros(n, dtype=int)
    fast_dir[0] = 1

    for i in range(1, n):
        prev_fast = trf_fast[i - 1]
        curr_close = close_np[i]
        range_val = fast_range_val[i]
        if np.isnan(range_val):
            range_val = 0.0

        if curr_close > prev_fast + range_val:
            trf_fast[i] = curr_close - range_val
            fast_dir[i] = 1
        elif curr_close < prev_fast - range_val:
            trf_fast[i] = curr_close + range_val
            fast_dir[i] = -1
        else:
            trf_fast[i] = prev_fast
            fast_dir[i] = fast_dir[i - 1]

    # Slow filter
    slow_range_val = (high_low.rolling(slow_period).mean() * slow_range).to_numpy()
    trf_slow = np.empty(n, dtype=float)
    trf_slow[0] = close_np[0]
    slow_dir = np.zeros(n, dtype=int)
    slow_dir[0] = 1

    for i in range(1, n):
        prev_slow = trf_slow[i - 1]
        curr_close = close_np[i]
        range_val = slow_range_val[i]
        if np.isnan(range_val):
            range_val = 0.0

        if curr_close > prev_slow + range_val:
            trf_slow[i] = curr_close - range_val
            slow_dir[i] = 1
        elif curr_close < prev_slow - range_val:
            trf_slow[i] = curr_close + range_val
            slow_dir[i] = -1
        else:
            trf_slow[i] = prev_slow
            slow_dir[i] = slow_dir[i - 1]

    # Generate signals: Long when both fast and slow are bullish (vectorised)
    trf_signal = np.where(
        (fast_dir == 1) & (slow_dir == 1), 1,
        np.where((fast_dir == -1) & (slow_dir == -1), -1, 0),
    )

    idx = close.index
    return (pd.Series(trf_fast, index=idx),
            pd.Series(trf_slow, index=idx),
            pd.Series(trf_signal, index=idx, dtype=int))


def calculate_trend_age(salma_color: pd.Series, trf_long: pd.Series) -> pd.Series:
    """
    Calculate trend age - number of bars since trend started (TRF Long + SALMA Green)

    Parameters:
    - salma_color: SALMA color series (1=green, -1=red)
    - trf_long: TRF long signal series (1=long, 0=not long)

    Returns:
    - trend_age: Number of bars since trend conditions were met
    """
    trend_active = ((salma_color == 1) & (trf_long == 1)).to_numpy()
    n = len(trend_active)
    age_arr = np.zeros(n, dtype=int)
    run = 0
    for i in range(n):
        run = run + 1 if trend_active[i] else 0
        age_arr[i] = run

    return pd.Series(age_arr, index=salma_color.index, dtype=int)


def _run_length(mask: pd.Series) -> pd.Series:
    """Consecutive True-run length for each bar (0 where False). O(n)."""
    arr = mask.to_numpy(dtype=bool)
    n = len(arr)
    out = np.zeros(n, dtype=int)
    run = 0
    for i in range(n):
        run = run + 1 if arr[i] else 0
        out[i] = run
    return pd.Series(out, index=mask.index, dtype=int)


def _line_dir(line: pd.Series) -> pd.Series:
    """Direction of a Range-Filter line (1 up, -1 down, holds on flat).

    For the Twin Range Filter this is exactly the filter's internal direction:
    the line only rises when the direction is up, only falls when down, and is
    flat otherwise.
    """
    v = line.to_numpy(dtype=float)
    n = len(v)
    out = np.zeros(n, dtype=int)
    if n:
        out[0] = 1
    for i in range(1, n):
        if np.isnan(v[i]) or np.isnan(v[i - 1]) or v[i] == v[i - 1]:
            out[i] = out[i - 1]
        elif v[i] > v[i - 1]:
            out[i] = 1
        else:
            out[i] = -1
    return pd.Series(out, index=line.index, dtype=int)


def calculate_salma_proximity(close: pd.Series, salma_line: pd.Series) -> pd.Series:
    """
    Calculate how close price is to SALMA line as percentage

    Returns:
    - proximity_pct: |close - salma| / salma * 100
    """
    proximity = ((close - salma_line).abs() / salma_line * 100).fillna(100)
    return proximity


def calculate_all_indicators(
    df: pd.DataFrame,
    salma_params: dict = None,
    trf_params: dict = None
) -> pd.DataFrame:
    """
    Calculate all indicators and add them to the DataFrame.

    Parameters:
    - df: DataFrame with OHLCV data (must have 'close', 'high', 'low', 'volume' columns)
    - salma_params: Dict with SALMA parameters
    - trf_params: Dict with Twin Range Filter parameters

    Returns:
    - DataFrame with added indicator columns
    """
    if salma_params is None:
        salma_params = {'length': 45, 'extra_smooth': 1, 'sd_width': 0.3, 'sd_length': 5}

    if trf_params is None:
        trf_params = {'fast_period': 12, 'fast_range': 1.0, 'slow_period': 4, 'slow_range': 2.0}

    close = df['close']
    high = df['high']
    low = df['low']
    volume = df['volume']

    # SALMA v3.0
    salma_line, salma_color = salma_v3(close, **salma_params)
    df['salma'] = salma_line
    df['salma_color'] = salma_color  # 1=green, -1=red
    df['salma_prev_color'] = salma_color.shift(1)

    # Detect color changes
    df['salma_red_to_green'] = (df['salma_prev_color'] == -1) & (df['salma_color'] == 1)
    df['salma_green_to_red'] = (df['salma_prev_color'] == 1) & (df['salma_color'] == -1)

    # Twin Range Filter
    trf_fast, trf_slow, trf_signal = twin_range_filter(close, **trf_params)
    df['trf_fast'] = trf_fast
    df['trf_slow'] = trf_slow
    df['trf_signal'] = trf_signal  # 1=Long, -1=Short, 0=Neutral
    df['trf_long'] = (trf_signal == 1).astype(int)
    df['trf_long_prev'] = df['trf_long'].shift(1)
    df['trf_long_signal'] = (df['trf_long'] == 1) & (df['trf_long_prev'] == 0)

    # Fast Range-Filter direction = the "TRF is currently Long/Short" trend state.
    # (Long persists across neutral bars until the fast filter flips short.)
    df['trf_fast_dir'] = _line_dir(trf_fast)
    df['trf_slow_dir'] = _line_dir(trf_slow)

    # RSI(14)
    df['rsi'] = rsi(close, 14)

    # ATR(14)
    df['atr'] = atr(high, low, close, 14)

    # RVOL(20)
    df['rvol'] = rvol(volume, 20)

    # Trend age (bars since TRF Long + SALMA Green started)
    df['trend_age'] = calculate_trend_age(salma_color, df['trf_long'])

    # Separate ages used by the entry rules:
    #   trf_long_age    -> bars since the FAST filter turned long (1..10 valid)
    #   salma_green_age -> bars since SALMA turned green (1..3 valid)
    df['trf_long_age'] = _run_length(df['trf_fast_dir'] == 1)
    df['salma_green_age'] = _run_length(df['salma_color'] == 1)

    # SALMA proximity (%)
    df['salma_proximity_pct'] = calculate_salma_proximity(close, salma_line)

    # Pullback detection: price pulled back to within 1.5% of SALMA while trend active
    df['near_salma'] = (df['salma_proximity_pct'] <= 1.5) & (df['trend_age'] > 0)

    # Re-acceleration: after pullback, price moves up and SALMA turns green again
    # This is captured by: was near SALMA, now SALMA green and price above SALMA
    df['pulled_back_near_salma'] = df['near_salma'].shift(1)
    df['reaccelerated'] = df['pulled_back_near_salma'] & (df['salma_color'] == 1) & (close > df['salma'])

    return df


if __name__ == "__main__":
    # Quick test with sample data
    import yfinance as yf

    print("Testing indicators with sample data...")
    data = yf.download("THYAO.IS", period="60d", interval="1h", progress=False)
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = data.columns.get_level_values(0)
    data = data.dropna()

    data = calculate_all_indicators(data)
    print(f"Data shape: {data.shape}")
    print(f"Columns: {data.columns.tolist()}")
    print(f"\nLast 5 rows:")
    print(data[['close', 'salma', 'salma_color', 'trf_fast', 'trf_slow', 'trf_signal', 'rsi', 'atr', 'rvol', 'trend_age', 'salma_proximity_pct']].tail())
    print(f"\nSALMA color changes (red->green): {data['salma_red_to_green'].sum()}")
    print(f"SALMA color changes (green->red): {data['salma_green_to_red'].sum()}")
    print(f"TRF Long signals: {data['trf_long_signal'].sum()}")
    print(f"RSI range: {data['rsi'].min():.1f} - {data['rsi'].max():.1f}")
    print(f"RVOL range: {data['rvol'].min():.2f} - {data['rvol'].max():.2f}")