"""BOUND Multi-Coin Exchange database and ledger foundation.

Design rules:
  * SQLite with WAL, busy timeout, and foreign keys enabled.
  * Money is stored as canonical exact-decimal TEXT and every calculation
    uses decimal.Decimal.  Migrations 0-11 are preserved byte-for-byte;
    migration 14 rebuilds the financial tables with TEXT columns so SQLite
    never applies REAL/float affinity to prices, quantities, fees or
    balances.
  * Every economic event posts a balanced double-entry set to
    ledger_entries: the sum of amounts per transaction is exactly zero.
  * Deposits are idempotent: UNIQUE(tx_id, asset_id, network) plus a
    SELECT-before-INSERT guard; the balance credit happens exactly once,
    gated by deposits.credited_at.
  * Schema changes are recorded in schema_migrations with a SHA-256
    checksum of the migration SQL (verify with verify_migrations()).
  * Write transactions use BEGIN IMMEDIATE, so concurrent order placement
    is serialized at the database instead of racing on a stale balance.

Additive changes relative to the original definitions (all preserved):
  * Migration 9 rebuilds ledger_entries without the ledger.tx_id ->
    deposits(id) foreign key. That FK made withdrawal/trade ledger rows
    impossible (their tx ids are not deposit ids; verified empirically:
    "FOREIGN KEY constraint failed").
  * withdrawals.user_id is added idempotently in _ensure_columns() so
    reserved (locked) funds can be released back to the owning user.
  * Migrations 12-15 add trading pairs, order-book indexes, exact
    TEXT money columns and withdrawal idempotency keys.  They never drop
    a populated table without first copying every row.
"""
from __future__ import annotations

import functools
import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any, Iterator, List, Optional, Tuple


