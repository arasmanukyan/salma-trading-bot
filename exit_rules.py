"""Shared profit-protection exit rules.

Used by ``LiveEngine.evaluate_exit`` (hourly/15-min scanners), the 15-second
dashboard loop and ``android_runner.py`` so the three can never drift apart.
Every threshold is read from ``strategy.risk_rules`` in config.json; the
numbers below are only fallbacks.

Spot (CRYPTO):
1. manual "Kar Yakala" switch (net USD target)
2. tight trailing stop: activates at +1.20% move, trails 0.45% below peak
   and keeps at least a +0.75% locked stop
3. hard stop loss: -2.80% move (config ``crypto_stop_pct``)

Futures: take profit +1.20%, breakeven lock at +0.70%, stop loss -1.50% on the
underlying price (-4.50% on the posted margin at 3x).
BIST: take profit +2.00%, breakeven lock at +1.00%, stop loss -5.00%.
"""


def detect_stop_slippage(market, entry_price, exit_price, direction="LONG", risk_rules=None):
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
        target = float(rr.get("crypto_stop_pct", 0.028))
        warn = float(rr.get("crypto_gap_pct", 0.031))
        move = price - entry

    actual_loss_pct = max(0.0, -(move / entry) * 100.0)
    return (actual_loss_pct >= warn * 100.0,
            actual_loss_pct,
            target * 100.0)


def evaluate_position_exit(market, entry_price, quantity, current_price, exit_fee,
                           tp_switch_enabled=0, tp_target_usd=2.0,
                           breakeven_locked=0, stop_loss=0.0, risk_rules=None,
                           direction="LONG", leverage=1, margin_usd=0.0,
                           highest_price=0.0):
    """Return a dict describing what to do for one open position."""
    rr = risk_rules or {}
    entry = float(entry_price or 0)
    qty = float(quantity or 0)
    price = float(current_price or 0)
    fee = float(exit_fee or 0)
    once_locked = int(breakeven_locked or 0)
    current_stop = float(stop_loss or 0)
    is_long = str(direction or "LONG").upper() != "SHORT"

    market_u = str(market).upper()
    is_bist = market_u == "BIST"
    is_futures = market_u == "FUTURES"

    if is_futures:
        move = (price - entry) if is_long else (entry - price)
        move_pct = (move / entry * 100.0) if entry > 0 else 0.0
        gross = move * qty
        net_usd = gross - fee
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
        trail_gap = 0.0
        tp_usd = None
        be_usd = None
        be_move = 0.0045
    elif is_bist:
        tp_pct = float(rr.get("bist_tp_pct", 0.02))
        be_pct = float(rr.get("bist_be_pct", 0.014))
        stop_pct = float(rr.get("bist_stop_pct", 0.05))
        trail_gap = 0.0
        tp_usd = None
        be_usd = None
        be_move = 0.0045
    else:
        # SPOT: Siki Trailing Stop (+1.45% aktivasyon, zirveden %0.30 takip, -%1.80 SL)
        tp_pct = None
        be_pct = float(rr.get("crypto_be_pct", 0.016))
        stop_pct = float(rr.get("crypto_stop_pct", 0.028))
        trail_gap = float(rr.get("crypto_trail_gap", 0.0045))
        tp_usd = None
        be_usd = None
        be_move = 0.0045

    mult = float(rr.get("breakeven_mult", 1.006))
    target_usd = float(tp_target_usd or 2.0)

    def result(sell=False, reason="", lock=False, new_stop=None, stop_upd=False):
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
            "stop_updated": stop_upd,
            "breakeven_stop": new_stop,
            "effective_stop": float(current_stop or 0),
        }

    # 1) Manual Kar Yakala switch
    if int(tp_switch_enabled or 0) == 1 and net_usd >= target_usd:
        return result(True, "MANUAL_TP_SWITCH")

    # 2) Automatic fixed take profit (Futures & BIST only; Spot rides trailing stop)
    if tp_pct is not None:
        if is_futures:
            tp_hit = move_pct >= tp_pct * 100.0
        else:
            tp_hit = price >= entry * (1.0 + tp_pct)
            if tp_usd is not None and net_usd >= tp_usd:
                tp_hit = True
        if tp_hit:
            return result(True, "TAKE_PROFIT")

    # 3) Profit lock / Tight trailing stop
    lock = False
    stop_upd = False
    new_stop = None

    if not is_futures and not is_bist and trail_gap > 0:
        peak = max(float(highest_price or 0.0), price, entry)
        # A lock below entry is stale (older ATR stop) and must not arm the
        # trailing stop; only a real profit lock or a +BE move activates it.
        locked_above_entry = bool(once_locked) and current_stop >= entry
        activated = (locked_above_entry
                     or (price >= entry * (1.0 + be_pct))
                     or (peak >= entry * (1.0 + be_pct)))
        if activated:
            candidate_stop = peak * (1.0 - trail_gap)
            # Keep a minimum profit lock: BE move minus the trailing gap.
            min_lock_stop = entry * (1.0 + max(0.0, be_pct - trail_gap))
            candidate_stop = max(candidate_stop, min_lock_stop)

            if not once_locked:
                lock = True
                stop_upd = True
                new_stop = candidate_stop
                once_locked = 1
                current_stop = candidate_stop
            elif candidate_stop > current_stop * 1.0001:
                stop_upd = True
                new_stop = candidate_stop
                current_stop = candidate_stop
    else:
        if not once_locked:
            if is_futures:
                be_hit = move_pct >= be_pct * 100.0
            else:
                be_hit = price >= entry * (1.0 + be_pct)
                if be_usd is not None and net_usd >= be_usd:
                    be_hit = True
            if be_hit:
                lock = True
                stop_upd = True
                if is_futures:
                    new_stop = entry * (1.0 + be_move) if is_long else entry * (1.0 - be_move)
                else:
                    new_stop = entry * mult
                once_locked = 1
                current_stop = new_stop

    # 4) Trailing / Breakeven stop hit
    if once_locked:
        be_stop = float(current_stop or 0)
        # A profit lock must sit on the profitable side of entry. A stale
        # ATR/loss-side stop left in the DB (older builds) is ignored so it
        # cannot close a spot position before the configured hard stop.
        valid_lock = be_stop > 0 and (is_futures or be_stop >= entry)
        if valid_lock:
            if is_futures:
                hit = price <= be_stop if is_long else price >= be_stop
            else:
                hit = price <= be_stop
            if hit:
                reason = "TRAILING_STOP" if (not is_futures and not is_bist and trail_gap > 0) else "BREAKEVEN_STOP"
                return result(True, reason, lock, new_stop, stop_upd)

    # 5) Hard Stop Loss (config only: spot -2.80%, BIST -5%, futures -1.50%)
    if is_futures:
        stop_hit = move_pct <= -stop_pct * 100.0
    else:
        stop_hit = price <= entry * (1.0 - stop_pct)
    if stop_hit:
        return result(True, "STOP_LOSS", lock, new_stop, stop_upd)

    return result(False, "", lock, new_stop, stop_upd)
