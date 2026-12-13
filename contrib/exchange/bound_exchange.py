#!/usr/bin/env python3
"""Read-only BOUND exchange helper: deposits, confirmations, reconciliation.

This tool never signs or broadcasts a transaction. It talks to a local BOUND node
over its authenticated JSON-RPC socket (loopback only) and prints JSON for an
exchange's deposit watcher or reconciliation job. Withdrawals are deliberately a
separate, explicitly confirmed step; ``withdraw-plan`` prints the exact RPC call
for an operator to review and run with ``bound-cli``.

The node must run with ``--index`` for address history (``getaddressbalance``,
``getaddressdeltas``, ``getaddressutxos``). Without it the tool stops with a clear
error instead of guessing from incomplete wallet history.

Examples (cookie and ports are per network):

    python3 bound_exchange.py --network mainnet reconcile --address B...
    python3 bound_exchange.py --network mainnet deposits --address B... \
        --min-confirmations 6 --state /var/lib/exchange/bound-deposits.json
    python3 bound_exchange.py --network mainnet withdraw-plan \
        --address B... --amount 1.25

The RPC cookie is read from the node's data directory and is never printed or
written to the state file.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

DEFAULT_PORTS = {"mainnet": 7332, "testnet": 18332, "regtest": 18543}
DEFAULT_DATADIRS = {
    "mainnet": Path("~/.bound/mainnet"),
    "testnet": Path("~/.bound/testnet"),
    "regtest": Path("~/.bound/regtest"),
}
COINBASE_MATURITY = 100
MAX_MONEY = Decimal("21000000")
COIN = Decimal("0.00000001")

# Only read-only methods, plus getnewaddress for issuing a deposit address.
ALLOWED = {
    "getblockchaininfo",
    "getindexinfo",
    "validateaddress",
    "getaddressbalance",
    "getaddressdeltas",
    "getaddressutxos",
    "getnewaddress",
    "getwalletinfo",
    "getmempoolinfo",
}


class RpcError(RuntimeError):
    pass


class Rpc:
    """Minimal JSON-RPC client with a strict read-only method allow-list."""

    def __init__(self, cookie: Path, port: int, timeout: int = 30):
        self.cookie = Path(cookie)
        self.port = int(port)
        self.timeout = int(timeout)

    def call(self, method: str, params: list[Any] | None = None) -> Any:
        if method not in ALLOWED:
            raise RpcError(f"method not allowed by this tool: {method}")
        if not self.cookie.is_file():
            raise RpcError(f"RPC cookie not found: {self.cookie}")
        credentials = self.cookie.read_text().strip()
        if not credentials:
            raise RpcError("RPC cookie is empty")
        body = json.dumps(
            {"jsonrpc": "2.0", "id": "bound-exchange", "method": method, "params": params or []}
        ).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/",
            data=body,
            headers={
                "Authorization": "Basic "
                + base64.b64encode(credentials.encode()).decode(),
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                reply = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise RpcError(f"node returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RpcError(f"cannot reach the node on 127.0.0.1:{self.port}") from exc
        if reply.get("error"):
            message = reply["error"].get("message", "RPC error")
            raise RpcError(str(message)[:500])
        return reply.get("result")


def parse_amount(text: str) -> str:
    """Return an 8-decimal BOUND amount string, rejecting zero/negative/too large."""
    try:
        value = Decimal(str(text))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("amount is not a number") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError("amount must be positive")
    if value > MAX_MONEY:
        raise ValueError("amount is larger than the total supply")
    quantized = value.quantize(COIN)
    if quantized != value:
        raise ValueError("amount has more than 8 decimal places")
    return format(quantized, "f")


def _as_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _chain(rpc: Rpc, network: str) -> dict[str, Any]:
    info = rpc.call("getblockchaininfo")
    actual = str(info.get("chain", ""))
    if actual != network:
        raise RpcError(
            f"network mismatch: this node is {actual!r}, expected {network!r}; refusing to continue"
        )
    return info


def _checked_address(rpc: Rpc, address: str) -> None:
    result = rpc.call("validateaddress", [address])
    if not isinstance(result, dict) or not result.get("isvalid"):
        raise RpcError("the node says this is not a valid address on its network")


def _require_index(rpc: Rpc) -> None:
    info = rpc.call("getindexinfo")
    if not isinstance(info, dict) or not info.get("enabled"):
        raise RpcError(
            "the node has no address index; start boundd with --index for deposits and reconciliation"
        )


def _paginate(
    rpc: Rpc,
    method: str,
    address: str,
    *,
    page_size: int = 1000,
    max_pages: int = 100,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(max_pages):
        batch = rpc.call(method, [address, page_size, page * page_size])
        if not isinstance(batch, list):
            raise RpcError(f"{method} returned an unexpected result")
        rows.extend(row for row in batch if isinstance(row, dict))
        if len(batch) < page_size:
            return rows
    raise RpcError(f"{method} has more history than this tool reads ({max_pages * page_size} rows)")


def reconcile(
    rpc: Rpc,
    address: str,
    network: str,
    *,
    min_confirmations: int = 6,
) -> dict[str, Any]:
    """Confirmed balance, history and per-deposit confirmations for one address."""
    if min_confirmations < 1:
        raise ValueError("min_confirmations must be at least 1")
    info = _chain(rpc, network)
    _checked_address(rpc, address)
    _require_index(rpc)

    tip = int(info.get("blocks", 0))
    summary = rpc.call("getaddressbalance", [address])
    deltas = _paginate(rpc, "getaddressdeltas", address)
    utxos = _paginate(rpc, "getaddressutxos", address)

    deposits: list[dict[str, Any]] = []
    for row in deltas:
        received = _as_decimal(row.get("received", "0"))
        if received <= 0:
            continue
        height = int(row.get("height", 0))
        confirmations = max(0, tip - height + 1)
        deposits.append(
            {
                "txid": str(row.get("txid", "")),
                "height": height,
                "confirmations": confirmations,
                "confirmed": confirmations >= min_confirmations,
                "received": format(received, "f"),
                "spent": format(_as_decimal(row.get("spent", "0")), "f"),
                "delta": format(_as_decimal(row.get("delta", "0")), "f"),
                "time": int(row.get("time", 0)),
            }
        )
    deposits.sort(key=lambda item: (item["height"], item["txid"]), reverse=True)

    coinbase = [
        {
            "txid": str(row.get("txid", "")),
            "vout": int(row.get("vout", 0)),
            "amount": str(row.get("amount", "0")),
            "height": int(row.get("height", 0)),
            "confirmations": int(row.get("confirmations", 0)),
            "mature": int(row.get("confirmations", 0)) >= COINBASE_MATURITY,
        }
        for row in utxos
        if row.get("coinbase")
    ]

    return {
        "network": network,
        "address": address,
        "tip_height": tip,
        "best_block_hash": str(info.get("bestblockhash", "")),
        "index": rpc.call("getindexinfo"),
        "confirmed": {
            "balance": str(summary.get("balance", "0")),
            "received": str(summary.get("received", "0")),
            "sent": str(summary.get("sent", "0")),
            "txcount": int(summary.get("txcount", 0)),
            "utxos": int(summary.get("utxos", 0)),
        },
        "min_confirmations": min_confirmations,
        "deposits": deposits,
        "immature_coinbase": coinbase,
    }


def _load_state(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {"seen": {}}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RpcError(f"cannot read state file {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("seen"), dict):
        raise RpcError(f"state file {path} has the wrong shape")
    return data


def _save_state(path: Path | None, state: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def deposit_events(
    report: dict[str, Any],
    state: dict[str, Any],
    *,
    min_confirmations: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compare a report with the last run's state: new deposits and disappeared ones."""
    seen: dict[str, Any] = dict(state.get("seen", {}))
    current: dict[str, Any] = {}
    events: list[dict[str, Any]] = []
    for deposit in report["deposits"]:
        if not deposit["confirmed"]:
            continue
        txid = deposit["txid"]
        current[txid] = {
            "height": deposit["height"],
            "received": deposit["received"],
        }
        if txid not in seen:
            events.append({"event": "deposit", **deposit})
    for txid, old in seen.items():
        if txid not in current:
            events.append(
                {
                    "event": "reorg_or_unconfirmed",
                    "txid": txid,
                    "previous_height": old.get("height"),
                    "previous_received": old.get("received"),
                    "min_confirmations": min_confirmations,
                }
            )
    next_state = {
        "network": report["network"],
        "address": report["address"],
        "seen": current,
    }
    return events, next_state


