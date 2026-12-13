"""Phase 6 withdrawal system tests.

Covers the unified reservation path (adapter validation ->
ExchangeDB.request_withdrawal), idempotency, admin authorization,
exactly-once rejection release, restricted broadcast (FakeRpc/stub
clients only — nothing is ever really broadcast), unknown-outcome
reconciliation, and verified completion for BOUND, BTC and ETH.

All tests run against isolated databases under
``/tmp/opencode/phase6_testdbs/``.  No node, wallet, chain data, or
production database is touched.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import unittest
from decimal import Decimal

REPO_ROOT = "/data/data/com.termux/files/home/Bound"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CONTRIB_EXCHANGE = os.path.join(REPO_ROOT, "contrib", "exchange")
if CONTRIB_EXCHANGE not in sys.path:
    sys.path.insert(0, CONTRIB_EXCHANGE)

from adapters.bitcoin import BitcoinAdapter  # noqa: E402
from adapters.bound import BoundAdapter  # noqa: E402
import hashlib  # noqa: E402

from adapters.base import NetworkMismatchError  # noqa: E402
from adapters.keccak import keccak256, keccak_sponge  # noqa: E402
from adapters.broadcast import (  # noqa: E402
    BROADCAST_ALLOWED,
    BroadcastClient,
    BroadcastRejectedError,
    BroadcastUnknownError,
    BroadcastVerificationError,
    broadcast_withdrawal,
    reconcile_broadcast,
)
from adapters.ethereum import EthereumAdapter  # noqa: E402
from adapters.network_config import (  # noqa: E402
    BITCOIN_REGTEST,
    BOUND_REGTEST,
    ETHEREUM_LOCAL,
)
from adapters.persistent_service import PersistentDepositScanService  # noqa: E402
from adapters.rpc_client import (  # noqa: E402
    JsonRpcClient,
    MethodNotAllowed,
    RpcError,
    RpcUnavailable,
)
from exchange_db import ExchangeDB  # noqa: E402

DB_ROOT = "/tmp/opencode/phase6_testdbs"

BOUND_DEST = "B" + "1" * 33
BTC_DEST = "1" + "A" * 30
ETH_DEST = "0x" + "a" * 40


class FakeRpc:
    """Stand-in read RPC with sensible defaults (mirrors test_adapters)."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def call(self, method, params=None):
        params = params or []
        self.calls.append((method, list(params)))
        if method in self.responses:
            return self.responses[method]
        if method == "getblockchaininfo":
            return {"chain": "regtest", "blocks": 100, "bestblockhash": "tip-hash"}
        if method == "validateaddress":
            return {"isvalid": str(params[0]).startswith(("B", "9", "1", "3", "0x"))}
        if method == "getwalletinfo":
            return {"locked": True}
        if method == "gettransaction":
            return {"hex": "", "amount": "5.0", "confirmations": 6,
                    "blockheight": 50, "blockhash": "hash-50", "blocktime": 1000}
        if method == "getrawtransaction":
            return "010203"
        if method == "eth_chainId":
            return "0x539"
        if method == "eth_gasPrice":
            return "0x0"
        if method == "eth_estimateGas":
            return "0x5208"
        if method == "eth_blockNumber":
            return "0x64"
        if method == "eth_getTransactionByHash":
            return {"hash": str(params[0]), "from": "0x" + "b" * 40,
                    "to": ETH_DEST, "value": hex(1500000000000000000),
                    "blockNumber": "0x64",
                    "blockHash": "0xblock", "gas": "0x5208",
                    "gasPrice": "0x0", "input": "0x", "nonce": "0x0"}
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "gasUsed": "0x5208"}
        raise RpcUnavailable("FakeRpc: no response for %s" % method)


class StubBroadcastClient:
    """Records broadcast calls; programmable per-method results/errors."""

    def __init__(self, results=None, errors=None):
        self.results = dict(results or {})
        self.errors = dict(errors or {})
        self.calls = []

    def call(self, method, params=None):
        params = params or []
        self.calls.append((method, list(params)))
        if method in self.errors:
            raise self.errors[method]
        return self.results.get(method, "stub-txid")

    def methods(self):
        return [m for m, _ in self.calls]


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


class WithdrawalTestBase(unittest.TestCase):
    def setUp(self):
        self.db, self.db_path = make_isolated_db(self._testMethodName)
        self.bound = self.db.upsert_asset("BOUND", "Bound", "bound", decimals=8)
        self.btc = self.db.upsert_asset("BTC", "Bitcoin", "bitcoin", decimals=8)
        self.eth = self.db.upsert_asset("ETH", "Ethereum", "ethereum", decimals=18)
        self.trader = self.db.upsert_user("trader@test.com", "hash", "trader")
        self.trader2 = self.db.upsert_user("trader2@test.com", "hash", "trader")
        self.admin = self.db.upsert_user("admin@test.com", "hash", "admin")
        self.db.update_balance(self.trader["id"], self.bound["id"],
                                available=Decimal("100"), locked=Decimal("0"))
        self.db.update_balance(self.trader["id"], self.btc["id"],
                                available=Decimal("10"), locked=Decimal("0"))
        self.db.update_balance(self.trader["id"], self.eth["id"],
                                available=Decimal("100"), locked=Decimal("0"))
        self.bound_adapter = BoundAdapter(BOUND_REGTEST, FakeRpc())
        self.btc_adapter = BitcoinAdapter(BITCOIN_REGTEST, FakeRpc())
        self.eth_adapter = EthereumAdapter(ETHEREUM_LOCAL, FakeRpc())
        self.service = PersistentDepositScanService(
            self.db,
            {
                "bound-regtest": self.bound_adapter,
                "bitcoin-regtest": self.btc_adapter,
                "ethereum-local": self.eth_adapter,
            },
        )

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def assert_invariants(self):
        for user_id in (self.trader["id"], self.trader2["id"], self.admin["id"]):
            for asset_id in (self.bound["id"], self.btc["id"], self.eth["id"]):
                bal = self.db.get_balance(user_id, asset_id)
                self.assertEqual(bal["available"] + bal["locked"], bal["total"])
                self.assertGreaterEqual(bal["locked"], Decimal("0"))
                self.assertGreaterEqual(bal["available"], Decimal("0"))
        groups = {}
        for e in self.db.list_ledger():
            key = (e["tx_type"], e["tx_id"])
            groups[key] = groups.get(key, Decimal("0")) + e["amount"]
        for key, total in groups.items():
            self.assertEqual(total, Decimal("0"), "unbalanced %s" % (key,))
        for asset_id in (self.bound["id"], self.btc["id"], self.eth["id"]):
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

    def request(self, amount="10", fee="1", asset=None, dest=BOUND_DEST, key=None,
                user=None):
        return self.db.request_withdrawal(
            (user or self.trader)["id"], (asset or self.bound)["id"], dest,
            Decimal(amount), fee=Decimal(fee), idempotency_key=key,
        )

    def signed_withdrawal(self, amount="10", fee="1", asset=None, dest=BOUND_DEST,
                          key=None, user=None):
        r = self.request(amount, fee, asset, dest, key, user)
        self.db.approve_withdrawal(
            r["withdrawal_id"], self.admin["id"],
            authenticated_approver_id=self.admin["id"])
        return r["withdrawal_id"]


