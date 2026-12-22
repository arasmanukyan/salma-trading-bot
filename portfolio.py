"""
Portfolio Management Module
Handles SQLite database, balance tracking, trade execution, and Telegram notifications.
"""

import sqlite3
import json
import logging
import os
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, asdict
from pathlib import Path
import pytz
import requests
import re

from formatting import fmt_price
from strategies import strategy_config as _strategy_config, strategy_name as _strategy_name

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Fresh-start capital bases (used by the one-off reset / defaults)
# Reset boundary: 2026-12-15 16:40 (TSI)
TRADING_START_AT = "2026-12-15T16:40:00+03:00"
INITIAL_CRYPTO_BALANCE = 1500.0
INITIAL_FUTURES_BALANCE = 500.0
INITIAL_BIST_BALANCE = 200000.0


def base_symbol(symbol: str) -> str:
    """Canonical base asset, so one coin is one coin across vaults.

    ``LTC/USDT`` (spot) and ``LTCUSDT`` (futures) both map to ``LTC``, which
    lets us stop the same coin being opened twice from two different vaults.
    BIST tickers are prefixed with ``BIST:`` because they are different
    companies, not the same underlying asset.
    """
    s = str(symbol or "").upper().strip()
    if s.endswith(".IS"):
        return "BIST:" + s[:-3]
    if "/" in s:
        s = s.split("/", 1)[0]
    for quote in ("USDT", "USDC", "BUSD", "FDUSD"):
        if s.endswith(quote) and len(s) > len(quote):
            return s[: -len(quote)]
    return s


@dataclass
class Trade:
    """Trade record."""
    id: Optional[int]
    timestamp: str
    market: str
    symbol: str
    side: str  # 'BUY' or 'SELL'
    quantity: float
    price: float
    commission: float
    net_amount: float
    balance_after: float
    pnl: float = 0.0
    pnl_pct: float = 0.0
    exit_reason: str = ""
    direction: str = "LONG"   # LONG / SHORT (spot & BIST always LONG)
    leverage: int = 1
    margin_usd: float = 0.0
    liquidation_price: float = 0.0
    strategy_id: int = 1
    strategy_name: str = "SALMA-TRF-1H"


@dataclass
class Position:
    """Current position."""
    market: str
    symbol: str
    quantity: float
    entry_price: float
    current_price: float
    unrealized_pnl: float
    unrealized_pnl_pct: float
    highest_price: float = 0.0  # For trailing stop
    stop_loss: float = 0.0
    take_profit: float = 0.0
    breakeven_locked: int = 0
    tp_switch_enabled: int = 0
    tp_target_usd: float = 2.0
    side: str = "LONG"
    leverage: int = 1
    margin_usd: float = 0.0
    liquidation_price: float = 0.0
    strategy_id: int = 1
    strategy_name: str = "SALMA-TRF-1H"
    strategy_alerted: int = 0


