"""Focused verification tests for ExchangeDB._tx() transaction infrastructure.

All tests run against isolated temporary databases under
``/tmp/opencode/tx_testdbs/`` and never touch production files or wallet2.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import unittest
from decimal import Decimal

REPO_ROOT = "/data/data/com.termux/files/home/Bound"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from exchange_db import ExchangeDB, qi  # noqa: E402


DB_ROOT = "/tmp/opencode/tx_testdbs"


def make_isolated_db(name: str) -> tuple[ExchangeDB, str]:
    os.makedirs(DB_ROOT, exist_ok=True)
    path = os.path.join(DB_ROOT, name + ".db")
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            os.remove(p)
    db = ExchangeDB(path)
    db.initialize()
    return db, path


def cleanup_db(db: ExchangeDB, path: str) -> None:
    if db.conn is not None:
        if db.conn.in_transaction:
            db.conn.rollback()
        db.close()
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            os.remove(p)


class TxLifecycleGuardTests(unittest.TestCase):
    """Verify _tx() lifecycle guards and active-transaction protection."""

    def setUp(self) -> None:
        self.db, self.db_path = make_isolated_db(self._testMethodName)

    def tearDown(self) -> None:
        cleanup_db(self.db, self.db_path)

    def test_uninitialized_and_closed_db_raise_runtime_error(self) -> None:
        fresh = ExchangeDB(self.db_path)
        with self.assertRaises(RuntimeError):
            with fresh._tx():
                pass
        self.assertEqual(fresh._tx_depth, 0)

        self.db.close()
        with self.assertRaises(RuntimeError):
            with self.db._tx():
                pass
        self.assertEqual(self.db._tx_depth, 0)

    def test_close_rejected_inside_active_tx_and_savepoint(self) -> None:
        with self.db._tx():
            self.db.upsert_user("outer@test.com", "h", "trader")
            with self.assertRaises(RuntimeError):
                self.db.close()
            self.assertEqual(self.db._tx_depth, 1)
            with self.db._tx():
                self.db.upsert_user("inner@test.com", "h", "trader")
                with self.assertRaises(RuntimeError):
                    self.db.close()
                self.assertEqual(self.db._tx_depth, 2)
            self.assertEqual(self.db._tx_depth, 1)
        self.assertEqual(self.db._tx_depth, 0)
        self.assertIsNotNone(self.db.get_user_by_email("outer@test.com"))
        self.assertIsNotNone(self.db.get_user_by_email("inner@test.com"))
        self.db.close()
        self.assertIsNone(self.db.conn)

    def test_initialize_rejected_inside_active_tx_and_savepoint(self) -> None:
        with self.db._tx():
            self.db.upsert_user("keep1@test.com", "h", "trader")
            with self.assertRaises(RuntimeError):
                self.db.initialize()
            self.assertEqual(self.db._tx_depth, 1)
            with self.db._tx():
                self.db.upsert_user("keep2@test.com", "h", "trader")
                with self.assertRaises(RuntimeError):
                    self.db.initialize()
                self.assertEqual(self.db._tx_depth, 2)
            self.assertEqual(self.db._tx_depth, 1)
        self.assertEqual(self.db._tx_depth, 0)
        self.assertIsNotNone(self.db.get_user_by_email("keep1@test.com"))
        self.assertIsNotNone(self.db.get_user_by_email("keep2@test.com"))
        res = self.db.initialize()
        self.assertEqual(res["status"], "ok")

    def test_close_rejected_during_external_uncommitted_tx(self) -> None:
        self.db.conn.execute(
            "INSERT INTO " + qi("users")
            + " (email, password_hash, role, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("ext-close@test.com", "h", "trader", "2026-01-01", "2026-01-01"),
        )
        self.assertTrue(self.db.conn.in_transaction)
        self.assertEqual(self.db._tx_depth, 0)
        with self.assertRaises(RuntimeError):
            self.db.close()
        self.assertTrue(self.db.conn.in_transaction)
        self.assertEqual(self.db._tx_depth, 0)
        row = self.db.get_user_by_email("ext-close@test.com")
        self.assertIsNotNone(row)
        self.db.conn.commit()
        self.db.close()
        self.assertIsNone(self.db.conn)

    def test_initialize_rejected_during_external_uncommitted_tx(self) -> None:
        self.db.conn.execute(
            "INSERT INTO " + qi("users")
            + " (email, password_hash, role, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("ext-init@test.com", "h", "trader", "2026-01-01", "2026-01-01"),
        )
        self.assertTrue(self.db.conn.in_transaction)
        self.assertEqual(self.db._tx_depth, 0)
        with self.assertRaises(RuntimeError):
            self.db.initialize()
        self.assertTrue(self.db.conn.in_transaction)
        self.assertEqual(self.db._tx_depth, 0)
        row = self.db.get_user_by_email("ext-init@test.com")
        self.assertIsNotNone(row)
        self.db.conn.commit()
        res = self.db.initialize()
        self.assertEqual(res["status"], "ok")
        self.assertIsNotNone(self.db.get_user_by_email("ext-init@test.com"))


class TxNestingAndRollbackTests(unittest.TestCase):
    """Verify SAVEPOINT nesting, external transactions, and error recovery."""

    def setUp(self) -> None:
        self.db, self.db_path = make_isolated_db(self._testMethodName)

    def tearDown(self) -> None:
        cleanup_db(self.db, self.db_path)

    def test_nested_savepoint_partial_rollback(self) -> None:
        with self.db._tx():
            self.db.upsert_user("outer@test.com", "h", "trader")
            try:
                with self.db._tx():
                    self.db.upsert_user("rolledback@test.com", "h", "trader")
                    raise ValueError("inner failure")
            except ValueError:
                pass
            self.db.upsert_user("outer2@test.com", "h", "trader")
        self.assertEqual(self.db._tx_depth, 0)
        self.assertIsNotNone(self.db.get_user_by_email("outer@test.com"))
        self.assertIsNotNone(self.db.get_user_by_email("outer2@test.com"))
        self.assertIsNone(self.db.get_user_by_email("rolledback@test.com"))

    def test_nested_three_level_full_rollback(self) -> None:
        with self.assertRaises(ValueError):
            with self.db._tx():
                self.db.upsert_user("l1@test.com", "h", "trader")
                with self.db._tx():
                    self.db.upsert_user("l2@test.com", "h", "trader")
                    with self.db._tx():
                        self.db.upsert_user("l3@test.com", "h", "trader")
                        raise ValueError("deep failure")
        self.assertEqual(self.db._tx_depth, 0)
        for email in ("l1@test.com", "l2@test.com", "l3@test.com"):
            self.assertIsNone(self.db.get_user_by_email(email))

    def test_external_uncommitted_transaction_uses_savepoint(self) -> None:
        self.db.conn.execute(
            "INSERT INTO " + qi("users")
            + " (email, password_hash, role, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("ext@test.com", "h", "trader", "2026-01-01", "2026-01-01"),
        )
        self.assertTrue(self.db.conn.in_transaction)
        with self.assertRaises(ValueError):
            with self.db._tx():
                self.db.upsert_user("inner_fail@test.com", "h", "trader")
                raise ValueError("fail inside external tx")
        self.assertEqual(self.db._tx_depth, 0)
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.commit()
        self.assertIsNotNone(self.db.get_user_by_email("ext@test.com"))
        self.assertIsNone(self.db.get_user_by_email("inner_fail@test.com"))

    def test_depth_recovers_and_subsequent_tx_succeeds(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db._tx():
                self.db.conn.execute(
                    "INSERT INTO " + qi("users")
                    + " (email, password_hash, role, created_at, updated_at)"
                    " VALUES (NULL, 'h', 'trader', 't', 't')"
                )
        self.assertEqual(self.db._tx_depth, 0)
        self.assertFalse(self.db.conn.in_transaction)
        u = self.db.upsert_user("after@test.com", "h", "trader")
        self.assertEqual(u["email"], "after@test.com")

    def test_phase4_helpers_do_not_commit_outer_tx_early(self) -> None:
        user = self.db.upsert_user("p4@test.com", "h", "trader")
        asset = self.db.upsert_asset("BOUND", "Bound", "bound-regtest")
        self.db.register_deposit_address(
            str(user["id"]), str(asset["id"]), "bound-regtest", "B" + "1" * 33
        )
        with self.assertRaises(RuntimeError):
            with self.db._tx():
                self.db.set_address_verification(
                    "B" + "1" * 33, "bound-regtest", "verified"
                )
                self.db.set_address_status(
                    "B" + "1" * 33, "bound-regtest", "retired"
                )
                self.db.update_scanner_checkpoint("bound-regtest", 42, "hash-42")
                raise RuntimeError("abort outer tx")
        self.assertEqual(self.db._tx_depth, 0)
        addr = self.db.get_deposit_address("B" + "1" * 33, "bound-regtest")
        self.assertEqual(addr["verification_status"], "pending")
        self.assertEqual(addr["status"], "active")
        cp = self.db.get_scanner_checkpoint("bound-regtest")
        self.assertEqual(cp["last_scanned_block"], 0)


class TxConcurrencyTests(unittest.TestCase):
    """Verify RLock shared-instance safety and BEGIN IMMEDIATE serialization."""

    def setUp(self) -> None:
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("conc@test.com", "h", "trader")
        self.asset = self.db.upsert_asset("BOUND", "Bound", "bound-regtest")
        self.db.update_balance(
            self.user["id"], self.asset["id"], available=Decimal("100")
        )

    def tearDown(self) -> None:
        cleanup_db(self.db, self.db_path)

    def test_shared_instance_concurrent_threads(self) -> None:
        errors: list[BaseException] = []
        barrier = threading.Barrier(8)

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(10):
                    with self.db._tx():
                        bal = self.db.get_balance(self.user["id"], self.asset["id"])
                        if bal["available"] >= Decimal("1"):
                            self.db._adjust_balance(
                                self.user["id"],
                                self.asset["id"],
                                total_delta=Decimal("-1"),
                                available_delta=Decimal("-1"),
                            )
                    self.db.get_balance(self.user["id"], self.asset["id"])
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        self.assertEqual(self.db._tx_depth, 0)
        final_bal = self.db.get_balance(self.user["id"], self.asset["id"])
        self.assertEqual(final_bal["available"], Decimal("20"))
        self.assertEqual(final_bal["total"], Decimal("20"))

    def test_multi_connection_begin_immediate_prevents_overspend(self) -> None:
        errors: list[BaseException] = []
        successes: list[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(6)

        def worker(idx: int) -> None:
            conn_db = ExchangeDB(self.db_path)
            try:
                conn_db.initialize()
                barrier.wait(timeout=5)
                with conn_db._tx():
                    bal = conn_db.get_balance(self.user["id"], self.asset["id"])
                    if bal["available"] >= Decimal("30"):
                        conn_db._adjust_balance(
                            self.user["id"],
                            self.asset["id"],
                            total_delta=Decimal("-30"),
                            available_delta=Decimal("-30"),
                        )
                        with lock:
                            successes.append(idx)
            except BaseException as exc:
                errors.append(exc)
            finally:
                conn_db.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(successes), 3)
        final_bal = self.db.get_balance(self.user["id"], self.asset["id"])
        self.assertEqual(final_bal["available"], Decimal("10"))
        self.assertEqual(final_bal["total"], Decimal("10"))


class TxBackupGuardTests(unittest.TestCase):
    """Checkpoint/backup must fail fast inside a transaction, never hang.

    Regression: backup_to() inside an open write transaction hung
    indefinitely in the SQLite backup retry loop (wedging this
    instance's lock), and checkpoint() raised a raw OperationalError.
    Both now use the same lifecycle guard as close()/initialize().
    """

    def setUp(self) -> None:
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.backup_path = self.db_path + "-backup.db"

    def tearDown(self) -> None:
        cleanup_db(self.db, self.db_path)
        for suffix in ("", "-wal", "-shm"):
            p = self.backup_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_backup_and_checkpoint_rejected_inside_tx_and_savepoint(self) -> None:
        with self.db._tx():
            self.db.upsert_user("outer@test.com", "h", "trader")
            with self.assertRaises(RuntimeError):
                self.db.backup_to(self.backup_path)
            with self.assertRaises(RuntimeError):
                self.db.checkpoint()
            self.assertEqual(self.db._tx_depth, 1)
            with self.db._tx():
                self.db.upsert_user("inner@test.com", "h", "trader")
                with self.assertRaises(RuntimeError):
                    self.db.backup_to(self.backup_path)
                with self.assertRaises(RuntimeError):
                    self.db.checkpoint()
                self.assertEqual(self.db._tx_depth, 2)
            self.assertEqual(self.db._tx_depth, 1)
        self.assertEqual(self.db._tx_depth, 0)
        self.assertIsNotNone(self.db.get_user_by_email("outer@test.com"))
        self.assertIsNotNone(self.db.get_user_by_email("inner@test.com"))
        # After commit, backup and checkpoint work normally.
        self.db.checkpoint()
        self.db.backup_to(self.backup_path)
        dest = ExchangeDB(self.backup_path)
        dest.initialize()
        self.assertIsNotNone(dest.get_user_by_email("outer@test.com"))
        dest.close()

    def test_backup_and_checkpoint_rejected_during_external_uncommitted_tx(self) -> None:
        self.db.conn.execute(
            "INSERT INTO " + qi("users")
            + " (email, password_hash, role, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("ext-backup@test.com", "h", "trader", "2026-01-01", "2026-01-01"),
        )
        self.assertTrue(self.db.conn.in_transaction)
        self.assertEqual(self.db._tx_depth, 0)
        with self.assertRaises(RuntimeError):
            self.db.backup_to(self.backup_path)
        with self.assertRaises(RuntimeError):
            self.db.checkpoint()
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.commit()
        self.db.backup_to(self.backup_path)
        dest = ExchangeDB(self.backup_path)
        dest.initialize()
        self.assertIsNotNone(dest.get_user_by_email("ext-backup@test.com"))
        dest.close()

    def test_backup_and_checkpoint_require_initialized_db(self) -> None:
        fresh = ExchangeDB(self.db_path)
        with self.assertRaises(RuntimeError):
            fresh.backup_to(self.backup_path)
        with self.assertRaises(RuntimeError):
            fresh.checkpoint()
        self.assertEqual(fresh._tx_depth, 0)
        self.db.close()
        with self.assertRaises(RuntimeError):
            self.db.backup_to(self.backup_path)
        with self.assertRaises(RuntimeError):
            self.db.checkpoint()
        self.assertIsNone(self.db.conn)


if __name__ == "__main__":
    unittest.main(verbosity=2)