def _rlp_length_prefix(length, offset):
    if length < 56:
        return bytes([offset + length])
    len_bytes = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(len_bytes)]) + len_bytes


def _rlp_encode(item):
    if isinstance(item, list):
        payload = b"".join(_rlp_encode(x) for x in item)
        return _rlp_length_prefix(len(payload), 0xC0) + payload
    if isinstance(item, int):
        item = b"" if item == 0 else item.to_bytes(
            (item.bit_length() + 7) // 8, "big")
    item = bytes(item)
    if len(item) == 1 and item[0] < 0x80:
        return item
    return _rlp_length_prefix(len(item), 0x80) + item


def make_signed_raw(to_hex, value_wei, chain_id=1337):
    """Build a legacy signed-tx-shaped payload (signatures are dummies)."""
    v = chain_id * 2 + 35
    fields = [0, 1, 21000, bytes.fromhex(to_hex[2:]), value_wei, b"", v, 1, 1]
    return "0x" + _rlp_encode(fields).hex()


ETH_VALUE_WEI = 1500000000000000000  # 1.5 ETH


def eth_hash(raw_hex: str) -> str:
    return "0x" + keccak256(bytes.fromhex(raw_hex[2:])).hex()


class DBWithdrawalTests(WithdrawalTestBase):
    def test_request_approve_broadcast_complete_bound(self):
        r = self.request(key="k-happy")
        self.assertEqual(r["status"], "pending_approval")
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("89"), Decimal("11"), Decimal("100")))
        self.db.approve_withdrawal(
            r["withdrawal_id"], self.admin["id"],
            authenticated_approver_id=self.admin["id"])
        w = self.db.get_withdrawal(r["withdrawal_id"])
        self.assertEqual(w["status"], "signed")
        self.assertIsNotNone(w["approved_at"])
        w = self.db.record_broadcast(r["withdrawal_id"], "boundtx1")
        self.assertEqual(w["status"], "broadcast")
        self.assertEqual(w["tx_id"], "boundtx1")
        self.assertIsNotNone(w["broadcast_at"])
        # Idempotent re-record of the same txid is a no-op.
        self.assertEqual(
            self.db.record_broadcast(r["withdrawal_id"], "boundtx1")["tx_id"],
            "boundtx1",
        )
        done = self.db.complete_withdrawal(r["withdrawal_id"], "boundtx1")
        self.assertEqual(done["status"], "completed")
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("89"), Decimal("0"), Decimal("89")))
        w = self.db.get_withdrawal(r["withdrawal_id"])
        events = [e["event"] for e in w["audit_trail"]]
        self.assertEqual(events, ["requested", "balance_reserved", "approved",
                                  "signed", "broadcast", "completed"])
        self.assert_invariants()

    def test_duplicate_idempotency_key_single_reservation(self):
        r1 = self.request(key="dup-1")
        r2 = self.request(key="dup-1")
        self.assertEqual(r1["withdrawal_id"], r2["withdrawal_id"])
        self.assertTrue(r2["idempotent_replay"])
        self.assertFalse(r1["idempotent_replay"])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("11"))  # locked once, not twice
        count = self.db.conn.execute(
            "SELECT COUNT(*) FROM withdrawals").fetchone()[0]
        self.assertEqual(count, 1)
        self.assert_invariants()

    def test_distinct_keys_create_distinct_withdrawals(self):
        r1 = self.request(key="k-a")
        r2 = self.request(key="k-b")
        self.assertNotEqual(r1["withdrawal_id"], r2["withdrawal_id"])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("22"))
        self.assert_invariants()

    def test_precision_beyond_asset_decimals_rejected(self):
        with self.assertRaises(ValueError):
            self.request(amount="0.000000001")  # 9dp > BOUND 8dp
        with self.assertRaises(ValueError):
            self.request(amount="1", fee="0.000000001")
        with self.assertRaises(ValueError):
            self.request(amount="0.0000000000000000001", asset=self.eth,
                         dest=ETH_DEST)  # 19dp > ETH 18dp
        self.assertEqual(self.db.list_withdrawals(), [])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assert_invariants()

    def test_unknown_and_inactive_asset_rejected(self):
        with self.assertRaises(ValueError):
            self.db.request_withdrawal(
                self.trader["id"], 9999, BOUND_DEST, Decimal("1"))
        inactive = self.db.upsert_asset(
            "XYZ", "X Coin", "testnet", decimals=8, status="disabled")
        self.db.update_balance(self.trader["id"], inactive["id"],
                                available=Decimal("10"))
        with self.assertRaises(ValueError):
            self.request(asset=inactive)
        self.assertEqual(self.db.list_withdrawals(), [])
        # Rollback: inactive-asset balance untouched by the failed request.
        bal = self.db.get_balance(self.trader["id"], inactive["id"])
        self.assertEqual((bal["available"], bal["locked"]),
                         (Decimal("10"), Decimal("0")))

    def test_approve_requires_admin_and_not_self(self):
        r = self.request()
        with self.assertRaises(PermissionError):
            self.db.approve_withdrawal(r["withdrawal_id"], self.trader2["id"])
        with self.assertRaises(PermissionError):
            self.db.approve_withdrawal(r["withdrawal_id"], 99999)
        # Status unchanged after failed approvals; funds still locked.
        self.assertEqual(
            self.db.get_withdrawal(r["withdrawal_id"])["status"],
            "pending_approval")
        # Self-approval: an admin requesting their own withdrawal.
        self.db.update_balance(self.admin["id"], self.bound["id"],
                                available=Decimal("50"))
        own = self.request(user=self.admin, key="self-1")
        with self.assertRaises(PermissionError):
            self.db.approve_withdrawal(own["withdrawal_id"], self.admin["id"])
        # A different admin can approve it.
        admin2 = self.db.upsert_user("admin2@test.com", "hash", "admin")
        self.db.approve_withdrawal(
            own["withdrawal_id"], admin2["id"],
            authenticated_approver_id=admin2["id"])
        self.assert_invariants()

    def test_reject_releases_exactly_once(self):
        r = self.request(key="rej-1")
        w = self.db.reject_withdrawal(
            r["withdrawal_id"], self.admin["id"], reason="bad address",
            authenticated_approver_id=self.admin["id"])
        self.assertEqual(w["status"], "rejected")
        self.assertTrue(w["balance_released"])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("100"), Decimal("0"), Decimal("100")))
        with self.assertRaises(ValueError):
            self.db.reject_withdrawal(
                r["withdrawal_id"], self.admin["id"],
                authenticated_approver_id=self.admin["id"])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"]),
                         (Decimal("100"), Decimal("0")))  # not released twice
        with self.assertRaises(ValueError):
            self.db.approve_withdrawal(
                r["withdrawal_id"], self.admin["id"],
                authenticated_approver_id=self.admin["id"])
        with self.assertRaises(ValueError):
            self.db.complete_withdrawal(r["withdrawal_id"], "sometx")
        events = [e["event"] for e in
                  self.db.get_withdrawal(r["withdrawal_id"])["audit_trail"]]
        self.assertIn("rejected", events)
        self.assert_invariants()

    def test_reject_after_approve_releases(self):
        wid = self.signed_withdrawal(key="rej-2")
        w = self.db.reject_withdrawal(
            wid, self.admin["id"], reason="risk review",
            authenticated_approver_id=self.admin["id"])
        self.assertEqual(w["status"], "rejected")
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"]),
                         (Decimal("100"), Decimal("0")))
        self.assert_invariants()

    def test_reject_requires_admin(self):
        r = self.request()
        with self.assertRaises(PermissionError):
            self.db.reject_withdrawal(r["withdrawal_id"], self.trader2["id"])
        self.assertEqual(
            self.db.get_withdrawal(r["withdrawal_id"])["status"],
            "pending_approval")
        self.assert_invariants()

    def test_complete_requires_broadcast_and_matching_txid(self):
        wid = self.signed_withdrawal(key="cmp-1")
        with self.assertRaises(ValueError):
            self.db.complete_withdrawal(wid, "tx-early")  # not broadcast yet
        with self.assertRaises(ValueError):
            self.db.complete_withdrawal(wid, None)
        self.db.record_broadcast(wid, "tx-real")
        with self.assertRaises(ValueError):
            self.db.complete_withdrawal(wid, "tx-wrong")
        with self.assertRaises(ValueError):
            self.db.complete_withdrawal(wid, None)
        self.db.complete_withdrawal(wid, "tx-real")
        with self.assertRaises(ValueError):
            self.db.complete_withdrawal(wid, "tx-real")  # double complete
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["total"], Decimal("89"))
        self.assert_invariants()

    def test_record_broadcast_guards_and_txid_uniqueness(self):
        r1 = self.request(key="bc-1")
        with self.assertRaises(ValueError):
            self.db.record_broadcast(r1["withdrawal_id"], "tx-x")  # pending
        wid1 = self.signed_withdrawal(key="bc-2")
        wid2 = self.signed_withdrawal(key="bc-3")
        self.db.record_broadcast(wid1, "shared-tx")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.record_broadcast(wid2, "shared-tx")
        self.assertEqual(self.db.get_withdrawal(wid2)["status"], "signed")
        self.assert_invariants()

    def test_get_and_list_withdrawals(self):
        r1 = self.request(key="lst-1")
        self.signed_withdrawal(key="lst-2")
        pending = self.db.list_withdrawals(status="pending_approval")
        self.assertEqual([w["withdrawal_id"] for w in pending],
                         [r1["withdrawal_id"]])
        self.assertEqual(len(self.db.list_withdrawals()), 2)
        self.assertEqual(len(self.db.list_withdrawals(
            user_id=self.trader["id"])), 2)
        w = self.db.get_withdrawal(r1["withdrawal_id"])
        self.assertEqual(w["amount"], "10")
        self.assertEqual(w["fee"], "1")
        self.assertEqual(w["idempotency_key"], "lst-1")
        self.assertIsNone(self.db.get_withdrawal(99999))
        self.assert_invariants()

    def test_insufficient_funds_request_rolls_back(self):
        ledger_before = len(self.db.list_ledger())
        with self.assertRaises(ValueError):
            self.request(amount="1000", fee="0")
        self.assertEqual(self.db.list_withdrawals(), [])
        self.assertEqual(len(self.db.list_ledger()), ledger_before)
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"]),
                         (Decimal("100"), Decimal("0")))
        self.assert_invariants()


