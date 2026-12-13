"""Phase 5 trading engine tests.

All tests run against an isolated ``exchange_db.py`` database under
``/tmp/opencode/phase5_testdbs/``.  No real node, wallet, or blockchain data
is touched, and nothing is ever broadcast.
"""

from __future__ import annotations

import os
import sys
import threading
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


DB_ROOT = "/tmp/opencode/phase5_testdbs"


def make_isolated_db(test_name):
    os.makedirs(DB_ROOT, exist_ok=True)
    path = os.path.join(DB_ROOT, test_name + ".db")
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            os.remove(p)
    db = ExchangeDB(path)
    db.initialize()
    # Seed the three assets used by default trading pairs.
    db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
    db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
    db.upsert_asset("ETH", "Ethereum", "ethereum", decimals=18)
    engine = TradingEngine(db, auto_seed_pairs=True)
    return db, engine, path


class TradingPairTests(unittest.TestCase):
    """Phase 5: trading pair configuration (BOUND/BTC, BOUND/ETH, BTC/ETH)."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("alice@test.com", "hash", "trader")
        self.engine.seed_default_pairs()

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_default_pairs_seeded(self):
        pairs = self.engine.get_trading_pairs()
        pair_symbols = {p["asset_pair"] for p in pairs}
        self.assertIn("BOUND/BTC", pair_symbols)
        self.assertIn("BOUND/ETH", pair_symbols)
        self.assertIn("BTC/ETH", pair_symbols)

    def test_pair_configuration(self):
        pair = self.engine.get_trading_pair("BOUND/BTC")
        self.assertIsNotNone(pair)
        self.assertEqual(pair["base_symbol"], "BOUND")
        self.assertEqual(pair["quote_symbol"], "BTC")
        self.assertEqual(pair["status"], "active")
        self.assertEqual(pair["fee_rate"], Decimal("0.002"))
        self.assertEqual(pair["min_order_size"], Decimal("0.00000001"))

    def test_unknown_pair_rejected(self):
        self.assertIsNone(self.engine.get_trading_pair("XXX/YYY"))

    def test_upsert_and_update_pair(self):
        # Create assets first
        self.db.upsert_asset("XYZ", "X Coin", "test", decimals=8)
        self.db.upsert_asset("ABC", "A Coin", "test", decimals=8)
        pair = self.engine.upsert_trading_pair(
            base_symbol="XYZ", quote_symbol="ABC",
            status="active", fee_tier="vip",
            fee_rate=Decimal("0.001"),
            min_order_size=Decimal("0.01"),
        )
        self.assertEqual(pair["asset_pair"], "XYZ/ABC")
        self.assertEqual(pair["fee_rate"], Decimal("0.001"))
        self.assertEqual(pair["min_order_size"], Decimal("0.01"))

    def test_disabled_pair_rejected(self):
        # Disable BOUND/BTC
        self.db.conn.execute(
            'UPDATE "trading_pairs" SET status=\'disabled\' WHERE asset_pair=?',
            ("BOUND/BTC",),
        )
        self.db.conn.commit()
        pair = self.engine.get_trading_pair("BOUND/BTC")
        self.assertEqual(pair["status"], "disabled")
        # Placing an order on a disabled pair should fail.
        # First fund the user.
        self.db.update_balance(
            self.user["id"],
            self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)["id"],
            available=Decimal("100"),
        )
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.user["id"], "BOUND/BTC", "buy", "limit",
                price=Decimal("1"), quantity=Decimal("1"),
            )


class OrderPlacementTests(unittest.TestCase):
    """Phase 5: buy and sell order placement."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("bob@test.com", "hash", "trader")
        # Fund user with BOUND and BTC
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.user["id"], self.bound["id"],
            available=Decimal("1000"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.user["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )
        self.engine.seed_default_pairs()

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_place_limit_buy_order(self):
        result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        self.assertEqual(result["side"], "buy")
        self.assertEqual(result["order_type"], "limit")
        self.assertEqual(result["status"], "open")
        self.assertEqual(result["quantity"], "100.00000000")
        # Locked funds: 100 * 0.001 = 0.1 BTC
        bal = self.db.get_balance(self.user["id"], self.btc["id"])
        self.assertEqual(bal["locked"], Decimal("0.1"))
        self.assertEqual(bal["available"], Decimal("9.9"))

    def test_place_limit_sell_order(self):
        result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.002"), quantity=Decimal("500"),
        )
        self.assertEqual(result["side"], "sell")
        self.assertEqual(result["status"], "open")
        # Locked funds: 500 BOUND
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("500"))

    def test_place_market_buy_order_no_book(self):
        # No sell orders on the book, market buy should not match anything
        # but should still create the order (filled=0, remaining=full)
        result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "buy", "market",
            quantity=Decimal("100"),
        )
        self.assertEqual(result["order_type"], "market")
        self.assertEqual(len(result["trades"]), 0)

    def test_invalid_quantity_rejected(self):
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.user["id"], "BOUND/BTC", "buy", "limit",
                price=Decimal("0.001"), quantity=Decimal("0"),
            )
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.user["id"], "BOUND/BTC", "buy", "limit",
                price=Decimal("0.001"), quantity=Decimal("-1"),
            )

    def test_below_min_order_size_rejected(self):
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.user["id"], "BOUND/BTC", "buy", "limit",
                price=Decimal("0.001"), quantity=Decimal("0.000000001"),
            )


