"""Tests for the BOUND mining management store.

Run from the repository root:

    python3 -m unittest discover -s web/tests -v

The tests use an in-memory fake node and a temporary database. They never read the
real RPC cookie, wallet database, chain data or private keys.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from decimal import Decimal  # noqa: E402

from management import (  # noqa: E402
    COINBASE_MATURITY,
    MIGRATIONS,
    REQUIRED_TABLES,
    ManagementError,
    ManagementStore,
    _money_decimal,
    _money_float,
    _status_sums,
    _sum_money,
)

WALLET_A = "95WalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
WALLET_B = "95WalletBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
WATCH_ONLY = "95WatchCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"


class FakeNode:
    """Small deterministic stand-in for the node RPC."""

    def __init__(self) -> None:
        self.on = False
        self.address = ""
        self.threads = 1
        self.calls: list[tuple[str, list]] = []
        self.transactions: list[dict] = []
        self.unspent: list[dict] = []
        self.index_enabled = False
        self.fail = False
        self.wallet_addresses = {WALLET_A, WALLET_B}
        self.address_balances: dict[str, str] = {}

    def __call__(self, method: str, params: list):
        self.calls.append((method, params))
        if method == "getindexinfo":
            return {"enabled": self.index_enabled}
        if method == "validateaddress":
            address = params[0]
            valid = isinstance(address, str) and address.startswith("95") and 20 <= len(address) <= 128
            return {"isvalid": valid, "address": address, "ismine": address in self.wallet_addresses}
        if method == "getmininginfo":
            if self.fail:
                raise RuntimeError("node unavailable")
            return {
                "mining": self.on,
                "status": "mining" if self.on else "off",
                "address": self.address,
                "hashespersec": 123.5 if self.on else 0.0,
                "threads": self.threads,
                "blocksfound": 42,
                "blocks": 700,
                "difficulty": 1.0,
                "pooledtx": 2,
            }
        if method == "getblockcount":
            return 700
        if method == "getnetworkinfo":
            return {"connections": 3, "connections_in": 1, "connections_out": 2}
        if method == "getmempoolinfo":
            return {"size": 2, "bytes": 200}
        if method == "getnetworkhashps":
            return 999.0
        if method == "getwalletinfo":
            return {
                "balance": "10.0",
                "unconfirmed_balance": "0",
                "immature_balance": "100",
                "txcount": 9,
                "locked": True,
            }
        if method == "getblockchaininfo":
            return {"chain": "regtest", "blocks": 700, "bestblockhash": "00" * 32}
        if method == "getpeerinfo":
            return [
                {
                    "id": 1,
                    "addr": "127.0.0.1:18544",
                    "inbound": False,
                    "handshake_done": True,
                    "start_height": 690,
                    "subver": "/BOUND:1.0/",
                    "blocks_in_flight": 2,
                }
            ]
        if method == "listtransactions":
            return self.transactions
        if method == "listunspent":
            return self.unspent
        if method == "setmining":
            if params[0]:
                self.on = True
                if len(params) > 1:
                    self.address = str(params[1])
                if len(params) > 2:
                    self.threads = int(params[2])
            else:
                self.on = False
                self.address = ""
            return self("getmininginfo", [])
        if method == "getaddressbalance":
            return {"address": params[0], "balance": self.address_balances.get(params[0], "0")}
        if method == "getaddressutxos":
            return [
                coin
                for coin in self.unspent
                if coin.get("address") == params[0]
            ]
        if method == "getaddressdeltas":
            return []
        raise RuntimeError("unexpected RPC method " + method)


def coinbase(
    txid: str,
    address: str,
    height: int,
    confirmations: int,
    amount: float = 50.0,
    category: str | None = None,
    timestamp: int | None = None,
) -> dict:
    if category is None:
        category = "generate" if confirmations >= COINBASE_MATURITY else "immature"
    return {
        "txid": txid,
        "category": category,
        "amount": f"{amount:.8f}",
        "confirmations": confirmations,
        "address": address,
        "blockheight": height,
        "time": timestamp if timestamp is not None else 1700000000 + height,
    }


class ManagementStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="bound-mgmt-test-")
        self.root = Path(self.temp.name)
        self.node = FakeNode()
        self.store = ManagementStore(
            self.root / "management.db",
            self.root / "backups",
            rpc=self.node,
            auto_backup=True,
        )
        self.store.initialize()

    def tearDown(self) -> None:
        self.temp.cleanup()

    # ------------------------------------------------------------- schema

    def test_schema_has_required_tables_and_migrations(self) -> None:
        with sqlite3.connect(self.root / "management.db") as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            versions = [
                row[0]
                for row in conn.execute(
                    "SELECT version FROM database_migrations ORDER BY version"
                ).fetchall()
            ]
        self.assertTrue(REQUIRED_TABLES.issubset(tables), REQUIRED_TABLES - tables)
        self.assertEqual(versions, [migration[0] for migration in MIGRATIONS])
        self.assertTrue(self.store.integrity_check()["ok"])

    def test_migration4_sessions_rewards_text_preserves_rows(self) -> None:
        import hashlib

        from management import MIGRATIONS as ALL_MIGRATIONS

        legacy_path = self.root / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        for version, _name, sql in ALL_MIGRATIONS[:3]:
            conn.executescript(sql)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS database_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                "applied_at TEXT NOT NULL, checksum TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO database_migrations"
                "(version, name, applied_at, checksum) VALUES (?, ?, ?, ?)",
                (version, _name, "2026-01-01T00:00:00Z",
                 hashlib.sha256(sql.encode("utf-8")).hexdigest()),
            )
        conn.execute(
            "INSERT INTO mining_sessions"
            "(address, status, started_at, rewards_observed) "
            "VALUES (?, 'stopped', '2020-01-01T00:00:00Z', 150.25)",
            (WALLET_A,),
        )
        conn.execute(
            "INSERT INTO mining_sessions"
            "(address, status, started_at, rewards_observed) "
            "VALUES (?, 'stopped', '2020-01-01T00:00:00Z', 0.00000001)",
            (WALLET_B,),
        )
        conn.commit()
        conn.close()

        def reopen() -> ManagementStore:
            store = ManagementStore(
                legacy_path, self.root / "legacy-backups",
                rpc=self.node, auto_backup=True,
            )
            store.initialize()
            return store

        store = reopen()
        with sqlite3.connect(legacy_path) as check:
            coltype = check.execute(
                "PRAGMA table_info(mining_sessions)"
            ).fetchall()
            rewards_type = next(r[2] for r in coltype
                                if r[1] == "rewards_observed")
            self.assertEqual(rewards_type.upper(), "TEXT")
            stored_rows = check.execute(
                "SELECT rewards_observed, typeof(rewards_observed) "
                "FROM mining_sessions ORDER BY id"
            ).fetchall()
            # Canonical plain-decimal TEXT, including the dust value
            # whose REAL cast would have produced '1.0e-08'.
            self.assertEqual(stored_rows, [("150.25", "text"),
                                           ("0.00000001", "text")])
            versions = [r[0] for r in check.execute(
                "SELECT version FROM database_migrations ORDER BY version")]
            self.assertEqual(versions, [1, 2, 3, 4])
        # API compatibility: sessions still expose a float.
        items = store.list_sessions()["items"]
        self.assertEqual(len(items), 2)
        main_item = next(i for i in items if i["address"] == WALLET_A)
        dust_item = next(i for i in items if i["address"] == WALLET_B)
        self.assertEqual(main_item["rewards_observed"], 150.25)
        self.assertIsInstance(main_item["rewards_observed"], float)
        self.assertEqual(dust_item["rewards_observed"], 0.00000001)
        session_id = main_item["id"]

        # Writer stores canonical TEXT via Decimal aggregation.
        with sqlite3.connect(legacy_path) as check:
            for txid, amount in (("7" * 64, "0.1"), ("8" * 64, "0.2")):
                check.execute(
                    "INSERT INTO payout_history"
                    "(address_id, address, txid, amount, status, block_time, "
                    "recorded_at, updated_at) "
                    "VALUES (NULL, ?, ?, ?, 'confirmed', 1700000000, "
                    "'2020-01-02T00:00:00Z', '2020-01-02T00:00:00Z')",
                    (WALLET_A, txid, amount),
                )
            check.commit()
        with store._lock, store._db() as live:
            store._update_session_metrics_locked(live, session_id)
            live.commit()
        with sqlite3.connect(legacy_path) as check:
            stored = check.execute(
                "SELECT rewards_observed, typeof(rewards_observed) "
                "FROM mining_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            self.assertEqual(stored, ("0.3", "text"))

        # Idempotent re-apply (crash between rebuild commit and the
        # version row): delete v4, re-initialize, data survives.
        with sqlite3.connect(legacy_path) as check:
            check.execute("DELETE FROM database_migrations WHERE version = 4")
            check.execute("PRAGMA user_version = 3")
            check.commit()
        store2 = reopen()
        with sqlite3.connect(legacy_path) as check:
            stored = check.execute(
                "SELECT rewards_observed FROM mining_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            self.assertEqual(stored[0], "0.3")
        main_after = next(
            i for i in store2.list_sessions()["items"]
            if i["address"] == WALLET_A)
        self.assertEqual(main_after["rewards_observed"], 0.3)

    def test_no_secret_columns_are_stored(self) -> None:
        forbidden = ("seed", "passphrase", "password", "private", "cookie", "token")
        with sqlite3.connect(self.root / "management.db") as conn:
            for table in REQUIRED_TABLES:
                columns = [
                    row[1].lower()
                    for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                ]
                for column in columns:
                    self.assertFalse(
                        any(word in column for word in forbidden),
                        f"{table}.{column} looks like a secret column",
                    )

    # ------------------------------------------------------------- addresses

    def test_import_existing_address_never_creates_a_wallet_address(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 4)
        self.assertEqual(detail["address"], WALLET_A)
        self.assertEqual(detail["label"], "Main")
        self.assertEqual(detail["profiles"][0]["name"], "Primary")
        self.assertEqual(detail["profiles"][0]["threads"], 4)
        self.assertTrue(detail["is_wallet_owned"])

        # Importing the same address updates it rather than duplicating it.
        again = self.store.import_address(WALLET_A, "Renamed", "", 4)
        self.assertEqual(again["id"], detail["id"])
        self.assertEqual(again["label"], "Renamed")
        self.assertEqual(len(self.store.list_addresses(include_archived=True)), 1)

        methods = [method for method, _params in self.node.calls]
        self.assertNotIn("getnewaddress", methods)
        self.assertNotIn("getnewaddress", json.dumps([m for m in methods]))

    def test_invalid_and_external_addresses(self) -> None:
        with self.assertRaises(ManagementError):
            self.store.import_address("not-an-address", "Bad", "", 1)
        with self.assertRaises(ManagementError):
            self.store.import_address(WATCH_ONLY, "Watch", "", 1, allow_external=False)
        detail = self.store.import_address(WATCH_ONLY, "Watch", "Watch profile", 1)
        self.assertFalse(detail["is_wallet_owned"])
        self.assertTrue(detail["is_watch_only"])

    def test_discovery_is_read_only(self) -> None:
        self.store.import_address(WALLET_A, "Imported", "", 1)
        self.node.transactions = [coinbase("a" * 64, WALLET_A, 690, 5)]
        self.node.unspent = [
            {"txid": "b" * 64, "address": WALLET_B, "amount": 50.0, "confirmations": 2, "coinbase": True}
        ]
        result = self.store.discover_wallet_addresses(limit=10)
        by_address = {item["address"]: item for item in result["items"]}
        self.assertTrue(by_address[WALLET_A]["imported"])
        self.assertFalse(by_address[WALLET_B]["imported"])
        methods = [method for method, _params in self.node.calls]
        self.assertNotIn("getnewaddress", methods)

    # ------------------------------------------------------------- profiles

    def test_profile_crud_and_selection(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 2)
        profile = detail["profiles"][0]
        self.assertTrue(profile["is_selected"])

        second = self.store.create_profile(
            detail["id"], "Secondary", threads=6, is_default=True
        )
        self.assertEqual(second["threads"], 6)
        selected = self.store.select_profile(second["id"])
        self.assertTrue(selected["is_selected"])
        updated = self.store.update_profile(second["id"], name="Night", threads=8)
        self.assertEqual((updated["name"], updated["threads"]), ("Night", 8))

        with self.assertRaises(ManagementError):
            self.store.create_profile(detail["id"], "Night", 1)

        self.store.delete_profile(second["id"])
        self.assertEqual(len(self.store.list_profiles()), 1)

    # ------------------------------------------------------------- rewards

    def test_sync_ingests_rewards_and_computes_totals(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 2)
        self.node.transactions = [
            coinbase("1" * 64, WALLET_A, 500, 150, 50.0),
            coinbase("2" * 64, WALLET_A, 690, 5, 50.0),
            coinbase("3" * 64, WALLET_A, 691, 1, 50.0, category="orphan"),
            {
                "txid": "4" * 64,
                "category": "receive",
                "amount": "1.0",
                "confirmations": 2,
                "address": WALLET_A,
                "blockheight": 690,
                "time": 1700000690,
            },
        ]
        result = self.store.sync_once()
        self.assertTrue(result["ok"])
        self.assertEqual(result["new_rewards"], 3)

        totals = self.store.query_payouts(address_id=detail["id"])["totals"]
        self.assertAlmostEqual(totals["total"], 150.0)
        self.assertAlmostEqual(totals["confirmed"], 50.0)
        self.assertAlmostEqual(totals["pending"], 50.0)
        self.assertAlmostEqual(totals["orphaned"], 50.0)

        # A second sync must not duplicate rows.
        second = self.store.sync_once()
        self.assertEqual(second["new_rewards"], 0)
        self.assertEqual(self.store.query_payouts(address_id=detail["id"])["total"], 3)

        dashboard = self.store.dashboard()
        self.assertAlmostEqual(dashboard["rewards"]["managed"]["total"], 150.0)
        self.assertEqual(dashboard["counts"]["addresses"], 1)

    def test_reward_filters_search_and_report(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 2)
        self.node.transactions = [
            coinbase("a" * 64, WALLET_A, 600, 120),
            coinbase("b" * 64, WALLET_A, 601, 3),
        ]
        self.store.sync_once()
        confirmed = self.store.query_payouts(address_id=detail["id"], status="confirmed")
        self.assertEqual(confirmed["total"], 1)
        searched = self.store.query_payouts(search="a" * 64)
        self.assertEqual(searched["total"], 1)
        report = self.store.report(date_from="2020-01-01", date_to="2099-01-01")
        self.assertEqual(report["totals"]["count"], 2)
        self.assertEqual(len(report["rows"]), 1)
        self.assertEqual(len(report["daily"]), 1)

    def test_money_helpers_are_exact_decimal(self) -> None:
        # Float sums would give 0.30000000000000004 here.
        self.assertEqual(_sum_money(["0.1", "0.2"]), Decimal("0.3"))
        self.assertEqual(
            _sum_money(["0.00000001", "0.00000002"]), Decimal("0.00000003"))
        self.assertEqual(_money_float(Decimal("0.3")), 0.3)
        self.assertEqual(_money_float("0.00000003"), 0.00000003)
        self.assertEqual(_money_decimal("bogus"), Decimal("0"))
        sums = _status_sums([
            ("confirmed", "0.1"), ("pending", "0.00000001"),
            ("orphan", "5"), ("weird", "7"),
        ])
        self.assertEqual(sums["total"], Decimal("12.10000001"))
        self.assertEqual(sums["confirmed"], Decimal("0.1"))
        self.assertEqual(sums["pending"], Decimal("0.00000001"))
        self.assertEqual(sums["orphaned"], Decimal("5"))

    def test_fractional_and_dust_totals_are_exact(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 2)
        self.node.transactions = [
            coinbase("a" * 64, WALLET_A, 600, 120, 0.1),
            coinbase("b" * 64, WALLET_A, 601, 120, 0.2),
            coinbase("c" * 64, WALLET_A, 602, 1, 0.00000001),
            coinbase("d" * 64, WALLET_A, 603, 1, 0.00000002),
            coinbase("e" * 64, WALLET_A, 604, 1, 5.0, category="orphan"),
        ]
        self.store.sync_once()

        queried = self.store.query_payouts(address_id=detail["id"])
        self.assertEqual(queried["totals"]["total"], 5.30000003)
        self.assertEqual(queried["totals"]["confirmed"], 0.3)
        self.assertEqual(queried["totals"]["pending"], 0.00000003)
        self.assertEqual(queried["totals"]["orphaned"], 5.0)

        # Exact amount ordering (Python Decimal sort, not float CAST).
        asc = self.store.query_payouts(
            address_id=detail["id"], sort="amount_asc")
        self.assertEqual([i["txid"] for i in asc["items"]],
                         ["c" * 64, "d" * 64, "a" * 64, "b" * 64, "e" * 64])
        desc = self.store.query_payouts(
            address_id=detail["id"], sort="amount_desc")
        self.assertEqual([i["txid"] for i in desc["items"]],
                         ["e" * 64, "b" * 64, "a" * 64, "d" * 64, "c" * 64])

        # Every aggregate surface agrees on the same exact totals.
        addr = self.store.get_address(detail["id"])
        self.assertEqual(addr["rewards"]["total"], 5.30000003)
        self.assertEqual(addr["rewards"]["confirmed"], 0.3)
        listed = next(i for i in self.store.list_addresses()
                      if i["id"] == detail["id"])
        self.assertEqual(listed["rewards_total"], 5.30000003)
        self.assertEqual(listed["rewards_pending"], 0.00000003)
        report = self.store.report(date_from="2020-01-01", date_to="2099-01-01")
        self.assertEqual(report["totals"]["total"], 5.30000003)
        self.assertEqual(report["totals"]["confirmed"], 0.3)
        self.assertEqual(report["rows"][0]["total"], 5.30000003)
        dashboard = self.store.dashboard()
        self.assertEqual(dashboard["rewards"]["all"]["total"], 5.30000003)
        self.assertEqual(dashboard["rewards"]["managed"]["confirmed"], 0.3)

    def test_statistics_buckets_exact_sums(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 2)
        with sqlite3.connect(self.root / "management.db") as conn:
            for txid, amount, status in (
                ("f" * 64, "0.1", "confirmed"),
                ("0" * 64, "0.2", "confirmed"),
                ("9" * 64, "0.00000001", "pending"),
            ):
                conn.execute(
                    "INSERT INTO payout_history"
                    "(address_id, address, txid, amount, status, recorded_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, '2099-01-01T00:00:00Z', '2099-01-01T00:00:00Z')",
                    (detail["id"], WALLET_A, txid, amount, status),
                )
            conn.commit()
        stats = self.store.get_statistics(hours=24, address_id=detail["id"])
        bucket = next(b for b in stats["reward_buckets"]
                      if b["day"] == "2099-01-01")
        self.assertEqual(bucket["count"], 3)
        self.assertEqual(bucket["amount"], 0.30000001)
        self.assertEqual(bucket["confirmed"], 0.3)

    def test_stats_and_csv_exports(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 2)
        self.node.transactions = [coinbase("c" * 64, WALLET_A, 650, 100)]
        self.store.sync_once()
        # A node-wide sample always exists after a sync.
        self.assertGreaterEqual(len(self.store.get_statistics(hours=24)["points"]), 1)
        # Per-address samples only exist while that address is the active miner.
        self.store.start_mining(profile_id=detail["profiles"][0]["id"], threads=2)
        self.store.sync_once()
        stats = self.store.get_statistics(hours=24, address_id=detail["id"])
        self.assertGreaterEqual(len(stats["points"]), 1)

        for kind in ("addresses", "profiles", "sessions", "payouts", "events", "statistics"):
            filename, text = self.store.export_csv(kind)
            self.assertTrue(filename.endswith(".csv"))
            self.assertTrue(text)
            rows = list(csv.reader(io.StringIO(text)))
            self.assertGreaterEqual(len(rows), 1)
            joined = text.lower()
            for secret in ("passphrase", "private key", "seed", "cookie"):
                self.assertNotIn(secret, joined)

    def test_event_export_includes_more_than_one_page(self) -> None:
        with sqlite3.connect(self.root / "management.db") as conn:
            conn.executemany(
                "INSERT INTO mining_events(type, severity, message, metadata_json, created_at) "
                "VALUES ('bulk', 'info', ?, '{}', '2026-01-01T00:00:00Z')",
                [(f"Bulk event {index}",) for index in range(600)],
            )
            conn.commit()
            expected = conn.execute("SELECT COUNT(*) FROM mining_events").fetchone()[0]
        _filename, text = self.store.export_csv("events")
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(len(rows) - 1, expected)

    # ------------------------------------------------------------- mining actions

    def test_payout_switch_requires_explicit_confirmation(self) -> None:
        first = self.store.import_address(WALLET_A, "First", "First profile", 2)
        second = self.store.import_address(WALLET_B, "Second", "Second profile", 1)
        first_profile = first["profiles"][0]
        second_profile = second["profiles"][0]

        started = self.store.start_mining(profile_id=first_profile["id"], threads=2)
        self.assertTrue(started["mining"]["mining"])

        with self.assertRaises(ManagementError) as caught:
            self.store.start_mining(profile_id=second_profile["id"], threads=1)
        self.assertEqual(caught.exception.status, 409)

        switched = self.store.switch_payout(second_profile["id"], confirm=True)
        self.assertEqual(switched["address"], WALLET_B)
        self.assertEqual(switched["switched_from"], WALLET_A)
        with sqlite3.connect(self.root / "management.db") as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM address_switch_history WHERE confirmed = 1"
            ).fetchone()[0]
        self.assertEqual(count, 1)

        sessions = self.store.list_sessions()
        self.assertGreaterEqual(sessions["total"], 2)
        self.assertEqual(
            sum(1 for session in sessions["items"] if session["status"] == "switched"),
            1,
        )

    def test_sessions_follow_start_stop_and_track_global_metrics(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 3)
        profile = detail["profiles"][0]
        self.store.start_mining(profile_id=profile["id"], threads=3)
        self.node.transactions = [coinbase("d" * 64, WALLET_A, 700, 1)]
        self.store.sync_once()
        running = self.store.list_sessions(status="running")
        self.assertEqual(running["total"], 1)
        session = running["items"][0]
        self.assertEqual(session["threads"], 3)
        self.assertEqual(session["blocks_found"], 1)
        self.assertGreater(session["last_hashrate"], 0)

        self.store.stop_mining()
        self.assertEqual(self.store.list_sessions(status="running")["total"], 0)
        stopped = self.store.list_sessions(status="stopped")["items"][0]
        self.assertIsNotNone(stopped["ended_at"])
        self.assertEqual(stopped["stop_reason"], "Stopped by user")

    def test_import_links_a_session_that_started_while_unmanaged(self) -> None:
        self.node.on = True
        self.node.address = WALLET_A
        self.node.threads = 2
        self.store.sync_once()
        unmanaged = self.store.list_sessions()["items"][0]
        self.assertIsNone(unmanaged["address_id"])
        detail = self.store.import_address(WALLET_A, "Late import", "Primary", 2)
        linked = self.store.list_sessions(address_id=detail["id"])
        self.assertEqual(linked["total"], 1)
        self.assertEqual(linked["items"][0]["address"], WALLET_A)

    def test_external_node_switch_is_detected_and_audited(self) -> None:
        first = self.store.import_address(WALLET_A, "First", "", 1)["profiles"][0]
        self.store.import_address(WALLET_B, "Second", "", 1)
        self.store.start_mining(profile_id=first["id"], threads=1)
        # Someone changes the payout outside the management UI.
        self.node.address = WALLET_B
        self.node.threads = 2
        self.store.sync_once()
        with sqlite3.connect(self.root / "management.db") as conn:
            switches = conn.execute(
                "SELECT COUNT(*) FROM address_switch_history"
            ).fetchone()[0]
            events = conn.execute(
                "SELECT COUNT(*) FROM mining_events WHERE type = 'address_switch_detected'"
            ).fetchone()[0]
        self.assertEqual(switches, 1)
        self.assertEqual(events, 1)

    # ------------------------------------------------------------- events / prefs

    def test_events_and_preferences(self) -> None:
        self.store.import_address(WALLET_A, "Main", "Primary", 1)
        events = self.store.list_events()
        self.assertGreater(events["unread"], 0)
        ack = self.store.acknowledge_events(all_events=True)
        self.assertEqual(ack["unread"], 0)
        self.assertEqual(self.store.list_events(acknowledged=False)["total"], 0)

        updated = self.store.update_preferences(
            {"default_threads": 4, "notifications_enabled": False, "reward_scan_limit": 250}
        )
        self.assertEqual(updated["default_threads"], "4")
        self.assertEqual(updated["notifications_enabled"], "0")
        self.assertEqual(updated["reward_scan_limit"], "250")

    # ------------------------------------------------------------- backup / restore

    def test_backup_integrity_and_restore(self) -> None:
        detail = self.store.import_address(WALLET_A, "Main", "Primary", 2)
        self.node.transactions = [coinbase("e" * 64, WALLET_A, 650, 100)]
        self.store.sync_once()
        self.store.rename_address(detail["id"], "Before backup")
        before = self.store.get_address(detail["id"])["label"]

        backup = self.store.create_backup("unit-test")
        self.assertTrue((self.root / "backups" / backup["name"]).is_file())
        self.assertTrue(self.store.integrity_check()["ok"])

        self.store.rename_address(detail["id"], "After backup")
        restored = self.store.restore_backup(backup["name"], "RESTORE")
        self.assertTrue(restored["integrity"]["ok"])
        self.assertEqual(self.store.get_address(detail["id"])["label"], before)
        self.assertIn("pre_restore", restored)

    def test_restore_requires_explicit_word_and_valid_name(self) -> None:
        backup = self.store.create_backup("unit-test")
        with self.assertRaises(ManagementError):
            self.store.restore_backup(backup["name"], "yes")
        with self.assertRaises(ManagementError):
            self.store.restore_backup("../../etc/passwd", "RESTORE")
        with self.assertRaises(ManagementError):
            self.store.restore_backup("management-missing.db", "RESTORE")

    def test_offline_node_keeps_saved_data(self) -> None:
        self.store.import_address(WALLET_A, "Main", "Primary", 1)
        self.node.fail = True
        result = self.store.sync_once()
        self.assertFalse(result["ok"])
        self.assertFalse(result["node_online"])
        self.assertEqual(len(self.store.list_addresses()), 1)
        dashboard = self.store.dashboard()
        self.assertFalse(dashboard["live"]["online"])

    def test_deep_scan_attributes_multi_address_utxos(self) -> None:
        self.store.import_address(WALLET_A, "A", "", 1)
        self.store.import_address(WALLET_B, "B", "", 1)
        self.node.unspent = [
            {"txid": "11" * 32, "address": WALLET_A, "amount": 50.0, "confirmations": 120, "height": 600, "coinbase": True},
            {"txid": "22" * 32, "address": WALLET_B, "amount": 50.0, "confirmations": 5, "height": 699, "coinbase": True},
            {"txid": "33" * 32, "address": WALLET_B, "amount": 1.0, "confirmations": 5, "height": 699, "coinbase": False},
        ]
        result = self.store.deep_scan(limit=100)
        self.assertEqual(result["new_count"], 2)
        addresses = {item["address"] for item in self.store.list_addresses()}
        self.assertEqual(addresses, {WALLET_A, WALLET_B})
        with sqlite3.connect(self.root / "management.db") as conn:
            rows = conn.execute(
                "SELECT address, status FROM payout_history ORDER BY address"
            ).fetchall()
        self.assertEqual(
            sorted(rows),
            [(WALLET_A, "confirmed"), (WALLET_B, "pending")],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