class RejectSettlementTests(WithdrawalTestBase):
    """Rejection settlement when a reversal consumed the reservation."""

    def _consume_locked(self, total_delta, available_delta, locked_delta):
        # Simulate a reorg reversal's pooled locked deduction directly
        # (persistent-service end-to-end coverage is in
        # test_persistent_service.ReorgTests, where the ledger holds).
        with self.db._tx():
            self.db._adjust_balance(
                self.trader["id"], self.bound["id"],
                total_delta=Decimal(total_delta),
                available_delta=Decimal(available_delta),
                locked_delta=Decimal(locked_delta),
            )

    def test_reject_settles_partially_consumed_reservation(self):
        wa = self.request(amount="60", fee="0", key="settle-a")
        wb = self.request(amount="30", fee="0", key="settle-b")
        self.assertEqual(
            self.db.get_balance(self.trader["id"], self.bound["id"])["locked"],
            Decimal("90"))
        # Reversal-like consumption: total 100->50, avail 10->0, locked 90->50.
        self._consume_locked("-50", "-10", "-40")
        # Reject the smaller withdrawal first: fully settled from the
        # remaining locked pool (30 of 50).
        w = self.db.reject_withdrawal(
            wb["withdrawal_id"], self.admin["id"],
            authenticated_approver_id=self.admin["id"])
        self.assertEqual(w["status"], "rejected")
        ev = w["audit_trail"][-1]
        self.assertEqual(ev["released"], "30")
        self.assertEqual(ev["consumed_shortfall"], "0")
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("30"), Decimal("20"), Decimal("50")))
        # Rejecting the larger one settles only the 20 still locked; the
        # 40 shortfall was already debited by the reversal, so it is not
        # released a second time.
        w = self.db.reject_withdrawal(
            wa["withdrawal_id"], self.admin["id"],
            authenticated_approver_id=self.admin["id"])
        ev = w["audit_trail"][-1]
        self.assertEqual(ev["released"], "20")
        self.assertEqual(ev["consumed_shortfall"], "40")
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("50"), Decimal("0"), Decimal("50")))
        with self.assertRaises(ValueError):
            self.db.reject_withdrawal(
                wa["withdrawal_id"], self.admin["id"],
                authenticated_approver_id=self.admin["id"])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("50"), Decimal("0"), Decimal("50")))

    def test_reject_fully_consumed_reservation(self):
        w0 = self.request(amount="10", fee="1", key="settle-full")
        self._consume_locked("-11", "0", "-11")
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("89"), Decimal("0"), Decimal("89")))
        w = self.db.reject_withdrawal(
            w0["withdrawal_id"], self.admin["id"],
            authenticated_approver_id=self.admin["id"])
        self.assertEqual(w["status"], "rejected")
        ev = w["audit_trail"][-1]
        self.assertEqual(ev["released"], "0")
        self.assertEqual(ev["consumed_shortfall"], "11")
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("89"), Decimal("0"), Decimal("89")))

    def test_claim_refused_when_reservation_consumed(self):
        wid = self.signed_withdrawal(amount="10", fee="1", key="claim-guard")
        self._consume_locked("-11", "0", "-11")
        with self.assertRaises(ValueError):
            self.db.claim_broadcast(wid)
        stub = StubBroadcastClient(results={"sendtoaddress": "tx-never"})
        with self.assertRaises(ValueError):
            broadcast_withdrawal(self.db, self.bound_adapter, stub, wid,
                                 passphrase="pw")
        self.assertEqual(stub.calls, [])
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "signed")


