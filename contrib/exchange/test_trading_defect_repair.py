"""Regression tests for the Phase 5 audit defects A1 and B1.

A1: a taker limit buy filled below its limit price stranded the
price-improvement surplus in ``locked`` forever.
B1: a partially filled market order double-released already-spent locked
funds (negative locked balance) and market remainders persisted as
unmatchable open orders.

All tests run against isolated databases under
``/tmp/opencode/phase5_repair_testdbs/``.  No real node, wallet, chain
data, or production database is touched.
"""

from __future__ import annotations

import os
import sys
import unittest
from decimal import Decimal

REPO_ROOT = "/data/data/com.termux/files/home/Bound"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CONTRIB_EXCHANGE = os.path.join(REPO_ROOT, "contrib", "exchange")
if CONTRIB_EXCHANGE not in sys.path:
    sys.path.insert(0, CONTRIB_EXCHANGE)

from adapters.trading_engine import TradingEngine  # noqa: E402
from exchange_db import ExchangeDB  # noqa: E402

DB_ROOT = "/tmp/opencode/phase5_repair_testdbs"


def make_isolated_db(test_name):
    os.makedirs(DB_ROOT, exist_ok=True)
    path = os.path.join(DB_ROOT, test_name + ".db")
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            os.remove(p)
    db = ExchangeDB(path)
    db.initialize()
    db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
    db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
    engine = TradingEngine(db, auto_seed_pairs=True)
    return db, engine, path


