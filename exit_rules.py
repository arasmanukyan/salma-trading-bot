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
                           highest_price=0.0, take_profit=0.0,
                           strategy_id=1, signal_exit_reason=""):
    """Return a dict describing what to do for one open position.

    Strategy-aware exits (single source of truth for runner + dashboard):
      1 SALMA-TRF-1H : fixed TP (futures/BIST), BE/trailing lock, hard SL.
      2 SALMA-TRF-1D : hard SL; at +20% profit an alert + trailing profit lock.
      3 IBS-1D       : emergency hard SL only (daily IBS signal exit handles TP).
      4 SALMA-PO3-4H : stored liquidity-sweep SL and 1:2.5 RR take profit.
    ``signal_exit_reason`` (e.g. SWING_TREND_EXIT / IBS_EXIT) is applied after
    hard stops, so a stop always wins over a slow signal.
    """
    rr = risk_rules or {}
    sid = int(strategy_id or 1)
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
        be_move = float(rr.get("futures_be_move", 0.0045))
    elif is_bist:
        tp_pct = float(rr.get("bist_tp_pct", 0.02))
        be_pct = float(rr.get("bist_be_pct", 0.014))
        stop_pct = float(rr.get("bist_stop_pct", 0.05))
        trail_gap = 0.0
        tp_usd = None
        be_usd = None
        be_move = float(rr.get("bist_be_move", 0.006))
    else:
        # SPOT: trailing stop (+1.60% activation, 0.45% below peak, min +1.15%)
        tp_pct = None
        be_pct = float(rr.get("crypto_be_pct", 0.016))
        stop_pct = float(rr.get("crypto_stop_pct", 0.028))
        trail_gap = float(rr.get("crypto_trail_gap", 0.0045))
        tp_usd = None
        be_usd = None
        be_move = 0.0

    # Strategy overrides: only strategy 1 uses the fixed TP / BE machinery.
    if sid in (2, 3, 4):
        if is_futures:
            stop_pct = float(rr.get("futures_stop_pct", 0.015))
        elif is_bist:
            stop_pct = float(rr.get("bist_stop_pct", 0.05))
        else:
            stop_pct = float(rr.get("crypto_stop_pct", 0.028))
        if sid == 3:
            stop_pct = float(rr.get("ibs_emergency_stop_pct", 0.08))
        tp_pct = None
        be_pct = None
        trail_gap = 0.0

    mult = float(rr.get("breakeven_mult", 1.006))
    target_usd = float(tp_target_usd or 2.0)

    def result(sell=False, reason="", lock=False, new_stop=None, stop_upd=False,
               profit_alert=False):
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
            "profit_alert": profit_alert,
        }

    # 1) Manual Kar Yakala switch (all strategies)
    if int(tp_switch_enabled or 0) == 1 and net_usd >= target_usd:
        return result(True, "MANUAL_TP_SWITCH")

    # 2) Strategy 4: liquidity-sweep stop and 1:2.5 RR target stored on entry.
    if sid == 4:
        tp_level = float(take_profit or 0)
        sl_level = float(current_stop or 0)
        if tp_level > 0 and ((is_long and price >= tp_level)
                             or (not is_long and price <= tp_level)):
            return result(True, "TAKE_PROFIT")
        if sl_level > 0 and ((is_long and price <= sl_level)
                             or (not is_long and price >= sl_level)):
            return result(True, "STOP_LOSS")

    # 3) Automatic fixed take profit (strategy 1 only; spot rides trailing)
    if sid == 1 and tp_pct is not None:
        if is_futures:
            tp_hit = move_pct >= tp_pct * 100.0
        else:
            tp_hit = price >= entry * (1.0 + tp_pct)
            if tp_usd is not None and net_usd >= tp_usd:
                tp_hit = True
        if tp_hit:
            return result(True, "TAKE_PROFIT")

    # 4) Profit lock / tight trailing stop
    lock = False
    stop_upd = False
    new_stop = None
    profit_alert = False

    if sid == 2:
        alert_pct = float(rr.get("swing_profit_alert_pct", 0.20)) * 100.0
        swing_gap = float(rr.get("swing_trail_gap", 0.10))
        if pnl_pct >= alert_pct:
            peak = max(float(highest_price or 0.0), price, entry)
            candidate_stop = peak * (1.0 - swing_gap)
            if not once_locked:
                lock = True
                stop_upd = True
                new_stop = candidate_stop
                once_locked = 1
                current_stop = candidate_stop
                profit_alert = True
            elif candidate_stop > current_stop * 1.0001:
                stop_upd = True
                new_stop = candidate_stop
                current_stop = candidate_stop
        if once_locked:
            be_stop = float(current_stop or 0)
            if be_stop > 0 and price <= be_stop:
                return result(True, "TRAILING_STOP", lock, new_stop, stop_upd, profit_alert)
    elif sid == 3:
        pass  # emergency SL below; daily IBS signal exit comes from the runner
    elif sid == 4:
        pass  # stored stop/target handled above
    elif trail_gap > 0:
        peak = max(float(highest_price or 0.0), price, entry)
        # A lock below entry is stale (older ATR stop) and must not arm the
        # trailing stop; only a real profit lock or a +BE move activates it.
        locked_above_entry = bool(once_locked) and current_stop >= entry
        activated = (locked_above_entry
                     or (price >= entry * (1.0 + be_pct))
                     or (peak >= entry * (1.0 + be_pct)))
        if activated:
            candidate_stop = peak * (1.0 - trail_gap)
            # Keep a minimum profit lock (SPOT: at least +1.15%).
            min_lock_stop = entry * (1.0 + max(
                float(rr.get("crypto_min_lock_pct", 0.0115)),
                (be_pct or 0.0) - trail_gap))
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

    # 5) Trailing / Breakeven stop hit (strategy 1 profit locks)
    if once_locked and sid == 1:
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

    # 6) Hard Stop Loss (config only: spot -2.80%, BIST -5%, futures -1.50%,
    #    IBS emergency -8%, strategy 4 uses its stored sweep stop above)
    if sid == 4 and float(current_stop or 0) > 0:
        stop_hit = False
    elif is_futures:
        stop_hit = move_pct <= -stop_pct * 100.0
    else:
        stop_hit = price <= entry * (1.0 - stop_pct)
    if stop_hit:
        return result(True, "STOP_LOSS", lock, new_stop, stop_upd)

    # 7) Strategy signal exit (daily Salma red / IBS top-quartile close)
    if signal_exit_reason:
        return result(True, signal_exit_reason, lock, new_stop, stop_upd)

    return result(False, "", lock, new_stop, stop_upd, profit_alert)