class ServiceDelegationTests(WithdrawalTestBase):
    def test_plan_delegates_single_row_no_reservation_ledger(self):
        plan = self.service.plan_withdrawal(
            "bound-regtest", BOUND_DEST, Decimal("10"),
            self.trader["id"], self.bound["id"],
            fee_estimate=Decimal("1"), idempotency_key="svc-1",
        )
        self.assertEqual(plan["status"], "pending_approval")
        self.assertTrue(plan["no_broadcast"])
        self.assertIn("withdrawal_id", plan)
        rows = self.db.list_withdrawals()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["withdrawal_id"], plan["withdrawal_id"])
        # Delegation means no total-changing reservation ledger entries.
        self.assertEqual(self.db.list_ledger("withdrawal_reservation"), [])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("89"), Decimal("11"), Decimal("100")))
        self.assert_invariants()

    def test_plan_network_asset_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            self.service.plan_withdrawal(
                "bound-regtest", BTC_DEST, Decimal("1"),
                self.trader["id"], self.btc["id"])
        self.assertEqual(self.db.list_withdrawals(), [])
        bal = self.db.get_balance(self.trader["id"], self.btc["id"])
        self.assertEqual((bal["available"], bal["locked"]),
                         (Decimal("10"), Decimal("0")))
        self.assert_invariants()

    def test_plan_invalid_address_no_reservation(self):
        bad_rpc = FakeRpc(responses={"validateaddress": {"isvalid": False}})
        service = PersistentDepositScanService(
            self.db, {"bound-regtest": BoundAdapter(BOUND_REGTEST, bad_rpc)})
        with self.assertRaises(Exception):
            service.plan_withdrawal(
                "bound-regtest", BOUND_DEST, Decimal("10"),
                self.trader["id"], self.bound["id"])
        self.assertEqual(self.db.list_withdrawals(), [])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("0"))
        self.assert_invariants()

    def test_plan_idempotent_replay_single_lock(self):
        p1 = self.service.plan_withdrawal(
            "bound-regtest", BOUND_DEST, Decimal("10"),
            self.trader["id"], self.bound["id"], idempotency_key="svc-dup")
        p2 = self.service.plan_withdrawal(
            "bound-regtest", BOUND_DEST, Decimal("10"),
            self.trader["id"], self.bound["id"], idempotency_key="svc-dup")
        self.assertEqual(p1["withdrawal_id"], p2["withdrawal_id"])
        self.assertTrue(p2["idempotent_replay"])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("10"))
        self.assert_invariants()

    def test_plan_insufficient_funds_no_row(self):
        with self.assertRaises(ValueError):
            self.service.plan_withdrawal(
                "bound-regtest", BOUND_DEST, Decimal("1000"),
                self.trader["id"], self.bound["id"])
        self.assertEqual(self.db.list_withdrawals(), [])
        self.assert_invariants()


