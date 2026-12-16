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
    """SALMA v3.0 — RedK "SmoothAndLazyMA" (TradingView Pine, exact).

    baseline = WMA(close, mult_len=5)
    dev      = 0.3 * STDEV(close, 5)          (ta.stdev = population, ddof=0)
    cprice   = clip(close, baseline - dev, baseline + dev)
    REMA     = WMA(WMA(cprice, length), smooth)   (smooth = 1 → identity)

    color: REMA_up = REMA > REMA[1] → 1 (green) else -1 (red).
    green_age = consecutive REMA_up bars (first green bar = 1).
    """
    sd_len = int(sd_length) if sd_length else 5
    smooth = int(extra_smooth) if extra_smooth and int(extra_smooth) > 0 else 1

    baseline = wma(close, sd_len)
    dev = float(sd_width) * stdev(close, sd_len)

    lo = baseline - dev
    hi = baseline + dev
    cprice = close.copy()
    valid = lo.notna() & hi.notna()
    cprice[valid] = close[valid].clip(lower=lo[valid], upper=hi[valid])

    salma_line = wma(wma(cprice, int(length)), smooth)

    # Color from REMA slope (REMA_up = REMA > REMA[1])
    vals = salma_line.to_numpy(dtype=float)
    n = len(vals)
    colors = np.zeros(n, dtype=int)
    for i in range(1, n):
        a, b = vals[i], vals[i - 1]
        if np.isnan(a) or np.isnan(b):
            colors[i] = 0
        else:
            colors[i] = 1 if a > b else -1
    if n:
        colors[0] = 0  # no previous value → undefined

    salma_color = pd.Series(colors, index=close.index, dtype=int)
    return salma_line, salma_color


def _smoothrng(x: pd.Series, t: int, m: float) -> pd.Series:
    """Pine colinmck smoothrng: EMA(EMA(|x-x[1]|, t), 2t-1) * m."""
    wper = t * 2 - 1
    avrng = ema(x.diff().abs(), t)        # ema alpha=2/(n+1), adjust=False
    return ema(avrng, wper) * m


def _rngfilt(x: pd.Series, r: pd.Series) -> pd.Series:
    """Pine colinmck rngfilt loop (exact), with nz()=0 for the first bar."""
    xa = x.to_numpy(dtype=float)
    ra = r.to_numpy(dtype=float)
    n = len(xa)
    filt = np.zeros(n, dtype=float)
    for i in range(n):
        prev = 0.0 if i == 0 else filt[i - 1]   # nz(filt[1])
        ri = ra[i] if not np.isnan(ra[i]) else 0.0
        xi = xa[i]
        if xi > prev:
            cand = xi - ri
            filt[i] = prev if cand < prev else cand
        else:
            cand = xi + ri
            filt[i] = prev if cand > prev else cand
    return pd.Series(filt, index=x.index)


