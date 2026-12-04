"""Shared profit-protection exit rules.

Used by both ``LiveEngine.evaluate_exit`` (hourly/15-min scanners) and the
dashboard's 15-second live loop so the two can never drift apart.

Order:
  1. manual "Kâr Yakala" switch (net USD target)
  2. take profit   (crypto: net >= +4$ OR price >= entry*1.012; BIST: +2.0%)
  3. breakeven lock (crypto: net >= +2.5$ OR price >= entry*1.0075; BIST: +1.0%)
  4. breakeven stop (price <= entry*1.0025 once locked)
  5. stop loss      (crypto: price <= entry*0.978; BIST: -5.0%)
"""


def evaluate_position_exit(market, entry_price, quantity, current_price, exit_fee,
                           tp_switch_enabled=0, tp_target_usd=2.0,
                           breakeven_locked=0, stop_loss=0.0, risk_rules=None):
    """Return a dict describing what to do for one open position."""
    rr = risk_rules or {}
    entry = float(entry_price or 0)
    qty = float(quantity or 0)
    price = float(current_price or 0)
    fee = float(exit_fee or 0)
    once_locked = int(breakeven_locked or 0)

    net_usd = (price - entry) * qty - fee
    pnl_pct = ((price - entry) / entry * 100.0) if entry > 0 else 0.0
    is_bist = str(market).upper() == "BIST"

    if is_bist:
        tp_pct = float(rr.get("bist_tp_pct", 0.02))
        be_pct = float(rr.get("bist_be_pct", 0.01))
        stop_pct = float(rr.get("bist_stop_pct", 0.05))
        tp_usd = None
        be_usd = None
    else:
        tp_pct = float(rr.get("crypto_tp_pct", 0.012))
        be_pct = float(rr.get("crypto_be_pct", 0.0075))
        stop_pct = float(rr.get("crypto_stop_pct", 0.022))
        tp_usd = float(rr.get("tp_usd", 4.0))
        be_usd = float(rr.get("be_usd", 2.5))

    mult = float(rr.get("breakeven_mult", 1.0025))
    target_usd = float(tp_target_usd or 2.0)

    def result(sell=False, reason="", lock=False, new_stop=None):
        return {
            "sell": sell,
            "reason": reason,
            "net_pnl_usd": net_usd,
            "pnl_pct": pnl_pct,
            "lock_breakeven": lock,
            "breakeven_stop": new_stop,
            "effective_stop": float(stop_loss or 0),
        }

    # 1) Manual Kâr Yakala switch
    if int(tp_switch_enabled or 0) == 1 and net_usd >= target_usd:
        return result(True, "MANUAL_TP_SWITCH")

    # 2) Automatic take profit
    tp_hit = price >= entry * (1.0 + tp_pct)
    if tp_usd is not None and net_usd >= tp_usd:
        tp_hit = True
    if tp_hit:
        return result(True, "TAKE_PROFIT")

    # 3) Breakeven lock
    lock = False
    new_stop = None
    if not once_locked:
        be_hit = price >= entry * (1.0 + be_pct)
        if be_usd is not None and net_usd >= be_usd:
            be_hit = True
        if be_hit:
            lock = True
            new_stop = entry * mult
            once_locked = 1
            stop_loss = new_stop

    # 4) Breakeven stop hit
    if once_locked:
        be_stop = float(stop_loss or (entry * mult))
        if be_stop > 0 and price <= be_stop:
            return result(True, "BREAKEVEN_STOP", lock, new_stop)

    # 5) Stop loss
    if price <= entry * (1.0 - stop_pct):
        return result(True, "STOP_LOSS", lock, new_stop)

    return result(False, "", lock, new_stop)
