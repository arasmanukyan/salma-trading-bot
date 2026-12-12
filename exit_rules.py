"""Shared profit-protection exit rules.

Used by both ``LiveEngine.evaluate_exit`` (hourly/15-min scanners) and the
dashboard's 15-second live loop so the two can never drift apart.

Spot/BIST order:
  1. manual "Kâr Yakala" switch (net USD target)
  2. take profit   (crypto: price >= entry*1.022; BIST: +2.0%)
  3. breakeven lock (crypto: price >= entry*1.012; BIST: +1.0%)
  4. breakeven stop (crypto: entry*1.003; BIST: entry*1.0025 once locked)
  5. stop loss      (crypto: price <= entry*0.987; BIST: -5.0%)

Crypto uses a 1:1.7 reward/risk profile (-1.30% stop, +2.20% target);
``tp_usd``/``be_usd`` may be set to 0 to disable the fixed-dollar shortcuts.

Futures (direction-aware, stop measured on price move and locked on the
profitable side of entry):
  TP +1.2% move, breakeven lock at +0.7% (stop entry +/-0.25%),
  stop loss -1.5% move, manual switch on net USD.
"""


def detect_stop_slippage(market, entry_price, exit_price, direction="LONG", risk_rules=None):
    """Compare the realized adverse move with the planned stop percentage.

    Returns (is_gap, actual_loss_pct, target_stop_pct) where percentages are
    positive numbers (e.g. 2.5 means -2.5%). Gaps are rare fast moves that
    blew through the stop by more than the configured tolerance.
    """
    rr = risk_rules or {}
    entry = float(entry_price or 0)
    price = float(exit_price or 0)
    if entry <= 0:
        return False, 0.0, 0.0
    market_u = str(market).upper()
    is_long = str(direction or "LONG").upper() != "SHORT"

    if market_u == "FUTURES":
        target = float(rr.get("futures_stop_pct", 0.015))
        warn = float(rr.get("futures_gap_pct", 0.017))
        move = (price - entry) if is_long else (entry - price)
    elif market_u == "BIST":
        target = float(rr.get("bist_stop_pct", 0.05))
        warn = float(rr.get("bist_gap_pct", 0.055))
        move = price - entry
    else:  # SPOT / CRYPTO
        target = float(rr.get("crypto_stop_pct", 0.022))
        warn = float(rr.get("crypto_gap_pct", 0.024))
        move = price - entry

    actual_loss_pct = max(0.0, -(move / entry) * 100.0)
    return (actual_loss_pct >= warn * 100.0,
            actual_loss_pct,
            target * 100.0)


def evaluate_position_exit(market, entry_price, quantity, current_price, exit_fee,
                           tp_switch_enabled=0, tp_target_usd=2.0,
                           breakeven_locked=0, stop_loss=0.0, risk_rules=None,
                           direction="LONG", leverage=1, margin_usd=0.0):
    """Return a dict describing what to do for one open position."""
    rr = risk_rules or {}
    entry = float(entry_price or 0)
    qty = float(quantity or 0)
    price = float(current_price or 0)
    fee = float(exit_fee or 0)
    once_locked = int(breakeven_locked or 0)
    is_long = str(direction or "LONG").upper() != "SHORT"

    market_u = str(market).upper()
    is_bist = market_u == "BIST"
    is_futures = market_u == "FUTURES"

    if is_futures:
        move = (price - entry) if is_long else (entry - price)
        move_pct = (move / entry * 100.0) if entry > 0 else 0.0
        gross = move * qty
        net_usd = gross - fee
        # PnL over posted margin (what the user sees for a leveraged position).
        margin = float(margin_usd or 0.0)
        pnl_pct = (gross / margin * 100.0) if margin > 0 else move_pct
    else:
        move_pct = ((price - entry) / entry * 100.0) if entry > 0 else 0.0
        gross = (price - entry) * qty
        net_usd = gross - fee
        pnl_pct = move_pct

    if is_futures:
        tp_pct = float(rr.get("futures_tp_pct", 0.012))
        be_pct = float(rr.get("futures_be_pct", 0.007))
        stop_pct = float(rr.get("futures_stop_pct", 0.015))
        tp_usd = None
        be_usd = None
        be_move = 0.0025  # lock stop 0.25% on the profitable side of entry
    elif is_bist:
        tp_pct = float(rr.get("bist_tp_pct", 0.02))
        be_pct = float(rr.get("bist_be_pct", 0.01))
        stop_pct = float(rr.get("bist_stop_pct", 0.05))
        tp_usd = None
        be_usd = None
        be_move = 0.0025
    else:
        tp_pct = float(rr.get("crypto_tp_pct", 0.022))
        be_pct = float(rr.get("crypto_be_pct", 0.012))
        stop_pct = float(rr.get("crypto_stop_pct", 0.013))
        # 0 (or missing) disables the fixed-USD shortcut so the price rules rule.
        tp_usd = float(rr.get("tp_usd", 0) or 0) or None
        be_usd = float(rr.get("be_usd", 0) or 0) or None
        be_move = 0.0025

    mult = float(rr.get("breakeven_mult", 1.0025))
    if not is_futures and not is_bist:
        mult = float(rr.get("crypto_breakeven_mult", mult))
    target_usd = float(tp_target_usd or 2.0)

    def result(sell=False, reason="", lock=False, new_stop=None):
        return {
            "sell": sell,
            "reason": reason,
            "net_pnl_usd": net_usd,
            "pnl_pct": pnl_pct,
            "move_pct": move_pct,
            "direction": "SHORT" if not is_long else "LONG",
            "leverage": int(leverage or 1),
            "margin_usd": float(margin_usd or 0.0),
            "lock_breakeven": lock,
            "breakeven_stop": new_stop,
            "effective_stop": float(stop_loss or 0),
        }

    # 1) Manual Kâr Yakala switch
    if int(tp_switch_enabled or 0) == 1 and net_usd >= target_usd:
        return result(True, "MANUAL_TP_SWITCH")

    # 2) Automatic take profit (price move for futures, notional net for spot)
    if is_futures:
        tp_hit = move_pct >= tp_pct * 100.0
    else:
        tp_hit = price >= entry * (1.0 + tp_pct)
        if tp_usd is not None and net_usd >= tp_usd:
            tp_hit = True
    if tp_hit:
        return result(True, "TAKE_PROFIT")

    # 3) Breakeven lock
    lock = False
    new_stop = None
    if not once_locked:
        if is_futures:
            be_hit = move_pct >= be_pct * 100.0
        else:
            be_hit = price >= entry * (1.0 + be_pct)
            if be_usd is not None and net_usd >= be_usd:
                be_hit = True
        if be_hit:
            lock = True
            if is_futures:
                new_stop = entry * (1.0 + be_move) if is_long else entry * (1.0 - be_move)
            else:
                new_stop = entry * mult
            once_locked = 1
            stop_loss = new_stop

    # 4) Breakeven stop hit
    if once_locked:
        be_stop = float(stop_loss or 0)
        if be_stop > 0:
            if is_futures:
                hit = price <= be_stop if is_long else price >= be_stop
            else:
                hit = price <= be_stop
            if hit:
                return result(True, "BREAKEVEN_STOP", lock, new_stop)

    # 5) Stop loss (futures: adverse move on the underlying price)
    if is_futures:
        stop_hit = move_pct <= -stop_pct * 100.0
    else:
        stop_hit = price <= entry * (1.0 - stop_pct)
    if stop_hit:
        return result(True, "STOP_LOSS", lock, new_stop)

    return result(False, "", lock, new_stop)