def withdraw_plan(rpc: Rpc, network: str, address: str, amount: str, fee_rate: str | None) -> dict[str, Any]:
    """Validate a withdrawal and return the exact sendtoaddress call, without calling it."""
    info = _chain(rpc, network)
    _checked_address(rpc, address)
    checked_amount = parse_amount(amount)
    params: list[Any] = [address, checked_amount]
    if fee_rate is not None:
        params.append(parse_amount(fee_rate))
    wallet = rpc.call("getwalletinfo")
    return {
        "network": network,
        "chain_height": int(info.get("blocks", 0)),
        "wallet_locked": bool(wallet.get("locked", True)),
        "method": "sendtoaddress",
        "params": params,
        "warning": "Review, unlock the wallet for the shortest time possible, then run this yourself.",
        "cli": "bound-cli --{} sendtoaddress {}".format(
            network if network != "mainnet" else "mainnet",
            " ".join(json.dumps(value) if isinstance(value, str) else str(value) for value in params),
        ),
    }


def _rpc_from_args(args: argparse.Namespace) -> Rpc:
    datadir = Path(args.datadir).expanduser() if args.datadir else DEFAULT_DATADIRS[args.network].expanduser()
    cookie = Path(args.cookie).expanduser() if args.cookie else datadir / ".cookie"
    port = args.rpc_port or DEFAULT_PORTS[args.network]
    return Rpc(cookie, port, args.timeout)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only BOUND exchange deposits and reconciliation",
        epilog="The RPC cookie is read from the node's data directory; it is never printed.",
    )
    parser.add_argument("--network", required=True, choices=sorted(DEFAULT_PORTS))
    parser.add_argument("--datadir", type=Path, help="node data directory (default ~/.bound/<network>)")
    parser.add_argument("--cookie", type=Path, help="RPC cookie file (default <datadir>/.cookie)")
    parser.add_argument("--rpc-port", type=int, help="override the network's default RPC port")
    parser.add_argument("--timeout", type=int, default=30)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="node, index and address status")
    status.add_argument("--address")

    recon = sub.add_parser("reconcile", help="confirmed balance and deposit history")
    recon.add_argument("--address", required=True)
    recon.add_argument("--min-confirmations", type=int, default=6)

    dep = sub.add_parser("deposits", help="emit new deposits and reorgs as JSON lines")
    dep.add_argument("--address", required=True)
    dep.add_argument("--min-confirmations", type=int, default=6)
    dep.add_argument("--state", type=Path, help="state file for de-duplication (mode 0600)")
    dep.add_argument("--watch", type=int, default=0, metavar="SECONDS", help="poll forever instead of once")
    dep.add_argument("--interval", type=int, default=30, metavar="SECONDS")

    new = sub.add_parser("new-address", help="ask the node's wallet for a fresh deposit address")
    del new  # address is printed as JSON

    plan = sub.add_parser("withdraw-plan", help="validate a withdrawal and print the RPC call")
    plan.add_argument("--address", required=True)
    plan.add_argument("--amount", required=True)
    plan.add_argument("--fee-rate", help="units per byte; omit for the node's next-block estimate")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    rpc = _rpc_from_args(args)
    try:
        if args.command == "status":
            info = _chain(rpc, args.network)
            result: dict[str, Any] = {
                "network": args.network,
                "height": info.get("blocks"),
                "best_block_hash": info.get("bestblockhash"),
                "index": rpc.call("getindexinfo"),
                "wallet": rpc.call("getwalletinfo"),
            }
            if args.address:
                result["address"] = rpc.call("validateaddress", [args.address])
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0

        if args.command == "new-address":
            print(json.dumps({"network": args.network, "address": rpc.call("getnewaddress")}))
            return 0

        if args.command == "withdraw-plan":
            plan = withdraw_plan(rpc, args.network, args.address, args.amount, args.fee_rate)
            print(json.dumps(plan, indent=2, sort_keys=True))
            return 0

        if args.command == "reconcile":
            report = reconcile(rpc, args.address, args.network, min_confirmations=args.min_confirmations)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0

        if args.command == "deposits":
            state_path = args.state
            state = _load_state(state_path)
            deadline = time.monotonic() + args.watch if args.watch > 0 else None
            while True:
                report = reconcile(rpc, args.address, args.network, min_confirmations=args.min_confirmations)
                events, next_state = deposit_events(report, state, min_confirmations=args.min_confirmations)
                state = next_state
                _save_state(state_path, state)
                for event in events:
                    print(json.dumps(event, sort_keys=True), flush=True)
                if deadline is None or time.monotonic() + max(5, args.interval) > deadline:
                    return 0
                time.sleep(max(5, args.interval))
    except (RpcError, ValueError) as exc:
        print(f"bound-exchange: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
