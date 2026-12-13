"""Phase 3 adapter tests.

All tests run against fake JSON-RPC clients and an isolated
``exchange_db.py`` database under ``/tmp/opencode/phase3_testdbs/``.  No real
node, wallet, or blockchain data is touched, and nothing is ever broadcast.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from decimal import Decimal, InvalidOperation

REPO_ROOT = "/data/data/com.termux/files/home/Bound"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CONTRIB_EXCHANGE = os.path.join(REPO_ROOT, "contrib", "exchange")
if CONTRIB_EXCHANGE not in sys.path:
    sys.path.insert(0, CONTRIB_EXCHANGE)

from adapters.network_config import (
    BOUND_REGTEST, BITCOIN_REGTEST, ETHEREUM_LOCAL, ETHEREUM_MAINNET,
    ETHEREUM_SEPOLIA, network_config,
)
from adapters.rpc_client import JsonRpcClient, MethodNotAllowed, RpcUnavailable
from adapters.bound import BoundAdapter
from adapters.bitcoin import BitcoinAdapter
from adapters.ethereum import EthereumAdapter
from adapters.service import DepositScanService
from adapters.base import (
    AddressInvalid, NetworkMismatchError, TransactionMissing, IndexUnavailable,
)

# Import ExchangeDB the same way the service does (root on sys.path).
from exchange_db import ExchangeDB  # noqa: E402


DB_ROOT = "/tmp/opencode/phase3_testdbs"


class FakeRpc:
    """Stand-in for JsonRpcClient with a .call(method, params) interface."""

    def __init__(self, responses=None, fail_after=None, fail_methods=None):
        self.responses = dict(responses or {})
        self.fail_after = fail_after  # raise on the Nth call
        self.fail_methods = set(fail_methods or [])
        self.calls = []
        self.call_count = 0
        self.down = False

    def set_down(self, down=True):
        self.down = down

    def call(self, method, params=None):
        params = params or []
        self.calls.append((method, list(params)))
        self.call_count += 1
        if self.down:
            raise RpcUnavailable("node is down (simulated)")
        if self.fail_after is not None and self.call_count > self.fail_after:
            raise RpcUnavailable("simulated connection loss after %d calls" % self.fail_after)
        if method in self.fail_methods:
            raise RpcUnavailable("simulated failure for %s" % method)
        if method in self.responses:
            return self.responses[method]
        # Default sensible responses by method name.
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
            return {"balance": "5", "received": "5", "sent": "0", "txcount": 1, "utxos": 1}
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
            return {"number": params[0], "hash": "0xblock", "transactions": []}
        if method == "eth_getTransactionByHash":
            return {"hash": str(params[0]), "from": "0x" + "a" * 40, "to": None,
                    "value": "0x0", "blockNumber": "0x64", "blockHash": "0xblock",
                    "gas": "0x5208", "gasPrice": "0x0", "input": "0x", "nonce": "0x0"}
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "gasUsed": "0x5208", "contractAddress": None}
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


class AdapterInterfaceTests(unittest.TestCase):
    """Every adapter implements the same 10-method interface."""

    def _bound_adapter(self, network=BOUND_REGTEST, rpc=None):
        return BoundAdapter(network, rpc or FakeRpc())

    def _btc_adapter(self, network=BITCOIN_REGTEST, rpc=None):
        return BitcoinAdapter(network, rpc or FakeRpc())

    def _eth_adapter(self, network=ETHEREUM_LOCAL, rpc=None):
        return EthereumAdapter(network, rpc or FakeRpc())

    def test_implements_interface(self):
        for adapter in (self._bound_adapter(), self._btc_adapter(), self._eth_adapter()):
            for method in ("get_network_info", "get_block_height", "get_block_hash",
                           "get_transaction", "validate_address", "get_confirmations",
                           "scan_deposits", "reconcile_deposits", "prepare_withdrawal",
                           "get_adapter_health"):
                self.assertTrue(callable(getattr(adapter, method)),
                                "%s missing %s" % (adapter.network_config.name, method))

    def test_get_network_info(self):
        adapter = self._bound_adapter()
        info = adapter.get_network_info()
        self.assertEqual(info["chain"], "regtest")
        self.assertEqual(info["height"], 100)
        self.assertEqual(info["network"], "bound-regtest")

    def test_block_height_and_hash(self):
        adapter = self._bound_adapter()
        self.assertEqual(adapter.get_block_height(), 100)
        self.assertEqual(adapter.get_block_hash(0), "hash-0")
        self.assertEqual(adapter.get_block_hash(100), "hash-100")

    def test_validate_address_valid(self):
        adapter = self._bound_adapter()
        result = adapter.validate_address("B" + "1" * 33)
        self.assertTrue(result["isvalid"])

    def test_validate_address_invalid(self):
        adapter = self._bound_adapter()
        with self.assertRaises(AddressInvalid):
            adapter.validate_address("not-an-address")

    def test_get_transaction_missing(self):
        adapter = self._bound_adapter(rpc=FakeRpc(fail_methods=["gettransaction", "getrawtransaction"]))
        with self.assertRaises(TransactionMissing):
            adapter.get_transaction("00" * 32)

    def test_prepare_withdrawal_no_broadcast(self):
        adapter = self._bound_adapter()
        plan = adapter.prepare_withdrawal("B" + "1" * 33, Decimal("1.25"))
        self.assertTrue(plan["no_broadcast"])
        self.assertEqual(plan["method"], "sendtoaddress")
        self.assertEqual(plan["amount"], "1.25")
        self.assertNotIn("sendrawtransaction", json.dumps(plan))

    def test_health_healthy(self):
        adapter = self._bound_adapter()
        health = adapter.get_adapter_health()
        self.assertTrue(health.healthy)
        self.assertEqual(health.network, "bound-regtest")
        self.assertEqual(health.height, 100)

    def test_ethereum_amount_conversion(self):
        adapter = self._eth_adapter(rpc=FakeRpc(responses={
            "eth_getTransactionByHash": {
                "hash": "0x" + "1" * 64, "from": "0x" + "a" * 40, "to": None,
                "value": hex(10**18), "blockNumber": "0x64", "blockHash": "0xblock",
                "gas": "0x5208", "gasPrice": "0x0", "input": "0x", "nonce": "0x0"},
            "eth_getTransactionReceipt": {"status": "0x1", "gasUsed": "0x5208",
                                          "contractAddress": None},
            "eth_blockNumber": "0x64",
        }))
        tx = adapter.get_transaction("0x" + "1" * 64)
        # 1 ETH = 10^18 wei, formatted to 18 decimal places.
        self.assertEqual(tx["amount"], "1.000000000000000000")
        self.assertEqual(tx["amount_wei"], str(10**18))


class NetworkSafetyTests(unittest.TestCase):
    """Step 7: explicit network selection, identity verification, no mixing."""

    def test_network_mismatch_refused(self):
        """Adapter configured for mainnet but node reports regtest -> refused."""
        mainnet_cfg = network_config("bound-mainnet")
        fake = FakeRpc(responses={"getblockchaininfo": {"chain": "regtest",
                                                          "blocks": 100,
                                                          "bestblockhash": "x"}})
        adapter = BoundAdapter(mainnet_cfg, fake)
        with self.assertRaises(NetworkMismatchError):
            adapter.verify_network()
        # Health should report unhealthy, not raise.
        health = adapter.get_adapter_health()
        self.assertFalse(health.healthy)

    def test_eth_chain_id_mismatch_refused(self):
        # ETH verify_network must compare the node's numeric chain ID,
        # not the config's own chain name (tautology regression).
        sepolia_node = FakeRpc(responses={"eth_chainId": hex(11155111)})
        adapter = EthereumAdapter(ETHEREUM_MAINNET, sepolia_node)
        with self.assertRaises(NetworkMismatchError):
            adapter.verify_network()
        with self.assertRaises(NetworkMismatchError):
            adapter.prepare_withdrawal(
                "0x" + "a" * 40, Decimal("1"), fee_estimate=Decimal("0.001"))
        # Unknown/unparseable chain ID is also a mismatch, never a pass.
        dead = EthereumAdapter(
            ETHEREUM_MAINNET, FakeRpc(responses={"eth_chainId": "bogus",
                                                 "net_version": "bogus"}))
        with self.assertRaises(NetworkMismatchError):
            dead.verify_network()

    def test_eth_chain_id_matching_accepted(self):
        # Default FakeRpc eth_chainId is 0x1 (mainnet).
        mainnet = EthereumAdapter(ETHEREUM_MAINNET, FakeRpc())
        self.assertTrue(mainnet.verify_network())
        plan = mainnet.prepare_withdrawal(
            "0x" + "a" * 40, Decimal("1"), fee_estimate=Decimal("0.001"))
        self.assertEqual(plan["method"], "eth_sendTransaction")
        sepolia = EthereumAdapter(
            ETHEREUM_SEPOLIA,
            FakeRpc(responses={"eth_chainId": hex(11155111)}))
        self.assertTrue(sepolia.verify_network())
        # Local configs pin no chain ID: any node chain ID is accepted.
        local = EthereumAdapter(ETHEREUM_LOCAL, FakeRpc())
        self.assertTrue(local.verify_network())

    def test_eth_unpinned_chain_id_must_be_numeric(self):
        # Unpinned configs fail closed when no numeric chain ID can be
        # obtained (bogus responses or RPC unavailable), instead of the
        # old name-comparison fallback that compared config to itself.
        bogus = EthereumAdapter(ETHEREUM_LOCAL, FakeRpc(responses={
            "eth_chainId": "bogus", "net_version": "bogus"}))
        with self.assertRaises(NetworkMismatchError):
            bogus.verify_network()
        unavailable = EthereumAdapter(ETHEREUM_LOCAL, FakeRpc(
            fail_methods={"eth_chainId", "net_version"}))
        with self.assertRaises(NetworkMismatchError):
            unavailable.verify_network()
        with self.assertRaises(NetworkMismatchError):
            unavailable.prepare_withdrawal(
                "0x" + "a" * 40, Decimal("1"),
                fee_estimate=Decimal("0.001"))
        # Chain ID 0 is not a valid numeric ID for any network.
        for zero in ("0x0", 0):
            zero_adapter = EthereumAdapter(ETHEREUM_LOCAL, FakeRpc(
                responses={"eth_chainId": zero}))
            with self.assertRaises(NetworkMismatchError):
                zero_adapter.verify_network()

    def test_explicit_network_config(self):
        cfg = network_config("bound-regtest")
        self.assertEqual(cfg.chain, "regtest")
        self.assertEqual(cfg.coin, "BOUND")
        self.assertEqual(cfg.default_confirmations, 6)
        cfg2 = network_config("ethereum-sepolia")
        self.assertEqual(cfg2.chain, "ethereum-sepolia")
        self.assertEqual(cfg2.coin_decimals, 18)
        self.assertEqual(cfg2.chain_id, 11155111)
        self.assertEqual(network_config("ethereum-mainnet").chain_id, 1)
        self.assertIsNone(network_config("ethereum-local").chain_id)

    def test_no_remote_by_default(self):
        with self.assertRaises(ValueError):
            JsonRpcClient(host="example.com", port=8332)

    def test_no_broadcast_on_all_adapters(self):
        """Broadcast methods are blocked by the JsonRpcClient policy, even
        against a dead node (the check happens before any connection attempt)."""
        dead_client = JsonRpcClient(host="127.0.0.1", port=1, timeout=1)
        for adapter in (BoundAdapter(BOUND_REGTEST, dead_client),
                        BitcoinAdapter(BITCOIN_REGTEST, dead_client),
                        EthereumAdapter(ETHEREUM_LOCAL, dead_client)):
            for bad in ("sendtoaddress", "sendrawtransaction", "walletpassphrase",
                        "eth_sendTransaction", "generate", "getnewaddress"):
                with self.assertRaises(MethodNotAllowed):
                    adapter.rpc.call(bad, [])


class DatabaseIntegrationTests(unittest.TestCase):
    """Step 6: idempotent deposits, single credit, reconciliation, reorg reversal."""

    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.user = self.db.upsert_user("alice@test.com", "hash", "trader")
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.eth = self.db.upsert_asset("ETH", "Ethereum", "ethereum", decimals=18)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def _bound_service(self, deltas=None):
        responses = {"getblockchaininfo": {"chain": "regtest", "blocks": 60,
                                           "bestblockhash": "tip-60"}}
        if deltas is not None:
            responses["getaddressdeltas"] = deltas
        rpc = FakeRpc(responses=responses)
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = DepositScanService(self.db, {"bound-regtest": adapter})
        return service, adapter, rpc

    def test_scan_records_deposit_idempotently(self):
        service, adapter, rpc = self._bound_service(deltas=[
            {"txid": "a" * 64, "height": 50, "time": 1000, "received": "5", "spent": "0", "delta": "5"},
        ])
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        events = service.scan_address("B" + "1" * 33)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["txid"], "a" * 64)
        # Second scan must not create a duplicate deposit row.
        count_before = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposits WHERE tx_id=?", ("a" * 64,)).fetchone()[0]
        events2 = service.scan_address("B" + "1" * 33)
        count_after = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposits WHERE tx_id=?", ("a" * 64,)).fetchone()[0]
        self.assertEqual(count_before, count_after, "duplicate deposit row created")
        self.assertEqual(len(events2), 0)  # nothing new

    def test_confirmation_credits_exactly_once(self):
        service, adapter, rpc = self._bound_service(deltas=[
            {"txid": "b" * 64, "height": 50, "time": 1000, "received": "5", "spent": "0", "delta": "5"},
        ])
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        service.scan_address("B" + "1" * 33)
        tip = 60  # confirmations = 60 - 50 + 1 = 11 >= 6
        report = service.reconcile_address("B" + "1" * 33)
        self.assertGreaterEqual(len(report["credited"]), 1)
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("5"))
        # Reconciling again must not credit twice.
        report2 = service.reconcile_address("B" + "1" * 33)
        self.assertEqual(len(report2["credited"]), 0)
        bal2 = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal2["total"], Decimal("5"))
        # Ledger is balanced.
        groups = {}
        for e in self.db.list_ledger():
            groups.setdefault((e["tx_type"], e["tx_id"]), Decimal(0))
            groups[(e["tx_type"], e["tx_id"])] += e["amount"]
        self.assertTrue(all(v == 0 for v in groups.values()), "unbalanced ledger group")

    def test_reorg_reverses_credit(self):
        service, adapter, rpc = self._bound_service(deltas=[
            {"txid": "c" * 64, "height": 50, "time": 1000, "received": "7", "spent": "0", "delta": "7"},
        ])
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        service.scan_address("B" + "1" * 33)
        service.reconcile_address("B" + "1" * 33)  # credits 7
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("7"))

        # Simulate reorg: the transaction disappears from the confirmed index.
        rpc2 = FakeRpc(responses={"getblockchaininfo": {"chain": "regtest", "blocks": 60,
                                                        "bestblockhash": "tip-60"},
                                "getaddressdeltas": []})  # tx c*64 gone
        adapter2 = BoundAdapter(BOUND_REGTEST, rpc2)
        service2 = DepositScanService(self.db, {"bound-regtest": adapter2})
        service2.address_registry = service.address_registry
        service2.credits = service.credits
        report = service2.reconcile_address("B" + "1" * 33)
        self.assertGreaterEqual(len(report["reversed"]), 1, "reorg not detected: %r" % report)
        bal_after = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal_after["total"], Decimal("0"), "reorg reversal failed: %s" % bal_after)
        # Ledger still balanced.
        groups = {}
        for e in self.db.list_ledger():
            groups.setdefault((e["tx_type"], e["tx_id"]), Decimal(0))
            groups[(e["tx_type"], e["tx_id"])] += e["amount"]
        self.assertTrue(all(v == 0 for v in groups.values()), "unbalanced ledger after reorg")

    def test_reorg_reversal_ledger_matches_balances(self):
        # Same regression as the persistent service: the reversal must
        # post exactly one user ledger entry so ledger==balances holds.
        service, adapter, rpc = self._bound_service(deltas=[
            {"txid": "e" * 64, "height": 50, "time": 1000, "received": "7", "spent": "0", "delta": "7"},
        ])
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        service.scan_address("B" + "1" * 33)
        service.reconcile_address("B" + "1" * 33)
        rpc2 = FakeRpc(responses={"getblockchaininfo": {"chain": "regtest", "blocks": 60,
                                                        "bestblockhash": "tip-60"},
                                  "getaddressdeltas": []})
        adapter2 = BoundAdapter(BOUND_REGTEST, rpc2)
        service2 = DepositScanService(self.db, {"bound-regtest": adapter2})
        service2.address_registry = service.address_registry
        service2.credits = service.credits
        service2.reconcile_address("B" + "1" * 33)
        self.assertEqual(
            self.db.get_balance(self.user["id"], self.bound["id"])["total"],
            Decimal("0"))
        reversal_user = [e["amount"] for e in
                         self.db.list_ledger("reorg_reversal")
                         if e["user_id"] is not None]
        self.assertEqual(reversal_user, [Decimal("-7")])
        self.assertEqual(self.db.list_ledger("balance_adjustment"), [])
        ledger_sum = sum(
            (e["amount"] for e in self.db.list_ledger()
             if str(e["asset_id"]) == str(self.bound["id"])
             and e["user_id"] is not None),
            Decimal("0"),
        )
        self.assertEqual(ledger_sum, Decimal("0"))

    def test_duplicate_deposit_different_network_is_separate(self):
        service, adapter, rpc = self._bound_service(deltas=[
            {"txid": "d" * 64, "height": 50, "time": 1000, "received": "1", "spent": "0", "delta": "1"},
        ])
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        service.scan_address("B" + "1" * 33)
        count_regtest = self.db.conn.execute(
            "SELECT COUNT(*) FROM deposits WHERE tx_id=? AND network='bound-regtest'",
            ("d" * 64,)).fetchone()[0]
        self.assertEqual(count_regtest, 1)

    def test_withdrawal_plan_reserves_without_broadcast(self):
        service, adapter, rpc = self._bound_service()
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        # Fund the user first via a direct balance set (simulates a prior credit).
        self.db.update_balance(self.user["id"], self.bound["id"],
                               available=Decimal("100"), locked=Decimal("0"))
        plan = service.plan_withdrawal("bound-regtest", "B" + "1" * 33,
                                       Decimal("10"), self.user["id"], self.bound["id"])
        self.assertTrue(plan["no_broadcast"])
        # Phase 6: planning now delegates to ExchangeDB.request_withdrawal,
        # so the persisted status is the DB workflow status.
        self.assertEqual(plan["status"], "pending_approval")
        self.assertEqual(plan["reserved"], "10")
        bal = self.db.get_balance(self.user["id"], self.bound["id"])
        self.assertEqual(bal["available"], Decimal("90"))
        self.assertEqual(bal["locked"], Decimal("10"))
        self.assertEqual(bal["total"], Decimal("100"))
        # Ledger balanced.
        groups = {}
        for e in self.db.list_ledger("withdrawal_reservation"):
            groups.setdefault((e["tx_type"], e["tx_id"]), Decimal(0))
            groups[(e["tx_type"], e["tx_id"])] += e["amount"]
        self.assertTrue(all(v == 0 for v in groups.values()))

    def test_withdrawal_plan_rejects_insufficient_funds(self):
        service, adapter, rpc = self._bound_service()
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        self.db.update_balance(self.user["id"], self.bound["id"],
                               available=Decimal("5"), locked=Decimal("0"))
        with self.assertRaises(ValueError):
            service.plan_withdrawal("bound-regtest", "B" + "1" * 33,
                                    Decimal("100"), self.user["id"], self.bound["id"])

    def test_invalid_address_rejected(self):
        service, adapter, rpc = self._bound_service()
        with self.assertRaises(AddressInvalid):
            adapter.validate_address("not-an-address")
        # Registering a deposit address with an invalid address fails closed.
        with self.assertRaises(AddressInvalid):
            service.register_deposit_address("not-an-address", self.user["id"],
                                             self.bound["id"], "bound-regtest")


class NodeDisconnectionTests(unittest.TestCase):
    """Step 7: node disconnection and recovery."""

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

    def test_disconnection_reports_unhealthy(self):
        rpc = FakeRpc()  # node up: register the address first
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = DepositScanService(self.db, {"bound-regtest": adapter})
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        # Now take the node down.
        rpc.set_down(True)
        health = adapter.get_adapter_health()
        self.assertFalse(health.healthy)
        self.assertIsNotNone(health.error)
        # scan/reconcile degrade gracefully (return empty / skipped) instead of crashing.
        events = service.scan_address("B" + "1" * 33)
        self.assertEqual(events, [])
        result = service.reconcile_address("B" + "1" * 33)
        self.assertIn("skipped", result)

    def test_recovery_after_disconnection(self):
        rpc = FakeRpc()
        adapter = BoundAdapter(BOUND_REGTEST, rpc)
        service = DepositScanService(self.db, {"bound-regtest": adapter})
        service.register_deposit_address("B" + "1" * 33, self.user["id"],
                                         self.bound["id"], "bound-regtest")
        # Initially healthy.
        self.assertTrue(adapter.get_adapter_health().healthy)
        # Take the node down.
        rpc.set_down(True)
        self.assertFalse(adapter.get_adapter_health().healthy)
        # Bring it back up with new deposits.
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


class RpcPrecisionTests(unittest.TestCase):
    """JSON numbers from the node must arrive as Decimal, never float."""

    def test_rpc_amounts_parse_as_decimal_and_params_serialize(self):
        received: dict = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - stdlib naming
                length = int(self.headers.get("Content-Length", 0))
                received.update(
                    json.loads(self.rfile.read(length) or b"{}"))
                payload = (
                    b'{"jsonrpc":"2.0","id":"x","result":'
                    b'{"amount":0.00000001,"balance":1234567.12345678}}'
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):  # silence test server logs
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = JsonRpcClient(
                host="127.0.0.1", port=server.server_address[1],
                user="u", password="p", timeout=5)
            result = client.call("getaddressbalance", [Decimal("1.25")])
            self.assertIsInstance(result["amount"], Decimal)
            self.assertEqual(result["amount"], Decimal("0.00000001"))
            self.assertEqual(result["balance"], Decimal("1234567.12345678"))
            # Decimal params serialize through the encoder without error.
            self.assertEqual(received["params"], [1.25])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
