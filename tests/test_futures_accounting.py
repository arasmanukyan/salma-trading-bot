"""Futures accounting regression tests (margin-only cash movements).

Run with:  python -m unittest tests.test_futures_accounting -v
"""

import os
import shutil
import tempfile
import unittest

from portfolio import PortfolioManager


def _config(db_path):
    return {
        "general": {"timezone": "Europe/Istanbul"},
        "database": {"path": db_path},
        "telegram": {"enabled": False},
        "markets": {
            "BIST": {"currency": "TRY", "initial_balance": 100000.0,
                     "commission_rate": 0.002, "min_commission": 0.0,
                     "max_positions": 3},
            "CRYPTO": {"currency": "USDT", "initial_balance": 1500.0,
                       "commission_rate": 0.001, "min_commission": 0.0,
                       "max_positions": 4, "fixed_position_usd": 375.0},
            "FUTURES": {"currency": "USDT", "initial_balance": 500.0,
                        "commission_rate": 0.0004, "min_commission": 0.0,
                        "max_positions": 2},
        },
        "strategy": {"position_sizing": {"FUTURES": {"max_positions": 2}}},
    }


class FuturesAccountingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "test.db")
        self.pm = PortfolioManager(_config(self.db))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_open_deducts_only_margin_and_fee(self):
        qty = 250.0 * 3 / 100.0  # 250$ margin at 3x, price 100
        self.pm.execute_futures_open("BTC/USDT", 100.0, qty, "LONG", 3, 250.0)
        # 500 - 250 margin - 0.30 opening fee
        self.assertAlmostEqual(self.pm.get_balance("FUTURES"), 249.70, places=6)

    def test_close_returns_margin_plus_realized_pnl(self):
        qty = 250.0 * 3 / 100.0  # notional 750
        self.pm.execute_futures_open("BTC/USDT", 100.0, qty, "LONG", 3, 250.0)
        trade = self.pm.execute_sell("FUTURES", "BTC/USDT", 101.2,
                                     exit_reason="TAKE_PROFIT")
        # +1.2% * 750 = +9.00 gross, fees paid both sides -> ~508.40
        self.assertAlmostEqual(trade.pnl, 9.00, places=6)
        self.assertAlmostEqual(trade.pnl_pct, 3.60, places=6)
        self.assertAlmostEqual(self.pm.get_balance("FUTURES"), 508.40, places=6)

    def test_balance_rebuild_from_ledger(self):
        qty = 250.0 * 3 / 100.0
        self.pm.execute_futures_open("BTC/USDT", 100.0, qty, "LONG", 3, 250.0)
        self.pm.execute_sell("FUTURES", "BTC/USDT", 101.2, exit_reason="TAKE_PROFIT")
        self.pm.balances["FUTURES"]["current_balance"] = 2500.0  # simulated drift
        self.pm.recompute_balances_from_trades()
        self.assertAlmostEqual(self.pm.get_balance("FUTURES"), 508.40, places=6)


if __name__ == "__main__":
    unittest.main()
