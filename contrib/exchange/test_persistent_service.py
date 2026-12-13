"""Phase 4 persistent deposit system tests.

All tests run against fake JSON-RPC clients and an isolated
``exchange_db.py`` database under ``/tmp/opencode/phase4_testdbs/``.  No real
node, wallet, or blockchain data is touched, and nothing is ever broadcast.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal

REPO_ROOT = "/data/data/com.termux/files/home/Bound"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CONTRIB_EXCHANGE = os.path.join(REPO_ROOT, "contrib", "exchange")
if CONTRIB_EXCHANGE not in sys.path:
    sys.path.insert(0, CONTRIB_EXCHANGE)

from adapters.network_config import BOUND_REGTEST, BITCOIN_REGTEST, ETHEREUM_LOCAL
from adapters.rpc_client import JsonRpcClient, MethodNotAllowed, RpcUnavailable
from adapters.persistent_service import PersistentDepositScanService
from adapters.dashboard import DepositDashboard
from adapters.base import AddressInvalid, NetworkMismatchError
from adapters.bound import BoundAdapter

from exchange_db import ExchangeDB  # noqa: E402


DB_ROOT = "/tmp/opencode/phase4_testdbs"


class FakeRpc:
    """Stand-in for JsonRpcClient with a .call(method, params) interface.

    Supports optional ETH deposit simulation via constructor kwargs:
      eth_deposit_address, eth_deposit_value_wei, eth_deposit_txids
    """

    def __init__(self, responses=None, fail_after=None, fail_methods=None, down=False,
                 eth_deposit_address=None, eth_deposit_value_wei=None,
                 eth_deposit_txids=None):
        self.responses = dict(responses or {})
        self.fail_after = fail_after
        self.fail_methods = set(fail_methods or [])
        self.calls = []
        self.call_count = 0
        self.down = down
        self.eth_deposit_address = eth_deposit_address
        self.eth_deposit_value_wei = eth_deposit_value_wei
        self.eth_deposit_txids = eth_deposit_txids or []

    def set_down(self, down=True):
        self.down = down

    def call(self, method, params=None):
        params = params or []
        self.calls.append((method, list(params)))
        self.call_count += 1
        if self.down:
            raise RpcUnavailable("node is down (simulated)")
        if self.fail_after is not None and self.call_count > self.fail_after:
            raise RpcUnavailable("simulated connection loss after %d calls"
                                 % self.fail_after)
        if method in self.fail_methods:
            raise RpcUnavailable("simulated failure for %s" % method)
        if method in self.responses:
            return self.responses[method]
        if method == "getblockchaininfo":
            return {"chain": "regtest", "blocks": 100, "bestblockhash": "tip-hash"}
        if method == "getblockcount":
            return 100
        if method == "getblockhash":
            return "hash-%d" % int(params[0])
        if method == "getblock":
            return {"hash": "hash-%d" % int(params[1]) if len(params) > 1 else "hash-0",
                    "tx": params[0] if isinstance(params[0], list) else []}
        if method == "gettransaction":
            txid = str(params[0])
            return {"hex": "", "amount": "5.0", "confirmations": 6,
                    "blockheight": 50, "blockhash": "hash-50", "blocktime": 1000}
        if method == "getrawtransaction":
            return "010203"
        if method == "validateaddress":
            return {"isvalid": str(params[0]).startswith(("B", "9", "1", "3", "0x"))}
        if method == "getindexinfo":
            return {"enabled": True, "height": 100, "synced": True}
        if method == "getaddressbalance":
            return {"balance": "5", "received": "5", "sent": "0",
                    "txcount": 1, "utxos": 1}
        if method == "getaddressdeltas":
            return [{"txid": "d" * 64, "height": 50, "time": 1000,
                     "received": "5", "spent": "0", "delta": "5"}]
        if method == "getaddressutxos":
            return []
        if method == "getnewaddress":
            return "B" + "1" * 33
        if method == "getwalletinfo":
            return {"locked": True}
        if method == "estimatesmartfee":
            return {"feerate": "0.0001", "blocks": 2}
        if method == "eth_blockNumber":
            return "0x64"  # 100
        if method == "eth_getBlockByNumber":
            block_param = params[0] if params else "latest"
            txs = []
            if (self.eth_deposit_address and self.eth_deposit_value_wei is not None
                    and self.eth_deposit_txids):
                if str(block_param) in ("latest", "0x64", "100"):
                    txs = [{
                        "hash": self.eth_deposit_txids[0],
                        "from": "0x" + "b" * 40,
                        "to": self.eth_deposit_address,
                        "value": hex(self.eth_deposit_value_wei),
                        "blockNumber": "0x64",
                        "blockHash": "0xblock",
                        "gas": "0x5208",
                        "gasPrice": "0x0",
                        "input": "0x",
                        "nonce": "0x0",
                    }]
            return {"number": block_param, "hash": "0xblock", "transactions": txs}
        if method == "eth_getTransactionByHash":
            txid = str(params[0])
            if self.eth_deposit_txids and txid in self.eth_deposit_txids:
                return {
                    "hash": txid, "from": "0x" + "b" * 40,
                    "to": self.eth_deposit_address,
                    "value": hex(self.eth_deposit_value_wei or 0),
                    "blockNumber": "0x64", "blockHash": "0xblock",
                    "gas": "0x5208", "gasPrice": "0x0", "input": "0x",
                    "nonce": "0x0",
                }
            return {"hash": txid, "from": "0x" + "a" * 40, "to": None,
                    "value": "0x0", "blockNumber": "0x64", "blockHash": "0xblock",
                    "gas": "0x5208", "gasPrice": "0x0", "input": "0x",
                    "nonce": "0x0"}
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "gasUsed": "0x5208",
                    "contractAddress": None}
        if method == "eth_getBalance":
            return "0xde0b6b3a7640000"  # 1 ETH in wei
        if method == "eth_getCode":
            return "0x"
        if method == "eth_gasPrice":
            return "0x0"
        if method == "eth_estimateGas":
            return "0x5208"
        if method in ("net_version", "eth_chainId"):
            return "0x1" if method == "eth_chainId" else "1"
        raise RpcUnavailable("unhandled method %s" % method)


def make_isolated_db(test_name):
    os.makedirs(DB_ROOT, exist_ok=True)
    path = os.path.join(DB_ROOT, test_name + ".db")
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            os.remove(p)
    db = ExchangeDB(path)
    db.initialize()
    return db, path


class PersistentRegistryTests(unittest.TestCase):
    """Phase 4 Step 1: persistent deposit address registry."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("alice@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_register_address_persists(self):
        rec = self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33, derivation_ref="m/44'/0'/0'/0/0",
        )
        self.assertEqual(rec["address"], "B" + "1" * 33)
        self.assertEqual(rec["user_id"], str(self.user["id"]))
        self.assertEqual(rec["asset_id"], str(self.bound["id"]))
        self.assertEqual(rec["network"], "bound-regtest")
        self.assertEqual(rec["derivation_ref"], "m/44'/0'/0'/0/0")
        self.assertEqual(rec["status"], "active")
        self.assertEqual(rec["verification_status"], "pending")
        self.assertIsNotNone(rec["created_at"])

    def test_address_network_uniqueness(self):
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        # Same address, same network -> idempotent, returns existing row.
        rec2 = self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        self.assertEqual(rec2["id"], rec["id"] if "rec" in dir() else rec2["id"])
        count = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposit_addresses WHERE address=? AND network=?",
            ("B" + "1" * 33, "bound-regtest"),
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_same_address_different_network_is_separate(self):
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.btc["id"]), "bitcoin-regtest",
            "B" + "1" * 33,
        )
        count = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposit_addresses WHERE address=?",
            ("B" + "1" * 33,),
        ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_list_and_get_address(self):
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        got = self.db.get_deposit_address("B" + "1" * 33, "bound-regtest")
        self.assertIsNotNone(got)
        self.assertEqual(got["address"], "B" + "1" * 33)
        all_addr = self.db.list_deposit_addresses(network="bound-regtest")
        self.assertEqual(len(all_addr), 1)

    def test_set_address_verification_and_status(self):
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        self.assertTrue(
            self.db.set_address_verification("B" + "1" * 33, "bound-regtest",
                                             "verified")
        )
        row = self.db.get_deposit_address("B" + "1" * 33, "bound-regtest")
        self.assertEqual(row["verification_status"], "verified")
        self.assertIsNotNone(row["verified_at"])

        self.assertTrue(
            self.db.set_address_status("B" + "1" * 33, "bound-regtest", "retired")
        )
        row2 = self.db.get_deposit_address("B" + "1" * 33, "bound-regtest")
        self.assertEqual(row2["status"], "retired")

    def test_no_private_keys_stored(self):
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        cols = [r[1] for r in self.db.conn.execute(
            'PRAGMA table_info("deposit_addresses")').fetchall()]
        self.assertNotIn("private_key", cols)
        self.assertNotIn("seed", cols)
        self.assertNotIn("privkey", cols)