class PortfolioManager:
    """Manages portfolio, trades, and balances with SQLite persistence."""

    def __init__(self, config: dict):
        self.config = config
        self.db_path = config.get('database', {}).get('path', 'trading_bot.db')
        self.timezone = pytz.timezone(config.get('general', {}).get('timezone', 'Europe/Istanbul'))

        # Market configurations
        self.markets = config.get('markets', {})

        # Telegram config
        self.telegram_config = config.get('telegram', {})
        self.telegram_token = None
        self.telegram_chat_id = None
        self._load_telegram_config()

        # Initialize database
        self._init_database()

        # Load or create balances
        self._load_balances()

    def _load_telegram_config(self):
        """Load Telegram bot token and chat_id from config file or config.json."""
        # First try the external config file
        config_path = self.telegram_config.get('config_path', '')
        if config_path:
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                    # Extract token and chat_id from the Python file
                    token_match = re.search(r'["\']?bot_token["\']?\s*[:=]\s*["\']([^"\']+)["\']', content)
                    chat_match = re.search(r'["\']?chat_id["\']?\s*[:=]\s*["\']([^"\']+)["\']', content)

                    if token_match:
                        self.telegram_token = token_match.group(1)
                    if chat_match:
                        self.telegram_chat_id = chat_match.group(1)

                logger.info("Loaded Telegram config from external file")
            except Exception as e:
                logger.warning(f"Could not load Telegram config from {config_path}: {e}")

        # Fallback to config.json (support token, bot_token, fallback_token, chat_id, fallback_chat_id)
        if not self.telegram_token:
            self.telegram_token = (
                self.telegram_config.get('token')
                or self.telegram_config.get('bot_token')
                or self.telegram_config.get('fallback_token', '')
            )
        if not self.telegram_chat_id:
            self.telegram_chat_id = str(
                self.telegram_config.get('chat_id')
                or self.telegram_config.get('fallback_chat_id', '')
            )

        # Environment variables take precedence (secrets must never live in files)
        env_token = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
        if env_token:
            self.telegram_token = env_token
        env_chat = os.environ.get("TELEGRAM_CHAT_ID")
        if env_chat:
            self.telegram_chat_id = env_chat

        if self.telegram_token and self.telegram_chat_id:
            logger.info("Telegram notifications enabled")
        else:
            logger.warning("Telegram not configured - notifications disabled")

    def _init_database(self):
        """Initialize SQLite database with required tables."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()

            # Trades table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    price REAL NOT NULL,
                    commission REAL NOT NULL,
                    net_amount REAL NOT NULL,
                    balance_after REAL NOT NULL,
                    pnl REAL DEFAULT 0,
                    pnl_pct REAL DEFAULT 0,
                    exit_reason TEXT DEFAULT '',
                    fee REAL DEFAULT 0,
                    direction TEXT DEFAULT 'LONG',
                    leverage INTEGER DEFAULT 1,
                    margin_usd REAL DEFAULT 0,
                    liquidation_price REAL DEFAULT 0,
                    strategy_id INTEGER DEFAULT 1,
                    strategy_name TEXT DEFAULT 'SALMA-TRF-1H'
                )
            ''')

            # Balances table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS balances (
                    market TEXT PRIMARY KEY,
                    currency TEXT NOT NULL,
                    initial_balance REAL NOT NULL,
                    current_balance REAL NOT NULL,
                    updated_at TEXT NOT NULL
                )
            ''')

            # Positions table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    entry_price REAL NOT NULL,
                    entry_time TEXT NOT NULL,
                    stop_loss REAL,
                    take_profit REAL,
                    highest_price REAL DEFAULT 0,
                    breakeven_locked INTEGER DEFAULT 0,
                    tp_switch_enabled INTEGER DEFAULT 0,
                    tp_target_usd REAL DEFAULT 2.0,
                    side TEXT DEFAULT 'LONG',
                    leverage INTEGER DEFAULT 1,
                    margin_usd REAL DEFAULT 0,
                    liquidation_price REAL DEFAULT 0,
                    strategy_id INTEGER DEFAULT 1,
                    strategy_name TEXT DEFAULT 'SALMA-TRF-1H',
                    strategy_alerted INTEGER DEFAULT 0,
                    UNIQUE(market, symbol)
                )
            ''')

            # Safe migrations (idempotent ALTER TABLE, preserves existing data)
            cursor.execute("PRAGMA table_info(positions)")
            pcols = [row[1] for row in cursor.fetchall()]
            for col, ddl in [
                ('highest_price', 'ALTER TABLE positions ADD COLUMN highest_price REAL DEFAULT 0'),
                ('breakeven_locked', 'ALTER TABLE positions ADD COLUMN breakeven_locked INTEGER DEFAULT 0'),
                ('tp_switch_enabled', 'ALTER TABLE positions ADD COLUMN tp_switch_enabled INTEGER DEFAULT 0'),
                ('tp_target_usd', 'ALTER TABLE positions ADD COLUMN tp_target_usd REAL DEFAULT 2.0'),
                ('side', "ALTER TABLE positions ADD COLUMN side TEXT DEFAULT 'LONG'"),
                ('leverage', 'ALTER TABLE positions ADD COLUMN leverage INTEGER DEFAULT 1'),
                ('margin_usd', 'ALTER TABLE positions ADD COLUMN margin_usd REAL DEFAULT 0'),
                ('liquidation_price', 'ALTER TABLE positions ADD COLUMN liquidation_price REAL DEFAULT 0'),
                ('strategy_id', 'ALTER TABLE positions ADD COLUMN strategy_id INTEGER DEFAULT 1'),
                ('strategy_name', "ALTER TABLE positions ADD COLUMN strategy_name TEXT DEFAULT 'SALMA-TRF-1H'"),
                ('strategy_alerted', 'ALTER TABLE positions ADD COLUMN strategy_alerted INTEGER DEFAULT 0'),
            ]:
                if col not in pcols:
                    cursor.execute(ddl)
                    logger.info(f"Migrated database: added {col} column to positions table")

            cursor.execute("PRAGMA table_info(trades)")
            tcols = [row[1] for row in cursor.fetchall()]
            for col, ddl in [
                ('exit_reason', 'ALTER TABLE trades ADD COLUMN exit_reason TEXT'),
                ('fee', 'ALTER TABLE trades ADD COLUMN fee REAL DEFAULT 0'),
                ('direction', "ALTER TABLE trades ADD COLUMN direction TEXT DEFAULT 'LONG'"),
                ('leverage', 'ALTER TABLE trades ADD COLUMN leverage INTEGER DEFAULT 1'),
                ('margin_usd', 'ALTER TABLE trades ADD COLUMN margin_usd REAL DEFAULT 0'),
                ('liquidation_price', 'ALTER TABLE trades ADD COLUMN liquidation_price REAL DEFAULT 0'),
                ('strategy_id', 'ALTER TABLE trades ADD COLUMN strategy_id INTEGER DEFAULT 1'),
                ('strategy_name', "ALTER TABLE trades ADD COLUMN strategy_name TEXT DEFAULT 'SALMA-TRF-1H'"),
            ]:
                if col not in tcols:
                    cursor.execute(ddl)
                    logger.info(f"Migrated database: added {col} column to trades table")

            # Legacy rows created before the multi-strategy build belong to
            # strategy 1; keep their history and label it instead of dropping.
            cursor.execute(
                "UPDATE trades SET strategy_id = 1 WHERE strategy_id IS NULL")
            cursor.execute(
                "UPDATE trades SET strategy_name = 'SALMA-TRF-1H' "
                "WHERE strategy_name IS NULL OR TRIM(strategy_name) = ''")
            cursor.execute(
                "UPDATE positions SET strategy_id = 1 WHERE strategy_id IS NULL")
            cursor.execute(
                "UPDATE positions SET strategy_name = 'SALMA-TRF-1H' "
                "WHERE strategy_name IS NULL OR TRIM(strategy_name) = ''")

            # Daily stats table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS daily_stats (
                    date TEXT PRIMARY KEY,
                    market TEXT NOT NULL,
                    starting_balance REAL NOT NULL,
                    ending_balance REAL NOT NULL,
                    total_trades INTEGER DEFAULT 0,
                    winning_trades INTEGER DEFAULT 0,
                    losing_trades INTEGER DEFAULT 0,
                    gross_pnl REAL DEFAULT 0,
                    net_pnl REAL DEFAULT 0,
                    max_drawdown REAL DEFAULT 0
                )
            ''')

            conn.commit()
        logger.info(f"Database initialized at {self.db_path}")

    def _load_balances(self):
        """Load balances from database or create initial ones."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT market, currency, initial_balance, current_balance FROM balances')
            rows = cursor.fetchall()

            self.balances = {}
            for market, currency, initial, current in rows:
                self.balances[market] = {
                    'currency': currency,
                    'initial_balance': initial,
                    'current_balance': current
                }

            # Create missing balances from config
            for market, mconfig in self.markets.items():
                if market not in self.balances:
                    initial = mconfig.get('initial_balance', 0)
                    currency = mconfig.get('currency', 'USD')
                    self.balances[market] = {
                        'currency': currency,
                        'initial_balance': initial,
                        'current_balance': initial
                    }
                    self._save_balance(market)

            logger.info(f"Loaded balances: {self.balances}")

    def _save_balance(self, market: str):
        """Save balance to database."""
        bal = self.balances[market]
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT OR REPLACE INTO balances (market, currency, initial_balance, current_balance, updated_at)
                VALUES (?, ?, ?, ?, ?)
            ''', (market, bal['currency'], bal['initial_balance'], bal['current_balance'],
                  datetime.now(self.timezone).isoformat()))
            conn.commit()

    def recompute_balances_from_trades(self):
        """Rebuild every market's cash from the trade ledger.

        cash = initial_balance + Σ SELL net_amount − Σ |BUY net_amount|

        This is leverage-safe: a futures BUY stores its margin (and opening
        fee) as a negative ``net_amount`` and a close stores
        ``margin + realized_pnl − close_fee`` as a positive one, so no trade
        is ever credited/debited at notional value.
        """
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            for market, initial in cursor.execute(
                    "SELECT market, initial_balance FROM balances").fetchall():
                buys = cursor.execute(
                    "SELECT COALESCE(SUM(ABS(net_amount)), 0) FROM trades "
                    "WHERE market = ? AND side = 'BUY'", (market,)).fetchone()[0]
                sells = cursor.execute(
                    "SELECT COALESCE(SUM(net_amount), 0) FROM trades "
                    "WHERE market = ? AND side = 'SELL'", (market,)).fetchone()[0]
                cash = float(initial or 0.0) + float(sells or 0.0) - float(buys or 0.0)
                cursor.execute(
                    "UPDATE balances SET current_balance = ?, updated_at = ? WHERE market = ?",
                    (round(cash, 8), datetime.now(self.timezone).isoformat(), market))
                logger.info(f"Balance reconstructed [{market}]: {cash:.8f}")
            conn.commit()
        self._load_balances()

    def get_balance(self, market: str) -> float:
        """Get current balance for a market."""
        return self.balances.get(market, {}).get('current_balance', 0.0)

    def get_initial_balance(self, market: str) -> float:
        """Get initial balance for a market."""
        return self.balances.get(market, {}).get('initial_balance', 0.0)

    def calculate_commission(self, market: str, amount: float) -> float:
        """Calculate commission for a trade."""
        mconfig = self.markets.get(market, {})
        rate = mconfig.get('commission_rate', 0.001)
        min_comm = mconfig.get('min_commission', 0.0)
        commission = max(amount * rate, min_comm)
        return round(commission, 2)

    def get_market_total_value(self, market: str) -> float:
        """Cash + cost basis of open positions for a market."""
        cash = self.get_balance(market)
        open_positions = self.get_open_positions(market)
        if market.upper() == "FUTURES":
            # Margin is the capital at work, not the leveraged notional.
            return cash + sum(float(p.margin_usd or 0.0) for p in open_positions)
        pos_cost = sum(p.quantity * p.entry_price for p in open_positions)
        return cash + pos_cost

    def market_max_positions(self, market: str) -> int:
        """Per-market max positions (falls back to strategy sub-dict, then global)."""
        m = self.config.get('markets', {}).get(market, {})
        if 'max_positions' in m:
            return int(m['max_positions'])
        ps = self.config.get('strategy', {}).get('position_sizing', {})
        return int(ps.get(market, {}).get('max_positions', ps.get('max_positions', 10)))

    def market_max_position_pct(self, market: str) -> float:
        """Per-market max position size as a fraction of cash."""
        m = self.config.get('markets', {}).get(market, {})
        if 'max_position_pct' in m:
            return float(m['max_position_pct'])
        ps = self.config.get('strategy', {}).get('position_sizing', {})
        return float(ps.get(market, {}).get('max_position_pct', ps.get('max_position_pct', 0.1)))

    def calculate_position_size(self, market: str, price: float, strategy_id: int = 1) -> float:
        """Position size for a new entry.

        Crypto (SPOT) uses a *compounding* slice: the live market equity
        divided by ``position_slice_divisor`` (5 slots -> equity/5, e.g. 300$
        on a 1.500$ account). The slice grows automatically as the account
        grows. If free cash is below the slice we use what is available (and
        still refuse sizes below ``min_position_usd``).

        BIST keeps the dynamic total-value / free-slot sizing.
        """
        if price is None or price <= 0:
            return 0.0
        mcfg = self.markets.get(market, {})
        cash = self.get_balance(market)

        if market.upper() == 'CRYPTO':
            divisor = int(mcfg.get('position_slice_divisor')
                          or mcfg.get('fixed_position_slices')
                          or mcfg.get('max_positions') or 5)
            divisor = max(1, divisor)
            equity = self.get_market_total_value(market)
            target = equity / divisor
            legacy_fixed = float(mcfg.get('fixed_position_usd') or 0)
            if legacy_fixed > 0:
                target = legacy_fixed
            min_usd = float(mcfg.get('min_position_usd', 50.0))
            rate = float(mcfg.get('commission_rate', 0.001))
            # Keep the fee (plus rounding headroom) inside the cash on the last slot.
            usable = min(target, cash / (1.0 + rate * 1.05))
            if usable < min_usd:
                return 0.0
            return round(usable / price, 6)

        if market.upper() == 'BIST':
            total_value = self.get_market_total_value('BIST')
            sid = int(strategy_id or 1)
            # 200.000 TL kasa: %50 Uzun Vade (4 slot x 25k) + %50 Kisa Vade (5 slot x 20k)
            if sid == 2:
                pool_budget = total_value * 0.50
                pool_slots = max(1, int(self.strategy_config(2).get('slots', {}).get('BIST', 4)))
            else:
                pool_budget = total_value * 0.50
                s1 = int(self.strategy_config(1).get('slots', {}).get('BIST', 3))
                s3 = int(self.strategy_config(3).get('slots', {}).get('BIST', 2))
                pool_slots = max(1, s1 + s3)
            target_val = min(pool_budget / pool_slots, cash * 0.98)
            return int(target_val / price) if target_val > 0 else 0

        max_pos = max(1, self.market_max_positions(market))
        total_value = self.get_market_total_value(market)
        open_cnt = len(self.get_open_positions(market))
        free_slots = max(1, max_pos - open_cnt)
        max_pct = self.market_max_position_pct(market)

        position_value = min(
            total_value / max_pos,     # dynamic slice of portfolio
            cash / free_slots,         # available cash over remaining empty slots
            cash * max_pct,            # per-market max-size cap
        )
        if position_value <= 0:
            return 0.0

        qty = position_value / price
        if market.upper() == 'BIST':
            qty = int(qty)              # whole shares
        else:
            qty = round(qty, 6)         # 6 decimals for crypto
        return qty

    # ------------------------------------------------------------------
    # Strategy quotas (multi-strategy architecture)
    # ------------------------------------------------------------------
    def strategy_config(self, strategy_id: int) -> dict:
        return _strategy_config(self.config, strategy_id)

    def strategy_label(self, strategy_id: int) -> str:
        return _strategy_name(self.config, strategy_id)

    def strategy_open_count(self, strategy_id: int, market: str) -> int:
        """Open positions of one strategy inside one vault."""
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM positions WHERE market = ? AND "
                "COALESCE(strategy_id, 1) = ?",
                (market, int(strategy_id or 1))).fetchone()
        return int(row[0] if row else 0)

    def strategy_capacity(self, strategy_id: int, market: str) -> int:
        """Free slots for a strategy in a market (0 = cannot open here)."""
        conf = self.strategy_config(strategy_id)
        slots = conf.get("slots") or {}
        cap = int(slots.get(market, 0) or 0)
        if cap <= 0:
            return 0
        return max(0, cap - self.strategy_open_count(strategy_id, market))

    def symbol_open_elsewhere(self, symbol: str, market: str, direction: str = "LONG"):
        """Find an open position on the same coin in *another* vault.

        Returns ``(market, symbol, direction)`` for the first match or None.
        Only same-direction duplicates are refused: a spot LONG plus a
        futures LONG on the same pair is one bet placed twice (the case that
        doubled the LTC/USDT loss), while an opposite-side futures hedge is
        a distinct trade.
        """
        base = base_symbol(symbol)
        if not base:
            return None
        want = str(direction or "LONG").upper()
        own = str(market or "").upper()
        for mkt in ("CRYPTO", "FUTURES", "BIST"):
            if mkt == own:
                continue
            for p in self.get_open_positions(mkt):
                if base_symbol(p.symbol) != base:
                    continue
                have = "LONG"
                if mkt == "FUTURES" and str(getattr(p, "side", "LONG") or "LONG").upper() == "SHORT":
                    have = "SHORT"
                if have == want:
                    return (mkt, p.symbol, have)
        return None

    def can_open_position(self, market: str, symbol: str, price: float, quantity: float,
                          strategy_id: int = None) -> Tuple[bool, str]:
        """Check if we can open a new position (market-scoped limits, rounding tolerance)."""
        # Check if position already exists
        if self.has_position(market, symbol):
            return False, f"Position already exists for {symbol}"

        # Korelasyon kilidi: ayni anda hem PAXG hem XAUT acilmasin (cift altin riski)
        gold_group = {"PAXG/USDT", "XAUT/USDT", "PAXGUSDT", "XAUTUSDT"}
        if symbol.upper() in gold_group:
            for open_p in self.get_open_positions(market):
                if open_p.symbol.upper() in gold_group and open_p.symbol.upper() != symbol.upper():
                    return False, f"Korelasyon kilidi: {open_p.symbol} zaten acik (cift altin engellendi)"

        # Per-strategy slot quota: one strategy must not lock the whole vault.
        if strategy_id is not None and self.strategy_capacity(strategy_id, market) <= 0:
            conf = self.strategy_config(strategy_id)
            cap = int((conf.get("slots") or {}).get(market, 0) or 0)
            return False, (f"Strategy {conf.get('name', strategy_id)} slot limit "
                           f"reached for {market} ({cap})")

        # Refuse the same coin twice across vaults (spot + futures double bet)
        dup = self.symbol_open_elsewhere(symbol, market)
        if dup:
            return False, (f"{symbol} already open in {dup[0]} as {dup[2]} "
                           f"({dup[1]}); same-direction duplicate blocked")

        # Check balance
        cost = price * quantity
        commission = self.calculate_commission(market, cost)
        total_cost = cost + commission
        balance = self.get_balance(market)

        if total_cost > balance:
            return False, f"Insufficient balance: need {total_cost:.2f}, have {balance:.2f}"

        # Check max positions (per market)
        max_positions = self.market_max_positions(market)
        current_positions = len(self.get_open_positions(market))
        if current_positions >= max_positions:
            return False, f"Max positions ({max_positions}) reached"

        # Check max position size: crypto is capped at its compounding slice
        # (equity / divisor), BIST keeps the per-market percentage cap.
        mcfg = self.markets.get(market, {})
        fixed_target = float(mcfg.get('fixed_position_usd') or 0)
        dynamic_divisor = int(mcfg.get('position_slice_divisor') or 0)
        if fixed_target > 0:
            max_allowed = fixed_target * 1.01
            if cost > max_allowed:
                return False, (f"Position size {cost:.2f} exceeds fixed slice "
                               f"{fixed_target:.2f}")
        elif dynamic_divisor > 0:
            slice_usd = self.get_market_total_value(market) / max(1, dynamic_divisor)
            if slice_usd > 0 and cost > slice_usd * 1.01:
                return False, (f"Position size {cost:.2f} exceeds dynamic slice "
                               f"{slice_usd:.2f}")
        else:
            max_pct = self.market_max_position_pct(market)
            max_allowed = balance * max_pct
            if cost > max_allowed * 1.005:
                return False, f"Position size {cost:.2f} exceeds max {max_pct*100}% of balance ({max_allowed:.2f})"

        return True, "OK"

    def execute_buy(self, market: str, symbol: str, price: float, quantity: float,
                    stop_loss: float = None, take_profit: float = None,
                    notify: bool = True, strategy_id: int = 1,
                    strategy_name: str = None) -> Optional[Trade]:
        """Execute a buy order.

        ``notify=False`` suppresses PortfolioManager's generic Telegram message
        so the caller can send its own single, richer notification. Every trade
        carries its strategy label (strategy_id / strategy_name).
        """
        can_trade, reason = self.can_open_position(
            market, symbol, price, quantity, strategy_id=strategy_id)
        if not can_trade:
            logger.warning(f"Cannot buy {symbol}: {reason}")
            return None

        strategy_name = strategy_name or self.strategy_label(strategy_id)
        cost = price * quantity
        commission = self.calculate_commission(market, cost)
        net_amount = cost + commission

        # Update balance
        self.balances[market]['current_balance'] -= net_amount
        self._save_balance(market)

        # Record trade
        trade = Trade(
            id=None,
            timestamp=datetime.now(self.timezone).isoformat(),
            market=market,
            symbol=symbol,
            side='BUY',
            quantity=quantity,
            price=price,
            commission=commission,
            net_amount=net_amount,
            balance_after=self.balances[market]['current_balance'],
            strategy_id=int(strategy_id or 1),
            strategy_name=strategy_name,
        )

        trade_id = self._save_trade(trade)
        trade.id = trade_id

        # Save position (track highest from entry; keep tp/breakeven defaults)
        self._save_position(market, symbol, quantity, price, stop_loss, take_profit,
                            highest_price=price, strategy_id=strategy_id,
                            strategy_name=strategy_name)

        # Send Telegram notification (caller may own the message)
        if notify:
            self._send_telegram_notification(trade, pnl=0)

        logger.info(f"BUY executed: {symbol} x{quantity} @ {price} (commission: {commission})")
        return trade

    # ------------------------------------------------------------------
    # USDⓈ-M Futures (LONG / SHORT, max 3x, isolated margin)
    # ------------------------------------------------------------------
    def select_futures_setup(self, price: float, score: float, atr: float) -> Optional[dict]:
        """Pick margin / leverage from signal strength and volatility.

        Strong low-volatility setups use the full 500$ at 3x (1500$ notional)
        when the full margin is free; otherwise a standard 250$ at 2x/3x.
        """
        mcfg = self.markets.get("FUTURES", {})
        if price is None or price <= 0:
            return None
        cash = self.get_balance("FUTURES")
        strong_margin = float(mcfg.get("strong_margin_usd", 500.0))
        standard_margin = float(mcfg.get("standard_margin_usd", 250.0))
        strong_lev = min(3, int(mcfg.get("strong_leverage", 3)))
        min_margin = float(mcfg.get("min_margin_usd", 100.0))
        atr_pct = (float(atr or 0) / price) if price else 1.0
        rate = float(mcfg.get("commission_rate", 0.0004))

        strong = (float(score or 0) >= float(mcfg.get("strong_min_score", 80))
                  and atr_pct <= float(mcfg.get("strong_max_atr_pct", 0.015)))
        if strong and cash >= strong_margin:
            leverage = strong_lev
            margin = min(strong_margin, cash / (1.0 + leverage * rate))
        else:
            leverage = 3 if atr_pct <= float(mcfg.get("standard_max_atr_pct", 0.03)) else 2
            leverage = min(leverage, 3)
            margin = min(standard_margin, cash / (1.0 + leverage * rate))
            if margin < min_margin:
                return None

        return {
            "margin_usd": round(margin, 2),
            "leverage": int(leverage),
            "quantity": round(margin * leverage / price, 6),
        }

    def calculate_liquidation_price(self, entry_price: float, leverage: int, direction: str) -> float:
        """Isolated-margin liquidation estimate (90% of margin consumed)."""
        lev = max(1, int(leverage or 1))
        if str(direction).upper() == "SHORT":
            return entry_price * (1 + (1.0 / lev) * 0.90)
        return entry_price * (1 - (1.0 / lev) * 0.90)

    def execute_futures_open(self, symbol: str, price: float, quantity: float,
                             direction: str, leverage: int, margin_usd: float,
                             notify: bool = True, strategy_id: int = 1,
                             strategy_name: str = None,
                             stop_loss: float = None,
                             take_profit: float = None) -> Optional[Trade]:
        """Open an isolated USDⓈ-M futures position, locking `margin_usd`."""
        market = "FUTURES"
        direction = str(direction).upper()
        if direction not in ("LONG", "SHORT"):
            return None
        if self.has_position(market, symbol):
            return None
        if self.strategy_capacity(strategy_id, market) <= 0:
            logger.warning(f"Cannot open FUTURES {symbol}: strategy slot limit reached")
            return None
        dup = self.symbol_open_elsewhere(symbol, market, direction)
        if dup:
            logger.warning(
                f"Cannot open FUTURES {direction} {symbol}: already open in "
                f"{dup[0]} as {dup[2]} ({dup[1]}); same-direction duplicate blocked")
            return None
        if len(self.get_open_positions(market)) >= self.market_max_positions(market):
            return None
        margin_usd = float(margin_usd)
        open_fee = self.calculate_commission(market, price * quantity)
        if margin_usd <= 0 or (margin_usd + open_fee) > self.get_balance(market):
            return None

        liq = self.calculate_liquidation_price(price, leverage, direction)
        strategy_name = strategy_name or self.strategy_label(strategy_id)
        # Only the isolated margin (plus the opening fee) leaves free cash.
        self.balances[market]['current_balance'] -= (margin_usd + open_fee)
        self._save_balance(market)

        trade = Trade(
            id=None,
            timestamp=datetime.now(self.timezone).isoformat(),
            market=market,
            symbol=symbol,
            side='BUY',
            quantity=quantity,
            price=price,
            commission=open_fee,
            net_amount=-(margin_usd + open_fee),
            balance_after=self.balances[market]['current_balance'],
            pnl=0.0,
            pnl_pct=0.0,
            direction=direction,
            leverage=int(leverage),
            margin_usd=margin_usd,
            liquidation_price=liq,
            strategy_id=int(strategy_id or 1),
            strategy_name=strategy_name,
        )
        trade.id = self._save_trade(trade)
        self._save_position(
            market, symbol, quantity, price,
            highest_price=price, side=direction, leverage=int(leverage),
            margin_usd=margin_usd, liquidation_price=liq,
            stop_loss=stop_loss, take_profit=take_profit,
            strategy_id=strategy_id, strategy_name=strategy_name,
        )
        if notify:
            self._send_telegram_notification(trade, pnl=0)
        logger.info(
            f"FUTURES {direction} opened: {symbol} x{quantity} @ {price} "
            f"margin={margin_usd:.2f} lev={leverage}x liq={liq:.8g}"
        )
        return trade

    def execute_sell(self, market: str, symbol: str, price: float, quantity: float = None,
                     exit_reason: str = "", notify: bool = True) -> Optional[Trade]:
        """Execute a sell order (closes position).

        ``notify=False`` suppresses PortfolioManager's generic Telegram message
        so the caller can send its own single, richer notification.
        """
        position = self.get_position(market, symbol)
        if not position:
            logger.warning(f"No position to sell for {symbol}")
            return None

        # Determine quantity to sell
        if quantity is None or quantity >= position.quantity:
            quantity = position.quantity
            close_full = True
        else:
            close_full = False

        entry_price = position.entry_price
        is_futures = market.upper() == "FUTURES"
        direction = (position.side or "LONG").upper() if is_futures else "LONG"
        leverage = int(position.leverage or 1) if is_futures else 1
        liquidation_price = float(position.liquidation_price or 0.0) if is_futures else 0.0
        margin_usd = float(position.margin_usd or 0.0) if is_futures else 0.0

        proceeds = price * quantity
        commission = self.calculate_commission(market, proceeds)

        if is_futures:
            # Linear USDT-M: return the margin plus/minus the directional PnL.
            gross = ((price - entry_price) if direction == "LONG"
                     else (entry_price - price)) * quantity
            ratio = (quantity / position.quantity) if position.quantity else 1.0
            returned_margin = margin_usd * ratio
            net_amount = returned_margin + gross - commission
            pnl = gross
            pnl_pct = (gross / returned_margin * 100) if returned_margin > 0 else 0.0
        else:
            net_amount = proceeds - commission
            pnl = (price - entry_price) * quantity
            pnl_pct = ((price - entry_price) / entry_price) * 100

        # Update balance
        self.balances[market]['current_balance'] += net_amount
        self._save_balance(market)

        # Record trade
        trade = Trade(
            id=None,
            timestamp=datetime.now(self.timezone).isoformat(),
            market=market,
            symbol=symbol,
            side='SELL',
            quantity=quantity,
            price=price,
            commission=commission,
            net_amount=net_amount,
            balance_after=self.balances[market]['current_balance'],
            pnl=pnl,
            pnl_pct=pnl_pct,
            exit_reason=exit_reason,
            direction=direction,
            leverage=leverage,
            margin_usd=margin_usd * (quantity / position.quantity if position.quantity else 1.0),
            liquidation_price=liquidation_price,
            strategy_id=int(getattr(position, "strategy_id", 1) or 1),
            strategy_name=getattr(position, "strategy_name", None) or "SALMA-TRF-1H",
        )

        trade_id = self._save_trade(trade)
        trade.id = trade_id

        # Update or remove position
        if close_full:
            self._remove_position(market, symbol)
        else:
            self._update_position_quantity(market, symbol, position.quantity - quantity)

        # Send Telegram notification (caller may own the message)
        if notify:
            self._send_telegram_notification(trade, pnl)

        logger.info(f"SELL executed: {symbol} x{quantity} @ {price} (PnL: {pnl:.2f}, {pnl_pct:.2f}%)")
        return trade

    def _save_trade(self, trade: Trade) -> int:
        """Save trade to database."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO trades (timestamp, market, symbol, side, quantity, price,
                                  commission, net_amount, balance_after, pnl, pnl_pct,
                                  exit_reason, fee, direction, leverage, margin_usd,
                                  liquidation_price, strategy_id, strategy_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (trade.timestamp, trade.market, trade.symbol, trade.side,
                  trade.quantity, trade.price, trade.commission, trade.net_amount,
                  trade.balance_after, trade.pnl, trade.pnl_pct, trade.exit_reason,
                  trade.commission, trade.direction, trade.leverage, trade.margin_usd,
                  trade.liquidation_price, int(trade.strategy_id or 1),
                  trade.strategy_name or "SALMA-TRF-1H"))
            conn.commit()
            return cursor.lastrowid

    def _save_position(self, market: str, symbol: str, quantity: float, entry_price: float,
                       stop_loss: float = None, take_profit: float = None, highest_price: float = 0.0,
                       side: str = "LONG", leverage: int = 1, margin_usd: float = 0.0,
                       liquidation_price: float = 0.0, strategy_id: int = 1,
                       strategy_name: str = None):
        """Save position to database."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT OR REPLACE INTO positions
                    (market, symbol, quantity, entry_price, entry_time, stop_loss, take_profit,
                     highest_price, side, leverage, margin_usd, liquidation_price,
                     strategy_id, strategy_name, strategy_alerted)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ''', (market, symbol, quantity, entry_price,
                  datetime.now(self.timezone).isoformat(), stop_loss, take_profit,
                  highest_price, side, int(leverage), margin_usd, liquidation_price,
                  int(strategy_id or 1), strategy_name or self.strategy_label(strategy_id)))
            conn.commit()

    def _update_position_quantity(self, market: str, symbol: str, new_quantity: float):
        """Update position quantity."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE positions SET quantity = ? WHERE market = ? AND symbol = ?
            ''', (new_quantity, market, symbol))
            conn.commit()

    def update_position_highest_price(self, market: str, symbol: str, highest_price: float):
        """Persist the highest price seen (for trailing/breakeven tracking)."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE positions SET highest_price = ? WHERE market = ? AND symbol = ?
            ''', (highest_price, market, symbol))
            conn.commit()

    def update_position_breakeven(self, market: str, symbol: str, locked: int, stop_price: float):
        """Persist the breakeven lock flag and the effective stop price."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE positions SET breakeven_locked = ?, stop_loss = ? WHERE market = ? AND symbol = ?
            ''', (int(locked), stop_price, market, symbol))
            conn.commit()

    def update_position_tp_switch(self, market: str, symbol: str, enabled: int, target_usd: float):
        """Persist the manual 'Kâr Yakala' switch state for a position."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE positions SET tp_switch_enabled = ?, tp_target_usd = ?
                WHERE market = ? AND symbol = ?
            ''', (int(enabled), float(target_usd), market, symbol))
            conn.commit()

    def update_position_alerted(self, market: str, symbol: str, alerted: int = 1):
        """Remember that a strategy signal alert (e.g. daily Salma red) was sent."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE positions SET strategy_alerted = ? WHERE market = ? AND symbol = ?",
                (int(alerted), market, symbol))
            conn.commit()

    def _remove_position(self, market: str, symbol: str):
        """Remove position from database."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM positions WHERE market = ? AND symbol = ?', (market, symbol))
            conn.commit()

    def get_position(self, market: str, symbol: str) -> Optional[Position]:
        """Get current position for a symbol."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT quantity, entry_price, entry_time, stop_loss, take_profit, highest_price,
                       breakeven_locked, tp_switch_enabled, tp_target_usd,
                       side, leverage, margin_usd, liquidation_price,
                       strategy_id, strategy_name, strategy_alerted
                FROM positions WHERE market = ? AND symbol = ?
            ''', (market, symbol))
            row = cursor.fetchone()

            if row:
                (quantity, entry_price, entry_time, stop_loss, take_profit, highest_price,
                 breakeven_locked, tp_switch_enabled, tp_target_usd,
                 side, leverage, margin_usd, liquidation_price,
                 strategy_id, strategy_name, strategy_alerted) = row
                return Position(
                    market=market,
                    symbol=symbol,
                    quantity=quantity,
                    entry_price=entry_price,
                    current_price=entry_price,  # Will be updated externally
                    unrealized_pnl=0,
                    unrealized_pnl_pct=0,
                    highest_price=highest_price or 0.0,
                    stop_loss=stop_loss or 0.0,
                    take_profit=take_profit or 0.0,
                    breakeven_locked=int(breakeven_locked or 0),
                    tp_switch_enabled=int(tp_switch_enabled or 0),
                    tp_target_usd=float(tp_target_usd if tp_target_usd is not None else 2.0),
                    side=(side or "LONG"),
                    leverage=int(leverage or 1),
                    margin_usd=float(margin_usd or 0.0),
                    liquidation_price=float(liquidation_price or 0.0),
                    strategy_id=int(strategy_id or 1),
                    strategy_name=(strategy_name or "SALMA-TRF-1H"),
                    strategy_alerted=int(strategy_alerted or 0),
                )
        return None

    def has_position(self, market: str, symbol: str) -> bool:
        """Check if position exists."""
        return self.get_position(market, symbol) is not None

    def get_open_positions(self, market: str) -> List[Position]:
        """Get all open positions for a market."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT symbol, quantity, entry_price, entry_time, stop_loss, take_profit, highest_price,
                       breakeven_locked, tp_switch_enabled, tp_target_usd,
                       side, leverage, margin_usd, liquidation_price,
                       strategy_id, strategy_name, strategy_alerted
                FROM positions WHERE market = ?
            ''', (market,))
            rows = cursor.fetchall()

            positions = []
            for row in rows:
                (symbol, quantity, entry_price, entry_time, stop_loss, take_profit, highest_price,
                 breakeven_locked, tp_switch_enabled, tp_target_usd,
                 side, leverage, margin_usd, liquidation_price,
                 strategy_id, strategy_name, strategy_alerted) = row
                positions.append(Position(
                    market=market,
                    symbol=symbol,
                    quantity=quantity,
                    entry_price=entry_price,
                    current_price=entry_price,
                    unrealized_pnl=0,
                    unrealized_pnl_pct=0,
                    highest_price=highest_price or 0.0,
                    stop_loss=stop_loss or 0.0,
                    take_profit=take_profit or 0.0,
                    breakeven_locked=int(breakeven_locked or 0),
                    tp_switch_enabled=int(tp_switch_enabled or 0),
                    tp_target_usd=float(tp_target_usd if tp_target_usd is not None else 2.0),
                    side=(side or "LONG"),
                    leverage=int(leverage or 1),
                    margin_usd=float(margin_usd or 0.0),
                    liquidation_price=float(liquidation_price or 0.0),
                    strategy_id=int(strategy_id or 1),
                    strategy_name=(strategy_name or "SALMA-TRF-1H"),
                    strategy_alerted=int(strategy_alerted or 0),
                ))
            return positions

    def update_position_prices(self, market: str, prices: Dict[str, float]):
        """Update current prices for positions and calculate unrealized PnL."""
        positions = self.get_open_positions(market)
        for pos in positions:
            if pos.symbol in prices:
                pos.current_price = prices[pos.symbol]
                pos.unrealized_pnl = (pos.current_price - pos.entry_price) * pos.quantity
                pos.unrealized_pnl_pct = ((pos.current_price - pos.entry_price) / pos.entry_price) * 100

    def get_trade_history(self, market: str = None, limit: int = 100) -> List[Trade]:
        """Get trade history."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            if market:
                cursor.execute('''
                    SELECT id, timestamp, market, symbol, side, quantity, price,
                           commission, net_amount, balance_after, pnl, pnl_pct
                    FROM trades WHERE market = ? ORDER BY timestamp DESC LIMIT ?
                ''', (market, limit))
            else:
                cursor.execute('''
                    SELECT id, timestamp, market, symbol, side, quantity, price,
                           commission, net_amount, balance_after, pnl, pnl_pct
                    FROM trades ORDER BY timestamp DESC LIMIT ?
                ''', (limit,))

            rows = cursor.fetchall()
            trades = []
            for row in rows:
                trades.append(Trade(*row))
            return trades

    def get_portfolio_summary(self) -> Dict:
        """Get complete portfolio summary."""
        summary = {}
        total_initial = 0
        total_current = 0

        for market in self.balances:
            bal = self.balances[market]
            positions = self.get_open_positions(market)

            position_value = sum(p.quantity * p.current_price for p in positions)
            unrealized_pnl = sum(p.unrealized_pnl for p in positions)

            total_initial += bal['initial_balance']
            total_current += bal['current_balance'] + position_value

            summary[market] = {
                'currency': bal['currency'],
                'initial_balance': bal['initial_balance'],
                'cash_balance': bal['current_balance'],
                'position_value': position_value,
                'total_value': bal['current_balance'] + position_value,
                'unrealized_pnl': unrealized_pnl,
                'total_pnl': (bal['current_balance'] + position_value) - bal['initial_balance'],
                'total_pnl_pct': ((bal['current_balance'] + position_value) - bal['initial_balance']) / bal['initial_balance'] * 100,
                'open_positions': len(positions)
            }

        summary['TOTAL'] = {
            'initial_balance': total_initial,
            'current_value': total_current,
            'total_pnl': total_current - total_initial,
            'total_pnl_pct': (total_current - total_initial) / total_initial * 100 if total_initial > 0 else 0
        }

        return summary

    def _send_telegram_notification(self, trade: Trade, pnl: float = 0):
        """Send trade notification to Telegram."""
        if not self.telegram_token or not self.telegram_chat_id:
            return

        if not self.telegram_config.get('enabled', True):
            return

        try:
            bal = self.balances[trade.market]
            currency = bal['currency']

            if trade.side == 'BUY':
                emoji = "🟢"
                action = "ALIM"
                pnl_text = ""
            else:
                emoji = "🔴" if pnl < 0 else "🟢"
                action = "SATIM"
                pnl_text = f"\n💰 <b>Net Kâr/Zarar:</b> {pnl:+.2f} {currency} ({trade.pnl_pct:+.2f}%)"

            message = f"""🏷️ <b>{trade.strategy_name or 'SALMA-TRF-1H'}</b>
{emoji} <b>{action} İşlemi</b>

