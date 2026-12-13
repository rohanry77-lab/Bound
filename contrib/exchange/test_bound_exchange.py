"""Tests for the read-only BOUND exchange helper.

Run from the repository root:

    python3 -m unittest discover -s contrib/exchange -v

The tests use a fake RPC and temporary files. They never read the real cookie,
wallet, chain data or private keys, and they never broadcast a transaction.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("bound_exchange.py")
SPEC = importlib.util.spec_from_file_location("bound_exchange", MODULE_PATH)
assert SPEC and SPEC.loader
bound_exchange = importlib.util.module_from_spec(SPEC)
sys.modules["bound_exchange"] = bound_exchange
SPEC.loader.exec_module(bound_exchange)


class FakeRpc:
    def __init__(self, chain: str = "mainnet", tip: int = 105, index: bool = True):
        self.chain = chain
        self.tip = tip
        self.index = index
        self.calls: list[tuple[str, list]] = []
        self.deltas = [
            {"txid": "a" * 64, "height": 100, "time": 1000, "received": "5", "spent": "0", "delta": "5"},
            {"txid": "b" * 64, "height": 40, "time": 900, "received": "50", "spent": "0", "delta": "50"},
        ]
        self.utxos = [
            {"txid": "b" * 64, "vout": 0, "amount": "50", "height": 40, "confirmations": 66, "coinbase": True},
            {"txid": "c" * 64, "vout": 0, "amount": "2", "height": 1, "confirmations": 105, "coinbase": True},
        ]

    def call(self, method: str, params: list | None = None):
        self.calls.append((method, params or []))
        if method == "getblockchaininfo":
            return {"chain": self.chain, "blocks": self.tip, "bestblockhash": "f" * 64}
        if method == "getindexinfo":
            return {"enabled": self.index, "height": self.tip, "synced": True}
        if method == "validateaddress":
            return {"isvalid": str(params[0]).startswith("B")}
        if method == "getaddressbalance":
            return {"balance": "57", "received": "57", "sent": "0", "txcount": 2, "utxos": 2}
        if method == "getaddressdeltas":
            count = int(params[1]) if len(params) > 1 else 1000
            skip = int(params[2]) if len(params) > 2 else 0
            return self.deltas[skip : skip + count]
        if method == "getaddressutxos":
            count = int(params[1]) if len(params) > 1 else 1000
            skip = int(params[2]) if len(params) > 2 else 0
            return self.utxos[skip : skip + count]
        if method == "getwalletinfo":
            return {"locked": True}
        if method == "getnewaddress":
            return "Bnewaddress"
        raise AssertionError(f"unexpected method {method}")


class ExchangeTests(unittest.TestCase):
    def test_amounts_are_exact_and_positive(self) -> None:
        self.assertEqual(bound_exchange.parse_amount("1.25"), "1.25000000")
        for bad in ("0", "-1", "0.000000001", "21000001"):
            with self.assertRaises(ValueError):
                bound_exchange.parse_amount(bad)

    def test_network_mismatch_is_refused(self) -> None:
        rpc = FakeRpc(chain="testnet")
        with self.assertRaises(bound_exchange.RpcError):
            bound_exchange.reconcile(rpc, "Baddress", "mainnet")
        self.assertEqual(rpc.calls[0][0], "getblockchaininfo")

    def test_index_is_required(self) -> None:
        rpc = FakeRpc(index=False)
        with self.assertRaises(bound_exchange.RpcError):
            bound_exchange.reconcile(rpc, "Baddress", "mainnet")

    def test_reconcile_confirmations_and_coinbase_maturity(self) -> None:
        rpc = FakeRpc(tip=105)
        report = bound_exchange.reconcile(rpc, "Baddress", "mainnet", min_confirmations=6)
        self.assertEqual(report["network"], "mainnet")
        self.assertEqual(report["tip_height"], 105)
        by_txid = {row["txid"]: row for row in report["deposits"]}
        self.assertEqual(by_txid["a" * 64]["confirmations"], 6)
        self.assertTrue(by_txid["a" * 64]["confirmed"])
        self.assertEqual(by_txid["b" * 64]["confirmations"], 66)
        immature = {row["txid"]: row for row in report["immature_coinbase"]}
        self.assertFalse(immature["b" * 64]["mature"])
        self.assertTrue(immature["c" * 64]["mature"])

    def test_deposit_state_emits_new_and_reorg_events(self) -> None:
        rpc = FakeRpc(tip=105)
        report = bound_exchange.reconcile(rpc, "Baddress", "mainnet", min_confirmations=6)
        events, state = bound_exchange.deposit_events(report, {"seen": {}}, min_confirmations=6)
        self.assertEqual({event["txid"] for event in events}, {"a" * 64, "b" * 64})
        self.assertTrue(all(event["event"] == "deposit" for event in events))

        events, state = bound_exchange.deposit_events(report, state, min_confirmations=6)
        self.assertEqual(events, [])

        rpc.deltas = [row for row in rpc.deltas if row["txid"] != "a" * 64]
        report = bound_exchange.reconcile(rpc, "Baddress", "mainnet", min_confirmations=6)
        events, _state = bound_exchange.deposit_events(report, state, min_confirmations=6)
        self.assertEqual([event["event"] for event in events], ["reorg_or_unconfirmed"])
        self.assertEqual(events[0]["txid"], "a" * 64)

    def test_state_file_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            bound_exchange._save_state(path, {"seen": {}})
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(json.loads(path.read_text()), {"seen": {}})

    def test_withdraw_plan_only_reads(self) -> None:
        rpc = FakeRpc()
        plan = bound_exchange.withdraw_plan(rpc, "mainnet", "Baddress", "1.25", "10")
        self.assertEqual(plan["method"], "sendtoaddress")
        self.assertEqual(plan["params"], ["Baddress", "1.25000000", "10.00000000"])
        self.assertNotIn("sendtoaddress", [method for method, _ in rpc.calls])
        self.assertIn("bound-cli", plan["cli"])

    def test_cli_deposits_once_with_state(self) -> None:
        rpc = FakeRpc()
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            old = bound_exchange._rpc_from_args
            bound_exchange._rpc_from_args = lambda _args: rpc
            try:
                stdout = tempfile.NamedTemporaryFile("w+", delete=False)
                old_stdout = sys.stdout
                sys.stdout = stdout
                try:
                    code = bound_exchange.main(
                        [
                            "--network",
                            "mainnet",
                            "deposits",
                            "--address",
                            "Baddress",
                            "--min-confirmations",
                            "6",
                            "--state",
                            str(state),
                        ]
                    )
                finally:
                    sys.stdout = old_stdout
                    stdout.close()
                self.assertEqual(code, 0)
                lines = [json.loads(line) for line in Path(stdout.name).read_text().splitlines()]
                self.assertEqual(len(lines), 2)
                self.assertTrue(all(line["event"] == "deposit" for line in lines))
                self.assertTrue(state.is_file())
            finally:
                bound_exchange._rpc_from_args = old


if __name__ == "__main__":
    unittest.main()