class PriceTimePriorityTests(unittest.TestCase):
    """Phase 5: price-time priority matching."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller1 = self.db.upsert_user("seller1@test.com", "hash", "trader")
        self.seller2 = self.db.upsert_user("seller2@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        # Fund sellers with BOUND
        for u in (self.seller1, self.seller2):
            self.db.update_balance(
                u["id"], self.bound["id"],
                available=Decimal("1000"), locked=Decimal("0"),
            )
        # Fund buyer with BTC
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_best_price_first(self):
        # Seller1 asks 0.002 BTC, Seller2 asks 0.001 BTC (better)
        self.engine.place_order(
            self.seller1["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.002"), quantity=Decimal("100"),
        )
        self.engine.place_order(
            self.seller2["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        # Buyer buys 50 BOUND at market -> should match seller2 at 0.001
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "market",
            quantity=Decimal("50"),
        )
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["price"], "0.001")
        self.assertEqual(result["trades"][0]["quantity"], "50")
        # Seller1's order at 0.002 should still be on the book (higher price)
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(len(book["asks"]), 2)
        self.assertEqual(book["asks"][0]["price"], "0.001")  # best ask first

    def test_time_priority_same_price(self):
        # Two sellers at the same price; first one should match first
        self.engine.place_order(
            self.seller1["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        self.engine.place_order(
            self.seller2["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "market",
            quantity=Decimal("150"),
        )
        self.assertEqual(len(result["trades"]), 2)
        # First trade should be with seller1 (time priority)
        self.assertEqual(result["trades"][0]["seller_id"], self.seller1["id"])
        self.assertEqual(result["trades"][0]["quantity"], "100")
        # Second trade with seller2 for the remaining 50
        self.assertEqual(result["trades"][1]["seller_id"], self.seller2["id"])
        self.assertEqual(result["trades"][1]["quantity"], "50")

    def test_order_book_price_time_priority(self):
        # Place bids at various prices
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.002"), quantity=Decimal("100"),
        )
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.0015"), quantity=Decimal("100"),
        )
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(str(book["bids"][0]["price"]), "0.002")  # highest bid first
        self.assertEqual(str(book["bids"][1]["price"]), "0.0015")
        self.assertEqual(str(book["bids"][2]["price"]), "0.001")


class PartialFillTests(unittest.TestCase):
    """Phase 5: partial order execution."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.seller["id"], self.bound["id"],
            available=Decimal("100"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_partial_fill_resting_order(self):
        # Seller offers 100 BOUND at 0.001 BTC
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        # Buyer wants only 30 BOUND
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["quantity"], "30")
        # Resting order should still be open with 70 remaining
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(len(book["asks"]), 1)
        self.assertEqual(book["asks"][0]["total_quantity"], "70")

    def test_partial_fill_taker_order(self):
        # Seller offers 30 BOUND at 0.001 BTC
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        # Buyer wants 100 BOUND but only 30 available
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["quantity"], "30")
        self.assertEqual(result["taker_remaining"], "70")
        self.assertEqual(result["taker_status"], "open")