class BroadcastTests(WithdrawalTestBase):
    def test_bound_broadcast_unlocks_sends_relocks(self):
        wid = self.signed_withdrawal(key="bcast-bound")
        stub = StubBroadcastClient(results={"sendtoaddress": "boundtx1"})
        w = self.service.broadcast_withdrawal(wid, stub, passphrase="pw")
        self.assertEqual(w["status"], "broadcast")
        self.assertEqual(w["tx_id"], "boundtx1")
        self.assertIsNotNone(w["broadcast_at"])
        self.assertEqual(stub.methods(),
                         ["walletpassphrase", "sendtoaddress", "walletlock"])
        send_params = stub.calls[1][1]
        # The reserved (absolute) fee is accounting-only and must never
        # be passed as the node's fee-rate parameter.
        self.assertEqual(send_params, [BOUND_DEST, "10"])
        self.assert_invariants()

    def test_btc_broadcast_success_no_unlock(self):
        wid = self.signed_withdrawal(
            amount="2", fee="0.1", asset=self.btc, dest=BTC_DEST, key="bcast-btc")
        stub = StubBroadcastClient(results={"sendtoaddress": "btctx9"})
        w = broadcast_withdrawal(self.db, self.btc_adapter, stub, wid)
        self.assertEqual(w["status"], "broadcast")
        self.assertEqual(w["tx_id"], "btctx9")
        self.assertEqual(stub.methods(), ["sendtoaddress"])
        self.assertEqual(stub.calls[0][1], [BTC_DEST, "2"])
        self.assert_invariants()

    def test_eth_requires_signed_raw_and_broadcasts_it(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="bcast-eth")
        raw = make_signed_raw(ETH_DEST, ETH_VALUE_WEI)
        expected_hash = eth_hash(raw)
        stub = StubBroadcastClient(
            results={"eth_sendRawTransaction": expected_hash})
        with self.assertRaises(ValueError):
            broadcast_withdrawal(self.db, self.eth_adapter, stub, wid)
        self.assertEqual(stub.calls, [])
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "signed")
        w = broadcast_withdrawal(
            self.db, self.eth_adapter, stub, wid, signed_raw_tx=raw)
        self.assertEqual(w["status"], "broadcast")
        self.assertEqual(w["tx_id"], expected_hash)
        self.assertEqual(stub.methods(), ["eth_sendRawTransaction"])
        self.assertEqual(stub.calls[0][1], [raw])
        # Full completion accounting for ETH (18dp asset).
        self.db.complete_withdrawal(wid, expected_hash)
        bal = self.db.get_balance(self.trader["id"], self.eth["id"])
        self.assertEqual((bal["available"], bal["locked"], bal["total"]),
                         (Decimal("98.499"), Decimal("0"), Decimal("98.499")))
        self.assert_invariants()

    def test_broadcast_timeout_unknown_then_reconcile(self):
        wid = self.signed_withdrawal(key="bcast-unknown")
        stub = StubBroadcastClient(
            errors={"sendtoaddress":
                    BroadcastUnknownError("sendtoaddress outcome unknown")})
        with self.assertRaises(BroadcastUnknownError):
            self.service.broadcast_withdrawal(wid, stub, passphrase="pw")
        # Exactly one send attempt, wallet re-locked, funds still locked.
        self.assertEqual(stub.methods().count("sendtoaddress"), 1)
        w = self.db.get_withdrawal(wid)
        # Unknown outcome: the claim is held (broadcasting), never
        # silently returned to signed for a blind resend.
        self.assertEqual(w["status"], "broadcasting")
        self.assertIn("broadcast_unknown",
                      [e["event"] for e in w["audit_trail"]])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("11"))
        # Reconcile by txid lookup instead of resending.
        w = self.service.reconcile_withdrawal_broadcast(wid, "realtx42")
        self.assertEqual(w["status"], "broadcast")
        self.assertEqual(w["tx_id"], "realtx42")
        self.db.complete_withdrawal(wid, "realtx42")
        self.assert_invariants()

    def test_broadcast_node_rejection_keeps_signed_retryable(self):
        wid = self.signed_withdrawal(key="bcast-reject")
        stub = StubBroadcastClient(
            errors={"sendtoaddress": RpcError("insufficient funds")})
        with self.assertRaises(BroadcastRejectedError):
            self.service.broadcast_withdrawal(wid, stub)
        w = self.db.get_withdrawal(wid)
        self.assertEqual(w["status"], "signed")
        self.assertIn("broadcast_failed",
                      [e["event"] for e in w["audit_trail"]])
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("11"))
        # Explicit operator retry after fixing the cause succeeds.
        stub2 = StubBroadcastClient(results={"sendtoaddress": "txretry"})
        w = self.service.broadcast_withdrawal(wid, stub2)
        self.assertEqual(w["tx_id"], "txretry")
        self.assert_invariants()

    def test_broadcast_only_from_signed(self):
        r = self.request(key="bcast-pending")
        stub = StubBroadcastClient()
        with self.assertRaises(ValueError):
            self.service.broadcast_withdrawal(r["withdrawal_id"], stub)
        self.assertEqual(stub.calls, [])
        self.assert_invariants()

    def test_broadcast_client_allowlist_readonly_client_still_blocks(self):
        # The shared read-only client still refuses broadcast methods,
        # before any network traffic.
        readonly = JsonRpcClient(
            host="127.0.0.1", port=1, cookie_path="/nonexistent-cookie")
        with self.assertRaises(MethodNotAllowed):
            readonly.call("sendtoaddress", [BOUND_DEST, "1"])
        bclient = BroadcastClient(
            host="127.0.0.1", port=1, cookie_path="/nonexistent-cookie")
        self.assertIn("sendtoaddress", BROADCAST_ALLOWED)
        self.assertIn("eth_sendRawTransaction", BROADCAST_ALLOWED)
        self.assertNotIn("sendrawtransaction", BROADCAST_ALLOWED)
        with self.assertRaises(MethodNotAllowed):
            bclient.call("sendmany", [])
        with self.assertRaises(MethodNotAllowed):
            bclient.call("sendrawtransaction", ["00"])