📊 <b>Sembol:</b> {trade.symbol}
📈 <b>Yön:</b> {trade.side}
📦 <b>Miktar:</b> {trade.quantity:.6f}
💵 <b>Fiyat:</b> {fmt_price(trade.price)} {currency}
💸 <b>Komisyon:</b> {trade.commission:.2f} {currency}
{pnl_text}
💼 <b>Güncel Bakiye:</b> {trade.balance_after:.2f} {currency}
🕐 <b>Zaman:</b> {trade.timestamp[:19]}"""

            url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
            payload = {
                'chat_id': self.telegram_chat_id,
                'text': message,
                'parse_mode': 'HTML'
            }

            response = requests.post(url, json=payload, timeout=10)
            if response.status_code == 200:
                logger.info(f"Telegram notification sent for {trade.symbol} {trade.side}")
            else:
                logger.warning(f"Telegram notification failed: {response.text}")

        except Exception as e:
            logger.error(f"Error sending Telegram notification: {e}")

    def send_summary_message(self):
        """Send portfolio summary to Telegram."""
        if not self.telegram_token or not self.telegram_chat_id:
            return

        try:
            summary = self.get_portfolio_summary()

            message = "📊 <b>Portföy Özeti</b>\n\n"

            for market, data in summary.items():
                if market == 'TOTAL':
                    continue
                pnl_emoji = "🟢" if data['total_pnl'] >= 0 else "🔴"
                message += f"{pnl_emoji} <b>{market} ({data['currency']})</b>\n"
                message += f"  Başlangıç: {data['initial_balance']:,.2f}\n"
                message += f"  Nakit: {data['cash_balance']:,.2f}\n"
                message += f"  Pozisyon: {data['position_value']:,.2f}\n"
                message += f"  Toplam: {data['total_value']:,.2f}\n"
                message += f"  K/Z: {data['total_pnl']:+,.2f} ({data['total_pnl_pct']:+.2f}%)\n"
                message += f"  Açık Poz: {data['open_positions']}\n\n"

            total = summary['TOTAL']
            total_emoji = "🟢" if total['total_pnl'] >= 0 else "🔴"
            message += f"{total_emoji} <b>GENEL TOPLAM</b>\n"
            message += f"  Başlangıç: {total['initial_balance']:,.2f}\n"
            message += f"  Değer: {total['current_value']:,.2f}\n"
            message += f"  K/Z: {total['total_pnl']:+,.2f} ({total['total_pnl_pct']:+.2f}%)"

            url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
            payload = {
                'chat_id': self.telegram_chat_id,
                'text': message,
                'parse_mode': 'HTML'
            }

            requests.post(url, json=payload, timeout=10)
            logger.info("Portfolio summary sent to Telegram")

        except Exception as e:
            logger.error(f"Error sending summary: {e}")


if __name__ == "__main__":
    # Test portfolio manager
    import json

    with open('config.json', 'r') as f:
        config = json.load(f)

    portfolio = PortfolioManager(config)

    print("Portfolio Summary:")
    summary = portfolio.get_portfolio_summary()
    print(json.dumps(summary, indent=2, default=str))

    # Test buy
    print("\nTesting BUY...")
    trade = portfolio.execute_buy('BIST', 'THYAO.IS', 100.0, 100)
    if trade:
        print(f"Trade: {trade}")

    print("\nPortfolio after buy:")
    print(json.dumps(portfolio.get_portfolio_summary(), indent=2, default=str))

    # Test sell
    print("\nTesting SELL...")
    trade = portfolio.execute_sell('BIST', 'THYAO.IS', 105.0)
    if trade:
        print(f"Trade: {trade}")

    print("\nPortfolio after sell:")
    print(json.dumps(portfolio.get_portfolio_summary(), indent=2, default=str))