class FullFillTests(unittest.TestCase):
    """Phase 5: full order execution."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.seller["id"], self.bound["id"],
            available=Decimal("50"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("1"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_full_fill_both_orders(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.002"), quantity=Decimal("50"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.002"), quantity=Decimal("50"),
        )
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["quantity"], "50")
        # Both orders should be filled
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(len(book["asks"]), 0)
        self.assertEqual(len(book["bids"]), 0)
        # Balances: buyer gets 50 BOUND, pays 0.1 BTC
        buyer_bound = self.db.get_balance(self.buyer["id"], self.bound["id"])
        self.assertEqual(buyer_bound["total"], Decimal("50"))
        buyer_btc = self.db.get_balance(self.buyer["id"], self.btc["id"])
        # 0.1 BTC gross - 0.0002 fee = 0.0998 BTC paid from locked, fee retained
        self.assertEqual(buyer_btc["locked"], Decimal("0"))
        # Seller gets net quote: 0.1 - 0.0002 = 0.0998 BTC
        seller_btc = self.db.get_balance(self.seller["id"], self.btc["id"])
        self.assertEqual(seller_btc["available"], Decimal("0.0998"))


class OrderCancellationTests(unittest.TestCase):
    """Phase 5: order cancellation and locked fund release."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("user@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.user["id"], self.bound["id"],
            available=Decimal("1000"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.user["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_cancel_buy_order_releases_locked_funds(self):
        result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        order_id = result["order_id"]
        bal_before = self.db.get_balance(self.user["id"], self.btc["id"])
        self.assertEqual(bal_before["locked"], Decimal("0.1"))

        cancel_result = self.engine.cancel_order(order_id, self.user["id"])
        self.assertEqual(cancel_result["status"], "cancelled")

        bal_after = self.db.get_balance(self.user["id"], self.btc["id"])
        self.assertEqual(bal_after["locked"], Decimal("0"))
        self.assertEqual(bal_after["available"], Decimal("10"))
        self.assertEqual(bal_after["total"], Decimal("10"))

    def test_cancel_sell_order_releases_locked_funds(self):
        result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("500"),
        )
        order_id = result["order_id"]
        bal_before = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal_before["locked"], Decimal("500"))

        self.engine.cancel_order(order_id, self.user["id"])
        bal_after = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal_after["locked"], Decimal("0"))
        self.assertEqual(bal_after["available"], Decimal("1000"))
        self.assertEqual(bal_after["total"], Decimal("1000"))

    def test_cancel_unknown_order_rejected(self):
        with self.assertRaises(ValueError):
            self.engine.cancel_order(99999, self.user["id"])

    def test_cancel_other_users_order_rejected(self):
        other = self.db.upsert_user("other@test.com", "hash", "trader")
        result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        with self.assertRaises(ValueError):
            self.engine.cancel_order(result["order_id"], other["id"])

    def test_cancel_already_filled_order_rejected(self):
        seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.db.update_balance(
            seller["id"], self.bound["id"],
            available=Decimal("100"), locked=Decimal("0"),
        )
        self.engine.place_order(
            seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        order_id = result["order_id"]
        with self.assertRaises(ValueError):
            self.engine.cancel_order(order_id, self.user["id"])


class InsufficientBalanceTests(unittest.TestCase):
    """Phase 5: insufficient balance rejection."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("user@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.user["id"], self.btc["id"],
            available=Decimal("0.001"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_insufficient_quote_balance_for_buy(self):
        # User has only 0.001 BTC, trying to buy 100 BOUND at 0.001 = needs 0.1 BTC
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.user["id"], "BOUND/BTC", "buy", "limit",
                price=Decimal("0.001"), quantity=Decimal("100"),
            )
        # Balance should be unchanged
        bal = self.db.get_balance(self.user["id"], self.btc["id"])
        self.assertEqual(bal["available"], Decimal("0.001"))
        self.assertEqual(bal["locked"], Decimal("0"))

    def test_insufficient_base_balance_for_sell(self):
        self.db.update_balance(
            self.user["id"], self.bound["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )
        # Trying to sell 100 BOUND but only have 10
        with self.assertRaises(ValueError):
            self.engine.place_order(
                self.user["id"], "BOUND/BTC", "sell", "limit",
                price=Decimal("0.001"), quantity=Decimal("100"),
            )
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["available"], Decimal("10"))
        self.assertEqual(bal["locked"], Decimal("0"))


class TradingFeeTests(unittest.TestCase):
    """Phase 5: trading fee calculations."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.seller["id"], self.bound["id"],
            available=Decimal("100"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_fee_calculated_on_trade(self):
        # fee_rate = 0.002 (0.2%)
        # Trade: 100 BOUND at 0.001 BTC = 0.1 BTC gross
        # Fee = 0.1 * 0.002 = 0.0002 BTC
        # Seller receives net = 0.1 - 0.0002 = 0.0998 BTC
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["fee"], "0.0002")

    def test_fee_retained_by_exchange(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        # Fee (0.0002 BTC) should be held by exchange (user_id None)
        # Check ledger for trade_quote entries
        ledger = self.db.list_ledger(tx_type="trade_quote")
        fee_entries = [
            e for e in ledger if e["user_id"] is None
        ]
        self.assertEqual(len(fee_entries), 1)
        self.assertEqual(fee_entries[0]["amount"], Decimal("0.0002"))


class DuplicateExecutionPreventionTests(unittest.TestCase):
    """Phase 5: duplicate execution prevention."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.seller["id"], self.bound["id"],
            available=Decimal("100"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_no_duplicate_credit_for_same_fill(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        result1 = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        bal1 = self.db.get_balance(self.buyer["id"], self.bound["id"])
        self.assertEqual(bal1["total"], Decimal("50"))

        # Re-reconciling is not applicable since matching is immediate and
        # atomic. The trade count should be exactly 1.
        trades = self.engine.get_recent_trades("BOUND/BTC")
        self.assertEqual(len(trades), 1)

    def test_order_not_double_matched(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        # Partial fill: buyer takes 20
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("20"),
        )
        self.assertEqual(result["trades"][0]["quantity"], "20")
        # Resting order should have 30 remaining
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(book["asks"][0]["total_quantity"], "30")
        # Another buyer takes the remaining 30
        buyer2 = self.db.upsert_user("buyer2@test.com", "hash", "trader")
        self.db.update_balance(
            buyer2["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )
        result2 = self.engine.place_order(
            buyer2["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("30"),
        )
        self.assertEqual(result2["trades"][0]["quantity"], "30")
        # Book should now be empty
        book2 = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(len(book2["asks"]), 0)


class SelfTradingPreventionTests(unittest.TestCase):
    """Phase 5: self-trading prevention."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("user@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.user["id"], self.bound["id"],
            available=Decimal("1000"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.user["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_self_trade_prevented(self):
        # User places both buy and sell orders at the same price
        buy_result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        sell_result = self.engine.place_order(
            self.user["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        # Both orders should rest on the book (no self-trade)
        book = self.engine.get_order_book("BOUND/BTC")
        self.assertEqual(len(book["bids"]), 1)
        self.assertEqual(len(book["asks"]), 1)
        # No trades should have occurred
        trades = self.engine.get_recent_trades("BOUND/BTC")
        self.assertEqual(len(trades), 0)


class DecimalPrecisionTests(unittest.TestCase):
    """Phase 5: decimal precision in financial amounts."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.seller["id"], self.bound["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("1"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_decimal_arithmetic_exact(self):
        # Trade: 0.1 BOUND at 0.00012345 BTC = 0.000012345 BTC
        # With 8 decimal precision, this should be quantized
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.00012345"), quantity=Decimal("0.1"),
        )
        result = self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.00012345"), quantity=Decimal("0.1"),
        )
        self.assertEqual(len(result["trades"]), 1)
        # Verify no floating point artifacts
        trade_qty = Decimal(result["trades"][0]["quantity"])
        self.assertEqual(trade_qty, Decimal("0.1"))

    def test_no_float_in_ledger(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"),
        )
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"),
        )
        # All ledger amounts should be Decimal, not float
        ledger = self.db.list_ledger()
        for entry in ledger:
            self.assertIsInstance(entry["amount"], Decimal)
            self.assertIsInstance(entry["balance_before"], Decimal)
            self.assertIsInstance(entry["balance_after"], Decimal)


class LedgerBalanceVerificationTests(unittest.TestCase):
    """Phase 5: ledger balance verification."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.buyer = self.db.upsert_user("buyer@test.com", "hash", "trader")
        self.seller = self.db.upsert_user("seller@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.seller["id"], self.bound["id"],
            available=Decimal("100"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.buyer["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_ledger_entries_balanced(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        # Every trade group must sum to zero
        groups = {}
        for e in self.db.list_ledger():
            groups.setdefault((e["tx_type"], e["tx_id"]), Decimal("0"))
            groups[(e["tx_type"], e["tx_id"])] += e["amount"]
        for key, total in groups.items():
            self.assertEqual(total, Decimal("0"),
                             "unbalanced ledger group %s: %s" % (key, total))

    def test_balances_match_ledger(self):
        self.engine.place_order(
            self.seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        self.engine.place_order(
            self.buyer["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        # Sum of user ledger amounts per asset should equal balance totals
        for asset_id in (self.bound["id"], self.btc["id"]):
            ledger_user_sum = Decimal("0")
            for e in self.db.list_ledger():
                if str(e["asset_id"]) == str(asset_id) and e["user_id"] is not None:
                    ledger_user_sum += e["amount"]
            rows = self.db.conn.execute(
                "SELECT total FROM balances WHERE asset_id=?", (asset_id,)
            ).fetchall()
            balance_sum = sum(Decimal(str(r[0])) for r in rows)
            self.assertEqual(ledger_user_sum, balance_sum)


class RollbackTests(unittest.TestCase):
    """Phase 5: database rollback on failure."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("user@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.user["id"], self.btc["id"],
            available=Decimal("0.001"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_rollback_on_insufficient_balance(self):
        bal_before = self.db.get_balance(self.user["id"], self.btc["id"])
        try:
            self.engine.place_order(
                self.user["id"], "BOUND/BTC", "buy", "limit",
                price=Decimal("0.001"), quantity=Decimal("1000"),
            )
        except ValueError:
            pass
        bal_after = self.db.get_balance(self.user["id"], self.btc["id"])
        self.assertEqual(bal_before["available"], bal_after["available"])
        self.assertEqual(bal_before["locked"], bal_after["locked"])
        self.assertEqual(bal_before["total"], bal_after["total"])
        # No order should have been created
        orders = self.db.get_user_orders(self.user["id"])
        self.assertEqual(len(orders), 0)


class RestartPersistenceTests(unittest.TestCase):
    """Phase 5: restart persistence."""

    def setUp(self):
        self.db_path = os.path.join(DB_ROOT, "restart-test.db")
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)
        # First session: create orders and trades
        db1 = ExchangeDB(self.db_path)
        db1.initialize()
        engine1 = TradingEngine(db1, auto_seed_pairs=True)
        user = db1.upsert_user("user@test.com", "hash", "trader")
        bound = db1.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        btc = db1.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        db1.update_balance(user["id"], btc["id"], available=Decimal("10"))
        db1.update_balance(user["id"], bound["id"], available=Decimal("1000"))
        seller = db1.upsert_user("seller@test.com", "hash", "trader")
        db1.update_balance(seller["id"], bound["id"], available=Decimal("100"))
        engine1.place_order(
            seller["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        engine1.place_order(
            user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("50"),
        )
        db1.close()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_orders_and_trades_survive_restart(self):
        # Second session: reopen the same database
        db2 = ExchangeDB(self.db_path)
        engine2 = TradingEngine(db2, auto_seed_pairs=False)
        try:
            # Orders and trades should persist
            orders = engine2.get_user_orders("user@test.com".replace("user@test.com", ""))
            # Use direct user_id lookup
            user_row = db2.conn.execute(
                "SELECT id FROM users WHERE email=?", ("user@test.com",)
            ).fetchone()
            user_id = user_row[0]
            orders = db2.get_user_orders(user_id)
            # The buyer placed exactly one order (the sell was the
            # counterparty's); it must survive the restart.
            self.assertEqual(len(orders), 1)
            trades = db2.get_recent_trades("BOUND/BTC")
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0]["quantity"], "50")
            # Balance should reflect the trade
            buyer_bound = db2.get_balance(user_id, "BOUND".replace("BOUND", ""))
            # Find asset id
            bound_id = db2.conn.execute(
                "SELECT id FROM assets WHERE symbol=?", ("BOUND",)
            ).fetchone()[0]
            bal = db2.get_balance(user_id, bound_id)
            # 1000 BOUND funded in setUp + 50 BOUND bought in the trade.
            self.assertEqual(bal["total"], Decimal("1050"))
        finally:
            db2.close()


class UnauthorizedAccessTests(unittest.TestCase):
    """Phase 5: unauthorized order access prevention."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user1 = self.db.upsert_user("user1@test.com", "hash", "trader")
        self.user2 = self.db.upsert_user("user2@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.db.update_balance(
            self.user1["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_user_cannot_access_another_users_order(self):
        result = self.engine.place_order(
            self.user1["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        order_id = result["order_id"]
        # User2 cannot cancel user1's order
        with self.assertRaises(ValueError):
            self.engine.cancel_order(order_id, self.user2["id"])

    def test_user_trades_only_show_own(self):
        self.engine.place_order(
            self.user1["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("100"),
        )
        user2_trades = self.engine.get_user_trades(self.user2["id"])
        self.assertEqual(len(user2_trades), 0)


class AllPairsTests(unittest.TestCase):
    """Phase 5: BOUND/BTC, BOUND/ETH, BTC/ETH configured trading pairs."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("user@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.eth = self.db.upsert_asset("ETH", "Ethereum", "ethereum", decimals=18)
        self.db.update_balance(
            self.user["id"], self.btc["id"],
            available=Decimal("10"), locked=Decimal("0"),
        )
        self.db.update_balance(
            self.user["id"], self.eth["id"],
            available=Decimal("100"), locked=Decimal("0"),
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_all_configured_pairs_exist(self):
        pairs = self.engine.get_trading_pairs()
        symbols = {p["asset_pair"] for p in pairs}
        self.assertIn("BOUND/BTC", symbols)
        self.assertIn("BOUND/ETH", symbols)
        self.assertIn("BTC/ETH", symbols)

    def test_eth_pair_order_placement(self):
        self.db.update_balance(
            self.user["id"], self.eth["id"],
            available=Decimal("100"), locked=Decimal("0"),
        )
        result = self.engine.place_order(
            self.user["id"], "BOUND/ETH", "buy", "limit",
            price=Decimal("0.5"), quantity=Decimal("10"),
        )
        self.assertEqual(result["status"], "open")
        # Locked: 10 * 0.5 = 5 ETH
        bal = self.db.get_balance(self.user["id"], self.eth["id"])
        self.assertEqual(bal["locked"], Decimal("5"))


class LegacyMatchOrderTests(unittest.TestCase):
    """Legacy ExchangeDB.match_order parity with engine self-trade prevention."""

    def setUp(self):
        self.db, self.engine, self.db_path = make_isolated_db(
            self._testMethodName
        )
        self.user = self.db.upsert_user("user@test.com", "hash", "trader")
        self.other = self.db.upsert_user("other@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        for u in (self.user, self.other):
            self.db.update_balance(
                u["id"], self.bound["id"],
                available=Decimal("1000"), locked=Decimal("0"),
            )
            self.db.update_balance(
                u["id"], self.btc["id"],
                available=Decimal("10"), locked=Decimal("0"),
            )
        self.engine.seed_default_pairs()

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_self_trade_via_match_order_rejected(self):
        buy = self.db.create_order(
            self.user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"))
        sell = self.db.create_order(
            self.user["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"))
        ledger_before = len(self.db.list_ledger())
        with self.assertRaises(ValueError):
            self.db.match_order(
                buy["order_id"], sell["order_id"],
                Decimal("0.001"), Decimal("10"))
        self.assertEqual(self.db.get_recent_trades("BOUND/BTC"), [])
        self.assertEqual(len(self.db.list_ledger()), ledger_before)
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("1000"))
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.btc["id"])["total"],
            Decimal("10"))

    def test_match_order_two_users_still_executes(self):
        buy = self.db.create_order(
            self.user["id"], "BOUND/BTC", "buy", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"))
        sell = self.db.create_order(
            self.other["id"], "BOUND/BTC", "sell", "limit",
            price=Decimal("0.001"), quantity=Decimal("10"))
        result = self.db.match_order(
            buy["order_id"], sell["order_id"],
            Decimal("0.001"), Decimal("10"))
        self.assertEqual(result["buyer_id"], self.user["id"])
        self.assertEqual(result["seller_id"], self.other["id"])
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("1010"))
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.btc["id"])["total"],
            Decimal("9.99"))
        self.assertEqual(
            self.db.get_balance(self.other["id"], self.bound["id"])["total"],
            Decimal("990"))
        self.assertEqual(
            self.db.get_balance(self.other["id"], self.btc["id"])["total"],
            Decimal("10.01"))
        self.assertEqual(len(self.db.get_recent_trades("BOUND/BTC")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