def qi(s: str) -> str:
    """Quote a SQL identifier safely (double-quoted, management.py style)."""
    return '"' + s + '"'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _synchronized(fn: Any) -> Any:
    """Serialize ExchangeDB operations on a shared SQLite connection."""
    @functools.wraps(fn)
    def wrapper(self: "ExchangeDB", *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


def _dec_str(value: Any) -> str:
    """Return a canonical plain-decimal string (never scientific notation).

    SQLite TEXT affinity stores that string byte-for-byte, and Decimal can
    parse it back exactly.  This is the only representation used for money.
    """
    d = Decimal(str(value))
    if d.is_nan() or d.is_infinite():
        raise ValueError("invalid decimal value: %r" % (value,))
    if d == 0:
        return "0"
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _id_value(value: Any) -> Any:
    """Return an id in its natural type.

    Id columns such as orders.user_id have TEXT affinity, so integer ids
    come back from SQLite as text (``"2"``).  Convert canonical integer
    text back to ``int`` so callers comparing ids (self-trade checks,
    ownership checks, API consumers) see the same type upsert returned.
    Non-numeric ids are returned unchanged.
    """
    if isinstance(value, str) and value.lstrip("-").isdigit():
        try:
            ivalue = int(value)
        except ValueError:
            return value
        if str(ivalue) == value:
            return ivalue
    return value


def _order_row_dict(row: tuple) -> dict[str, Any]:
    """Canonical order dict from an orders row (see get_order SELECT)."""
    return {
        "id": row[0], "user_id": _id_value(row[1]), "asset_pair": row[2],
        "side": row[3], "order_type": row[4],
        "price": None if row[5] is None else _dec_str(row[5]),
        "quantity": _dec_str(row[6]),
        "filled_quantity": _dec_str(row[7]),
        "remaining_quantity": _dec_str(row[8]),
        "status": row[9], "created_at": row[10], "updated_at": row[11],
    }


def get_connection(db_path: str | Path) -> sqlite3.Connection:
    p = str(Path(db_path).resolve())
    c = sqlite3.connect(p, timeout=30.0, check_same_thread=False)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=30000")
    return c


# Migration definitions: (version, name, sql).
# Versions 0-8 are byte-identical to the original Phase 2 definitions.
MIGRATIONS: List[Tuple[int, str, str]] = [
    (
        0,
        "initial exchange schema",
        """CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'trader',
    fa_secret TEXT,
    last_login TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    failed_login_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);""",
    ),
    (
        1,
        "assets table",
        """CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    network TEXT NOT NULL,
    address_format TEXT,
    decimals INTEGER NOT NULL DEFAULT 8,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);""",
    ),
    (
        2,
        "balances table",
        """CREATE TABLE IF NOT EXISTS balances (
    user_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    total REAL NOT NULL DEFAULT 0,
    available REAL NOT NULL DEFAULT 0,
    locked REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, asset_id),
    FOREIGN KEY (user_id) REFERENCES users (id),
    FOREIGN KEY (asset_id) REFERENCES assets (id)
);""",
    ),
    (
        3,
        "deposits table",
        """CREATE TABLE IF NOT EXISTS deposits (
    id INTEGER PRIMARY KEY,
    tx_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    network TEXT NOT NULL,
    deposit_address_id TEXT,
    amount REAL NOT NULL,
    confirmations_required INTEGER NOT NULL DEFAULT 6,
    confirmations_achieved INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    block_height INTEGER,
    block_hash TEXT,
    received_at TEXT NOT NULL,
    credited_at TEXT,
    reorg_noted INTEGER NOT NULL DEFAULT 0,
    audit_trail TEXT NOT NULL DEFAULT '[]',
    UNIQUE (tx_id, asset_id, network),
    FOREIGN KEY (asset_id) REFERENCES assets (id),
    FOREIGN KEY (deposit_address_id) REFERENCES users (id)
);""",
    ),
    (
        4,
        "withdrawals table",
        """CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY,
    tx_id TEXT,
    asset_id TEXT NOT NULL,
    destination_address TEXT NOT NULL,
    amount REAL NOT NULL,
    fee REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    balance_reserved INTEGER NOT NULL DEFAULT 0,
    balance_released INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    signed_at TEXT,
    broadcast_at TEXT,
    confirmed_at TEXT,
    audit_trail TEXT NOT NULL DEFAULT '[]',
    UNIQUE (tx_id, asset_id)
);""",
    ),
    (
        5,
        "ledger_entries table",
        """CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY,
    tx_type TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    user_id TEXT,
    amount REAL NOT NULL DEFAULT 0,
    balance_before REAL NOT NULL DEFAULT 0,
    balance_after REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    description TEXT,
    FOREIGN KEY (tx_id) REFERENCES deposits (id),
    FOREIGN KEY (asset_id) REFERENCES assets (id),
    FOREIGN KEY (user_id) REFERENCES users (id)
);""",
    ),
    (
        6,
        "orders table",
        """CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    asset_pair TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    price REAL,
    quantity REAL NOT NULL,
    filled_quantity REAL NOT NULL DEFAULT 0,
    remaining_quantity REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    trade_id TEXT,
    UNIQUE (user_id, asset_pair, side, order_type, price, quantity, created_at),
    FOREIGN KEY (user_id) REFERENCES users (id)
);""",
    ),
    (
        7,
        "trades table",
        """CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY,
    buy_order_id TEXT NOT NULL,
    sell_order_id TEXT NOT NULL,
    asset_pair TEXT NOT NULL,
    price REAL NOT NULL,
    quantity REAL NOT NULL,
    buyer_id TEXT,
    seller_id TEXT,
    created_at TEXT NOT NULL,
    side TEXT NOT NULL,
    FOREIGN KEY (buy_order_id) REFERENCES orders (id),
    FOREIGN KEY (sell_order_id) REFERENCES orders (id)
);""",
    ),
    (
        8,
        "schema migrations table",
        """CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    checksum TEXT NOT NULL
);""",
    ),
    (
        9,
        "ledger_entries without deposits FK; polymorphic tx_id",
        """CREATE TABLE IF NOT EXISTS ledger_entries_v2 (
    id INTEGER PRIMARY KEY,
    tx_type TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    user_id TEXT,
    amount REAL NOT NULL DEFAULT 0,
    balance_before REAL NOT NULL DEFAULT 0,
    balance_after REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    description TEXT,
    FOREIGN KEY (asset_id) REFERENCES assets (id),
    FOREIGN KEY (user_id) REFERENCES users (id)
);
INSERT OR IGNORE INTO ledger_entries_v2 (id, tx_type, tx_id, asset_id, user_id, amount, balance_before, balance_after, created_at, description)
    SELECT id, tx_type, tx_id, asset_id, user_id, amount, balance_before, balance_after, created_at, description FROM ledger_entries;
DROP TABLE IF EXISTS ledger_entries;
ALTER TABLE ledger_entries_v2 RENAME TO ledger_entries;""",
    ),
    (
        10,
        "deposit addresses registry",
        """CREATE TABLE IF NOT EXISTS deposit_addresses (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    network TEXT NOT NULL,
    address TEXT NOT NULL,
    derivation_ref TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    verification_status TEXT NOT NULL DEFAULT 'pending',
    verified_at TEXT,
    UNIQUE (address, network),
    FOREIGN KEY (user_id) REFERENCES users (id),
    FOREIGN KEY (asset_id) REFERENCES assets (id)
);""",
    ),
    (
        11,
        "scanner checkpoints",
        """CREATE TABLE IF NOT EXISTS scanner_checkpoints (
    network TEXT PRIMARY KEY,
    last_scanned_block INTEGER NOT NULL DEFAULT 0,
    best_block_hash TEXT,
    updated_at TEXT NOT NULL
);""",
    ),
    (
        12,
        "trading pairs configuration",
        """CREATE TABLE IF NOT EXISTS trading_pairs (
    id INTEGER PRIMARY KEY,
    base_asset_id TEXT NOT NULL,
    quote_asset_id TEXT NOT NULL,
    asset_pair TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'active',
    fee_tier TEXT NOT NULL DEFAULT 'standard',
    fee_rate REAL NOT NULL DEFAULT 0.002,
    min_order_size REAL NOT NULL DEFAULT 0.00000001,
    price_precision INTEGER NOT NULL DEFAULT 8,
    quantity_precision INTEGER NOT NULL DEFAULT 8,
    created_at TEXT NOT NULL,
    FOREIGN KEY (base_asset_id) REFERENCES assets (id),
    FOREIGN KEY (quote_asset_id) REFERENCES assets (id)
);""",
    ),
    (
        13,
        "order book indexes",
        """CREATE INDEX IF NOT EXISTS idx_orders_pair_side_status
    ON "orders" (asset_pair, side, status);
CREATE INDEX IF NOT EXISTS idx_orders_pair_side_price
    ON "orders" (asset_pair, side, price);
CREATE INDEX IF NOT EXISTS idx_orders_user_status
    ON "orders" (user_id, status);
CREATE INDEX IF NOT EXISTS idx_trades_pair_time
    ON "trades" (asset_pair, created_at);
CREATE INDEX IF NOT EXISTS idx_trades_user
    ON "trades" (buyer_id, seller_id);
CREATE INDEX IF NOT EXISTS idx_ledger_tx_type
    ON "ledger_entries" (tx_type, created_at);""",
    ),
    (
        14,
        "exact-decimal TEXT money columns",
        """PRAGMA foreign_keys=OFF;
PRAGMA legacy_alter_table=ON;
BEGIN TRANSACTION;
DROP TABLE IF EXISTS "balances_v14";
DROP TABLE IF EXISTS "deposits_v14";
DROP TABLE IF EXISTS "withdrawals_v14";
DROP TABLE IF EXISTS "ledger_entries_v14";
DROP TABLE IF EXISTS "orders_v14";
DROP TABLE IF EXISTS "trades_v14";
DROP TABLE IF EXISTS "trading_pairs_v14";
CREATE TABLE "balances_v14" (
    user_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    total TEXT NOT NULL DEFAULT '0',
    available TEXT NOT NULL DEFAULT '0',
    locked TEXT NOT NULL DEFAULT '0',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, asset_id),
    FOREIGN KEY (user_id) REFERENCES users (id),
    FOREIGN KEY (asset_id) REFERENCES assets (id)
);
INSERT INTO "balances_v14" (user_id, asset_id, total, available, locked, updated_at)
    SELECT user_id, asset_id, CAST(total AS TEXT), CAST(available AS TEXT),
           CAST(locked AS TEXT), updated_at FROM "balances";
DROP TABLE "balances";
ALTER TABLE "balances_v14" RENAME TO "balances";
CREATE TABLE "deposits_v14" (
    id INTEGER PRIMARY KEY,
    tx_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    network TEXT NOT NULL,
    deposit_address_id TEXT,
    amount TEXT NOT NULL,
    confirmations_required INTEGER NOT NULL DEFAULT 6,
    confirmations_achieved INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    block_height INTEGER,
    block_hash TEXT,
    received_at TEXT NOT NULL,
    credited_at TEXT,
    reorg_noted INTEGER NOT NULL DEFAULT 0,
    audit_trail TEXT NOT NULL DEFAULT '[]',
    UNIQUE (tx_id, asset_id, network),
    FOREIGN KEY (asset_id) REFERENCES assets (id),
    FOREIGN KEY (deposit_address_id) REFERENCES users (id)
);
INSERT INTO "deposits_v14" (id, tx_id, asset_id, network, deposit_address_id,
    amount, confirmations_required, confirmations_achieved, status,
    block_height, block_hash, received_at, credited_at, reorg_noted, audit_trail)
    SELECT id, tx_id, asset_id, network, deposit_address_id,
           CAST(amount AS TEXT), confirmations_required, confirmations_achieved,
           status, block_height, block_hash, received_at, credited_at,
           reorg_noted, audit_trail FROM "deposits";
DROP TABLE "deposits";
ALTER TABLE "deposits_v14" RENAME TO "deposits";
CREATE TABLE "withdrawals_v14" (
    id INTEGER PRIMARY KEY,
    tx_id TEXT,
    asset_id TEXT NOT NULL,
    destination_address TEXT NOT NULL,
    amount TEXT NOT NULL,
    fee TEXT NOT NULL DEFAULT '0',
    status TEXT NOT NULL DEFAULT 'pending',
    balance_reserved INTEGER NOT NULL DEFAULT 0,
    balance_released INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    signed_at TEXT,
    broadcast_at TEXT,
    confirmed_at TEXT,
    audit_trail TEXT NOT NULL DEFAULT '[]',
    user_id TEXT REFERENCES users (id),
    UNIQUE (tx_id, asset_id)
);
INSERT INTO "withdrawals_v14" (id, tx_id, asset_id, destination_address,
    amount, fee, status, balance_reserved, balance_released, created_at,
    approved_at, signed_at, broadcast_at, confirmed_at, audit_trail, user_id)
    SELECT id, tx_id, asset_id, destination_address,
           CAST(amount AS TEXT), CAST(fee AS TEXT), status,
           balance_reserved, balance_released, created_at, approved_at,
           signed_at, broadcast_at, confirmed_at, audit_trail, user_id
    FROM "withdrawals";
DROP TABLE "withdrawals";
ALTER TABLE "withdrawals_v14" RENAME TO "withdrawals";
CREATE TABLE "ledger_entries_v14" (
    id INTEGER PRIMARY KEY,
    tx_type TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    user_id TEXT,
    amount TEXT NOT NULL DEFAULT '0',
    balance_before TEXT NOT NULL DEFAULT '0',
    balance_after TEXT NOT NULL DEFAULT '0',
    created_at TEXT NOT NULL,
    description TEXT,
    FOREIGN KEY (asset_id) REFERENCES assets (id),
    FOREIGN KEY (user_id) REFERENCES users (id)
);
INSERT INTO "ledger_entries_v14" (id, tx_type, tx_id, asset_id, user_id,
    amount, balance_before, balance_after, created_at, description)
    SELECT id, tx_type, tx_id, asset_id, user_id,
           CAST(amount AS TEXT), CAST(balance_before AS TEXT),
           CAST(balance_after AS TEXT), created_at, description
    FROM "ledger_entries";
DROP TABLE "ledger_entries";
ALTER TABLE "ledger_entries_v14" RENAME TO "ledger_entries";
CREATE TABLE "orders_v14" (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    asset_pair TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    price TEXT,
    quantity TEXT NOT NULL,
    filled_quantity TEXT NOT NULL DEFAULT '0',
    remaining_quantity TEXT NOT NULL DEFAULT '0',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    trade_id TEXT,
    UNIQUE (user_id, asset_pair, side, order_type, price, quantity, created_at),
    FOREIGN KEY (user_id) REFERENCES users (id)
);
INSERT INTO "orders_v14" (id, user_id, asset_pair, side, order_type, price,
    quantity, filled_quantity, remaining_quantity, status, created_at,
    updated_at, trade_id)
    SELECT id, user_id, asset_pair, side, order_type, CAST(price AS TEXT),
           CAST(quantity AS TEXT), CAST(filled_quantity AS TEXT),
           CAST(remaining_quantity AS TEXT), status, created_at,
           updated_at, trade_id FROM "orders";
DROP TABLE "orders";
ALTER TABLE "orders_v14" RENAME TO "orders";
CREATE TABLE "trades_v14" (
    id INTEGER PRIMARY KEY,
    buy_order_id TEXT NOT NULL,
    sell_order_id TEXT NOT NULL,
    asset_pair TEXT NOT NULL,
    price TEXT NOT NULL,
    quantity TEXT NOT NULL,
    buyer_id TEXT,
    seller_id TEXT,
    created_at TEXT NOT NULL,
    side TEXT NOT NULL,
    FOREIGN KEY (buy_order_id) REFERENCES orders (id),
    FOREIGN KEY (sell_order_id) REFERENCES orders (id)
);
INSERT INTO "trades_v14" (id, buy_order_id, sell_order_id, asset_pair,
    price, quantity, buyer_id, seller_id, created_at, side)
    SELECT id, buy_order_id, sell_order_id, asset_pair,
           CAST(price AS TEXT), CAST(quantity AS TEXT), buyer_id,
           seller_id, created_at, side FROM "trades";
DROP TABLE "trades";
ALTER TABLE "trades_v14" RENAME TO "trades";
CREATE TABLE "trading_pairs_v14" (
    id INTEGER PRIMARY KEY,
    base_asset_id TEXT NOT NULL,
    quote_asset_id TEXT NOT NULL,
    asset_pair TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'active',
    fee_tier TEXT NOT NULL DEFAULT 'standard',
    fee_rate TEXT NOT NULL DEFAULT '0.002',
    min_order_size TEXT NOT NULL DEFAULT '0.00000001',
    price_precision INTEGER NOT NULL DEFAULT 8,
    quantity_precision INTEGER NOT NULL DEFAULT 8,
    created_at TEXT NOT NULL,
    FOREIGN KEY (base_asset_id) REFERENCES assets (id),
    FOREIGN KEY (quote_asset_id) REFERENCES assets (id)
);
INSERT INTO "trading_pairs_v14" (id, base_asset_id, quote_asset_id,
    asset_pair, status, fee_tier, fee_rate, min_order_size,
    price_precision, quantity_precision, created_at)
    SELECT id, base_asset_id, quote_asset_id, asset_pair, status,
           fee_tier, CAST(fee_rate AS TEXT), CAST(min_order_size AS TEXT),
           price_precision, quantity_precision, created_at
    FROM "trading_pairs";
DROP TABLE "trading_pairs";
ALTER TABLE "trading_pairs_v14" RENAME TO "trading_pairs";
CREATE INDEX IF NOT EXISTS idx_orders_pair_side_status
    ON "orders" (asset_pair, side, status);
CREATE INDEX IF NOT EXISTS idx_orders_pair_side_price
    ON "orders" (asset_pair, side, price);
CREATE INDEX IF NOT EXISTS idx_orders_user_status
    ON "orders" (user_id, status);
CREATE INDEX IF NOT EXISTS idx_trades_pair_time
    ON "trades" (asset_pair, created_at);
CREATE INDEX IF NOT EXISTS idx_trades_user
    ON "trades" (buyer_id, seller_id);
CREATE INDEX IF NOT EXISTS idx_ledger_tx_type
    ON "ledger_entries" (tx_type, created_at);
COMMIT;
PRAGMA legacy_alter_table=OFF;
PRAGMA foreign_keys=ON;""",
    ),
    (
        15,
        "withdrawal idempotency keys",
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_withdrawals_idempotency
    ON "withdrawals" (idempotency_key) WHERE idempotency_key IS NOT NULL;""",
    ),
]

# Money columns rebuilt as exact-decimal TEXT by migration 14.
_MONEY_TEXT_COLUMNS: dict[str, Tuple[str, ...]] = {
    "balances": ("total", "available", "locked"),
    "deposits": ("amount",),
    "withdrawals": ("amount", "fee"),
    "ledger_entries": ("amount", "balance_before", "balance_after"),
    "orders": ("price", "quantity", "filled_quantity", "remaining_quantity"),
    "trades": ("price", "quantity"),
    "trading_pairs": ("fee_rate", "min_order_size"),
}

EXPECTED_TABLES = [
    "assets",
    "balances",
    "deposits",
    "ledger_entries",
    "orders",
    "schema_migrations",
    "trades",
    "trading_pairs",
    "users",
    "withdrawals",
]


class ExchangeDB:
    """Persistent database foundation for the BOUND Multi-Coin Exchange."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(Path(db_path).resolve())
        self.conn: Optional[sqlite3.Connection] = None
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._sp_seq = 0

    # -- lifecycle ---------------------------------------------------------

    @_synchronized
    def initialize(self) -> dict[str, Any]:
        """Create/open the database, apply pending migrations, ensure schema.

        Safe to call repeatedly: already-applied migrations are skipped and
        every ensure-step is idempotent.
        """
        if self._tx_depth > 0 or (self.conn is not None and self.conn.in_transaction):
            raise RuntimeError(
                "cannot reinitialize database during an active transaction"
            )
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        self.conn = get_connection(self.db_path)
        self._ensure_migrations_table()
        self._recover_interrupted_migration()
        current = self._schema_version()
        applied: List[int] = []
        for version, name, sql in MIGRATIONS:
            if version > current:
                self._apply_migration(version, name, sql)
                applied.append(version)
        self._ensure_required_tables()
        self._ensure_columns()
        return {
            "status": "ok",
            "applied": applied,
            "migration_version": self._schema_version(),
        }

    @_synchronized
    def close(self) -> None:
        if self._tx_depth > 0 or (self.conn is not None and self.conn.in_transaction):
            raise RuntimeError(
                "cannot close database during an active transaction"
            )
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self) -> "ExchangeDB":
        return self

    def __exit__(self, *a: Any) -> bool:
        self.close()
        return False

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """Run a block atomically using BEGIN IMMEDIATE (with SAVEPOINT nesting).

        Serialized across threads via ``self._lock`` (RLock) and across
        connections/processes via SQLite ``BEGIN IMMEDIATE``.
        """
        with self._lock:
            if self.conn is None:
                raise RuntimeError("database is not initialized")
            if self._tx_depth == 0 and not self.conn.in_transaction:
                mode = "top"
                sp_name = ""
                self.conn.execute("BEGIN IMMEDIATE")
            else:
                mode = "savepoint"
                self._sp_seq += 1
                sp_name = "_tx_sp_%d" % self._sp_seq
                self.conn.execute("SAVEPOINT " + qi(sp_name))
            self._tx_depth += 1
            try:
                yield self.conn
                if mode == "top":
                    self.conn.commit()
                else:
                    self.conn.execute("RELEASE SAVEPOINT " + qi(sp_name))
            except BaseException:
                if self.conn is not None:
                    if mode == "top":
                        try:
                            self.conn.rollback()
                        except sqlite3.Error:
                            pass
                    else:
                        try:
                            self.conn.execute("ROLLBACK TO SAVEPOINT " + qi(sp_name))
                            self.conn.execute("RELEASE SAVEPOINT " + qi(sp_name))
                        except sqlite3.Error:
                            pass
                raise
            finally:
                self._tx_depth -= 1

    # -- migrations --------------------------------------------------------

    @_synchronized
    def _schema_version(self) -> int:
        row = self.conn.execute(
            "SELECT MAX(version) FROM " + qi("schema_migrations")
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else -1

    @_synchronized
    def _ensure_migrations_table(self) -> None:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("schema_migrations")
            + " (version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
            " applied_at TEXT NOT NULL, checksum TEXT NOT NULL)"
        )
        self.conn.commit()

    @_synchronized
    def _normalize_money_text(self) -> None:
        """Canonicalize migrated money cells to plain-decimal TEXT.

        Migration 14's SQL CAST leaves artifacts of the old REAL storage
        (e.g. ``1.0e-08``, ``100.0``); rewrite every money cell through
        :func:`_dec_str` so stored values are canonical exact decimals.
        Idempotent: canonical values rewrite to themselves, so a retry
        after a crash between the SQL rebuild and the version row is safe.
        """
        with self._tx():
            for table, columns in _MONEY_TEXT_COLUMNS.items():
                rows = self.conn.execute(
                    "SELECT rowid, "
                    + ", ".join(qi(c) for c in columns)
                    + " FROM " + qi(table)
                ).fetchall()
                assignments = ", ".join(qi(c) + "=?" for c in columns)
                for row in rows:
                    values = [
                        None if v is None else _dec_str(v) for v in row[1:]
                    ]
                    self.conn.execute(
                        "UPDATE " + qi(table) + " SET " + assignments
                        + " WHERE rowid=?",
                        (*values, row[0]),
                    )

    @_synchronized
    def _apply_migration(self, version: int, name: str, sql: str) -> None:
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        try:
            if version in (14, 15):
                # Both migrations need ensure-columns present first:
                # 14 copies withdrawals.user_id (older databases only gain
                # it from _ensure_columns(), run after migrations in
                # initialize()); 15 indexes withdrawals.idempotency_key.
                self._ensure_columns()
            # executescript runs each statement in autocommit, so the SQL is
            # applied first; the version row is recorded only on success and
            # every migration is idempotent, which makes retries safe.
            self.conn.executescript(sql)
            if version == 14:
                self._normalize_money_text()
                violations = self.conn.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if violations:
                    raise RuntimeError(
                        "foreign key violations after migration 14: %r"
                        % (violations,)
                    )
        except Exception as exc:
            # Roll back any still-open transaction (migration 14 wraps
            # its rebuild in BEGIN/COMMIT) so a retry starts clean.
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            raise RuntimeError(
                "migration %d (%s) failed: %s" % (version, name, exc)
            ) from exc
        self.conn.execute(
            "INSERT OR REPLACE INTO " + qi("schema_migrations")
            + " (version, name, applied_at, checksum) VALUES (?, ?, ?, ?)",
            (version, name, _now(), checksum),
        )
        self.conn.commit()

    @_synchronized
    def _table_exists(self, name: str) -> bool:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        return bool(row and row[0])

    @_synchronized
    def _recover_interrupted_migration(self) -> None:
        """Finish migration 9 if a previous run stopped between DROP and RENAME."""
        if self._table_exists("ledger_entries_v2") and not self._table_exists(
            "ledger_entries"
        ):
            self.conn.execute(
                'ALTER TABLE "ledger_entries_v2" RENAME TO "ledger_entries"'
            )
            self.conn.commit()

    @_synchronized
    def verify_migrations(self) -> dict[str, Any]:
        """Recompute every migration checksum and compare with the stored one."""
        rows = self.conn.execute(
            "SELECT version, name, checksum FROM " + qi("schema_migrations")
            + " ORDER BY version"
        ).fetchall()
        recorded = {int(r[0]): (r[1], r[2]) for r in rows}
        known = {m[0] for m in MIGRATIONS}
        details: List[dict[str, Any]] = []
        ok = True
        for version, name, sql in MIGRATIONS:
            expected = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            if version not in recorded:
                details.append(
                    {"version": version, "name": name, "status": "missing",
                     "checksum_match": False}
                )
                ok = False
            else:
                match = recorded[version][1] == expected
                details.append(
                    {"version": version, "name": name,
                     "status": "ok" if match else "checksum-mismatch",
                     "checksum_match": match}
                )
                ok = ok and match
        for version in sorted(set(recorded) - known):
            details.append(
                {"version": version, "name": recorded[version][0],
                 "status": "unexpected", "checksum_match": False}
            )
            ok = False
        return {"ok": ok, "count": len(details), "migrations": details}

    @_synchronized
    def table_names(self) -> List[str]:
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [r[0] for r in rows]

    @_synchronized
    def index_names(self) -> List[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index'"
            " ORDER BY name"
        ).fetchall()
        return [
            {"name": r[0], "table": r[1], "sql": r[2]} for r in rows
        ]

    # -- schema ensures (idempotent) ---------------------------------------

    @_synchronized
    def _ensure_required_tables(self) -> None:
        # Money columns use the post-migration-14 TEXT types so a table
        # created here (rather than by a migration) matches final schema.
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("users")
            + " (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE,"
            " password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'trader',"
            " fa_secret TEXT, last_login TEXT, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL, failed_login_attempts INTEGER NOT NULL"
            " DEFAULT 0, locked_until TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("assets")
            + " (id INTEGER PRIMARY KEY, symbol TEXT NOT NULL UNIQUE,"
            " name TEXT NOT NULL, network TEXT NOT NULL, address_format TEXT,"
            " decimals INTEGER NOT NULL DEFAULT 8, status TEXT NOT NULL"
            " DEFAULT 'active', created_at TEXT NOT NULL)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("balances")
            + " (user_id TEXT NOT NULL, asset_id TEXT NOT NULL,"
            " total TEXT NOT NULL DEFAULT '0', available TEXT NOT NULL DEFAULT '0',"
            " locked TEXT NOT NULL DEFAULT '0', updated_at TEXT NOT NULL,"
            " PRIMARY KEY (user_id, asset_id),"
            " FOREIGN KEY (user_id) REFERENCES " + qi("users") + " (id),"
            " FOREIGN KEY (asset_id) REFERENCES " + qi("assets") + " (id))"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("deposits")
            + " (id INTEGER PRIMARY KEY, tx_id TEXT NOT NULL, asset_id TEXT NOT NULL,"
            " network TEXT NOT NULL, deposit_address_id TEXT, amount TEXT NOT NULL,"
            " confirmations_required INTEGER NOT NULL DEFAULT 6,"
            " confirmations_achieved INTEGER NOT NULL DEFAULT 0,"
            " status TEXT NOT NULL DEFAULT 'pending', block_height INTEGER,"
            " block_hash TEXT, received_at TEXT NOT NULL, credited_at TEXT,"
            " reorg_noted INTEGER NOT NULL DEFAULT 0,"
            " audit_trail TEXT NOT NULL DEFAULT '[]',"
            " UNIQUE (tx_id, asset_id, network),"
            " FOREIGN KEY (asset_id) REFERENCES " + qi("assets") + " (id),"
            " FOREIGN KEY (deposit_address_id) REFERENCES " + qi("users") + " (id))"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("withdrawals")
            + " (id INTEGER PRIMARY KEY, tx_id TEXT, asset_id TEXT NOT NULL,"
            " destination_address TEXT NOT NULL, amount TEXT NOT NULL,"
            " fee TEXT NOT NULL DEFAULT '0', status TEXT NOT NULL DEFAULT 'pending',"
            " balance_reserved INTEGER NOT NULL DEFAULT 0,"
            " balance_released INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL, approved_at TEXT, signed_at TEXT,"
            " broadcast_at TEXT, confirmed_at TEXT,"
            " audit_trail TEXT NOT NULL DEFAULT '[]', idempotency_key TEXT,"
            " UNIQUE (tx_id, asset_id))"
        )
        # Note: no tx_id -> deposits FK; see migration 9 rationale in the
        # module docstring.
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("ledger_entries")
            + " (id INTEGER PRIMARY KEY, tx_type TEXT NOT NULL, tx_id TEXT NOT NULL,"
            " asset_id TEXT NOT NULL, user_id TEXT, amount TEXT NOT NULL DEFAULT '0',"
            " balance_before TEXT NOT NULL DEFAULT '0',"
            " balance_after TEXT NOT NULL DEFAULT '0', created_at TEXT NOT NULL,"
            " description TEXT,"
            " FOREIGN KEY (asset_id) REFERENCES " + qi("assets") + " (id),"
            " FOREIGN KEY (user_id) REFERENCES " + qi("users") + " (id))"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("orders")
            + " (id INTEGER PRIMARY KEY, user_id TEXT NOT NULL,"
            " asset_pair TEXT NOT NULL, side TEXT NOT NULL, order_type TEXT NOT NULL,"
            " price TEXT, quantity TEXT NOT NULL,"
            " filled_quantity TEXT NOT NULL DEFAULT '0',"
            " remaining_quantity TEXT NOT NULL DEFAULT '0',"
            " status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL, trade_id TEXT,"
            " UNIQUE (user_id, asset_pair, side, order_type, price, quantity,"
            " created_at),"
            " FOREIGN KEY (user_id) REFERENCES " + qi("users") + " (id))"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("trades")
            + " (id INTEGER PRIMARY KEY, buy_order_id TEXT NOT NULL,"
            " sell_order_id TEXT NOT NULL, asset_pair TEXT NOT NULL,"
            " price TEXT NOT NULL, quantity TEXT NOT NULL, buyer_id TEXT,"
            " seller_id TEXT, created_at TEXT NOT NULL, side TEXT NOT NULL,"
            " FOREIGN KEY (buy_order_id) REFERENCES " + qi("orders") + " (id),"
            " FOREIGN KEY (sell_order_id) REFERENCES " + qi("orders") + " (id))"
        )
        # Phase 4 persistent deposit registry tables.
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("deposit_addresses")
            + " (id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, asset_id TEXT NOT NULL,"
            " network TEXT NOT NULL, address TEXT NOT NULL, derivation_ref TEXT,"
            " created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',"
            " verification_status TEXT NOT NULL DEFAULT 'pending', verified_at TEXT,"
            " UNIQUE (address, network),"
            " FOREIGN KEY (user_id) REFERENCES " + qi("users") + " (id),"
            " FOREIGN KEY (asset_id) REFERENCES " + qi("assets") + " (id))"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS " + qi("scanner_checkpoints")
            + " (network TEXT PRIMARY KEY, last_scanned_block INTEGER NOT NULL"
            " DEFAULT 0, best_block_hash TEXT, updated_at TEXT NOT NULL)"
        )
        self.conn.commit()

    @_synchronized
    def _ensure_columns(self) -> None:
        """Add withdrawals.user_id and withdrawals.idempotency_key.

        user_id is needed to release locked funds; idempotency_key backs
        migration 15's unique index.  Implemented as an idempotent ensure
        rather than migrations so a retry can never fail with
        "duplicate column name".
        """
        cols = [
            r[1]
            for r in self.conn.execute(
                "PRAGMA table_info(" + qi("withdrawals") + ")"
            ).fetchall()
        ]
        changed = False
        if "user_id" not in cols:
            self.conn.execute(
                "ALTER TABLE " + qi("withdrawals")
                + " ADD COLUMN user_id TEXT REFERENCES " + qi("users") + " (id)"
            )
            changed = True
        if "idempotency_key" not in cols:
            self.conn.execute(
                "ALTER TABLE " + qi("withdrawals")
                + " ADD COLUMN idempotency_key TEXT"
            )
            changed = True
        if changed:
            self.conn.commit()

    # -- persistent deposit address registry (Phase 4) --------------------

    @_synchronized
    def register_deposit_address(
        self,
        user_id: Any,
        asset_id: Any,
        network: str,
        address: str,
        derivation_ref: Optional[str] = None,
        status: str = "active",
        verification_status: str = "pending",
    ) -> dict[str, Any]:
        """Register a deposit address persistently.

        Never stores private keys.  The address/network pair is unique so the
        same deposit address cannot be registered twice on the same network.
        Returns the existing row if the address is already registered.
        """
        now = _now()
        with self._tx():
            # Idempotent: return existing registration if present.
            existing = self.conn.execute(
                "SELECT id, user_id, asset_id, network, address, derivation_ref,"
                " created_at, status, verification_status, verified_at FROM "
                + qi("deposit_addresses") + " WHERE address=? AND network=?",
                (address, network),
            ).fetchone()
            if existing:
                return {
                    "id": existing[0], "user_id": existing[1],
                    "asset_id": existing[2], "network": existing[3],
                    "address": existing[4], "derivation_ref": existing[5],
                    "created_at": existing[6], "status": existing[7],
                    "verification_status": existing[8], "verified_at": existing[9],
                }
            self.conn.execute(
                "INSERT INTO " + qi("deposit_addresses")
                + " (user_id, asset_id, network, address, derivation_ref,"
                " created_at, status, verification_status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, asset_id, network, address, derivation_ref, now,
                 status, verification_status),
            )
        row = self.conn.execute(
            "SELECT id, user_id, asset_id, network, address, derivation_ref,"
            " created_at, status, verification_status, verified_at FROM "
            + qi("deposit_addresses") + " WHERE address=? AND network=?",
            (address, network),
        ).fetchone()
        if not row:
            raise RuntimeError("deposit address insert did not persist")
        return {
            "id": row[0], "user_id": row[1], "asset_id": row[2],
            "network": row[3], "address": row[4], "derivation_ref": row[5],
            "created_at": row[6], "status": row[7],
            "verification_status": row[8], "verified_at": row[9],
        }

    @_synchronized
    def get_deposit_address(self, address: str, network: str) -> Optional[dict[str, Any]]:
        """Look up a registered deposit address by address + network."""
        row = self.conn.execute(
            "SELECT id, user_id, asset_id, network, address, derivation_ref,"
            " created_at, status, verification_status, verified_at FROM "
            + qi("deposit_addresses") + " WHERE address=? AND network=?",
            (address, network),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0], "user_id": row[1], "asset_id": row[2],
            "network": row[3], "address": row[4], "derivation_ref": row[5],
            "created_at": row[6], "status": row[7],
            "verification_status": row[8], "verified_at": row[9],
        }

    @_synchronized
    def list_deposit_addresses(
        self, network: Optional[str] = None, user_id: Optional[Any] = None
    ) -> List[dict[str, Any]]:
        """List registered deposit addresses, optionally filtered by network/user."""
        sql = (
            "SELECT id, user_id, asset_id, network, address, derivation_ref,"
            " created_at, status, verification_status, verified_at FROM "
            + qi("deposit_addresses")
        )
        params: List[Any] = []
        conditions: List[str] = []
        if network is not None:
            conditions.append("network=?")
            params.append(network)
        if user_id is not None:
            conditions.append("user_id=?")
            params.append(user_id)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY created_at"
        rows = self.conn.execute(sql, params).fetchall()
        return [
            {
                "id": r[0], "user_id": r[1], "asset_id": r[2],
                "network": r[3], "address": r[4], "derivation_ref": r[5],
                "created_at": r[6], "status": r[7],
                "verification_status": r[8], "verified_at": r[9],
            }
            for r in rows
        ]

    @_synchronized
    def set_address_verification(
        self, address: str, network: str, status: str, verified_at: Optional[str] = None
    ) -> bool:
        """Update the verification status of a registered deposit address."""
        now = verified_at or _now()
        with self._tx():
            cur = self.conn.execute(
                "UPDATE " + qi("deposit_addresses")
                + " SET verification_status=?, verified_at=? WHERE address=? AND network=?",
                (status, now, address, network),
            )
        return cur.rowcount > 0

    @_synchronized
    def set_address_status(self, address: str, network: str, status: str) -> bool:
        """Update the lifecycle status of a registered deposit address."""
        with self._tx():
            cur = self.conn.execute(
                "UPDATE " + qi("deposit_addresses")
                + " SET status=? WHERE address=? AND network=?",
                (status, address, network),
            )
        return cur.rowcount > 0

    # -- persistent scanner checkpoints (Phase 4) ------------------------

    @_synchronized
    def get_scanner_checkpoint(self, network: str) -> dict[str, Any]:
        """Return the scanner checkpoint for *network*."""
        row = self.conn.execute(
            "SELECT network, last_scanned_block, best_block_hash, updated_at FROM "
            + qi("scanner_checkpoints") + " WHERE network=?",
            (network,),
        ).fetchone()
        if not row:
            return {
                "network": network,
                "last_scanned_block": 0,
                "best_block_hash": None,
                "updated_at": None,
            }
        return {
            "network": row[0], "last_scanned_block": row[1],
            "best_block_hash": row[2], "updated_at": row[3],
        }

    @_synchronized
    def update_scanner_checkpoint(
        self, network: str, last_scanned_block: int,
        best_block_hash: Optional[str] = None,
    ) -> None:
        """Persist the scanner checkpoint for *network* atomically."""
        now = _now()
        with self._tx():
            row = self.conn.execute(
                "SELECT 1 FROM " + qi("scanner_checkpoints") + " WHERE network=?",
                (network,),
            ).fetchone()
            if row:
                self.conn.execute(
                    "UPDATE " + qi("scanner_checkpoints")
                    + " SET last_scanned_block=?, best_block_hash=?, updated_at=?"
                    + " WHERE network=?",
                    (last_scanned_block, best_block_hash, now, network),
                )
            else:
                self.conn.execute(
                    "INSERT INTO " + qi("scanner_checkpoints")
                    + " (network, last_scanned_block, best_block_hash, updated_at)"
                    + " VALUES (?, ?, ?, ?)",
                    (network, last_scanned_block, best_block_hash, now),
                )

    # -- users -------------------------------------------------------------

    @_synchronized
    def upsert_user(
        self, email: str, password_hash: str, role: str = "trader"
    ) -> dict[str, Any]:
        now = _now()
        with self._tx():
            self.conn.execute(
                "INSERT INTO " + qi("users")
                + " (email, password_hash, role, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (email) DO UPDATE SET"
                " password_hash=excluded.password_hash, role=excluded.role,"
                " updated_at=excluded.updated_at",
                (email, password_hash, role, now, now),
            )
        user = self.get_user_by_email(email)
        if user is None:
            raise RuntimeError("user upsert failed for " + email)
        return user

    @_synchronized
    def get_user_by_email(self, email: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT id, email, password_hash, role, created_at, updated_at,"
            " failed_login_attempts, locked_until FROM " + qi("users")
            + " WHERE email=?",
            (email,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0], "email": row[1], "password_hash": row[2],
            "role": row[3], "created_at": row[4], "updated_at": row[5],
            "failed_login_attempts": row[6], "locked_until": row[7],
        }

    def authenticate_user(
        self, email: str, password_hash: str
    ) -> Optional[dict[str, Any]]:
        u = self.get_user_by_email(email)
        if u is None or u["password_hash"] != password_hash:
            return None
        if u["locked_until"] and u["locked_until"] > _now():
            return None
        return u

    # -- assets ------------------------------------------------------------

    @_synchronized
    def upsert_asset(
        self,
        symbol: str,
        name: str,
        network: str,
        address_format: Optional[str] = None,
        decimals: int = 8,
        status: str = "active",
    ) -> dict[str, Any]:
        with self._tx():
            self.conn.execute(
                "INSERT INTO " + qi("assets")
                + " (symbol, name, network, address_format, decimals, status,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (symbol) DO NOTHING",
                (symbol, name, network, address_format, decimals, status, _now()),
            )
        row = self.conn.execute(
            "SELECT id, symbol, name, network, address_format, decimals, status,"
            " created_at FROM " + qi("assets") + " WHERE symbol=?",
            (symbol,),
        ).fetchone()
        if not row:
            raise RuntimeError("asset upsert failed for " + symbol)
        return {
            "id": row[0], "symbol": row[1], "name": row[2], "network": row[3],
            "address_format": row[4], "decimals": row[5], "status": row[6],
            "created_at": row[7],
        }

    # -- balances ----------------------------------------------------------

    @_synchronized
    def get_balance(self, user_id: Any, asset_id: Any) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT total, available, locked, updated_at FROM " + qi("balances")
            + " WHERE user_id=? AND asset_id=?",
            (user_id, asset_id),
        ).fetchone()
        if not row:
            return {
                "total": Decimal("0"), "available": Decimal("0"),
                "locked": Decimal("0"), "updated_at": None,
            }
        return {
            "total": Decimal(str(row[0])),
            "available": Decimal(str(row[1])),
            "locked": Decimal(str(row[2])),
            "updated_at": row[3],
        }

    @_synchronized
    def _set_balance_row(
        self,
        user_id: Any,
        asset_id: Any,
        total: Decimal,
        available: Decimal,
        locked: Decimal,
        now: str,
    ) -> None:
        # Invariant enforced in Decimal (exact) before anything is stored.
        if total < 0 or available < 0 or locked < 0:
            raise ValueError(
                "balance cannot be negative (total=%s available=%s locked=%s)"
                % (total, available, locked)
            )
        if available + locked != total:
            raise ValueError(
                "available (%s) + locked (%s) must equal total (%s)"
                % (available, locked, total)
            )
        row = self.conn.execute(
            "SELECT 1 FROM " + qi("balances")
            + " WHERE user_id=? AND asset_id=?",
            (user_id, asset_id),
        ).fetchone()
        if row:
            self.conn.execute(
                "UPDATE " + qi("balances")
                + " SET total=?, available=?, locked=?, updated_at=?"
                " WHERE user_id=? AND asset_id=?",
                (_dec_str(total), _dec_str(available), _dec_str(locked), now, user_id, asset_id),
            )
        else:
            self.conn.execute(
                "INSERT INTO " + qi("balances")
                + " (user_id, asset_id, total, available, locked, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, asset_id, _dec_str(total), _dec_str(available), _dec_str(locked), now),
            )

    @_synchronized
    def _adjust_balance(
        self,
        user_id: Any,
        asset_id: Any,
        total_delta: Any = Decimal("0"),
        available_delta: Any = Decimal("0"),
        locked_delta: Any = Decimal("0"),
    ) -> None:
        td = Decimal(str(total_delta))
        ad = Decimal(str(available_delta))
        ld = Decimal(str(locked_delta))
        cur = self.get_balance(user_id, asset_id)
        self._set_balance_row(
            user_id,
            asset_id,
            cur["total"] + td,
            cur["available"] + ad,
            cur["locked"] + ld,
            _now(),
        )

    @_synchronized
    def update_balance(
        self,
        user_id: Any,
        asset_id: Any,
        total: Any = None,
        available: Any = None,
        locked: Any = None,
    ) -> dict[str, Any]:
        """Set absolute balance values (total defaults to available+locked).

        A non-zero change of the user's total posts a balanced
        "balance_adjustment" ledger pair so liability reconciliation holds.
        """
        cur = self.get_balance(user_id, asset_id)
        a = Decimal(str(available)) if available is not None else cur["available"]
        l = Decimal(str(locked)) if locked is not None else cur["locked"]
        t = Decimal(str(total)) if total is not None else (a + l)
        delta = t - cur["total"]
        with self._tx():
            self._set_balance_row(user_id, asset_id, t, a, l, _now())
            if delta != 0:
                self._post_ledger(
                    "balance_adjustment",
                    "manual-" + str(uuid.uuid4()),
                    asset_id,
                    [
                        {
                            "user_id": user_id,
                            "amount": delta,
                            "balance_before": cur["total"],
                            "balance_after": t,
                            "description": "manual balance adjustment",
                        },
                        {
                            "user_id": None,
                            "amount": -delta,
                            "balance_before": 0,
                            "balance_after": 0,
                            "description": "adjustment clearing",
                        },
                    ],
                )
        return self.get_balance(user_id, asset_id)

    # -- ledger ------------------------------------------------------------

    @_synchronized
    def _post_ledger(
        self, tx_type: str, tx_id: Any, asset_id: Any, entries: List[dict[str, Any]]
    ) -> None:
        """Post a balanced double-entry set (must sum to exactly zero)."""
        total = Decimal("0")
        for e in entries:
            total += Decimal(str(e["amount"]))
        if total != 0:
            raise ValueError(
                "ledger entries for %s do not balance: sum=%s" % (tx_type, total)
            )
        if not entries:
            raise ValueError("ledger entries for %s is empty" % tx_type)
        now = _now()
        for e in entries:
            amount = Decimal(str(e["amount"]))
            before = Decimal(str(e.get("balance_before", 0) or 0))
            after = Decimal(str(e.get("balance_after", 0) or 0))
            self.conn.execute(
                "INSERT INTO " + qi("ledger_entries")
                + " (tx_type, tx_id, asset_id, user_id, amount, balance_before,"
                " balance_after, created_at, description)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tx_type,
                    str(tx_id),
                    asset_id,
                    e.get("user_id"),
                    _dec_str(amount),
                    _dec_str(before),
                    _dec_str(after),
                    now,
                    e.get("description"),
                ),
            )

    @_synchronized
    def list_ledger(self, tx_type: Optional[str] = None) -> List[dict[str, Any]]:
        sql = (
            "SELECT id, tx_type, tx_id, asset_id, user_id, amount,"
            " balance_before, balance_after, created_at, description FROM "
            + qi("ledger_entries")
        )
        params: List[Any] = []
        if tx_type is not None:
            sql += " WHERE tx_type=?"
            params.append(tx_type)
        sql += " ORDER BY id"
        rows = self.conn.execute(sql, params).fetchall()
        return [
            {
                "id": r[0], "tx_type": r[1], "tx_id": r[2], "asset_id": r[3],
                "user_id": r[4], "amount": Decimal(str(r[5])),
                "balance_before": Decimal(str(r[6])),
                "balance_after": Decimal(str(r[7])), "created_at": r[8],
                "description": r[9],
            }
            for r in rows
        ]

    # -- deposits ----------------------------------------------------------

    _DEPOSIT_SELECT = (
        "SELECT id, tx_id, asset_id, network, deposit_address_id, amount,"
        " confirmations_required, confirmations_achieved, status, block_height,"
        " block_hash, received_at, credited_at, reorg_noted, audit_trail FROM "
        + qi("deposits")
        + " WHERE tx_id=? AND asset_id=? AND network=?"
    )

    @staticmethod
    def _deposit_dict(row: tuple) -> dict[str, Any]:
        return {
            "id": row[0], "tx_id": row[1], "asset_id": row[2], "network": row[3],
            "deposit_address_id": row[4], "amount": Decimal(str(row[5])),
            "confirmations_required": row[6], "confirmations_achieved": row[7],
            "status": row[8], "block_height": row[9], "block_hash": row[10],
            "received_at": row[11], "credited_at": row[12],
            "reorg_noted": bool(row[13]),
            "audit_trail": json.loads(row[14] or "[]"),
        }

    @_synchronized
    def record_deposit(
        self,
        tx_id: str,
        asset_id: Any,
        network: str,
        deposit_address_id: Optional[Any],
        amount: Any,
        confirmations_required: int = 6,
    ) -> dict[str, Any]:
        """Record a deposit idempotently (no balance movement yet).

        The balance credit happens exactly once in
        update_deposit_confirmations() when the confirmation threshold is
        reached and status becomes 'confirmed'.
        """
        amount_d = Decimal(str(amount))
        if amount_d <= 0:
            raise ValueError("deposit amount must be positive")
        if confirmations_required < 0:
            raise ValueError("confirmations_required cannot be negative")
        row = self.conn.execute(
            self._DEPOSIT_SELECT, (tx_id, asset_id, network)
        ).fetchone()
        if row:
            return self._deposit_dict(row)
        now = _now()
        trail = json.dumps(
            [{"event": "deposit_recorded", "confirmations": 0, "timestamp": now}]
        )
        try:
            with self._tx():
                self.conn.execute(
                    "INSERT INTO " + qi("deposits")
                    + " (tx_id, asset_id, network, deposit_address_id, amount,"
                    " confirmations_required, confirmations_achieved, status,"
                    " received_at, audit_trail)"
                    " VALUES (?, ?, ?, ?, ?, ?, 0, 'pending', ?, ?)",
                    (
                        tx_id, asset_id, network, deposit_address_id,
                        _dec_str(amount_d), confirmations_required, now, trail,
                    ),
                )
        except sqlite3.IntegrityError:
            # Either a concurrent duplicate (UNIQUE(tx_id, asset_id, network))
            # or an FK violation; return the existing row when there is one.
            row = self.conn.execute(
                self._DEPOSIT_SELECT, (tx_id, asset_id, network)
            ).fetchone()
            if row:
                return self._deposit_dict(row)
            raise
        row = self.conn.execute(
            self._DEPOSIT_SELECT, (tx_id, asset_id, network)
        ).fetchone()
        if not row:
            raise RuntimeError("deposit insert did not persist")
        return self._deposit_dict(row)

    @_synchronized
    def update_deposit_confirmations(
        self,
        tx_id: str,
        asset_id: Any,
        network: str,
        confirmations: int,
        status: str = "pending",
        block_height: Optional[int] = None,
        block_hash: Optional[str] = None,
    ) -> dict[str, Any]:
        """Update confirmation state; credit the balance exactly once.

        Credit rule: status == 'confirmed' AND confirmations >= required AND
        deposits.credited_at IS NULL AND the deposit has an owning user.
        Repeated calls therefore never double-credit (idempotent).
        """
        confirmations = int(confirmations)
        if confirmations < 0:
            raise ValueError("confirmations cannot be negative")
        now = _now()
        credited_now = False
        with self._tx():
            row = self.conn.execute(
                "SELECT id, amount, confirmations_required, credited_at,"
                " audit_trail, deposit_address_id FROM " + qi("deposits")
                + " WHERE tx_id=? AND asset_id=? AND network=?",
                (tx_id, asset_id, network),
            ).fetchone()
            if not row:
                raise ValueError(
                    "deposit not found: %s/%s/%s" % (tx_id, asset_id, network)
                )
            dep_id, amount_raw, required, credited_at, trail_raw, addr_id = row
            trail = json.loads(trail_raw or "[]")
            trail.append(
                {
                    "event": "confirmation_update",
                    "confirmations": confirmations,
                    "timestamp": now,
                    "status": status,
                }
            )
            amount_d = Decimal(str(amount_raw))
            if status == "confirmed" and confirmations >= int(required):
                if credited_at is not None:
                    trail.append(
                        {
                            "event": "credit_skipped",
                            "reason": "already_credited",
                            "timestamp": now,
                        }
                    )
                elif addr_id is None:
                    trail.append(
                        {
                            "event": "credit_skipped",
                            "reason": "no_owning_user",
                            "timestamp": now,
                        }
                    )
                else:
                    bal_before = self.get_balance(addr_id, asset_id)
                    self._adjust_balance(
                        addr_id,
                        asset_id,
                        total_delta=amount_d,
                        available_delta=amount_d,
                    )
                    bal_after = self.get_balance(addr_id, asset_id)
                    self._post_ledger(
                        "deposit_credit",
                        dep_id,
                        asset_id,
                        [
                            {
                                "user_id": addr_id,
                                "amount": amount_d,
                                "balance_before": bal_before["total"],
                                "balance_after": bal_after["total"],
                                "description": "deposit credited to user",
                            },
                            {
                                "user_id": None,
                                "amount": -amount_d,
                                "balance_before": 0,
                                "balance_after": 0,
                                "description": "deposit clearing",
                            },
                        ],
                    )
                    credited_now = True
            cols = [
                "confirmations_achieved=?", "status=?", "audit_trail=?"
            ]
            params: List[Any] = [confirmations, status, json.dumps(trail)]
            if block_height is not None:
                cols.append("block_height=?")
                params.append(int(block_height))
            if block_hash is not None:
                cols.append("block_hash=?")
                params.append(block_hash)
            if status == "reorged":
                # Flag only: never claw back automatically; manual review.
                cols.append("reorg_noted=1")
            if credited_now:
                cols.append("credited_at=?")
                params.append(now)
            params.extend([tx_id, asset_id, network])
            self.conn.execute(
                "UPDATE " + qi("deposits") + " SET " + ", ".join(cols)
                + " WHERE tx_id=? AND asset_id=? AND network=?",
                params,
            )
        row = self.conn.execute(
            self._DEPOSIT_SELECT, (tx_id, asset_id, network)
        ).fetchone()
        if not row:
            raise RuntimeError("deposit update did not persist")
        result = self._deposit_dict(row)
        result["credited"] = credited_now
        return result

    # -- withdrawals -------------------------------------------------------

    _WITHDRAWAL_SELECT = (
        "SELECT id, tx_id, asset_id, destination_address, amount, fee,"
        " status, balance_reserved, balance_released, created_at,"
        " approved_at, signed_at, broadcast_at, confirmed_at, audit_trail,"
        " user_id, idempotency_key FROM "
    )

    @staticmethod
    def _withdrawal_dict(row: tuple) -> dict[str, Any]:
        return {
            "id": row[0], "withdrawal_id": row[0], "tx_id": row[1],
            "asset_id": _id_value(row[2]),
            "destination_address": row[3],
            "amount": _dec_str(row[4]), "fee": _dec_str(row[5]),
            "status": row[6],
            "balance_reserved": bool(row[7]),
            "balance_released": bool(row[8]),
            "created_at": row[9], "approved_at": row[10],
            "signed_at": row[11], "broadcast_at": row[12],
            "confirmed_at": row[13],
            "audit_trail": json.loads(row[14] or "[]"),
            "user_id": _id_value(row[15]),
            "idempotency_key": row[16],
        }

    @_synchronized
    def request_withdrawal(
        self,
        user_id: Any,
        asset_id: Any,
        destination_address: Optional[str],
        amount: Any,
        fee: Any = Decimal("0"),
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Reserve funds: available -> locked, and record the request.

        The whole operation is atomic: any failure (for example a NULL
        destination_address rejected by the NOT NULL constraint) rolls the
        balance movement back.  The asset must exist, be active, and the
        amount/fee must be representable at the asset's decimals.  When
        ``idempotency_key`` is given, a repeat submission returns the
        existing withdrawal (``idempotent_replay=True``) without locking
        funds a second time.
        """
        amount_d = Decimal(str(amount))
        fee_d = Decimal(str(fee))
        if not amount_d.is_finite() or amount_d <= 0:
            raise ValueError("withdrawal amount must be positive")
        if not fee_d.is_finite() or fee_d < 0:
            raise ValueError("fee cannot be negative")
        if not isinstance(destination_address, str) or not destination_address.strip():
            raise ValueError("destination_address is required")
        now = _now()
        with self._tx():
            if idempotency_key is not None:
                existing = self.conn.execute(
                    self._WITHDRAWAL_SELECT + qi("withdrawals")
                    + " WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    replay = self._withdrawal_dict(existing)
                    # The key is global: a replay only succeeds for the
                    # identical payload.  A key reused (by anyone) with a
                    # different user/asset/destination/amount/fee is a
                    # conflict, never another user's record.
                    if (
                        str(replay["user_id"]) != str(user_id)
                        or str(replay["asset_id"]) != str(asset_id)
                        or replay["destination_address"] != destination_address
                        or Decimal(replay["amount"]) != amount_d
                        or Decimal(replay["fee"]) != fee_d
                    ):
                        raise ValueError(
                            "idempotency_key already used with a different "
                            "withdrawal payload"
                        )
                    replay["idempotent_replay"] = True
                    return replay
            asset_row = self.conn.execute(
                "SELECT symbol, decimals, status FROM " + qi("assets")
                + " WHERE id=?",
                (asset_id,),
            ).fetchone()
            if not asset_row:
                raise ValueError("unknown asset: %s" % (asset_id,))
            _symbol, decimals, asset_status = asset_row
            if asset_status != "active":
                raise ValueError(
                    "asset %s is not active (status=%s)" % (_symbol, asset_status)
                )
            scale = Decimal(10) ** int(decimals)
            for label, value in (("amount", amount_d), ("fee", fee_d)):
                scaled = value * scale
                if scaled != scaled.to_integral_value():
                    raise ValueError(
                        "%s %s has more than %s decimal places for asset %s"
                        % (label, value, decimals, _symbol)
                    )
            bal = self.get_balance(user_id, asset_id)
            need = amount_d + fee_d
            if bal["available"] < need:
                raise ValueError(
                    "insufficient available balance: have %s, need %s"
                    % (bal["available"], need)
                )
            self._adjust_balance(
                user_id,
                asset_id,
                available_delta=-need,
                locked_delta=need,
            )
            trail = json.dumps(
                [
                    {
                        "event": "requested",
                        "user_id": str(user_id),
                        "amount": _dec_str(amount_d),
                        "fee": _dec_str(fee_d),
                        "timestamp": now,
                    },
                    {
                        "event": "balance_reserved",
                        "available_delta": _dec_str(-need),
                        "locked_delta": _dec_str(need),
                        "timestamp": now,
                    },
                ]
            )
            cur = self.conn.execute(
                "INSERT INTO " + qi("withdrawals")
                + " (asset_id, destination_address, amount, fee, status,"
                " balance_reserved, balance_released, created_at, audit_trail,"
                " user_id, idempotency_key)"
                " VALUES (?, ?, ?, ?, 'pending_approval', 1, 0, ?, ?, ?, ?)",
                (
                    asset_id, destination_address, _dec_str(amount_d), _dec_str(fee_d),
                    now, trail, user_id, idempotency_key,
                ),
            )
            wid = int(cur.lastrowid)
        return {
            "withdrawal_id": wid, "asset_id": asset_id, "user_id": user_id,
            "destination_address": destination_address,
            "amount": str(amount_d), "fee": str(fee_d),
            "status": "pending_approval", "balance_reserved": True,
            "idempotency_key": idempotency_key, "idempotent_replay": False,
        }

    def _require_admin(
        self,
        approver_id: Any,
        requesting_user_id: Any,
        action: str,
        authenticated_approver_id: Any = None,
    ) -> None:
        """Require an authenticated admin user other than the requester.

        ``authenticated_approver_id`` is the identity established by the
        calling service's authentication layer; it is required and must
        equal the claimed ``approver_id`` — a bare claimed ID is never
        sufficient.  Raises PermissionError when authentication is
        missing/mismatched, the approver is unknown, is not an admin
        (users.role), or is the user who requested the withdrawal
        (four-eyes principle).  Caller must hold _tx (reads are safe
        either way; the check must be atomic with the transition).
        """
        if authenticated_approver_id is None or str(
            authenticated_approver_id
        ) != str(approver_id):
            raise PermissionError(
                "authenticated admin identity required to %s withdrawals"
                % action
            )
        row = self.conn.execute(
            "SELECT id, role FROM " + qi("users") + " WHERE id=?",
            (approver_id,),
        ).fetchone()
        if not row:
            raise PermissionError(
                "approver not found: %s" % (approver_id,)
            )
        if str(row[0]) == str(requesting_user_id):
            raise PermissionError(
                "approver cannot %s their own withdrawal" % action
            )
        if row[1] != "admin":
            raise PermissionError(
                "user %s is not an admin and cannot %s withdrawals"
                % (row[0], action)
            )

    @_synchronized
    def approve_withdrawal(
        self,
        withdrawal_id: Any,
        approver_id: str,
        method: str = "admin",
        authenticated_approver_id: Any = None,
    ) -> dict[str, Any]:
        now = _now()
        with self._tx():
            row = self.conn.execute(
                "SELECT asset_id, destination_address, amount, fee, status,"
                " audit_trail, user_id FROM " + qi("withdrawals")
                + " WHERE id=?",
                (withdrawal_id,),
            ).fetchone()
            if not row:
                raise ValueError("withdrawal not found: %s" % withdrawal_id)
            asset_id, dest, amount_raw, fee_raw, status, trail_raw, user_id = row
            if status != "pending_approval":
                raise ValueError(
                    "withdrawal %s is not pending approval (status=%s)"
                    % (withdrawal_id, status)
                )
            self._require_admin(
                approver_id, user_id, "approve",
                authenticated_approver_id=authenticated_approver_id,
            )
            trail = json.loads(trail_raw or "[]")
            trail.append(
                {
                    "event": "approved", "approver_id": approver_id,
                    "method": method, "timestamp": now,
                }
            )
            trail.append(
                {
                    "event": "signed", "timestamp": now,
                    "note": "phase-2 placeholder signer; no keys touched",
                }
            )
            self.conn.execute(
                "UPDATE " + qi("withdrawals")
                + " SET status='signed', approved_at=?, signed_at=?,"
                " audit_trail=? WHERE id=?",
                (now, now, json.dumps(trail), withdrawal_id),
            )
        return {
            "withdrawal_id": withdrawal_id, "asset_id": asset_id,
            "user_id": user_id, "destination_address": dest,
            "amount": str(Decimal(str(amount_raw))),
            "fee": str(Decimal(str(fee_raw))),
            "status": "signed", "approver_id": approver_id, "method": method,
        }

    @_synchronized
    def reject_withdrawal(
        self,
        withdrawal_id: Any,
        approver_id: Any,
        reason: str = "",
        authenticated_approver_id: Any = None,
    ) -> dict[str, Any]:
        """Reject a pending/signed withdrawal and settle its reservation.

        Exactly-once: the status guard and balance_released flag are
        checked and set inside the same transaction as the release
        (locked -> available, total unchanged, no ledger entry — the
        mirror of the reservation in request_withdrawal).  A second
        rejection, or rejecting a broadcast/completed withdrawal, raises
        ValueError and moves no funds.

        Settlement when the reservation was partly/fully consumed:
        a reorg reversal deducts from the pooled locked balance, so the
        locked backing for this withdrawal may be less than its need.
        Rejection then releases only what is still locked
        (``settled = min(locked, need)``); the shortfall was already
        debited from the user's total by the reversal's ledger pair, so
        releasing it again would double-credit.  Both amounts are
        recorded in the audit trail (``released`` / ``consumed_shortfall``).
        Locked funds are pooled across reservations, so settlement is
        allocated in rejection order: rejecting this withdrawal assigns
        it the remaining backing first, and any shortfall on later
        withdrawals is likewise already reflected in their shortfalls.
        """
        now = _now()
        with self._tx():
            row = self.conn.execute(
                self._WITHDRAWAL_SELECT + qi("withdrawals") + " WHERE id=?",
                (withdrawal_id,),
            ).fetchone()
            if not row:
                raise ValueError("withdrawal not found: %s" % withdrawal_id)
            w = self._withdrawal_dict(row)
            self._require_admin(
                approver_id, w["user_id"], "reject",
                authenticated_approver_id=authenticated_approver_id,
            )
            if w["status"] not in ("pending_approval", "signed"):
                raise ValueError(
                    "withdrawal %s cannot be rejected (status=%s)"
                    % (withdrawal_id, w["status"])
                )
            if w["balance_released"]:
                raise ValueError(
                    "withdrawal %s already released" % withdrawal_id
                )
            need = Decimal(w["amount"]) + Decimal(w["fee"])
            bal = self.get_balance(w["user_id"], w["asset_id"])
            settled = min(bal["locked"], need)
            shortfall = need - settled
            if settled > 0:
                self._adjust_balance(
                    w["user_id"], w["asset_id"],
                    available_delta=settled, locked_delta=-settled,
                )
            trail = w["audit_trail"]
            trail.append(
                {
                    "event": "rejected",
                    "approver_id": str(approver_id),
                    "reason": reason,
                    "released": _dec_str(settled),
                    "consumed_shortfall": _dec_str(shortfall),
                    "timestamp": now,
                }
            )
            self.conn.execute(
                "UPDATE " + qi("withdrawals")
                + " SET status='rejected', balance_released=1, audit_trail=?"
                " WHERE id=?",
                (json.dumps(trail), withdrawal_id),
            )
        return self.get_withdrawal(withdrawal_id)

    @_synchronized
    def get_withdrawal(self, withdrawal_id: Any) -> Optional[dict[str, Any]]:
        """Return one withdrawal by id, or None."""
        row = self.conn.execute(
            self._WITHDRAWAL_SELECT + qi("withdrawals") + " WHERE id=?",
            (withdrawal_id,),
        ).fetchone()
        return self._withdrawal_dict(row) if row else None

    @_synchronized
    def list_withdrawals(
        self,
        status: Optional[str] = None,
        user_id: Any = None,
        limit: int = 100,
    ) -> List[dict[str, Any]]:
        """List withdrawals (admin queue), oldest first, optionally filtered."""
        sql = self._WITHDRAWAL_SELECT + qi("withdrawals")
        conditions: List[str] = []
        params: List[Any] = []
        if status is not None:
            conditions.append("status=?")
            params.append(status)
        if user_id is not None:
            conditions.append("user_id=?")
            params.append(user_id)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY id LIMIT ?"
        params.append(int(limit))
        rows = self.conn.execute(sql, params).fetchall()
        return [self._withdrawal_dict(r) for r in rows]

    @_synchronized
    def claim_broadcast(self, withdrawal_id: Any) -> dict[str, Any]:
        """Atomically claim a signed withdrawal for broadcast.

        Transitions ``signed -> broadcasting`` inside one transaction
        and returns the withdrawal with a fresh ``claim_token`` (also
        recorded in the audit trail).  Only the claim holder may send;
        every concurrent claim fails, so exactly one caller can ever
        reach the network send for this withdrawal.  A claimed
        withdrawal whose send outcome is unknown stays ``broadcasting``
        until reconciled — it is never silently returned to ``signed``
        for a blind resend (see ``release_broadcast_claim`` for the
        definitive-rejection path, which does return it to ``signed``).
        """
        now = _now()
        token = uuid.uuid4().hex
        with self._tx():
            row = self.conn.execute(
                self._WITHDRAWAL_SELECT + qi("withdrawals") + " WHERE id=?",
                (withdrawal_id,),
            ).fetchone()
            if not row:
                raise ValueError("withdrawal not found: %s" % withdrawal_id)
            w = self._withdrawal_dict(row)
            if w["status"] != "signed":
                raise ValueError(
                    "withdrawal %s is not signed (status=%s); "
                    "already claimed or not approvable for broadcast"
                    % (withdrawal_id, w["status"])
                )
            # Never broadcast against a reservation that no longer has
            # locked backing (e.g. consumed by a reorg reversal): the
            # send would pay out hot-wallet coins the exchange ledger
            # can no longer debit at completion.
            need = Decimal(w["amount"]) + Decimal(w["fee"])
            bal = self.get_balance(w["user_id"], w["asset_id"])
            if bal["locked"] < need:
                raise ValueError(
                    "locked balance %s below withdrawal need %s; "
                    "reservation may have been consumed (e.g. reorg "
                    "reversal) — refusing to broadcast"
                    % (bal["locked"], need)
                )
            trail = w["audit_trail"]
            trail.append(
                {
                    "event": "broadcast_claimed", "claim_token": token,
                    "timestamp": now,
                }
            )
            self.conn.execute(
                "UPDATE " + qi("withdrawals")
                + " SET status='broadcasting', audit_trail=? WHERE id=?",
                (json.dumps(trail), withdrawal_id),
            )
        claimed = self.get_withdrawal(withdrawal_id)
        claimed["claim_token"] = token
        return claimed

    @_synchronized
    def release_broadcast_claim(
        self,
        withdrawal_id: Any,
        detail: str = "",
        event: str = "broadcast_failed",
        approver_id: Any = None,
        authenticated_approver_id: Any = None,
    ) -> dict[str, Any]:
        """Release a broadcast claim back to ``signed`` (nothing was sent).

        Only for definitive non-sends (node rejection, missing
        credentials, wallet-unlock failure).  Unknown-outcome sends must
        NOT use this — they stay ``broadcasting`` for reconciliation.
        When ``approver_id`` is given (manual operator release of a
        crashed claim), admin authorization is enforced.
        """
        now = _now()
        with self._tx():
            row = self.conn.execute(
                self._WITHDRAWAL_SELECT + qi("withdrawals") + " WHERE id=?",
                (withdrawal_id,),
            ).fetchone()
            if not row:
                raise ValueError("withdrawal not found: %s" % withdrawal_id)
            w = self._withdrawal_dict(row)
            if approver_id is not None:
                self._require_admin(
                    approver_id, w["user_id"], "release",
                    authenticated_approver_id=authenticated_approver_id,
                )
            if w["status"] != "broadcasting":
                raise ValueError(
                    "withdrawal %s has no broadcast claim to release "
                    "(status=%s)" % (withdrawal_id, w["status"])
                )
            trail = w["audit_trail"]
            trail.append(
                {"event": event, "detail": detail, "timestamp": now}
            )
            self.conn.execute(
                "UPDATE " + qi("withdrawals")
                + " SET status='signed', audit_trail=? WHERE id=?",
                (json.dumps(trail), withdrawal_id),
            )
        return self.get_withdrawal(withdrawal_id)

    @_synchronized
    def record_broadcast(
        self,
        withdrawal_id: Any,
        tx_id: Any,
        claim_token: Any = None,
    ) -> dict[str, Any]:
        """Record a successful broadcast: signed/broadcasting -> broadcast.

        Stores the chain tx_id (UNIQUE(tx_id, asset_id) backstops
        duplicates) and broadcast_at.  Re-recording the same tx_id for
        an already-broadcast withdrawal is an idempotent no-op.  When a
        ``claim_token`` is supplied (the broadcast-claim holder), it
        must match the latest broadcast_claimed event — a stale claim
        whose claim was released and re-claimed cannot record.
        """
        if tx_id is None or str(tx_id) == "":
            raise ValueError("chain tx_id is required to record a broadcast")
        tx_id_str = str(tx_id)
        now = _now()
        with self._tx():
            row = self.conn.execute(
                self._WITHDRAWAL_SELECT + qi("withdrawals") + " WHERE id=?",
                (withdrawal_id,),
            ).fetchone()
            if not row:
                raise ValueError("withdrawal not found: %s" % withdrawal_id)
            w = self._withdrawal_dict(row)
            if w["status"] == "broadcast" and w["tx_id"] == tx_id_str:
                return w
            if w["status"] not in ("signed", "broadcasting"):
                raise ValueError(
                    "withdrawal %s is not signed (status=%s)"
                    % (withdrawal_id, w["status"])
                )
            if w["status"] == "broadcasting" and claim_token is not None:
                latest_claim = None
                for event in reversed(w["audit_trail"]):
                    if event.get("event") == "broadcast_claimed":
                        latest_claim = event.get("claim_token")
                        break
                if latest_claim != str(claim_token):
                    raise ValueError(
                        "stale broadcast claim for withdrawal %s"
                        % (withdrawal_id,)
                    )
            trail = w["audit_trail"]
            trail.append(
                {"event": "broadcast", "tx_id": tx_id_str, "timestamp": now}
            )
            self.conn.execute(
                "UPDATE " + qi("withdrawals")
                + " SET status='broadcast', broadcast_at=?, tx_id=?,"
                " audit_trail=? WHERE id=?",
                (now, tx_id_str, json.dumps(trail), withdrawal_id),
            )
        return self.get_withdrawal(withdrawal_id)

    def _append_withdrawal_audit(
        self, withdrawal_id: Any, event: dict[str, Any]
    ) -> dict[str, Any]:
        """Append an audit event to a signed/broadcasting withdrawal."""
        with self._tx():
            row = self.conn.execute(
                self._WITHDRAWAL_SELECT + qi("withdrawals") + " WHERE id=?",
                (withdrawal_id,),
            ).fetchone()
            if not row:
                raise ValueError("withdrawal not found: %s" % withdrawal_id)
            w = self._withdrawal_dict(row)
            if w["status"] not in ("signed", "broadcasting"):
                raise ValueError(
                    "withdrawal %s is not signed (status=%s)"
                    % (withdrawal_id, w["status"])
                )
            trail = w["audit_trail"]
            trail.append(event)
            self.conn.execute(
                "UPDATE " + qi("withdrawals") + " SET audit_trail=?"
                " WHERE id=?",
                (json.dumps(trail), withdrawal_id),
            )
        return self.get_withdrawal(withdrawal_id)

    @_synchronized
    def mark_broadcast_unknown(
        self, withdrawal_id: Any, detail: str = ""
    ) -> dict[str, Any]:
        """Record that a broadcast attempt had an unknown outcome.

        Status stays ``signed``/``broadcasting`` and funds stay locked: the caller must
        reconcile (e.g. by txid lookup) before any resend — a blind
        resend could double-pay.
        """
        return self._append_withdrawal_audit(
            withdrawal_id,
            {
                "event": "broadcast_unknown", "detail": detail,
                "timestamp": _now(),
            },
        )

    @_synchronized
    def record_broadcast_failure(
        self, withdrawal_id: Any, detail: str = ""
    ) -> dict[str, Any]:
        """Record a definitive broadcast rejection by the node.

        Status stays ``signed`` and funds stay locked; an operator may
        fix the cause and explicitly retry the broadcast.
        """
        return self._append_withdrawal_audit(
            withdrawal_id,
            {
                "event": "broadcast_failed", "detail": detail,
                "timestamp": _now(),
            },
        )

    @_synchronized
    def complete_withdrawal(
        self, withdrawal_id: Any, tx_id: Optional[str] = None
    ) -> dict[str, Any]:
        """Release the lock, debit the user's total, post the ledger pair.

        Verified completion only: the withdrawal must have been
        broadcast (record_broadcast) and the supplied chain tx_id must
        match the recorded one.
        """
        if tx_id is None or str(tx_id) == "":
            raise ValueError("chain tx_id is required to complete a withdrawal")
        tx_id_str = str(tx_id)
        now = _now()
        with self._tx():
            row = self.conn.execute(
                "SELECT asset_id, destination_address, amount, fee, status,"
                " balance_released, audit_trail, user_id, tx_id"
                " FROM " + qi("withdrawals")
                + " WHERE id=?",
                (withdrawal_id,),
            ).fetchone()
            if not row:
                raise ValueError("withdrawal not found: %s" % withdrawal_id)
            (asset_id, dest, amount_raw, fee_raw, status, released, trail_raw,
             user_id, recorded_tx_id) = row
            if released:
                raise ValueError(
                    "withdrawal %s already completed" % withdrawal_id
                )
            if status != "broadcast":
                raise ValueError(
                    "withdrawal %s not broadcast (status=%s)"
                    % (withdrawal_id, status)
                )
            if recorded_tx_id is not None and str(recorded_tx_id) != tx_id_str:
                raise ValueError(
                    "tx_id %s does not match recorded broadcast tx_id %s"
                    % (tx_id_str, recorded_tx_id)
                )
            if user_id is None:
                raise ValueError(
                    "withdrawal %s has no owning user recorded"
                    % withdrawal_id
                )
            amount_d = Decimal(str(amount_raw))
            fee_d = Decimal(str(fee_raw))
            need = amount_d + fee_d
            bal_before = self.get_balance(user_id, asset_id)
            if bal_before["locked"] < need:
                raise ValueError(
                    "locked balance %s below withdrawal need %s"
                    % (bal_before["locked"], need)
                )
            self._adjust_balance(
                user_id, asset_id, total_delta=-need, locked_delta=-need
            )
            bal_after = self.get_balance(user_id, asset_id)
            self._post_ledger(
                "withdrawal_completion",
                withdrawal_id,
                asset_id,
                [
                    {
                        "user_id": user_id,
                        "amount": -need,
                        "balance_before": bal_before["total"],
                        "balance_after": bal_after["total"],
                        "description": "withdrawal principal+fee debited",
                    },
                    {
                        "user_id": None,
                        "amount": need,
                        "balance_before": 0,
                        "balance_after": 0,
                        "description": "withdrawal clearing",
                    },
                ],
            )
            trail = json.loads(trail_raw or "[]")
            trail.append(
                {
                    "event": "completed", "timestamp": now,
                    "chain_tx_id": tx_id_str,
                }
            )
            self.conn.execute(
                "UPDATE " + qi("withdrawals")
                + " SET status='completed', confirmed_at=?,"
                " balance_released=1, tx_id=?,"
                " audit_trail=? WHERE id=?",
                (
                    now, tx_id_str,
                    json.dumps(trail), withdrawal_id,
                ),
            )
        return {
            "withdrawal_id": withdrawal_id, "status": "completed",
            "asset_id": asset_id, "user_id": user_id,
            "destination_address": dest, "amount": str(amount_d),
            "fee": str(fee_d), "chain_tx_id": tx_id_str, "released": str(need),
        }

    # -- orders and trades -------------------------------------------------

    @_synchronized
    def create_order(
        self,
        user_id: Any,
        asset_pair: str,
        side: str,
        order_type: str,
        price: Any = None,
        quantity: Any = None,
    ) -> dict[str, Any]:
        if side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        if order_type not in ("limit", "market"):
            raise ValueError("order_type must be 'limit' or 'market'")
        qty = Decimal(str(quantity)) if quantity is not None else Decimal("0")
        if qty <= 0:
            raise ValueError("quantity must be positive")
        px: Optional[Decimal] = None
        if order_type == "limit":
            if price is None:
                raise ValueError("limit orders require a price")
            px = Decimal(str(price))
            if px <= 0:
                raise ValueError("price must be positive")
        now = _now()
        with self._tx():
            cur = self.conn.execute(
                "INSERT INTO " + qi("orders")
                + " (user_id, asset_pair, side, order_type, price, quantity,"
                " filled_quantity, remaining_quantity, status, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                (
                    user_id, asset_pair, side, order_type,
                    None if px is None else _dec_str(px), _dec_str(qty), "0", _dec_str(qty),
                    now, now,
                ),
            )
            oid = int(cur.lastrowid)
        return {
            "order_id": oid, "user_id": user_id, "asset_pair": asset_pair,
            "side": side, "order_type": order_type,
            "price": None if px is None else str(px), "quantity": str(qty),
            "filled_quantity": "0", "remaining_quantity": str(qty),
            "status": "open", "created_at": now,
        }

    @_synchronized
    def match_order(
        self, buy_order_id: Any, sell_order_id: Any, price: Any, quantity: Any
    ) -> dict[str, Any]:
        """Execute a trade: move balances on both legs and post both pairs.

        Buyer pays quote and receives base; seller receives quote and pays
        base. Each asset leg is its own balanced double-entry pair.
        """
        px = Decimal(str(price))
        qty = Decimal(str(quantity))
        if px <= 0:
            raise ValueError("price must be positive")
        if qty <= 0:
            raise ValueError("quantity must be positive")
        now = _now()
        order_sql = (
            "SELECT id, user_id, asset_pair, side, order_type,"
            " filled_quantity, remaining_quantity, status FROM "
            + qi("orders") + " WHERE id=?"
        )
        with self._tx():
            buy = self.conn.execute(order_sql, (buy_order_id,)).fetchone()
            sell = self.conn.execute(order_sql, (sell_order_id,)).fetchone()
            if not buy or not sell:
                raise ValueError("order not found")
            if buy[3] != "buy" or sell[3] != "sell":
                raise ValueError(
                    "match requires a buy order and a sell order"
                    " (got %s / %s)" % (buy[3], sell[3])
                )
            if buy[2] != sell[2]:
                raise ValueError(
                    "asset pair mismatch: %s vs %s" % (buy[2], sell[2])
                )
            if Decimal(str(buy[6])) < qty:
                raise ValueError(
                    "buy order remaining quantity %s < %s" % (buy[6], qty)
                )
            if Decimal(str(sell[6])) < qty:
                raise ValueError(
                    "sell order remaining quantity %s < %s" % (sell[6], qty)
                )
            asset_pair = buy[2]
            parts = asset_pair.split("/")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ValueError(
                    "asset_pair must look like BASE/QUOTE, got %r" % asset_pair
                )
            base_sym, quote_sym = parts[0], parts[1]
            base_row = self.conn.execute(
                "SELECT id FROM " + qi("assets") + " WHERE symbol=?",
                (base_sym,),
            ).fetchone()
            quote_row = self.conn.execute(
                "SELECT id FROM " + qi("assets") + " WHERE symbol=?",
                (quote_sym,),
            ).fetchone()
            if not base_row:
                raise ValueError("unknown base asset: " + base_sym)
            if not quote_row:
                raise ValueError("unknown quote asset: " + quote_sym)
            base_id = base_row[0]
            quote_id = quote_row[0]
            buyer_id = buy[1]
            seller_id = sell[1]
            # Self-trade prevention, parity with the matching engine
            # (_match_orders_for_pair): the same user must never be on
            # both sides of an executed trade.  TEXT-affinity ids are
            # compared as strings, as elsewhere.
            if str(buyer_id) == str(seller_id):
                raise ValueError(
                    "self-trade prevented: buyer and seller are the same user"
                )
            quote_total = px * qty
            if self.get_balance(buyer_id, quote_id)["available"] < quote_total:
                raise ValueError(
                    "buyer has insufficient quote balance for %s" % quote_total
                )
            if self.get_balance(seller_id, base_id)["available"] < qty:
                raise ValueError(
                    "seller has insufficient base balance for %s" % qty
                )
            b_buyer_q = self.get_balance(buyer_id, quote_id)
            b_buyer_b = self.get_balance(buyer_id, base_id)
            b_seller_b = self.get_balance(seller_id, base_id)
            b_seller_q = self.get_balance(seller_id, quote_id)
            self._adjust_balance(
                buyer_id, quote_id,
                total_delta=-quote_total, available_delta=-quote_total,
            )
            self._adjust_balance(
                buyer_id, base_id,
                total_delta=qty, available_delta=qty,
            )
            self._adjust_balance(
                seller_id, base_id,
                total_delta=-qty, available_delta=-qty,
            )
            self._adjust_balance(
                seller_id, quote_id,
                total_delta=quote_total, available_delta=quote_total,
            )
            # Absolute Decimal updates (money columns are TEXT; SQL
            # arithmetic on them would fall back to float).
            for oid, orow in ((buy_order_id, buy), (sell_order_id, sell)):
                filled_new = Decimal(str(orow[5])) + qty
                remaining_new = Decimal(str(orow[6])) - qty
                ostatus = "filled" if remaining_new <= 0 else orow[7]
                self.conn.execute(
                    "UPDATE " + qi("orders")
                    + " SET filled_quantity = ?,"
                    " remaining_quantity = ?, status = ?, updated_at = ?"
                    " WHERE id = ?",
                    (_dec_str(filled_new), _dec_str(remaining_new),
                     ostatus, now, oid),
                )
            cur = self.conn.execute(
                "INSERT INTO " + qi("trades")
                + " (buy_order_id, sell_order_id, asset_pair, price, quantity,"
                " buyer_id, seller_id, created_at, side)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'match')",
                (
                    buy_order_id, sell_order_id, asset_pair, _dec_str(px), _dec_str(qty),
                    buyer_id, seller_id, now,
                ),
            )
            tid = int(cur.lastrowid)
            self._post_ledger(
                "trade_quote",
                tid,
                quote_id,
                [
                    {
                        "user_id": buyer_id,
                        "amount": -quote_total,
                        "balance_before": b_buyer_q["total"],
                        "balance_after": self.get_balance(
                            buyer_id, quote_id
                        )["total"],
                        "description": "buyer pays quote",
                    },
                    {
                        "user_id": seller_id,
                        "amount": quote_total,
                        "balance_before": b_seller_q["total"],
                        "balance_after": self.get_balance(
                            seller_id, quote_id
                        )["total"],
                        "description": "seller receives quote",
                    },
                ],
            )
            self._post_ledger(
                "trade_base",
                tid,
                base_id,
                [
                    {
                        "user_id": seller_id,
                        "amount": -qty,
                        "balance_before": b_seller_b["total"],
                        "balance_after": self.get_balance(
                            seller_id, base_id
                        )["total"],
                        "description": "seller delivers base",
                    },
                    {
                        "user_id": buyer_id,
                        "amount": qty,
                        "balance_before": b_buyer_b["total"],
                        "balance_after": self.get_balance(
                            buyer_id, base_id
                        )["total"],
                        "description": "buyer receives base",
                    },
                ],
            )
        return {
            "trade_id": tid, "buy_order_id": buy_order_id,
            "sell_order_id": sell_order_id, "asset_pair": asset_pair,
            "price": _dec_str(px), "quantity": _dec_str(qty),
            "quote_amount": _dec_str(quote_total),
            "buyer_id": _id_value(buyer_id),
            "seller_id": _id_value(seller_id),
        }

    # -- trading engine (Phase 5) ------------------------------------------

    @_synchronized
    def upsert_trading_pair(
        self,
        base_symbol: str,
        quote_symbol: str,
        status: str = "active",
        fee_tier: str = "standard",
        fee_rate: Any = Decimal("0.002"),
        min_order_size: Any = Decimal("0.00000001"),
        price_precision: int = 8,
        quantity_precision: int = 8,
    ) -> dict[str, Any]:
        """Register or update a trading pair.

        The asset_pair is derived as BASE/QUOTE (e.g. BOUND/BTC).
        Idempotent: re-upserting the same pair updates its configuration.
        """
        base_row = self.conn.execute(
            "SELECT id FROM " + qi("assets") + " WHERE symbol=?", (base_symbol,)
        ).fetchone()
        quote_row = self.conn.execute(
            "SELECT id FROM " + qi("assets") + " WHERE symbol=?", (quote_symbol,)
        ).fetchone()
        if not base_row:
            raise ValueError("unknown base asset: " + base_symbol)
        if not quote_row:
            raise ValueError("unknown quote asset: " + quote_symbol)
        if base_row[0] == quote_row[0]:
            raise ValueError("base and quote assets must differ")

        asset_pair = base_symbol + "/" + quote_symbol
        fee_rate_d = Decimal(str(fee_rate))
        min_size_d = Decimal(str(min_order_size))
        if fee_rate_d < 0:
            raise ValueError("fee_rate cannot be negative")
        if min_size_d <= 0:
            raise ValueError("min_order_size must be positive")
        now = _now()
        with self._tx():
            self.conn.execute(
                "INSERT INTO " + qi("trading_pairs")
                + " (base_asset_id, quote_asset_id, asset_pair, status,"
                " fee_tier, fee_rate, min_order_size, price_precision,"
                " quantity_precision, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (asset_pair) DO UPDATE SET"
                " base_asset_id=excluded.base_asset_id,"
                " quote_asset_id=excluded.quote_asset_id,"
                " status=excluded.status, fee_tier=excluded.fee_tier,"
                " fee_rate=excluded.fee_rate, min_order_size=excluded.min_order_size,"
                " price_precision=excluded.price_precision,"
                " quantity_precision=excluded.quantity_precision",
                (
                    base_row[0], quote_row[0], asset_pair, status, fee_tier,
                    _dec_str(fee_rate_d), _dec_str(min_size_d), price_precision,
                    quantity_precision, now,
                ),
            )
        return self.get_trading_pair(asset_pair)

    @_synchronized
    def get_trading_pair(self, asset_pair: str) -> Optional[dict[str, Any]]:
        """Return a trading pair configuration by asset_pair (e.g. BOUND/BTC)."""
        row = self.conn.execute(
            "SELECT id, base_asset_id, quote_asset_id, asset_pair, status,"
            " fee_tier, fee_rate, min_order_size, price_precision,"
            " quantity_precision, created_at FROM " + qi("trading_pairs")
            + " WHERE asset_pair=?",
            (asset_pair,),
        ).fetchone()
        if not row:
            return None
        base = self.conn.execute(
            "SELECT symbol FROM " + qi("assets") + " WHERE id=?", (row[1],)
        ).fetchone()
        quote = self.conn.execute(
            "SELECT symbol FROM " + qi("assets") + " WHERE id=?", (row[2],)
        ).fetchone()
        return {
            "id": row[0], "base_asset_id": row[1], "quote_asset_id": row[2],
            "asset_pair": row[3], "base_symbol": base[0] if base else None,
            "quote_symbol": quote[0] if quote else None, "status": row[4],
            "fee_tier": row[5], "fee_rate": Decimal(str(row[6])),
            "min_order_size": Decimal(str(row[7])),
            "price_precision": row[8], "quantity_precision": row[9],
            "created_at": row[10],
        }

    @_synchronized
    def get_trading_pairs(
        self, status: Optional[str] = None
    ) -> List[dict[str, Any]]:
        """List all trading pairs, optionally filtered by status."""
        sql = (
            "SELECT id, base_asset_id, quote_asset_id, asset_pair, status,"
            " fee_tier, fee_rate, min_order_size, price_precision,"
            " quantity_precision, created_at FROM " + qi("trading_pairs")
        )
        params: List[Any] = []
        if status is not None:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY asset_pair"
        rows = self.conn.execute(sql, params).fetchall()
        result: List[dict[str, Any]] = []
        for row in rows:
            base = self.conn.execute(
                "SELECT symbol FROM " + qi("assets") + " WHERE id=?", (row[1],)
            ).fetchone()
            quote = self.conn.execute(
                "SELECT symbol FROM " + qi("assets") + " WHERE id=?", (row[2],)
            ).fetchone()
            result.append({
                "id": row[0], "base_asset_id": row[1], "quote_asset_id": row[2],
                "asset_pair": row[3], "base_symbol": base[0] if base else None,
                "quote_symbol": quote[0] if quote else None, "status": row[4],
                "fee_tier": row[5], "fee_rate": Decimal(str(row[6])),
                "min_order_size": Decimal(str(row[7])),
                "price_precision": row[8], "quantity_precision": row[9],
                "created_at": row[10],
            })
        return result

    @_synchronized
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

        For limit orders, the required funds are locked (available -> locked)
        immediately. For market orders, funds are locked during matching.

        After insertion, the order is immediately matched against the resting
        book (price-time priority).  Any unmatched limit order remainder stays
        as a resting order; any unmatched market order remainder is rejected.

        Returns the order dict plus any trades executed.
        """
        pair = self.get_trading_pair(asset_pair)
        if not pair:
            raise ValueError("unknown or inactive trading pair: " + asset_pair)
        if pair["status"] != "active":
            raise ValueError("trading pair is not active: " + asset_pair)

        if side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        if order_type not in ("limit", "market"):
            raise ValueError("order_type must be 'limit' or 'market'")

        qty = Decimal(str(quantity)) if quantity is not None else Decimal("0")
        if qty <= 0:
            raise ValueError("quantity must be positive")
        min_size = pair["min_order_size"]
        if qty < min_size:
            raise ValueError(
                "quantity %s below minimum order size %s" % (qty, min_size)
            )

        # Quantize price and quantity to configured precision.
        px: Optional[Decimal] = None
        if order_type == "limit":
            if price is None:
                raise ValueError("limit orders require a price")
            px = Decimal(str(price))
            if px <= 0:
                raise ValueError("price must be positive")
            px = px.quantize(
                Decimal("1." + "0" * pair["price_precision"])
            )
        qty = qty.quantize(
            Decimal("1." + "0" * pair["quantity_precision"])
        )

        base_id = pair["base_asset_id"]
        quote_id = pair["quote_asset_id"]
        now = _now()

        # Lock + insert + match atomically in one BEGIN IMMEDIATE
        # transaction (nested calls use SAVEPOINTs via _tx).  Any failure
        # -- insufficient funds, a matching error -- rolls the whole
        # placement back: no locked funds, no orphan order.
        with self._tx():
            # Pre-validate and lock funds for limit orders.
            if order_type == "limit":
                assert px is not None
                if side == "buy":
                    # Buyer locks quote currency: price * quantity
                    needed = px * qty
                    bal = self.get_balance(user_id, quote_id)
                    if bal["available"] < needed:
                        raise ValueError(
                            "insufficient available quote balance: have %s, need %s"
                            % (bal["available"], needed)
                        )
                    self._adjust_balance(
                        user_id, quote_id,
                        available_delta=-needed, locked_delta=needed,
                    )
                else:
                    # Seller locks base currency: quantity
                    bal = self.get_balance(user_id, base_id)
                    if bal["available"] < qty:
                        raise ValueError(
                            "insufficient available base balance: have %s, need %s"
                            % (bal["available"], qty)
                        )
                    self._adjust_balance(
                        user_id, base_id,
                        available_delta=-qty, locked_delta=qty,
                    )

            # Insert the order.
            cur = self.conn.execute(
                "INSERT INTO " + qi("orders")
                + " (user_id, asset_pair, side, order_type, price, quantity,"
                " filled_quantity, remaining_quantity, status, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                (
                    user_id, asset_pair, side, order_type,
                    None if px is None else _dec_str(px), _dec_str(qty), "0", _dec_str(qty),
                    now, now,
                ),
            )
            order_id = int(cur.lastrowid)

            # Match immediately against the book (both limit and market
            # orders).  For limit orders, only prices at or better than
            # the limit will match.
            match_result = self._match_orders_for_pair(
                asset_pair, taker_order_id=order_id, taker_user_id=user_id,
                taker_side=side, taker_qty=qty, taker_order_type=order_type,
                taker_price=px,
            )
            trades_executed = match_result["trades"]

            # Re-fetch the order to get updated status after matching.
            order_row = self.get_order(order_id)

        return {
            "order_id": order_id, "user_id": user_id,
            "asset_pair": asset_pair, "side": side, "order_type": order_type,
            "price": None if px is None else str(px),
            "quantity": str(qty),
            "filled_quantity": _dec_str(order_row["filled_quantity"]),
            "remaining_quantity": _dec_str(order_row["remaining_quantity"]),
            "status": order_row["status"],
            "created_at": order_row["created_at"],
            "trades": trades_executed,
            "taker_status": match_result["taker_status"],
            "taker_filled": match_result["taker_filled"],
            "taker_remaining": match_result["taker_remaining"],
        }

    @_synchronized
    def cancel_order(
        self, order_id: Any, user_id: Any
    ) -> dict[str, Any]:
        """Cancel an open order and release any locked funds.

        Only the order's owner may cancel it.
        """
        now = _now()
        with self._tx():
            row = self.conn.execute(
                "SELECT id, user_id, asset_pair, side, order_type, price,"
                " quantity, filled_quantity, remaining_quantity, status"
                + " FROM " + qi("orders") + " WHERE id=?",
                (order_id,),
            ).fetchone()
            if not row:
                raise ValueError("order not found: %s" % order_id)
            (
                oid, uid, apair, side, otype, price_raw, qty_raw,
                filled_raw, remaining_raw, status,
            ) = row
            # orders.user_id has TEXT affinity, so ids come back as text
            # even when they were inserted as ints; compare as strings.
            if str(uid) != str(user_id):
                raise ValueError(
                    "order %s belongs to another user" % order_id
                )
            if status != "open":
                raise ValueError(
                    "order %s is not open (status=%s)" % (order_id, status)
                )

            # Release locked funds.
            pair = self.get_trading_pair(apair)
            base_id = pair["base_asset_id"]
            quote_id = pair["quote_asset_id"]
            remaining = Decimal(str(remaining_raw))
            if otype == "limit":
                assert price_raw is not None
                px = Decimal(str(price_raw))
                if side == "buy":
                    # Release locked quote: price * remaining
                    locked_qty = px * remaining
                    self._adjust_balance(
                        uid, quote_id,
                        available_delta=locked_qty, locked_delta=-locked_qty,
                    )
                else:
                    # Release locked base: remaining
                    self._adjust_balance(
                        uid, base_id,
                        available_delta=remaining, locked_delta=-remaining,
                    )

            self.conn.execute(
                "UPDATE " + qi("orders")
                + " SET status='cancelled', updated_at=?,"
                " remaining_quantity=0 WHERE id=?",
                (now, order_id),
            )
            self._post_ledger(
                "order_cancelled",
                order_id,
                base_id,
                [
                    {
                        "user_id": uid,
                        "amount": Decimal("0"),
                        "balance_before": self.get_balance(uid, base_id)["total"],
                        "balance_after": self.get_balance(uid, base_id)["total"],
                        "description": "order cancelled, locked funds released",
                    },
                ],
            )
        return {
            "order_id": order_id, "status": "cancelled",
            "asset_pair": apair, "side": side, "user_id": _id_value(uid),
        }

    @_synchronized
    def get_order(
        self, order_id: Any
    ) -> Optional[dict[str, Any]]:
        """Return an order by id."""
        row = self.conn.execute(
            "SELECT id, user_id, asset_pair, side, order_type, price, quantity,"
            " filled_quantity, remaining_quantity, status, created_at, updated_at"
            + " FROM " + qi("orders") + " WHERE id=?",
            (order_id,),
        ).fetchone()
        if not row:
            return None
        return _order_row_dict(row)

    @_synchronized
    def get_order_book(
        self, asset_pair: str, depth: int = 50
    ) -> dict[str, Any]:
        """Return the order book (bids and asks) for a trading pair.

        Bids are sorted by price descending (best bid first).
        Asks are sorted by price ascending (best ask first).
        Only open orders are included.
        """
        pair = self.get_trading_pair(asset_pair)
        if not pair:
            raise ValueError("unknown trading pair: " + asset_pair)

        # Aggregate by price level in Decimal (Python), not SQL SUM():
        # money columns are exact-decimal TEXT (migration 14), where SQL
        # ordering/aggregation would fall back to float arithmetic and
        # lexicographic text ordering.
        def _levels(side: str, reverse: bool) -> List[dict[str, Any]]:
            rows = self.conn.execute(
                "SELECT price, remaining_quantity FROM " + qi("orders")
                + " WHERE asset_pair=? AND side=? AND status='open'",
                (asset_pair, side),
            ).fetchall()
            totals: dict[Decimal, Decimal] = {}
            counts: dict[Decimal, int] = {}
            for price_raw, qty_raw in rows:
                if price_raw is None:
                    continue
                remaining_qty = Decimal(str(qty_raw))
                if remaining_qty <= 0:
                    continue
                price_d = Decimal(str(price_raw))
                totals[price_d] = totals.get(price_d, Decimal("0")) + remaining_qty
                counts[price_d] = counts.get(price_d, 0) + 1
            levels = [
                {
                    "price": _dec_str(price_d),
                    "total_quantity": _dec_str(totals[price_d]),
                    "order_count": counts[price_d],
                }
                for price_d in sorted(totals, reverse=reverse)
            ]
            return levels[: int(depth)]

        bids = _levels("buy", reverse=True)
        asks = _levels("sell", reverse=False)

        best_bid = bids[0]["price"] if bids else None
        best_ask = asks[0]["price"] if asks else None
        spread = None
        if best_bid is not None and best_ask is not None:
            spread = Decimal(str(best_ask)) - Decimal(str(best_bid))

        return {
            "asset_pair": asset_pair,
            "bids": bids,
            "asks": asks,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "spread": _dec_str(spread) if spread is not None else None,
            "depth": depth,
        }

    @_synchronized
    def get_recent_trades(
        self, asset_pair: str, limit: int = 100
    ) -> List[dict[str, Any]]:
        """Return recent trades for a trading pair, most recent first."""
        rows = self.conn.execute(
            "SELECT id, buy_order_id, sell_order_id, asset_pair, price, quantity,"
            " buyer_id, seller_id, created_at, side FROM " + qi("trades")
            + " WHERE asset_pair=?" + " ORDER BY created_at DESC, id DESC LIMIT ?",
            (asset_pair, int(limit)),
        ).fetchall()
        return [
            {
                "id": r[0], "buy_order_id": r[1], "sell_order_id": r[2],
                "asset_pair": r[3], "price": _dec_str(r[4]),
                "quantity": _dec_str(r[5]),
                "buyer_id": _id_value(r[6]), "seller_id": _id_value(r[7]),
                "created_at": r[8], "side": r[9],
            }
            for r in rows
        ]

    @_synchronized
    def get_user_orders(
        self, user_id: Any, status: Optional[str] = None,
        asset_pair: Optional[str] = None,
    ) -> List[dict[str, Any]]:
        """Return orders for a user, optionally filtered by status/pair."""
        sql = (
            "SELECT id, user_id, asset_pair, side, order_type, price, quantity,"
            " filled_quantity, remaining_quantity, status, created_at, updated_at"
            + " FROM " + qi("orders") + " WHERE user_id=?"
        )
        params: List[Any] = [user_id]
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        if asset_pair is not None:
            sql += " AND asset_pair=?"
            params.append(asset_pair)
        sql += " ORDER BY created_at DESC, id DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [_order_row_dict(r) for r in rows]

    @_synchronized
    def get_user_trades(
        self, user_id: Any, asset_pair: Optional[str] = None,
    ) -> List[dict[str, Any]]:
        """Return trades for a user (as buyer or seller)."""
        sql = (
            "SELECT id, buy_order_id, sell_order_id, asset_pair, price, quantity,"
            " buyer_id, seller_id, created_at, side FROM " + qi("trades")
            + " WHERE buyer_id=? OR seller_id=?"
        )
        params: List[Any] = [user_id, user_id]
        if asset_pair is not None:
            sql += " AND asset_pair=?"
            params.append(asset_pair)
        sql += " ORDER BY created_at DESC, id DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [
            {
                "id": r[0], "buy_order_id": r[1], "sell_order_id": r[2],
                "asset_pair": r[3], "price": _dec_str(r[4]),
                "quantity": _dec_str(r[5]),
                "buyer_id": _id_value(r[6]), "seller_id": _id_value(r[7]),
                "created_at": r[8], "side": r[9],
            }
            for r in rows
        ]

    @_synchronized
    def _match_orders_for_pair(
        self,
        asset_pair: str,
        taker_order_id: Any,
        taker_user_id: Any,
        taker_side: str,
        taker_qty: Decimal,
        taker_order_type: str = "limit",
        taker_price: Optional[Decimal] = None,
    ) -> dict[str, Any]:
        """Internal matching engine: match a taker order against resting orders.

        Price-time priority: best price first, then earliest created_at.
        Self-trading is prevented (taker cannot match own orders).
        All balance movements and ledger entries are atomic.

        For limit orders, funds are pre-locked at order placement and consumed
        here; a taker limit buy filled below its limit price immediately
        releases the price-improvement surplus for the filled quantity, so
        locked quote always equals limit price * remaining quantity.  For
        market orders, available funds are locked on-the-fly per fill and
        consumed by that fill; any unmatched remainder is cancelled
        (rejected), never left resting as an unmatchable open order.
        """
        pair = self.get_trading_pair(asset_pair)
        base_id = pair["base_asset_id"]
        quote_id = pair["quote_asset_id"]
        fee_rate = pair["fee_rate"]
        now = _now()

        # Determine resting side (opposite of taker).
        resting_side = "sell" if taker_side == "buy" else "buy"

        # Fetch resting orders; price-time priority ordering is applied
        # in Python Decimal below (money columns are exact-decimal TEXT,
        # where SQL ORDER BY would sort lexicographically and `> 0`
        # comparisons would use SQLite type ordering, not numeric).
        order_sql = (
            "SELECT id, user_id, price, filled_quantity,"
            " remaining_quantity, created_at"
            + " FROM " + qi("orders")
            + " WHERE asset_pair=? AND side=? AND status='open'"
        )

        remaining = taker_qty
        trades: List[dict[str, Any]] = []
        taker_filled = Decimal("0")

        # Track funds *currently held* locked by this matching call (for
        # market orders): incremented when a fill locks funds and
        # decremented when that fill consumes them, so the post-loop
        # release can never release already-spent funds a second time.
        taker_locked_quote = Decimal("0")
        taker_locked_base = Decimal("0")

        with self._tx():
            resting_rows = self.conn.execute(
                order_sql, (asset_pair, resting_side)
            ).fetchall()
            # Price-time priority in Decimal: best price first (lowest
            # ask / highest bid), then earliest created_at, then id.
            resting_rows = [
                r for r in resting_rows
                if r[2] is not None and Decimal(str(r[4])) > 0
            ]
            if resting_side == "sell":
                resting_rows.sort(
                    key=lambda r: (Decimal(str(r[2])), r[5], r[0])
                )
            else:
                resting_rows.sort(
                    key=lambda r: (-Decimal(str(r[2])), r[5], r[0])
                )

            for (
                resting_id, resting_user_id, resting_price_raw,
                resting_filled_raw, resting_remaining_raw,
                resting_created_at,
            ) in resting_rows:
                if remaining <= 0:
                    break
                # Prevent self-trading.  (TEXT-affinity user ids: compare
                # as strings, as in cancel_order.)
                if str(resting_user_id) == str(taker_user_id):
                    continue

                resting_price = Decimal(str(resting_price_raw))
                resting_remaining = Decimal(str(resting_remaining_raw))

                # Price compatibility check for limit orders.
                if taker_order_type == "limit" and taker_price is not None:
                    if taker_side == "buy" and resting_price > taker_price:
                        continue  # resting ask above taker's bid
                    if taker_side == "sell" and resting_price < taker_price:
                        continue  # resting bid below taker's ask

                execute_price = resting_price  # resting price wins (price-time)
                execute_qty = min(remaining, resting_remaining)
                if execute_qty <= 0:
                    continue

                # Calculate amounts.
                gross_quote = execute_price * execute_qty  # quote amount
                fee = gross_quote * fee_rate
                net_quote = gross_quote - fee  # seller receives (net of fee)
                buyer_quote_total = gross_quote  # buyer pays gross

                # Identify buyer and seller.
                buyer_id = taker_user_id if taker_side == "buy" else resting_user_id
                seller_id = resting_user_id if taker_side == "buy" else taker_user_id

                # ---- Validate and lock funds ----
                if taker_side == "buy":
                    # Taker is the buyer; resting order is the seller.
                    # Buyer needs quote currency.
                    if taker_order_type == "limit":
                        # Funds already pre-locked at order placement.
                        buyer_locked = self.get_balance(buyer_id, quote_id)
                        if buyer_locked["locked"] < buyer_quote_total:
                            raise ValueError(
                                "buyer has insufficient locked quote balance"
                            )
                    else:
                        # Market order: lock available quote funds on-the-fly.
                        buyer_available = self.get_balance(buyer_id, quote_id)
                        if buyer_available["available"] < buyer_quote_total:
                            raise ValueError(
                                "insufficient available quote balance for "
                                "market order: have %s, need %s"
                                % (buyer_available["available"], buyer_quote_total)
                            )
                        self._adjust_balance(
                            buyer_id, quote_id,
                            available_delta=-buyer_quote_total,
                            locked_delta=buyer_quote_total,
                        )
                        taker_locked_quote += buyer_quote_total
                    # Seller (resting) has base pre-locked.
                    seller_locked = self.get_balance(seller_id, base_id)
                    if seller_locked["locked"] < execute_qty:
                        raise ValueError(
                            "seller has insufficient locked base balance"
                        )
                else:
                    # Taker is the seller; resting order is the buyer.
                    # Seller needs base currency.
                    if taker_order_type == "limit":
                        seller_locked = self.get_balance(seller_id, base_id)
                        if seller_locked["locked"] < execute_qty:
                            raise ValueError(
                                "seller has insufficient locked base balance"
                            )
                    else:
                        # Market order: lock available base funds on-the-fly.
                        seller_available = self.get_balance(seller_id, base_id)
                        if seller_available["available"] < execute_qty:
                            raise ValueError(
                                "insufficient available base balance for "
                                "market order: have %s, need %s"
                                % (seller_available["available"], execute_qty)
                            )
                        self._adjust_balance(
                            seller_id, base_id,
                            available_delta=-execute_qty,
                            locked_delta=execute_qty,
                        )
                        taker_locked_base += execute_qty
                    # Buyer (resting) has quote pre-locked.
                    buyer_locked = self.get_balance(buyer_id, quote_id)
                    if buyer_locked["locked"] < buyer_quote_total:
                        raise ValueError(
                            "buyer has insufficient locked quote balance"
                        )

                # ---- Execute: move locked funds ----
                # Buyer: locked quote -> spent; receive base.
                self._adjust_balance(
                    buyer_id, quote_id,
                    total_delta=-buyer_quote_total,
                    locked_delta=-buyer_quote_total,
                )
                self._adjust_balance(
                    buyer_id, base_id,
                    total_delta=execute_qty,
                    available_delta=execute_qty,
                )
                # Seller: locked base -> delivered; receive net quote.
                self._adjust_balance(
                    seller_id, base_id,
                    total_delta=-execute_qty,
                    locked_delta=-execute_qty,
                )
                self._adjust_balance(
                    seller_id, quote_id,
                    total_delta=net_quote,
                    available_delta=net_quote,
                )
                # Fee: retained by exchange.  It is recorded only as the
                # clearing ledger entry below (user_id NULL, like the
                # deposit/withdrawal clearing legs).  There is no balance
                # row for it: balances.user_id is NOT NULL and references
                # users(id), so a None-user balance cannot exist (and the
                # balances-match-ledger invariant sums only real users).

                # ---- Per-fill reservation accounting ----
                # Market taker: the funds locked for this fill were just
                # consumed above (locked -> spent), so they are no longer
                # held.  Decrement the held tracker by exactly the consumed
                # amount; releasing the cumulative locked total after the
                # loop would double-release spent funds.
                if taker_order_type == "market":
                    if taker_side == "buy":
                        taker_locked_quote -= buyer_quote_total
                    else:
                        taker_locked_base -= execute_qty
                # Limit taker buy filled below its limit price: only the
                # execution value was consumed from the reservation, so
                # release the price-improvement surplus for this fill
                # (locked -> available, total unchanged, no ledger entry,
                # like lock/release moves).  Afterwards the buyer's locked
                # quote equals limit price * remaining quantity, which is
                # what cancellation later releases.
                if (
                    taker_side == "buy"
                    and taker_order_type == "limit"
                    and taker_price is not None
                    and execute_price < taker_price
                ):
                    surplus = (taker_price - execute_price) * execute_qty
                    if surplus > 0:
                        self._adjust_balance(
                            buyer_id, quote_id,
                            available_delta=surplus,
                            locked_delta=-surplus,
                        )

                # Update order remaining quantities.
                new_taker_remaining = remaining - execute_qty
                new_resting_remaining = resting_remaining - execute_qty

                taker_status = "open"
                if new_taker_remaining <= 0:
                    taker_status = "filled"
                resting_status = "open"
                if new_resting_remaining <= 0:
                    resting_status = "filled"

                # Absolute Decimal updates (TEXT money columns: no SQL
                # arithmetic, which would fall back to float).
                new_taker_filled = taker_filled + execute_qty
                new_resting_filled = (
                    Decimal(str(resting_filled_raw)) + execute_qty
                )
                self.conn.execute(
                    "UPDATE " + qi("orders")
                    + " SET filled_quantity = ?,"
                    " remaining_quantity = ?, status = ?, updated_at = ?"
                    + " WHERE id = ?",
                    (
                        _dec_str(new_taker_filled),
                        _dec_str(new_taker_remaining), taker_status,
                        now, taker_order_id,
                    ),
                )
                self.conn.execute(
                    "UPDATE " + qi("orders")
                    + " SET filled_quantity = ?,"
                    " remaining_quantity = ?, status = ?, updated_at = ?"
                    + " WHERE id = ?",
                    (
                        _dec_str(new_resting_filled),
                        _dec_str(new_resting_remaining),
                        resting_status, now, resting_id,
                    ),
                )

                # Insert trade record.
                cur = self.conn.execute(
                    "INSERT INTO " + qi("trades")
                    + " (buy_order_id, sell_order_id, asset_pair, price, quantity,"
                    " buyer_id, seller_id, created_at, side)"
                    + " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'match')",
                    (
                        taker_order_id if taker_side == "buy" else resting_id,
                        resting_id if taker_side == "buy" else taker_order_id,
                        asset_pair, _dec_str(execute_price), _dec_str(execute_qty),
                        buyer_id, seller_id, now,
                    ),
                )
                trade_id = int(cur.lastrowid)

                # Post balanced ledger entries for the trade.
                # Quote leg: buyer pays, seller receives, fee retained.
                b_before = self.get_balance(buyer_id, quote_id)
                s_before = self.get_balance(seller_id, quote_id)
                self._post_ledger(
                    "trade_quote",
                    trade_id,
                    quote_id,
                    [
                        {
                            "user_id": buyer_id,
                            "amount": -buyer_quote_total,
                            "balance_before": Decimal(
                                str(b_before["total"])  # type: ignore[arg-type]
                            ) + buyer_quote_total,
                            "balance_after": b_before["total"],
                            "description": "buyer pays quote (gross)",
                        },
                        {
                            "user_id": seller_id,
                            "amount": net_quote,
                            "balance_before": Decimal(
                                str(s_before["total"])  # type: ignore[arg-type]
                            ) - net_quote,
                            "balance_after": s_before["total"],
                            "description": "seller receives quote (net of fee)",
                        },
                        {
                            "user_id": None,
                            "amount": fee,
                            "balance_before": Decimal("0"),
                            "balance_after": Decimal("0"),
                            "description": "trading fee retained",
                        },
                    ],
                )
                # Base leg: seller delivers, buyer receives.
                b_before_b = self.get_balance(buyer_id, base_id)
                s_before_b = self.get_balance(seller_id, base_id)
                self._post_ledger(
                    "trade_base",
                    trade_id,
                    base_id,
                    [
                        {
                            "user_id": seller_id,
                            "amount": -execute_qty,
                            "balance_before": Decimal(
                                str(s_before_b["total"])  # type: ignore[arg-type]
                            ) + execute_qty,
                            "balance_after": s_before_b["total"],
                            "description": "seller delivers base",
                        },
                        {
                            "user_id": buyer_id,
                            "amount": execute_qty,
                            "balance_before": Decimal(
                                str(b_before_b["total"])  # type: ignore[arg-type]
                            ) - execute_qty,
                            "balance_after": b_before_b["total"],
                            "description": "buyer receives base",
                        },
                    ],
                )

                trades.append({
                    "trade_id": trade_id,
                    "buy_order_id": (
                        taker_order_id if taker_side == "buy" else resting_id
                    ),
                    "sell_order_id": (
                        resting_id if taker_side == "buy" else taker_order_id
                    ),
                    "asset_pair": asset_pair,
                    "price": _dec_str(execute_price),
                    "quantity": _dec_str(execute_qty),
                    "buyer_id": _id_value(buyer_id),
                    "seller_id": _id_value(seller_id),
                    "fee": _dec_str(fee),
                    "created_at": now,
                })

                remaining = new_taker_remaining
                taker_filled += execute_qty

            # ---- Release any still-held market locks, reject remainder ----
            # Held amounts are normally zero here (each fill consumed what
            # it locked); release whatever is genuinely still held, never
            # funds already spent by fills.
            if taker_order_type == "market" and remaining > 0:
                if taker_side == "buy" and taker_locked_quote > 0:
                    self._adjust_balance(
                        taker_user_id, quote_id,
                        available_delta=taker_locked_quote,
                        locked_delta=-taker_locked_quote,
                    )
                if taker_side == "sell" and taker_locked_base > 0:
                    self._adjust_balance(
                        taker_user_id, base_id,
                        available_delta=taker_locked_base,
                        locked_delta=-taker_locked_base,
                    )
                # Documented market-order policy: the unmatched remainder
                # is rejected (cancelled), never left resting as an open
                # order at a NULL price that can never match or appear in
                # the book.  Filled quantity/remaining already reflect the
                # executed fills (remaining_quantity stays as the unfilled
                # remainder, so filled + remaining == quantity).
                self.conn.execute(
                    "UPDATE " + qi("orders")
                    + " SET status='cancelled', updated_at = ?"
                    + " WHERE id = ?",
                    (now, taker_order_id),
                )

        # Determine taker final status.
        if remaining <= 0:
            taker_status = "filled"
        elif taker_order_type == "market":
            taker_status = "cancelled"
        else:
            taker_status = "open"

        return {
            "taker_order_id": taker_order_id,
            "taker_status": taker_status,
            "taker_filled": _dec_str(taker_filled),
            "taker_remaining": _dec_str(remaining),
            "trades": trades,
        }

    # -- exchange settings (placeholder for Phase 4) -----------------------

    def set_exchange_setting(
        self,
        key: str,
        value: str,
        updated_by: str = "system",
        description: str = "",
    ) -> dict[str, Any]:
        return {
            "key": key, "value": value, "updated_by": updated_by,
            "status": "acknowledged",
        }

    def get_exchange_setting(self, key: str) -> Optional[dict[str, Any]]:
        return None

    # -- backup ------------------------------------------------------------

    def _require_no_active_tx(self, action: str) -> None:
        """Reject lifecycle operations that are unsafe inside a transaction.

        Mirrors the close()/initialize() guards.  Without this,
        backup_to() inside an open write transaction hangs indefinitely
        (the SQLite backup API retries forever while the source is in a
        transaction, wedging every other thread on this instance's
        lock), and checkpoint() surfaces a raw OperationalError.
        """
        if self.conn is None:
            raise RuntimeError("database is not initialized")
        if self._tx_depth > 0 or self.conn.in_transaction:
            raise RuntimeError(
                "cannot %s database during an active transaction" % action
            )

    @_synchronized
    def checkpoint(self) -> None:
        """Flush the WAL into the main database file (safe to copy after).

        Raises RuntimeError during an active transaction, or when the
        checkpoint cannot complete (busy: another connection still holds
        the WAL), instead of silently leaving a copy-unsafe state.
        """
        self._require_no_active_tx("checkpoint")
        row = self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row and row[0]:
            raise RuntimeError(
                "wal_checkpoint busy: another connection still holds the WAL"
            )

    @_synchronized
    def backup_to(self, path: str | Path) -> str:
        """Create a consistent snapshot of the database at *path*.

        Raises RuntimeError during an active transaction: backing up an
        uncommitted transaction would either hang forever or snapshot
        state the source later rolls back.
        """
        self._require_no_active_tx("backup")
        p = str(Path(path).resolve())
        dest = sqlite3.connect(p)
        try:
            self.conn.backup(dest)
        finally:
            dest.close()
        return p