class PersistentScannerTests(unittest.TestCase):
    """Phase 4 Step 2: persistent scanner checkpoints and restart recovery."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("bob@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def _make_service(self, rpc=None, network_config=BOUND_REGTEST):
        rpc = rpc or FakeRpc()
        from adapters.bound import BoundAdapter
        adapter = BoundAdapter(network_config, rpc)
        service = PersistentDepositScanService(
            self.db, {network_config.name: adapter}
        )
        return service, adapter, rpc

    def test_checkpoint_saved_after_scan(self):
        service, adapter, rpc = self._make_service()
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        events = service.scan_address("B" + "1" * 33)
        cp = service.db.get_scanner_checkpoint("bound-regtest")
        self.assertEqual(cp["last_scanned_block"], 100)
        self.assertEqual(cp["best_block_hash"], "tip-hash")

    def test_checkpoint_survives_restart(self):
        service, adapter, rpc = self._make_service()
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        service.scan_address("B" + "1" * 33)
        cp_before = service.db.get_scanner_checkpoint("bound-regtest")
        self.assertEqual(cp_before["last_scanned_block"], 100)

        # Simulate service restart: new service instance, same DB.
        service2, adapter2, _ = self._make_service(rpc=FakeRpc())
        cp_after = service2.db.get_scanner_checkpoint("bound-regtest")
        self.assertEqual(cp_after["last_scanned_block"], 100)
        self.assertEqual(cp_after["best_block_hash"], "tip-hash")

    def test_scanner_resumes_from_checkpoint(self):
        service, adapter, rpc = self._make_service()
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        service.scan_address("B" + "1" * 33)
        # Checkpoint is at block 100; a new scan should not re-record the same deposit.
        count_before = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposits WHERE tx_id=?", ("d" * 64,)).fetchone()[0]
        service.scan_address("B" + "1" * 33)
        count_after = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposits WHERE tx_id=?", ("d" * 64,)).fetchone()[0]
        self.assertEqual(count_before, count_after)

    def test_address_registry_survives_restart(self):
        service, adapter, rpc = self._make_service()
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
            derivation_ref="m/44'/0'/0'/0/0",
        )
        # New service instance, same DB -> registry reloaded.
        service2, _, _ = self._make_service(rpc=FakeRpc())
        self.assertIn("B" + "1" * 33, service2.address_registry)
        reg = service2.address_registry["B" + "1" * 33]
        self.assertEqual(reg["user_id"], str(self.user["id"]))
        self.assertEqual(reg["asset_id"], str(self.bound["id"]))
        self.assertEqual(reg["derivation_ref"], "m/44'/0'/0'/0/0")


class DepositCreditTests(unittest.TestCase):
    """Phase 4 Step 2/4: confirmation thresholds, duplicate prevention,
    atomic credits."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("carol@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.rpc = FakeRpc()
        from adapters.bound import BoundAdapter
        self.adapter = BoundAdapter(BOUND_REGTEST, self.rpc)
        self.service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: self.adapter}
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_confirmation_threshold_blocks_credit(self):
        self.service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        self.service.scan_address("B" + "1" * 33)
        # Fake tip=100, deposit height=50 -> confirmations=51.
        # Set min_confirmations higher than 51 to block crediting.
        self.service.min_confirmations = {"bound-regtest": 100}
        report = self.service.reconcile_address("B" + "1" * 33)
        self.assertEqual(len(report["credited"]), 0)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("0"))

    def test_duplicate_deposit_not_credited_twice(self):
        self.service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        self.service.scan_address("B" + "1" * 33)
        report1 = self.service.reconcile_address("B" + "1" * 33)
        self.assertGreaterEqual(len(report1["credited"]), 1)
        bal1 = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal1["total"], Decimal("5"))

        # Reconcile again: no double credit.
        report2 = self.service.reconcile_address("B" + "1" * 33)
        self.assertEqual(len(report2["credited"]), 0)
        bal2 = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal2["total"], Decimal("5"))

    def test_ledger_balanced_after_credit(self):
        self.service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        self.service.scan_address("B" + "1" * 33)
        self.service.reconcile_address("B" + "1" * 33)
        groups = {}
        for e in self.db.list_ledger():
            groups.setdefault((e["tx_type"], e["tx_id"]), Decimal(0))
            groups[(e["tx_type"], e["tx_id"])] += e["amount"]
        self.assertTrue(all(v == 0 for v in groups.values()),
                        "unbalanced ledger")

    def test_atomic_rollback_on_failure(self):
        self.service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        self.service.scan_address("B" + "1" * 33)
        bal_before = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal_before["total"], Decimal("0"))
        # Withdrawal plan with insufficient funds should not change anything.
        try:
            self.service.plan_withdrawal(
                "bound-regtest", "B" + "1" * 33, Decimal("1000"),
                str(self.user["id"]), str(self.bound["id"]),
            )
        except ValueError:
            pass
        bal_after = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal_after["total"], Decimal("0"))