class AuditFixTests(WithdrawalTestBase):
    """Regressions for the independent Phase 6 audit findings."""

    def test_concurrent_broadcast_sends_exactly_once(self):
        # C1: two concurrent broadcast attempts; the DB claim must let
        # exactly one reach sendtoaddress.
        import threading
        import time

        wid = self.signed_withdrawal(key="race-1")

        class SlowStub:
            def __init__(self):
                self.calls = []
                self._lock = threading.Lock()

            def call(self, method, params=None):
                with self._lock:
                    self.calls.append((method, list(params or [])))
                if method == "sendtoaddress":
                    time.sleep(0.4)
                    return "tx-race"
                return "ok"

        stub = SlowStub()
        barrier = threading.Barrier(2)
        results = []

        def worker():
            d = ExchangeDB(self.db_path)
            d.initialize()
            try:
                barrier.wait(timeout=10)
                w = broadcast_withdrawal(
                    d, self.bound_adapter, stub, wid, passphrase="pw")
                results.append(("ok", w["tx_id"]))
            except BaseException as exc:
                results.append((type(exc).__name__, str(exc)[:60]))
            finally:
                d.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        sends = [c for c in stub.calls if c[0] == "sendtoaddress"]
        self.assertEqual(len(sends), 1, "double-pay: %r" % (results,))
        self.assertEqual(sorted(r[0] for r in results), ["ValueError", "ok"])
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "broadcast")
        self.assert_invariants()

    def test_claim_blocks_resend_and_stale_token_cannot_record(self):
        wid = self.signed_withdrawal(key="claim-1")
        claimed = self.db.claim_broadcast(wid)
        self.assertEqual(claimed["status"], "broadcasting")
        self.assertTrue(claimed["claim_token"])
        stub = StubBroadcastClient(results={"sendtoaddress": "tx-claim"})
        with self.assertRaises(ValueError):
            broadcast_withdrawal(self.db, self.bound_adapter, stub, wid)
        self.assertEqual(stub.calls, [])
        with self.assertRaises(ValueError):
            self.db.record_broadcast(wid, "tx-claim", claim_token="bogus")
        w = self.db.record_broadcast(
            wid, "tx-claim", claim_token=claimed["claim_token"])
        self.assertEqual(w["status"], "broadcast")
        self.assert_invariants()

    def test_fee_never_passed_as_rate(self):
        # H1: reserved fee=5 must not appear as a sendtoaddress parameter.
        wid = self.signed_withdrawal(amount="10", fee="5", key="fee-1")
        stub = StubBroadcastClient(results={"sendtoaddress": "txfee"})
        broadcast_withdrawal(self.db, self.bound_adapter, stub, wid)
        params = [c[1] for c in stub.calls if c[0] == "sendtoaddress"][0]
        self.assertEqual(params, [BOUND_DEST, "10"])
        self.assert_invariants()

    def test_eth_payload_mismatch_refused_before_send(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="eth-mismatch")
        stub = StubBroadcastClient(
            results={"eth_sendRawTransaction": "0xhash"})
        wrong_dest = make_signed_raw("0x" + "c" * 40, ETH_VALUE_WEI)
        with self.assertRaises(BroadcastVerificationError):
            broadcast_withdrawal(
                self.db, self.eth_adapter, stub, wid,
                signed_raw_tx=wrong_dest)
        wrong_value = make_signed_raw(ETH_DEST, ETH_VALUE_WEI + 1)
        with self.assertRaises(BroadcastVerificationError):
            broadcast_withdrawal(
                self.db, self.eth_adapter, stub, wid,
                signed_raw_tx=wrong_value)
        wrong_chain = make_signed_raw(ETH_DEST, ETH_VALUE_WEI, chain_id=1)
        with self.assertRaises(BroadcastVerificationError):
            broadcast_withdrawal(
                self.db, self.eth_adapter, stub, wid,
                signed_raw_tx=wrong_chain)
        self.assertEqual(stub.calls, [])  # nothing was ever sent
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "signed")
        self.assert_invariants()

    def test_eth_reverted_tx_reconcile_rejected(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="eth-reverted")
        rpc = FakeRpc(responses={
            "eth_getTransactionReceipt": {"status": "0x0",
                                          "gasUsed": "0x5208"}})
        adapter = EthereumAdapter(ETHEREUM_LOCAL, rpc)
        with self.assertRaises(BroadcastVerificationError):
            reconcile_broadcast(self.db, adapter, wid, "0xdead")
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "signed")
        bal = self.db.get_balance(self.trader["id"], self.eth["id"])
        self.assertEqual(bal["locked"], Decimal("1.501"))
        self.assert_invariants()

    def test_eth_post_send_lookup_mismatch_blocks_recording(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="eth-postmismatch")
        rpc = FakeRpc(responses={
            "eth_getTransactionByHash": {
                "hash": "0xhash", "from": "0x" + "b" * 40,
                "to": "0x" + "d" * 40, "value": hex(ETH_VALUE_WEI),
                "blockNumber": "0x64", "blockHash": "0xblock",
                "gas": "0x5208", "gasPrice": "0x0", "input": "0x",
                "nonce": "0x0"}})
        adapter = EthereumAdapter(ETHEREUM_LOCAL, rpc)
        raw = make_signed_raw(ETH_DEST, ETH_VALUE_WEI)
        # Node returns the CORRECT hash for the payload, so the failure
        # must come from the lookup verification (wrong recipient).
        stub = StubBroadcastClient(
            results={"eth_sendRawTransaction": eth_hash(raw)})
        with self.assertRaises(BroadcastVerificationError):
            broadcast_withdrawal(self.db, adapter, stub, wid, signed_raw_tx=raw)
        w = self.db.get_withdrawal(wid)
        self.assertEqual(w["status"], "broadcasting")  # claimed, incident
        self.assertIn("broadcast_failed",
                      [e["event"] for e in w["audit_trail"]])
        self.assert_invariants()

    def test_unlock_timeout_relocks_and_releases_claim(self):
        wid = self.signed_withdrawal(key="unlock-timeout")
        stub = StubBroadcastClient(errors={
            "walletpassphrase": BroadcastUnknownError("unlock timeout")})
        with self.assertRaises(BroadcastUnknownError):
            broadcast_withdrawal(
                self.db, self.bound_adapter, stub, wid, passphrase="pw")
        self.assertEqual(stub.methods(), ["walletpassphrase", "walletlock"])
        self.assertNotIn("sendtoaddress", stub.methods())
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "signed")
        self.assert_invariants()

    def test_chain_mismatch_rejected_in_prepare_and_plan(self):
        # H3: configured-vs-actual chain identity is enforced.
        bad_bound_rpc = FakeRpc(responses={
            "getblockchaininfo": {"chain": "testnet", "blocks": 7,
                                  "bestblockhash": "t"}})
        adapter = BoundAdapter(BOUND_REGTEST, bad_bound_rpc)
        with self.assertRaises(NetworkMismatchError):
            adapter.prepare_withdrawal(BOUND_DEST, Decimal("1"))
        bad_btc_rpc = FakeRpc(responses={
            "getblockchaininfo": {"chain": "mainnet", "blocks": 7,
                                  "bestblockhash": "m"}})
        btc_adapter = BitcoinAdapter(BITCOIN_REGTEST, bad_btc_rpc)
        with self.assertRaises(NetworkMismatchError):
            btc_adapter.prepare_withdrawal(BTC_DEST, Decimal("1"))
        # Service plan path inherits the check and reserves nothing.
        service = PersistentDepositScanService(
            self.db, {"bound-regtest": adapter})
        with self.assertRaises(NetworkMismatchError):
            service.plan_withdrawal(
                "bound-regtest", BOUND_DEST, Decimal("1"),
                self.trader["id"], self.bound["id"])
        self.assertEqual(self.db.list_withdrawals(), [])
        self.assert_invariants()

    def test_cross_user_and_payload_conflicting_idempotency_key(self):
        r1 = self.request(key="shared-1")
        with self.assertRaises(ValueError):
            self.db.request_withdrawal(
                self.trader2["id"], self.bound["id"], BOUND_DEST,
                Decimal("10"), fee=Decimal("1"), idempotency_key="shared-1")
        with self.assertRaises(ValueError):
            self.db.request_withdrawal(
                self.trader["id"], self.bound["id"], BOUND_DEST,
                Decimal("99"), fee=Decimal("1"), idempotency_key="shared-1")
        bal2 = self.db.get_balance(self.trader2["id"], self.bound["id"])
        self.assertEqual(bal2["locked"], Decimal("0"))
        self.assertEqual(len(self.db.list_withdrawals()), 1)
        self.assert_invariants()

    def test_empty_destination_rejected_at_db_layer(self):
        with self.assertRaises(ValueError):
            self.db.request_withdrawal(
                self.trader["id"], self.bound["id"], "", Decimal("1"))
        with self.assertRaises(ValueError):
            self.db.request_withdrawal(
                self.trader["id"], self.bound["id"], None, Decimal("1"))
        with self.assertRaises(ValueError):
            self.db.request_withdrawal(
                self.trader["id"], self.bound["id"], "   ", Decimal("1"))
        self.assertEqual(self.db.list_withdrawals(), [])
        self.assert_invariants()

    def test_authenticated_admin_identity_required_and_matched(self):
        r = self.request(key="auth-1")
        with self.assertRaises(PermissionError):
            self.db.approve_withdrawal(r["withdrawal_id"], self.admin["id"])
        with self.assertRaises(PermissionError):
            self.db.approve_withdrawal(
                r["withdrawal_id"], self.admin["id"],
                authenticated_approver_id=self.trader["id"])
        with self.assertRaises(PermissionError):
            self.db.reject_withdrawal(
                r["withdrawal_id"], self.admin["id"],
                authenticated_approver_id=self.trader2["id"])
        self.db.approve_withdrawal(
            r["withdrawal_id"], self.admin["id"],
            authenticated_approver_id=self.admin["id"])
        self.assert_invariants()

    def test_duplicate_txid_after_send_becomes_incident(self):
        w1 = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="dup-eth-1")
        w2 = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="dup-eth-2")
        raw = make_signed_raw(ETH_DEST, ETH_VALUE_WEI)
        stub = StubBroadcastClient(
            results={"eth_sendRawTransaction": eth_hash(raw)})
        first = broadcast_withdrawal(
            self.db, self.eth_adapter, stub, w1, signed_raw_tx=raw)
        self.assertEqual(first["status"], "broadcast")
        with self.assertRaises(BroadcastVerificationError):
            broadcast_withdrawal(
                self.db, self.eth_adapter, stub, w2, signed_raw_tx=raw)
        w2d = self.db.get_withdrawal(w2)
        self.assertEqual(w2d["status"], "broadcasting")
        self.assertIn("broadcast_failed",
                      [e["event"] for e in w2d["audit_trail"]])
        # A further broadcast attempt is blocked at the claim: the
        # already-sent transaction is never blindly resent.
        sends = [c for c in stub.calls
                 if c[0] == "eth_sendRawTransaction"]
        with self.assertRaises(ValueError):
            broadcast_withdrawal(
                self.db, self.eth_adapter, stub, w2, signed_raw_tx=raw)
        self.assertEqual(
            len([c for c in stub.calls
                 if c[0] == "eth_sendRawTransaction"]), len(sends))
        self.assert_invariants()

    def test_eth_typed2_payload_verified_and_broadcast(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="eth-typed2")
        # EIP-1559 typed payload: [chainId, nonce, maxPriority, maxFee,
        # gasLimit, to, value, data, accessList, yParity, r, s]
        fields = [1337, 0, 1, 2, 21000, bytes.fromhex(ETH_DEST[2:]),
                  ETH_VALUE_WEI, b"", [], 0, 1, 1]
        raw = "0x02" + _rlp_encode(fields).hex()
        stub = StubBroadcastClient(
            results={"eth_sendRawTransaction": eth_hash(raw)})
        w = broadcast_withdrawal(
            self.db, self.eth_adapter, stub, wid, signed_raw_tx=raw)
        self.assertEqual(w["status"], "broadcast")
        self.assertEqual(w["tx_id"], eth_hash(raw))
        self.assertEqual(stub.calls[0][1], [raw])
        self.assert_invariants()

    def test_credentials_error_releases_claim_not_rejection(self):
        wid = self.signed_withdrawal(key="cred-1")
        stub = StubBroadcastClient(errors={
            "sendtoaddress":
                RpcError("no RPC credentials configured (cookie)")})
        with self.assertRaises(RpcError):
            broadcast_withdrawal(self.db, self.bound_adapter, stub, wid)
        w = self.db.get_withdrawal(wid)
        self.assertEqual(w["status"], "signed")  # claim released
        events = [e["event"] for e in w["audit_trail"]]
        self.assertIn("broadcast_failed", events)
        bal = self.db.get_balance(self.trader["id"], self.bound["id"])
        self.assertEqual(bal["locked"], Decimal("11"))
        self.assert_invariants()


