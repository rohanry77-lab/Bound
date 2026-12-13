"""Trading engine adapter (Phase 5).

Wraps ``exchange_db.py`` (ExchangeDB) to provide a clean trading engine API:

* Order placement (limit and market) with pre-trade balance locking
* Order cancellation with locked-fund release
* Order book queries (bids/asks, price-time priority)
* Recent trade history and per-user order/trade history
* Trading pair configuration (BOUND/BTC, BOUND/ETH, BTC/ETH by default)

All balance movements are atomic and use exact Decimal arithmetic.
Self-trading is prevented.  No blockchain transactions are broadcast.

This module never touches wallet2, chainstate, blocks/, or any running node.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Optional

try:
    from exchange_db import ExchangeDB, qi  # type: ignore
except ImportError:  # allow importing from anywhere on sys.path
    import importlib.util
    from pathlib import Path

    _root = Path(__file__).resolve().parents[3] / "exchange_db.py"
    _spec = importlib.util.spec_from_file_location("exchange_db", _root)
    _module = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
    _spec.loader.exec_module(_module)  # type: ignore[union-attr]
    ExchangeDB = _module.ExchangeDB  # type: ignore[assignment]
    qi = _module.qi  # type: ignore[assignment]


# Default trading pairs from the Phase 5 implementation plan.
DEFAULT_TRADING_PAIRS: list[dict[str, Any]] = [
    {
        "base_symbol": "BOUND",
        "quote_symbol": "BTC",
        "status": "active",
        "fee_tier": "standard",
        "fee_rate": "0.002",
        "min_order_size": "0.00000001",
        "price_precision": 8,
        "quantity_precision": 8,
    },
    {
        "base_symbol": "BOUND",
        "quote_symbol": "ETH",
        "status": "active",
        "fee_tier": "standard",
        "fee_rate": "0.002",
        "min_order_size": "0.00000001",
        "price_precision": 8,
        "quantity_precision": 8,
    },
    {
        "base_symbol": "BTC",
        "quote_symbol": "ETH",
        "status": "active",
        "fee_tier": "standard",
        "fee_rate": "0.002",
        "min_order_size": "0.00000001",
        "price_precision": 8,
        "quantity_precision": 8,
    },
]


class TradingEngine:
    """High-level trading engine backed by the Phase 2 ledger database.

    Parameters:
        db: an initialized :class:`ExchangeDB` instance.
        auto_seed_pairs: if True, register the default trading pairs
            (BOUND/BTC, BOUND/ETH, BTC/ETH) on initialization if the
            corresponding assets exist.
    """

    def __init__(
        self,
        db: ExchangeDB,
        auto_seed_pairs: bool = False,
    ):
        self.db = db
        # A freshly constructed (or reopened) ExchangeDB has no connection
        # until initialize() runs; do it here so wrapping such a handle in
        # an engine works.  ExchangeDB's own lifecycle guards (_tx/close/
        # initialize during an active transaction) are unaffected.
        if getattr(db, "conn", None) is None:
            db.initialize()
        if auto_seed_pairs:
            self.seed_default_pairs()

    def seed_default_pairs(self) -> None:
        """Register default trading pairs (BOUND/BTC, BOUND/ETH, BTC/ETH)
        for any assets that already exist in the database.

        Safe to call multiple times; existing pairs are not duplicated.
        """
        # Build symbol -> asset_id lookup.
        symbols: dict[str, Any] = {}
        for sym in ("BOUND", "BTC", "ETH"):
            row = self.db.conn.execute(
                "SELECT id FROM " + qi("assets") + " WHERE symbol=?",
                (sym,),
            ).fetchone()
            if row:
                symbols[sym] = row[0]
        for pair_cfg in DEFAULT_TRADING_PAIRS:
            base = pair_cfg["base_symbol"]
            quote = pair_cfg["quote_symbol"]
            if base in symbols and quote in symbols:
                asset_pair = base + "/" + quote
                existing_pair = self.db.get_trading_pair(asset_pair)
                if existing_pair is None:
                    self.db.upsert_trading_pair(
                        base_symbol=base,
                        quote_symbol=quote,
                        status=pair_cfg["status"],
                        fee_tier=pair_cfg["fee_tier"],
                        fee_rate=pair_cfg["fee_rate"],
                        min_order_size=pair_cfg["min_order_size"],
                        price_precision=pair_cfg["price_precision"],
                        quantity_precision=pair_cfg["quantity_precision"],
                    )

    def get_trading_pairs(
        self, status: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """List all trading pairs, optionally filtered by status."""
        self.seed_default_pairs()
        return self.db.get_trading_pairs(status=status)

    def get_trading_pair(self, asset_pair: str) -> Optional[dict[str, Any]]:
        """Return a trading pair configuration by asset_pair (e.g. BOUND/BTC)."""
        self.seed_default_pairs()
        return self.db.get_trading_pair(asset_pair)

    def upsert_trading_pair(self, **kwargs: Any) -> dict[str, Any]:
        """Register or update a trading pair."""
        return self.db.upsert_trading_pair(**kwargs)

    # ------------------------------------------------------------------ orders

    def place_order(
        self,
        user_id: Any,
        asset_pair: str,
        side: str,
        order_type: str,
        price: Any = None,
        quantity: Any = None,
    ) -> dict[str, Any]:
        """Place a limit or market order.

        For limit orders, the required funds are locked immediately.
        For market orders, the order is matched against the best available
        prices in the book; any unmatched remainder is rejected.

        Returns the order dict plus any trades executed.
        """
        # Ensure default pairs are seeded (in case assets were created after
        # the engine was instantiated).
        self.get_trading_pair(asset_pair)
        return self.db.place_order(
            user_id=user_id,
            asset_pair=asset_pair,
            side=side,
            order_type=order_type,
            price=price,
            quantity=quantity,
        )

    def cancel_order(self, order_id: Any, user_id: Any) -> dict[str, Any]:
        """Cancel an open order and release any locked funds.

        Only the order's owner may cancel it.
        """
        return self.db.cancel_order(order_id=order_id, user_id=user_id)

    def get_order(self, order_id: Any) -> Optional[dict[str, Any]]:
        """Return an order by id."""
        return self.db.get_order(order_id)

    # ------------------------------------------------------------------ order book

    def get_order_book(
        self, asset_pair: str, depth: int = 50
    ) -> dict[str, Any]:
        """Return the order book (bids and asks) for a trading pair."""
        return self.db.get_order_book(asset_pair=asset_pair, depth=depth)

    # ------------------------------------------------------------------ trades

    def get_recent_trades(
        self, asset_pair: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Return recent trades for a trading pair, most recent first."""
        return self.db.get_recent_trades(asset_pair=asset_pair, limit=limit)

    def get_user_orders(
        self,
        user_id: Any,
        status: Optional[str] = None,
        asset_pair: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Return orders for a user, optionally filtered by status/pair."""
        return self.db.get_user_orders(
            user_id=user_id, status=status, asset_pair=asset_pair
        )

    def get_user_trades(
        self, user_id: Any, asset_pair: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Return trades for a user (as buyer or seller)."""
        return self.db.get_user_trades(user_id=user_id, asset_pair=asset_pair)