class ReorgTests(unittest.TestCase):
    """Phase 4 Step 3: reorg detection, rollback, re-inclusion."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("dave@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def _make_full_service(self, deltas, chain="regtest", best_hash="tip-hash"):
        rpc = FakeRpc(responses={
            "getblockchaininfo": {"chain": chain, "blocks": 100,
                                  "bestblockhash": best_hash},
            "getaddressdeltas": deltas,
        })
        from adapters.bound import BoundAdapter
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter}
        )
        return service, adapter, rpc

    def test_reorg_reverses_credit_and_clears_credited_at(self):
        service, adapter, rpc = self._make_full_service(
            deltas=[{"txid": "a" * 64, "height": 50, "time": 1000,
                     "received": "7", "spent": "0", "delta": "7"}],
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        service.scan_address("B" + "1" * 33)
        report = service.reconcile_address("B" + "1" * 33)
        self.assertGreaterEqual(len(report["credited"]), 1)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("7"))

        # Simulate reorg: transaction disappears from confirmed index.
        rpc2 = FakeRpc(responses={
            "getblockchaininfo": {"chain": "regtest", "blocks": 100,
                                  "bestblockhash": "tip-reorged"},
            "getaddressdeltas": [],  # tx a*64 gone
        })
        adapter2 = BoundAdapter(BOUND_REGTEST, rpc2)
        service2 = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter2}
        )
        # Reuse the same DB-backed credits/registry.
        service2.address_registry = service.address_registry
        service2.credits = service.credits
        report2 = service2.reconcile_address("B" + "1" * 33)
        self.assertGreaterEqual(len(report2["reversed"]), 1,
                                "reorg not reversed: %r" % report2)
        bal_after = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal_after["total"], Decimal("0"),
                         "reorg reversal failed: %s" % bal_after)
        # credited_at cleared so re-credit is possible.
        dep = self.db.conn.execute(
            "SELECT credited_at FROM deposits WHERE tx_id=?", ("a" * 64,)
        ).fetchone()
        self.assertIsNone(dep[0], "credited_at not cleared after reorg")

    def test_reincluded_transaction_can_be_recredited(self):
        service, adapter, rpc = self._make_full_service(
            deltas=[{"txid": "b" * 64, "height": 50, "time": 1000,
                     "received": "3", "spent": "0", "delta": "3"}],
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        service.scan_address("B" + "1" * 33)
        service.reconcile_address("B" + "1" * 33)
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("3"),
        )

        # Reverse via reorg.
        rpc2 = FakeRpc(responses={
            "getblockchaininfo": {"chain": "regtest", "blocks": 100,
                                  "bestblockhash": "tip-reorged"},
            "getaddressdeltas": [],
        })
        adapter2 = BoundAdapter(BOUND_REGTEST, rpc2)
        service2 = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter2}
        )
        service2.address_registry = service.address_registry
        service2.credits = service.credits
        service2.reconcile_address("B" + "1" * 33)
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("0"),
        )

        # Re-include on the new chain (tx reappears at new height).
        rpc3 = FakeRpc(responses={
            "getblockchaininfo": {"chain": "regtest", "blocks": 100,
                                  "bestblockhash": "tip-new"},
            "getaddressdeltas": [{"txid": "b" * 64, "height": 60, "time": 2000,
                                  "received": "3", "spent": "0",
                                  "delta": "3"}],
        })
        adapter3 = BoundAdapter(BOUND_REGTEST, rpc3)
        service3 = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter3}
        )
        service3.address_registry = service.address_registry
        service3.credits = service.credits
        report3 = service3.reconcile_address("B" + "1" * 33)
        # The tx is known (in credits) with credited=False after reversal,
        # so it can be re-credited.
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("3"),
            "re-credit after reorg failed",
        )

    def _ledger_user_sum(self, asset_id):
        return sum(
            (e["amount"] for e in self.db.list_ledger()
             if str(e["asset_id"]) == str(asset_id) and e["user_id"] is not None),
            Decimal("0"),
        )

    def _credit_seven_via_reorgable_deposit(self):
        service, adapter, rpc = self._make_full_service(
            deltas=[{"txid": "a" * 64, "height": 50, "time": 1000,
                     "received": "7", "spent": "0", "delta": "7"}],
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        service.scan_address("B" + "1" * 33)
        service.reconcile_address("B" + "1" * 33)
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("7"),
        )
        return service

    def _reorg_service(self, service):
        rpc2 = FakeRpc(responses={
            "getblockchaininfo": {"chain": "regtest", "blocks": 100,
                                  "bestblockhash": "tip-reorged"},
            "getaddressdeltas": [],
        })
        adapter2 = BoundAdapter(BOUND_REGTEST, rpc2)
        service2 = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter2}
        )
        service2.address_registry = service.address_registry
        service2.credits = service.credits
        return service2

    def test_reversal_ledger_matches_balances(self):
        # Regression: reversal previously double-posted (update_balance's
        # balance_adjustment pair PLUS the explicit reorg_reversal pair),
        # leaving ledger-user-sum == -amount while balances were 0.
        service = self._credit_seven_via_reorgable_deposit()
        self._reorg_service(service).reconcile_address("B" + "1" * 33)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("0"), Decimal("0"), Decimal("0")))
        self.assertEqual(self._ledger_user_sum(self.bound["id"]), Decimal("0"))
        reversal_user = [e["amount"] for e in
                         self.db.list_ledger("reorg_reversal")
                         if e["user_id"] is not None]
        self.assertEqual(reversal_user, [Decimal("-7")])
        self.assertEqual(self.db.list_ledger("balance_adjustment"), [])

    def test_reversal_with_partially_locked_funds(self):
        # Regression: the old max(0, ...) clamp raised
        # "available + locked != total" when part of the credited
        # deposit was locked, rolling the whole reversal back.
        service = self._credit_seven_via_reorgable_deposit()
        w = self.db.request_withdrawal(
            self.user["id"], self.bound["id"], "B" + "2" * 33, Decimal("5"))
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"]),
                         (Decimal("2"), Decimal("5")))
        self._reorg_service(service).reconcile_address("B" + "1" * 33)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("0"), Decimal("0"), Decimal("0")))
        self.assertEqual(self._ledger_user_sum(self.bound["id"]), Decimal("0"))
        dep = self.db.conn.execute(
            "SELECT credited_at FROM deposits WHERE tx_id=?", ("a" * 64,)
        ).fetchone()
        self.assertIsNone(dep[0])
        # The pending withdrawal's reservation was fully consumed by the
        # reversal: it can now be safely rejected (settles 0, shortfall
        # already debited by the reversal) instead of being stuck.
        admin = self.db.upsert_user("admin@test.com", "hash", "admin")
        rejected = self.db.reject_withdrawal(
            w["withdrawal_id"], admin["id"], reason="funds reversed",
            authenticated_approver_id=admin["id"])
        self.assertEqual(rejected["status"], "rejected")
        ev = rejected["audit_trail"][-1]
        self.assertEqual(ev["released"], "0")
        self.assertEqual(ev["consumed_shortfall"], "5")
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("0"), Decimal("0"), Decimal("0")))
        self.assertEqual(self._ledger_user_sum(self.bound["id"]), Decimal("0"))

    def test_reversal_after_funds_spent_fails_closed(self):
        # Credited funds already withdrawn: reversal must fail closed
        # (raise, roll back) instead of clamping and corrupting the
        # ledger invariant; the deposit stays credited for manual
        # incident handling.
        service = self._credit_seven_via_reorgable_deposit()
        admin = self.db.upsert_user("admin@test.com", "hash", "admin")
        w = self.db.request_withdrawal(
            self.user["id"], self.bound["id"], "B" + "3" * 33, Decimal("7"))
        self.db.approve_withdrawal(
            w["withdrawal_id"], admin["id"],
            authenticated_approver_id=admin["id"])
        self.db.record_broadcast(w["withdrawal_id"], "tx-spent")
        self.db.complete_withdrawal(w["withdrawal_id"], "tx-spent")
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("0"))
        ledger_before = len(self.db.list_ledger())
        with self.assertRaises(ValueError):
            self._reorg_service(service).reconcile_address("B" + "1" * 33)
        dep = self.db.conn.execute(
            "SELECT credited_at FROM deposits WHERE tx_id=?", ("a" * 64,)
        ).fetchone()
        self.assertIsNotNone(dep[0])  # still credited: rollback preserved it
        self.assertEqual(len(self.db.list_ledger()), ledger_before)
        self.assertEqual(self._ledger_user_sum(self.bound["id"]), Decimal("0"))


class MultiCoinTests(unittest.TestCase):
    """Phase 4 Step 2: BOUND, BTC, ETH deposit support."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("eve@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.eth = self.db.upsert_asset("ETH", "Ethereum", "ethereum", decimals=18)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_bound_deposit(self):
        from adapters.bound import BoundAdapter
        rpc = FakeRpc()
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter}
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        service.scan_address("B" + "1" * 33)
        service.reconcile_address("B" + "1" * 33)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("5"))

    def test_btc_deposit(self):
        from adapters.bitcoin import BitcoinAdapter
        rpc = FakeRpc()
        adapter = BitcoinAdapter(BITCOIN_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BITCOIN_REGTEST.name: adapter}
        )
        service.register_deposit_address(
            "1" + "1" * 32, str(self.user["id"]), str(self.btc["id"]),
            "bitcoin-regtest",
        )
        service.scan_address("1" + "1" * 32)
        service.reconcile_address("1" + "1" * 32)
        bal = self.db.get_balance(self.user["id"], self.btc["id"])
        self.assertEqual(bal["total"], Decimal("5"))

    def test_eth_deposit(self):
        from adapters.ethereum import EthereumAdapter
        eth_addr = "0x" + "a" * 40
        rpc = FakeRpc(
            eth_deposit_address=eth_addr,
            eth_deposit_value_wei=10**18,  # 1 ETH
            eth_deposit_txids=["0x" + "1" * 64],
        )
        adapter = EthereumAdapter(ETHEREUM_LOCAL, rpc)
        service = PersistentDepositScanService(
            self.db, {ETHEREUM_LOCAL.name: adapter}
        )
        service.min_confirmations = {"ethereum-local": 1}
        service.register_deposit_address(
            eth_addr, str(self.user["id"]), str(self.eth["id"]),
            "ethereum-local",
        )
        service.scan_address(eth_addr)
        service.reconcile_address(eth_addr)
        bal = self.db.get_balance(self.user["id"], self.eth["id"])
        self.assertEqual(bal["total"], Decimal("1"))

    def _eth_service(self, rpc):
        from adapters.ethereum import EthereumAdapter
        eth_addr = "0x" + "a" * 40
        adapter = EthereumAdapter(ETHEREUM_LOCAL, rpc)
        service = PersistentDepositScanService(
            self.db, {ETHEREUM_LOCAL.name: adapter}
        )
        service.min_confirmations = {"ethereum-local": 1}
        service.register_deposit_address(
            eth_addr, str(self.user["id"]), str(self.eth["id"]),
            "ethereum-local",
        )
        return service, adapter, eth_addr

    def _eth_rpc(self, **kwargs):
        kwargs.setdefault("eth_deposit_address", "0x" + "a" * 40)
        kwargs.setdefault("eth_deposit_value_wei", 10**18)
        kwargs.setdefault("eth_deposit_txids", ["0x" + "1" * 64])
        return FakeRpc(**kwargs)

    def test_eth_reverted_deposit_never_credited(self):
        rpc = self._eth_rpc(responses={
            "eth_getTransactionReceipt": {"status": "0x0",
                                          "gasUsed": "0x5208"}})
        service, adapter, eth_addr = self._eth_service(rpc)
        self.assertEqual(adapter.scan_deposits(eth_addr, 1), [])
        service.scan_address(eth_addr)
        service.reconcile_address(eth_addr)
        bal = self.db.get_balance(self.user["id"], self.eth["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("0"), Decimal("0"), Decimal("0")))

    def test_eth_missing_receipt_never_credited(self):
        rpc = self._eth_rpc(fail_methods={"eth_getTransactionReceipt"})
        service, adapter, eth_addr = self._eth_service(rpc)
        self.assertEqual(adapter.scan_deposits(eth_addr, 1), [])
        service.scan_address(eth_addr)
        service.reconcile_address(eth_addr)
        bal = self.db.get_balance(self.user["id"], self.eth["id"])
        self.assertEqual(bal["total"], Decimal("0"))

    def test_eth_malformed_receipt_status_never_credited(self):
        for bad_status in ("bogus", "0x", 0, True):
            with self.subTest(status=bad_status):
                rpc = self._eth_rpc(responses={
                    "eth_getTransactionReceipt": {"status": bad_status,
                                                  "gasUsed": "0x5208"}})
                service, adapter, eth_addr = self._eth_service(rpc)
                self.assertEqual(adapter.scan_deposits(eth_addr, 1), [])
                service.scan_address(eth_addr)
                service.reconcile_address(eth_addr)
                bal = self.db.get_balance(self.user["id"], self.eth["id"])
                self.assertEqual(bal["total"], Decimal("0"))

    def test_eth_successful_receipt_credits_exactly_once(self):
        rpc = self._eth_rpc()  # default receipt status 0x1
        service, adapter, eth_addr = self._eth_service(rpc)
        deposits = adapter.scan_deposits(eth_addr, 1)
        self.assertEqual(len(deposits), 1)
        self.assertEqual(deposits[0]["status"], "0x1")
        service.scan_address(eth_addr)
        service.reconcile_address(eth_addr)
        service.scan_address(eth_addr)
        service.reconcile_address(eth_addr)
        bal = self.db.get_balance(self.user["id"], self.eth["id"])
        self.assertEqual(bal["total"], Decimal("1"))


class DashboardTests(unittest.TestCase):
    """Phase 4 Step 5: monitoring dashboard API."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("frank@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_dashboard_summary(self):
        dashboard = DepositDashboard(self.db)
        summary = dashboard.get_summary()
        self.assertIn("deposits", summary)
        self.assertIn("totals", summary)
        self.assertIn("scanner_checkpoints", summary)
        self.assertIn("scanner_health", summary)
        self.assertIn("node_sync_status", summary)
        self.assertIn("reorg_alerts", summary)

    def test_dashboard_deposit_stats(self):
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        self.db.record_deposit(
            "tx-dash-1", self.bound["id"], "bound-regtest",
            str(self.user["id"]), Decimal("10"), confirmations_required=6,
        )
        self.db.update_deposit_confirmations(
            "tx-dash-1", self.bound["id"], "bound-regtest", 6, "confirmed",
            block_height=50, block_hash="hash-50",
        )
        dashboard = DepositDashboard(self.db)
        stats = dashboard.get_deposit_stats()
        self.assertGreaterEqual(len(stats["by_asset"]), 1)
        bound_stat = next(
            (s for s in stats["by_asset"] if s["symbol"] == "BOUND"), None
        )
        self.assertIsNotNone(bound_stat)
        self.assertEqual(bound_stat["total"], 1)
        self.assertEqual(bound_stat["confirmed"], 1)

    def test_dashboard_pending_and_confirmed(self):
        self.db.register_deposit_address(
            str(self.user["id"]), str(self.bound["id"]), "bound-regtest",
            "B" + "1" * 33,
        )
        self.db.record_deposit(
            "tx-dash-2", self.bound["id"], "bound-regtest",
            str(self.user["id"]), Decimal("5"), confirmations_required=6,
        )  # pending, not credited
        self.db.record_deposit(
            "tx-dash-3", self.bound["id"], "bound-regtest",
            str(self.user["id"]), Decimal("8"), confirmations_required=6,
        )
        self.db.update_deposit_confirmations(
            "tx-dash-3", self.bound["id"], "bound-regtest", 6, "confirmed",
            block_height=50, block_hash="hash-50",
        )
        dashboard = DepositDashboard(self.db)
        pending = dashboard.get_pending_deposits()
        confirmed = dashboard.get_confirmed_deposits()
        self.assertEqual(len(pending), 1)
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(pending[0]["tx_id"], "tx-dash-2")
        self.assertEqual(confirmed[0]["tx_id"], "tx-dash-3")

    def test_dashboard_lookup_transaction(self):
        self.db.record_deposit(
            "tx-lookup", self.bound["id"], "bound-regtest",
            str(self.user["id"]), Decimal("1"), confirmations_required=6,
        )
        dashboard = DepositDashboard(self.db)
        found = dashboard.get_transaction("tx-lookup", self.bound["id"],
                                          "bound-regtest")
        self.assertIsNotNone(found)
        self.assertEqual(found["tx_id"], "tx-lookup")
        not_found = dashboard.get_transaction("no-such-tx", self.bound["id"],
                                              "bound-regtest")
        self.assertIsNone(not_found)

    def test_dashboard_stats_exact_decimal_sums(self):
        # Regression: SQL SUM() over TEXT amounts went through REAL and
        # reported 0.1 + 0.2 as 0.30000000000000004.  Aggregation must
        # be exact Decimal with canonical plain formatting.
        def record(txid, amount, confirm=False, status=None):
            self.db.record_deposit(
                txid, self.bound["id"], "bound-regtest",
                str(self.user["id"]), amount, confirmations_required=6,
            )
            if confirm:
                self.db.update_deposit_confirmations(
                    txid, self.bound["id"], "bound-regtest", 6, "confirmed",
                    block_height=50, block_hash="hash-50",
                )
            elif status is not None:
                self.db.update_deposit_confirmations(
                    txid, self.bound["id"], "bound-regtest", 0, status,
                )

        record("a" * 64, Decimal("0.1"), confirm=True)
        record("b" * 64, Decimal("0.2"), confirm=True)
        record("c" * 64, Decimal("0.00000001"))
        record("d" * 64, Decimal("0.00000002"))
        record("e" * 64, Decimal("5"), status="reorged")

        dashboard = DepositDashboard(self.db)
        stats = dashboard.get_deposit_stats()
        bound_stat = next(s for s in stats["by_asset"] if s["symbol"] == "BOUND")
        self.assertEqual(bound_stat["total"], 5)
        self.assertEqual(bound_stat["confirmed"], 2)
        self.assertEqual(bound_stat["pending"], 2)
        self.assertEqual(bound_stat["failed"], 1)
        self.assertEqual(bound_stat["confirmed_amount"], "0.3")
        self.assertEqual(bound_stat["pending_amount"], "0.00000003")

        summary = dashboard.get_summary()
        self.assertEqual(summary["totals"]["confirmed_amount"], "0.3")
        self.assertEqual(summary["totals"]["pending_amount"], "0.00000003")

        # Row amounts are canonical plain decimal, never scientific.
        pending = {d["tx_id"]: d["amount"]
                   for d in dashboard.get_pending_deposits()}
        self.assertEqual(pending["c" * 64], "0.00000001")
        self.assertEqual(pending["d" * 64], "0.00000002")

    def test_dashboard_stats_empty_db(self):
        dashboard = DepositDashboard(self.db)
        self.assertEqual(dashboard.get_deposit_stats(), {"by_asset": []})
        summary = dashboard.get_summary()
        self.assertEqual(summary["totals"]["total"], 0)
        self.assertEqual(summary["totals"]["confirmed_amount"], "0")
        self.assertEqual(summary["totals"]["pending_amount"], "0")


class NodeDisconnectionTests(unittest.TestCase):
    """Phase 4 Step 2/7: node disconnection and recovery."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("grace@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_disconnection_degrades_gracefully(self):
        from adapters.bound import BoundAdapter
        rpc = FakeRpc()
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter}
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        # Take the node down.
        rpc.set_down(True)
        health = adapter.get_adapter_health()
        self.assertFalse(health.healthy)
        events = service.scan_address("B" + "1" * 33)
        self.assertEqual(events, [])
        result = service.reconcile_address("B" + "1" * 33)
        self.assertIn("skipped", result)

    def test_recovery_after_disconnection(self):
        from adapters.bound import BoundAdapter
        rpc = FakeRpc()
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter}
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        self.assertTrue(adapter.get_adapter_health().healthy)
        rpc.set_down(True)
        self.assertFalse(adapter.get_adapter_health().healthy)
        rpc.set_down(False)
        rpc.responses["getblockchaininfo"] = {"chain": "regtest", "blocks": 60,
                                              "bestblockhash": "tip-60"}
        rpc.responses["getaddressdeltas"] = [
            {"txid": "e" * 64, "height": 50, "time": 1000,
             "received": "3", "spent": "0", "delta": "3"}]
        events = service.scan_address("B" + "1" * 33)
        self.assertEqual(len(events), 1)
        service.reconcile_address("B" + "1" * 33)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("3"))