def twin_range_filter(
    close: pd.Series,
    fast_period: int = 12,
    fast_range: float = 1.0,
    slow_period: int = 4,
    slow_range: float = 2.0,
    **kwargs
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Twin Range Filter (colinmck, TradingView Pine exact).

    smrng = (smoothrng(close,12,1.0) + smoothrng(close,4,2.0)) / 2
    filt  = rngfilt(close, smrng)
    upward/downward counters per Pine; longCond/shortCond; CondIni state.

    Returns:
    - filt   : range-filter line
    - smrng  : the smoothed range (kept for compatibility/plot)
    - condini: 1 (Long active) / -1 (Short active) / 0 (neutral, holds prev)
    """
    per1, mult1 = int(fast_period), float(fast_range)
    per2, mult2 = int(slow_period), float(slow_range)

    smrng = (_smoothrng(close, per1, mult1) + _smoothrng(close, per2, mult2)) / 2.0
    filt = _rngfilt(close, smrng)

    fa = filt.to_numpy(dtype=float)
    ca = close.to_numpy(dtype=float)
    n = len(fa)
    upward = np.zeros(n, dtype=int)
    downward = np.zeros(n, dtype=int)
    for i in range(1, n):
        if fa[i] > fa[i - 1]:
            upward[i] = upward[i - 1] + 1
            downward[i] = 0
        elif fa[i] < fa[i - 1]:
            downward[i] = downward[i - 1] + 1
            upward[i] = 0
        else:
            upward[i] = upward[i - 1]
            downward[i] = downward[i - 1]

    condini = np.zeros(n, dtype=int)
    state = 0
    for i in range(n):
        long_cond = (ca[i] > fa[i]) and (upward[i] > 0)
        short_cond = (ca[i] < fa[i]) and (downward[i] > 0)
        if long_cond:
            state = 1
        elif short_cond:
            state = -1
        condini[i] = state

    idx = close.index
    return (pd.Series(filt, index=idx),
            pd.Series(smrng, index=idx),
            pd.Series(condini, index=idx, dtype=int))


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


def heikin_ashi(df: pd.DataFrame) -> pd.DataFrame:
    """TradingView-compatible Heikin Ashi candles.

    ha_close = (O + H + L + C) / 4
    ha_open  = (prev_ha_open + prev_ha_close) / 2   (first bar: (O + C) / 2)
    ha_high  = max(high, ha_open, ha_close)
    ha_low   = min(low,  ha_open, ha_close)

    The real OHLC columns are left untouched: signals/indicators use these HA
    columns, while execution prices and stop levels keep using real OHLC.
    """
    o = df['open'].to_numpy(dtype=float)
    h = df['high'].to_numpy(dtype=float)
    l = df['low'].to_numpy(dtype=float)
    c = df['close'].to_numpy(dtype=float)
    n = len(c)

    ha_close = (o + h + l + c) / 4.0
    ha_open = np.empty(n, dtype=float)
    if n:
        ha_open[0] = (o[0] + c[0]) / 2.0
    for i in range(1, n):
        ha_open[i] = (ha_open[i - 1] + ha_close[i - 1]) / 2.0
    ha_high = np.maximum(h, np.maximum(ha_open, ha_close))
    ha_low = np.minimum(l, np.minimum(ha_open, ha_close))

    return pd.DataFrame({
        'ha_open': ha_open,
        'ha_high': ha_high,
        'ha_low': ha_low,
        'ha_close': ha_close,
    }, index=df.index)


def calculate_all_indicators(
    df: pd.DataFrame,
    salma_params: dict = None,
    trf_params: dict = None,
    use_ha: bool = True
) -> pd.DataFrame:
    """
    Calculate all indicators and add them to the DataFrame.

    Per the multi-strategy architecture, every signal/indicator/trend value is
    computed on Heikin Ashi candles (``ha_open/high/low/close``). Real OHLC is
    preserved for execution prices, liquidity levels and stop triggers.

    Parameters:
    - df: DataFrame with OHLCV data (must have 'open','high','low','close','volume')
    - salma_params: Dict with SALMA parameters
    - trf_params: Dict with Twin Range Filter parameters

    Returns:
    - DataFrame with added indicator columns
    """
    if salma_params is None:
        salma_params = {'length': 45, 'extra_smooth': 1, 'sd_width': 0.3, 'sd_length': 5}

    if trf_params is None:
        trf_params = {'fast_period': 12, 'fast_range': 1.0, 'slow_period': 4, 'slow_range': 2.0}

    # Heikin Ashi source (all indicator math below runs on these series).
    ha = heikin_ashi(df)
    df['ha_open'] = ha['ha_open']
    df['ha_high'] = ha['ha_high']
    df['ha_low'] = ha['ha_low']
    df['ha_close'] = ha['ha_close']
    df['ha_green'] = (df['ha_close'] >= df['ha_open']).astype(int)
    df['ha_green_age'] = _run_length(df['ha_green'] == 1)

    # IBS on both Heikin Ashi and standard OHLC range (strategy [IBS-1D]).
    rng = (df['ha_high'] - df['ha_low']).replace(0, np.nan)
    df['ha_ibs'] = ((df['ha_close'] - df['ha_low']) / rng).clip(lower=0.0, upper=1.0).fillna(0.5)
    std_rng = (df['high'] - df['low']).replace(0, np.nan)
    df['std_ibs'] = ((df['close'] - df['low']) / std_rng).clip(lower=0.0, upper=1.0).fillna(0.5)

    df['candle_green'] = (df['close'] >= df['open']).astype(int)
    if use_ha:
        close = df['ha_close']
        high = df['ha_high']
        low = df['ha_low']
    else:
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

    # Twin Range Filter (colinmck Pine): filt + CondIni state
    trf_filt, trf_smrng, condini = twin_range_filter(close, **trf_params)
    df['trf_filt'] = trf_filt
    df['trf_smrng'] = trf_smrng
    df['trf_fast'] = trf_filt     # backward-compat alias for plotting
    df['trf_slow'] = trf_smrng    # backward-compat alias
    df['trf_signal'] = condini    # CondIni: 1=Long, -1=Short, 0=neutral(holds prev)
    df['trf_long'] = (condini == 1).astype(int)
    df['trf_long_prev'] = df['trf_long'].shift(1)
    df['trf_long_signal'] = (df['trf_long'] == 1) & (df['trf_long_prev'] == 0)

    # RSI(14)
    df['rsi'] = rsi(close, 14)

    # ATR(14)
    df['atr'] = atr(high, low, close, 14)

    # RVOL(20)
    df['rvol'] = rvol(volume, 20)

    # Trend age (bars since TRF Long + SALMA Green started)
    df['trend_age'] = calculate_trend_age(salma_color, df['trf_long'])

    # Separate ages used by the entry rules:
    #   trf_long_age    -> consecutive bars CondIni==1 (Long label bar = 1)
    #   salma_green_age -> consecutive REMA_up bars (first green bar = 1)
    df['trf_long_age'] = _run_length(df['trf_long'] == 1)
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