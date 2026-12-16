"""Multi-strategy signal definitions (all on Heikin Ashi candles).

Four strategies share one execution/exit engine:

  1 SALMA-TRF-1H   : 1H HA Salma + TRF direction, 5m HA Salma + TRF aligned.
  2 SALMA-TRF-1D   : 1D HA Salma turns green (TRF confirmed) + 3 green HA days.
  3 IBS-1D         : 1D HA IBS <= 0.10 at daily close; exit HA IBS >= 0.75.
  4 SALMA-PO3-4H   : 4H HA direction + 15m liquidity sweep / structure break,
                     SL just beyond the sweep wick, TP at 1:2.5 RR.

Entry/exit prices always come from real OHLC; only signals/indicators/trend
use Heikin Ashi. ``df`` inputs here are already passed through
``indicators.calculate_all_indicators`` (HA indicator columns present).
"""

STRATEGY_NAMES = {
    1: "SALMA-TRF-1H",
    2: "SALMA-TRF-1D",
    3: "IBS-1D",
    4: "SALMA-PO3-4H",
}

DEFAULT_STRATEGIES = {
    1: {
        "name": STRATEGY_NAMES[1], "enabled": True,
        "timeframe": "1h", "confirm_timeframe": "5m", "min_score": 50,
        "slots": {"BIST": 3, "CRYPTO": 3, "FUTURES": 3},
    },
    2: {
        "name": STRATEGY_NAMES[2], "enabled": True,
        "timeframe": "1d", "min_score": 0, "green_days": 3,
        "slots": {"BIST": 4, "CRYPTO": 1},
    },
    3: {
        "name": STRATEGY_NAMES[3], "enabled": True,
        "timeframe": "1d", "min_score": 0,
        "ibs_entry": 0.10, "ibs_exit": 0.75, "emergency_stop_pct": 0.08,
        "slots": {"BIST": 1, "CRYPTO": 1},
    },
    4: {
        "name": STRATEGY_NAMES[4], "enabled": False,
        "timeframe": "4h", "entry_timeframe": "15m", "min_score": 55,
        "rr": 2.5, "sweep_lookback": 12, "sweep_buffer_pct": 0.001,
        "slots": {},
    },
}


def strategy_config(cfg: dict, strategy_id: int) -> dict:
    """Merged strategy config (defaults <- config.json)."""
    sid = int(strategy_id or 1)
    base = dict(DEFAULT_STRATEGIES.get(sid, {}))
    raw = (((cfg or {}).get("strategy", {}) or {}).get("strategies", {}) or {})
    override = raw.get(str(sid)) or raw.get(sid) or {}
    slots = dict(base.get("slots") or {})
    if override.get("slots"):
        slots.update(override["slots"])
    base.update({k: v for k, v in override.items() if k != "slots"})
    base["slots"] = slots
    if base.get("name"):
        STRATEGY_NAMES[sid] = base["name"]
    return base


def strategy_name(cfg: dict, strategy_id: int) -> str:
    return strategy_config(cfg, strategy_id).get("name") or STRATEGY_NAMES.get(int(strategy_id or 1), "SALMA-TRF-1H")


def _f(row, key, default=0.0):
    try:
        value = row.get(key)
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_long(direction) -> bool:
    return str(direction or "LONG").upper() != "SHORT"


def confirm_alignment(df, direction="LONG") -> bool:
    """Lower timeframe standard OHLC Salma + TRF must agree with the 1H HA trend."""
    if df is None or len(df) < 3:
        return False
    row = df.iloc[-1]
    color = int(_f(row, "salma_color"))
    trf = int(_f(row, "trf_signal"))
    green = int(_f(row, "candle_green", _f(row, "ha_green")))
    if _is_long(direction):
        return color == 1 and trf == 1 and green == 1
    return color == -1 and trf == -1 and green == 0


def signal_salma_trf(df, direction="LONG") -> bool:
    """Strategy 1 base rule on one timeframe (1H or 5m)."""
    if df is None or len(df) < 3:
        return False
    row = df.iloc[-1]
    color = int(_f(row, "salma_color"))
    trf = int(_f(row, "trf_signal"))
    ha_green = int(_f(row, "ha_green"))
    if _is_long(direction):
        return color == 1 and trf == 1 and ha_green == 1
    return color == -1 and trf == -1 and ha_green == 0


def signal_swing_1d(df, green_days: int = 3) -> dict:
    """Strategy 2: daily HA Salma green + TRF long, after N green HA days."""
    if df is None or len(df) < max(5, green_days + 2):
        return None
    row = df.iloc[-1]
    prev = df.iloc[-2]
    color = int(_f(row, "salma_color"))
    trf = int(_f(row, "trf_signal"))
    green_age = int(_f(row, "ha_green_age"))
    salma_age = int(_f(row, "salma_green_age"))
    prev_color = int(_f(prev, "salma_color"))
    # Salma is green, TRF confirms, at least N consecutive green HA days and
    # the turn is still recent (do not chase a months-old trend).
    if color != 1 or trf != 1 or green_age < green_days:
        return None
    if salma_age > max(6, green_days + 3):
        return None
    if prev_color == -1:
        # First green bar: wait for the N green closes, never enter on bar 1.
        return None
    return {
        "signal_type": "SWING_3_GREEN_DAYS",
        "direction": "LONG",
        "green_days": green_age,
    }