class RepairTestBase(unittest.TestCase):
    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.seller2 = self.db.upsert_user("seller2@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )
        for s in (self.seller, self.seller2):
            self.db.update_balance(
                s["id"], self.bound["id"],
                available=Decimal("1000"), locked=Decimal("0"),
            )
        self.engine.seed_default_pairs()

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def assert_invariants(self):
        """Balance shape, per-group ledger balance, ledger==balances totals."""
        for user_id in (self.buyer["id"], self.seller["id"], self.seller2["id"]):
            for asset_id in (self.bound["id"], self.btc["id"]):
                bal = self.db.get_balance(user_id, asset_id)
                self.assertEqual(bal["available"] + bal["locked"], bal["total"])
                self.assertGreaterEqual(bal["available"], Decimal("0"))
                self.assertGreaterEqual(bal["locked"], Decimal("0"))
                self.assertGreaterEqual(bal["total"], Decimal("0"))
        groups = {}
        for e in self.db.list_ledger():
            key = (e["tx_type"], e["tx_id"])
            groups[key] = groups.get(key, Decimal("0")) + e["amount"]
        for key, total in groups.items():
            self.assertEqual(total, Decimal("0"), "unbalanced %s" % (key,))
        for asset_id in (self.bound["id"], self.btc["id"]):
            ledger_sum = sum(
                (e["amount"] for e in self.db.list_ledger()
                 if str(e["asset_id"]) == str(asset_id)
                 and e["user_id"] is not None),
                Decimal("0"),
            )
            balance_sum = sum(
                (Decimal(str(r[0])) for r in self.db.conn.execute(
                    "SELECT total FROM balances WHERE asset_id=?", (asset_id,)
                )),
                Decimal("0"),
            )
            self.assertEqual(ledger_sum, balance_sum)


class PriceImprovementTests(RepairTestBase):
    """A1: taker limit buy filled below its limit price."""

    def test_full_fill_limit_buy_price_improvement_releases_surplus(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        # Locks 50 * 0.002 = 0.1 BTC; executes at 0.001 spending 0.05.
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.002"), quantity=Decimal("50"),
        )
        self.assertEqual(result["status"], "filled")
        self.assertEqual(result["taker_remaining"], "0")
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["price"], "0.001")
        self.assertEqual(result["trades"][0]["quantity"], "50")
        self.assertEqual(result["trades"][0]["fee"], "0.0001")
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("9.95"))
        self.assertEqual(bal["available"], Decimal("9.95"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_balance(self.buyer["id"], self.bound["id"])["total"],
            Decimal("50"),
        )
        self.assertEqual(
            self.db.get_balance(self.seller["id"], self.btc["id"])["available"],
            Decimal("0.0499"),
        )
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["bids"], [])
        self.assertEqual(book["asks"], [])
        self.assert_invariants()

    def test_partial_fill_limit_buy_price_improvement_keeps_exact_reservation(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        # Locks 100 * 0.002 = 0.2 BTC; spent 0.03, surplus 0.03 released,
        # reservation for the 70 remainder is exactly 70 * 0.002 = 0.14.
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.002"), quantity=Decimal("100"),
        )
        self.assertEqual(result["status"], "open")
        self.assertEqual(result["taker_status"], "open")
        self.assertEqual(result["taker_filled"], "30")
        self.assertEqual(result["taker_remaining"], "70")
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("9.97"))
        self.assertEqual(bal["available"], Decimal("9.83"))
        self.assertEqual(bal["locked"], Decimal("0.14"))
        self.assertEqual(
            self.db.get_balance(self.buyer["id"], self.bound["id"])["total"],
            Decimal("30"),
        )
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(len(book["bids"]), 1)
        self.assertEqual(book["bids"][0]["price"], "0.002")
        self.assertEqual(book["bids"][0]["total_quantity"], "70")
        self.assert_invariants()

    def test_partial_fill_then_cancel_releases_all_reservation(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.002"), quantity=Decimal("100"),
        )
        self.engine.cancel_order(result["order_id"], self.buyer["id"])
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("9.97"))
        self.assertEqual(bal["available"], Decimal("9.97"))
        self.assertEqual(bal["locked"], Decimal("0"))
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["bids"], [])
        self.assertEqual(book["asks"], [])
        self.assert_invariants()

    def test_multiple_fills_different_prices_release_per_fill_surplus(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.0015"), quantity=Decimal("10"),
        )
        self.engine.place_order(
            self.seller2["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"),
        )
        # Locks 30 * 0.002 = 0.06.  Fills: 10 @ 0.001 (surplus 0.01),
        # 10 @ 0.0015 (surplus 0.005); remainder 10 keeps 0.02 reserved.
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.002"), quantity=Decimal("30"),
        )
        self.assertEqual(len(result["trades"]), 2)
        self.assertEqual(result["trades"][0]["price"], "0.001")
        self.assertEqual(result["trades"][0]["quantity"], "10")
        self.assertEqual(result["trades"][0]["fee"], "0.00002")
        self.assertEqual(result["trades"][0]["seller_id"], self.seller2["id"])
        self.assertEqual(result["trades"][1]["price"], "0.0015")
        self.assertEqual(result["trades"][1]["quantity"], "10")
        self.assertEqual(result["trades"][1]["fee"], "0.00003")
        self.assertEqual(result["trades"][1]["seller_id"], self.seller["id"])
        self.assertEqual(result["taker_remaining"], "10")
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("9.975"))
        self.assertEqual(bal["available"], Decimal("9.955"))
        self.assertEqual(bal["locked"], Decimal("0.02"))
        self.assertEqual(
            self.db.get_balance(self.buyer["id"], self.bound["id"])["total"],
            Decimal("20"),
        )
        self.assertEqual(
            self.db.get_balance(self.seller2["id"], self.btc["id"])["available"],
            Decimal("0.00998"),
        )
        self.assertEqual(
            self.db.get_balance(self.seller["id"], self.btc["id"])["available"],
            Decimal("0.01497"),
        )
        self.assert_invariants()
        # Cancellation then releases exactly the remaining reservation.
        self.engine.cancel_order(result["order_id"], self.buyer["id"])
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["available"], Decimal("9.975"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assert_invariants()


class MarketOrderTests(RepairTestBase):
    """B1: partial market fills and market remainder rejection."""

    def test_partial_market_buy_rejects_remainder(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "market",
            quantity=Decimal("100"),
        )
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["quantity"], "30")
        self.assertEqual(result["trades"][0]["price"], "0.001")
        self.assertEqual(result["trades"][0]["fee"], "0.00006")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["taker_status"], "cancelled")
        self.assertEqual(result["taker_filled"], "30")
        self.assertEqual(result["taker_remaining"], "70")
        self.assertEqual(result["remaining_quantity"], "70")
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("9.97"))
        self.assertEqual(bal["available"], Decimal("9.97"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_balance(self.buyer["id"], self.bound["id"])["total"],
            Decimal("30"),
        )
        self.assertEqual(
            self.db.get_balance(self.seller["id"], self.btc["id"])["available"],
            Decimal("0.02994"),
        )
        self.assertEqual(
            self.db.get_balance(self.seller["id"], self.bound["id"])["locked"],
            Decimal("0"),
        )
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["bids"], [])
        self.assertEqual(book["asks"], [])
        self.assertEqual(
            self.db.get_user_orders(self.buyer["id"], status="open"), []
        )
        self.assert_invariants()

    def test_partial_market_sell_rejects_remainder(self):
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        result = self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "market",
            quantity=Decimal("100"),
        )
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["quantity"], "30")
        self.assertEqual(result["trades"][0]["fee"], "0.00006")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["taker_status"], "cancelled")
        self.assertEqual(result["taker_remaining"], "70")
        bal = self.db.get_balance(self.seller["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("970"))
        self.assertEqual(bal["available"], Decimal("970"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_balance(self.seller["id"], self.btc["id"])["available"],
            Decimal("0.02994"),
        )
        self.assertEqual(
            self.db.get_balance(self.buyer["id"], self.bound["id"])["total"],
            Decimal("30"),
        )
        buyer_btc = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(buyer_btc["total"], Decimal("9.97"))
        self.assertEqual(buyer_btc["locked"], Decimal("0"))
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["bids"], [])
        self.assertEqual(book["asks"], [])
        self.assert_invariants()

    def test_fully_filled_market_buy(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "market",
            quantity=Decimal("50"),
        )
        self.assertEqual(result["status"], "filled")
        self.assertEqual(result["taker_status"], "filled")
        self.assertEqual(result["taker_remaining"], "0")
        self.assertEqual(len(result["trades"]), 1)
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("9.95"))
        self.assertEqual(bal["available"], Decimal("9.95"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_balance(self.seller["id"], self.btc["id"])["available"],
            Decimal("0.0499"),
        )
        self.assert_invariants()

    def test_fully_filled_market_sell(self):
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        result = self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "market",
            quantity=Decimal("50"),
        )
        self.assertEqual(result["status"], "filled")
        self.assertEqual(result["taker_remaining"], "0")
        self.assertEqual(len(result["trades"]), 1)
        bal = self.db.get_balance(self.seller["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("950"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_balance(self.seller["id"], self.btc["id"])["available"],
            Decimal("0.0499"),
        )
        self.assertEqual(
            self.db.get_balance(self.buyer["id"], self.bound["id"])["total"],
            Decimal("50"),
        )
        self.assert_invariants()

    def test_market_buy_no_book_rejected_no_funds_locked(self):
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "market",
            quantity=Decimal("100"),
        )
        self.assertEqual(result["trades"], [])
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["taker_remaining"], "100")
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("10"))
        self.assertEqual(bal["available"], Decimal("10"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_user_orders(self.buyer["id"], status="open"), []
        )
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["bids"], [])
        self.assertEqual(book["asks"], [])
        self.assert_invariants()

    def test_market_sell_no_book_rejected_no_funds_locked(self):
        result = self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "market",
            quantity=Decimal("100"),
        )
        self.assertEqual(result["trades"], [])
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["taker_remaining"], "100")
        bal = self.db.get_balance(self.seller["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("1000"))
        self.assertEqual(bal["available"], Decimal("1000"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_user_orders(self.seller["id"], status="open"), []
        )
        self.assert_invariants()

    def test_market_partial_liquidity_multiple_asks_remainder_rejected(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"),
        )
        self.engine.place_order(
            self.seller2["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.002"), quantity=Decimal("10"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "market",
            quantity=Decimal("100"),
        )
        self.assertEqual(len(result["trades"]), 2)
        self.assertEqual(result["trades"][0]["price"], "0.001")
        self.assertEqual(result["trades"][0]["fee"], "0.00002")
        self.assertEqual(result["trades"][1]["price"], "0.002")
        self.assertEqual(result["trades"][1]["fee"], "0.00004")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["taker_remaining"], "80")
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("9.97"))
        self.assertEqual(bal["available"], Decimal("9.97"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(
            self.db.get_balance(self.buyer["id"], self.bound["id"])["total"],
            Decimal("20"),
        )
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["bids"], [])
        self.assertEqual(book["asks"], [])
        self.assert_invariants()

    def test_market_buy_insufficient_quote_rolls_back(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("0.001"), locked=Decimal("0"),
        )
        ledger_before = len(self.db.list_ledger())
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.buyer["id"], "BOUND/BTC", "buy", "market",
                quantity=Decimal("100"),
            )
        bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("0.001"))
        self.assertEqual(bal["available"], Decimal("0.001"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(self.db.get_user_orders(self.buyer["id"]), [])
        self.assertEqual(self.engine.get_recent_trades("BOUND/BTC"), [])
        self.assertEqual(len(self.db.list_ledger()), ledger_before)
        seller_bal = self.db.get_balance(self.seller["id"], self.bound["id"])
        self.assertEqual(seller_bal["locked"], Decimal("30"))
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["asks"][0]["total_quantity"], "30")
        self.assert_invariants()

    def test_market_sell_insufficient_base_rolls_back(self):
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        self.db.update_balance(
            self.seller["id"], self.bound["id"],
            available=Decimal("5"), locked=Decimal("0"),
        )
        ledger_before = len(self.db.list_ledger())
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.seller["id"], "BOUND/BTC", "sell", "market",
                quantity=Decimal("100"),
            )
        bal = self.db.get_balance(self.seller["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("5"))
        self.assertEqual(bal["available"], Decimal("5"))
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assertEqual(self.db.get_user_orders(self.seller["id"]), [])
        self.assertEqual(self.engine.get_recent_trades("BOUND/BTC"), [])
        self.assertEqual(len(self.db.list_ledger()), ledger_before)
        buyer_bal = self.db.get_balance(self.buyer["id"], self.btc["id"])
        self.assertEqual(buyer_bal["locked"], Decimal("0.03"))
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["bids"][0]["total_quantity"], "30")
        self.assert_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=2)