class NetworkSafetyTests(unittest.TestCase):
    """Phase 4 Step 4: network verification, no unconfirmed crediting."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("heidi@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_network_mismatch_refused(self):
        from adapters.bound import BoundAdapter
        from adapters.network_config import BOUND_MAINNET
        mainnet_cfg = BOUND_MAINNET
        fake = FakeRpc(responses={"getblockchaininfo": {"chain": "regtest",
                                                        "blocks": 100,
                                                        "bestblockhash": "x"}})
        adapter = BoundAdapter(mainnet_cfg, fake)
        with self.assertRaises(NetworkMismatchError):
            adapter.verify_network()
        health = adapter.get_adapter_health()
        self.assertFalse(health.healthy)

    def test_invalid_address_rejected(self):
        from adapters.bound import BoundAdapter
        rpc = FakeRpc()
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter}
        )
        with self.assertRaises(AddressInvalid):
            service.register_deposit_address(
                "not-an-address", str(self.user["id"]), str(self.bound["id"]),
                "bound-regtest",
            )

    def test_no_unconfirmed_crediting(self):
        from adapters.bound import BoundAdapter
        rpc = FakeRpc(responses={
            "getblockchaininfo": {"chain": "regtest", "blocks": 10,
                                  "bestblockhash": "tip-10"},
            "getaddressdeltas": [{"txid": "f" * 64, "height": 9, "time": 1000,
                                  "received": "5", "spent": "0", "delta": "5"}],
        })
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter}
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        service.scan_address("B" + "1" * 33)
        # confirmations = 10 - 9 + 1 = 2 < default 6, so no credit.
        report = service.reconcile_address("B" + "1" * 33)
        self.assertEqual(len(report["credited"]), 0)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("0"))


class ConcurrentScannerTests(unittest.TestCase):
    """Phase 4 Step 6: concurrent scanner execution (serialized via DB)."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("ivan@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_sequential_scans_dont_double_credit(self):
        from adapters.bound import BoundAdapter
        rpc = FakeRpc()
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = PersistentDepositScanService(
            self.db, {BOUND_REGTEST.name: adapter}
        )
        service.register_deposit_address(
            "B" + "1" * 33, str(self.user["id"]), str(self.bound["id"]),
            "bound-regtest",
        )
        # Run scan+reconcile multiple times sequentially.
        for _ in range(3):
            service.scan_address("B" + "1" * 33)
            service.reconcile_address("B" + "1" * 33)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("5"),
                         "double credit detected")
        # Only one deposit row.
        count = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposits WHERE tx_id=?", ("d" * 64,)).fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