def signal_ibs_1d(df, entry_level: float = 0.10) -> dict:
    """Strategy 3: buy at daily close when standard OHLC IBS is in the bottom 10%."""
    if df is None or len(df) < 5:
        return None
    row = df.iloc[-1]
    ibs = _f(row, "std_ibs", _f(row, "ha_ibs", 0.5))
    if ibs <= float(entry_level):
        return {"signal_type": f"IBS_{ibs:.2f}", "direction": "LONG", "ibs": ibs}
    return None


def signal_po3_4h(df4, df15, rr: float = 2.5, lookback: int = 12,
                  buffer_pct: float = 0.001) -> dict:
    """Strategy 4: 4H direction + 15m liquidity sweep and structure break.

    LONG: the 4H is bullish, price sweeps below the real 4H open on the 15m,
    then closes back above the pre-sweep swing high with 15m HA Salma+TRF up.
    SHORT is the mirror image. Returns the real entry/SL/TP levels.
    """
    if df4 is None or len(df4) < 3 or df15 is None or len(df15) < lookback + 3:
        return None
    r4 = df4.iloc[-1]
    color4 = int(_f(r4, "salma_color"))
    trf4 = int(_f(r4, "trf_signal"))
    if not ((color4 == 1 and trf4 == 1) or (color4 == -1 and trf4 == -1)):
        return None
    direction = "LONG" if color4 == 1 and trf4 == 1 else "SHORT"
    h4_open = _f(r4, "open")
    if h4_open <= 0:
        return None

    recent = df15.iloc[-lookback:]
    lows = recent["low"].astype(float)
    highs = recent["high"].astype(float)
    row = df15.iloc[-1]
    close = _f(row, "close")
    color15 = int(_f(row, "salma_color"))
    trf15 = int(_f(row, "trf_signal"))
    ha_green = int(_f(row, "ha_green"))

    if _is_long(direction):
        if not (color15 == 1 and trf15 == 1 and ha_green == 1):
            return None
        sweep_pos = int(np_argmin(lows.to_numpy()))
        sweep_low = float(lows.iloc[sweep_pos])
        if sweep_low >= h4_open:
            return None  # never swept the 4H open -> no liquidity grab
        if close <= h4_open:
            return None  # must reclaim the 4H open
        pre = highs.iloc[:sweep_pos] if sweep_pos > 0 else highs
        structure_high = float(pre.max()) if len(pre) else float(highs.iloc[-2])
        if close <= structure_high:
            return None  # market structure not broken upwards
        stop = sweep_low * (1.0 - float(buffer_pct))
        risk = close - stop
        if risk <= 0:
            return None
        return {
            "direction": "LONG", "signal_type": "PO3_SWEEP_LONG",
            "entry": close, "stop": round(stop, 10),
            "take_profit": round(close + risk * float(rr), 10),
            "risk": risk, "sweep": sweep_low,
        }

    if not (color15 == -1 and trf15 == -1 and ha_green == 0):
        return None
    sweep_pos = int(np_argmax(highs.to_numpy()))
    sweep_high = float(highs.iloc[sweep_pos])
    if sweep_high <= h4_open:
        return None
    if close >= h4_open:
        return None
    pre = lows.iloc[:sweep_pos] if sweep_pos > 0 else lows
    structure_low = float(pre.min()) if len(pre) else float(lows.iloc[-2])
    if close >= structure_low:
        return None
    stop = sweep_high * (1.0 + float(buffer_pct))
    risk = stop - close
    if risk <= 0:
        return None
    return {
        "direction": "SHORT", "signal_type": "PO3_SWEEP_SHORT",
        "entry": close, "stop": round(stop, 10),
        "take_profit": round(close - risk * float(rr), 10),
        "risk": risk, "sweep": sweep_high,
    }


def np_argmin(values) -> int:
    best = 0
    for i, value in enumerate(values):
        if value < values[best]:
            best = i
    return best


def np_argmax(values) -> int:
    best = 0
    for i, value in enumerate(values):
        if value > values[best]:
            best = i
    return best


def swing_exit(df, rr: dict = None) -> tuple:
    """Strategy 2 daily trend check -> ("SELL"|"HOLD"|"ALERT"|None, reason).

    When HA Salma turns red we always want a Telegram alert. We only sell if
    the trend strength is gone (TRF no longer long); otherwise the position is
    held through the red day.
    """
    if df is None or len(df) < 3:
        return None, ""
    row = df.iloc[-1]
    prev = df.iloc[-2]
    color = int(_f(row, "salma_color"))
    prev_color = int(_f(prev, "salma_color"))
    if color != -1:
        return None, ""
    red_today = prev_color == 1
    trf = int(_f(row, "trf_signal"))
    close = _f(row, "close")
    filt = _f(row, "trf_filt")
    strong = trf == 1 and filt > 0 and close >= filt
    if strong:
        return ("ALERT" if red_today else "HOLD"), "SALMA_KIRMIZI_TREND_GUCLU"
    return "SELL", "SALMA_KIRMIZI_TREND_ZAYIF"


def ibs_exit(df, exit_level: float = 0.75) -> bool:
    """Strategy 3: daily standard OHLC close in the top quartile of its range."""
    if df is None or len(df) < 2:
        return False
    row = df.iloc[-1]
    return _f(row, "std_ibs", _f(row, "ha_ibs", 0.5)) >= float(exit_level)