class EthHashVerificationTests(WithdrawalTestBase):
    """Local Keccak-256 verification of ETH signed raw transactions."""

    def test_keccak256_known_vectors(self):
        vectors = {
            b"": "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470",
            b"abc": "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45",
            b"hello world": "47173285a8d7341e5e972fc677286384f802f8ef42a5ec5f03bbfa254cb01fad",
            b"The quick brown fox jumps over the lazy dog":
                "4d741b6f1eb29cb2a9b9911c82f56fa8d73b04959d3d9d222895df6c0b28aa15",
            b"\x80": "56e81f171bcc55a6ff8345e692c0f86e5b48e01b996cadc001622fb5e363b421",
        }
        for data, expected in vectors.items():
            self.assertEqual(keccak256(data).hex(), expected, repr(data[:12]))
        # Keccak-256 is NOT standardized SHA3-256 (different suffix).
        self.assertNotEqual(keccak256(b"").hex(),
                            hashlib.sha3_256(b"").hexdigest())

    def test_keccak_sponge_matches_shake256_oracle_multiblock(self):
        # Same Keccak-f1600 permutation/absorb with the SHAKE suffix
        # (0x1F) must match hashlib.shake_256 at every padding edge,
        # including multi-block inputs and the rate boundary.
        for n in (0, 1, 135, 136, 137, 200, 500):
            data = bytes((i * 7 + 3) % 256 for i in range(n))
            self.assertEqual(
                keccak_sponge(data, 0x1F, 64).hex(),
                hashlib.shake_256(data).digest(64).hex(),
                f"len={n}",
            )

    def test_returned_hash_mismatch_fails_closed(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="eth-hash-mismatch")
        raw = make_signed_raw(ETH_DEST, ETH_VALUE_WEI)
        stub = StubBroadcastClient(
            results={"eth_sendRawTransaction": "0x" + "0" * 64})
        with self.assertRaises(BroadcastVerificationError):
            broadcast_withdrawal(
                self.db, self.eth_adapter, stub, wid, signed_raw_tx=raw)
        self.assertEqual(len(stub.calls), 1)  # sent once, never recorded
        w = self.db.get_withdrawal(wid)
        self.assertEqual(w["status"], "broadcasting")  # claimed incident
        self.assertIsNone(w["tx_id"])
        failed = [e for e in w["audit_trail"]
                  if e["event"] == "broadcast_failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("hash mismatch", failed[0]["detail"])
        # No blind resend: the held claim blocks any second send.
        with self.assertRaises(ValueError):
            broadcast_withdrawal(
                self.db, self.eth_adapter, stub, wid, signed_raw_tx=raw)
        self.assertEqual(len(stub.calls), 1)
        bal = self.db.get_balance(self.trader["id"], self.eth["id"])
        self.assertEqual(bal["locked"], Decimal("1.501"))
        self.assert_invariants()

    def test_malformed_raw_fails_before_send(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="eth-malformed")
        stub = StubBroadcastClient(
            results={"eth_sendRawTransaction": "0xhash"})
        for bad in ("0xzz", "0xdeadbeef", "not-hex"):
            with self.assertRaises(BroadcastVerificationError):
                broadcast_withdrawal(
                    self.db, self.eth_adapter, stub, wid, signed_raw_tx=bad)
        self.assertEqual(stub.calls, [])
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "signed")
        self.assert_invariants()

    def test_reconcile_hash_mismatch_and_match(self):
        wid = self.signed_withdrawal(
            amount="1.5", fee="0.001", asset=self.eth, dest=ETH_DEST,
            key="eth-reconcile-hash")
        raw = make_signed_raw(ETH_DEST, ETH_VALUE_WEI)
        good_hash = eth_hash(raw)
        with self.assertRaises(BroadcastVerificationError):
            reconcile_broadcast(
                self.db, self.eth_adapter, wid, "0x" + "0" * 64,
                signed_raw_tx=raw)
        self.assertEqual(self.db.get_withdrawal(wid)["status"], "signed")
        w = reconcile_broadcast(
            self.db, self.eth_adapter, wid, good_hash, signed_raw_tx=raw)
        self.assertEqual(w["status"], "broadcast")
        self.assertEqual(w["tx_id"], good_hash)
        self.assert_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=2)
