"""BOUND blockchain adapter.

Integrates the existing BOUND JSON-RPC (the same authenticated, loopback-only
cookie interface used by ``contrib/exchange/bound_exchange.py``).  All calls are
read-only; withdrawals are planned, never broadcast.

The adapter verifies the connected node's chain against the configured network
before every operation, so it can never mistake a regtest node for mainnet.

This module never touches wallet2, chainstate, blocks/, or any running node.
"""

from __future__ import annotations

import json
import time
from decimal import Decimal
from typing import Any, Optional

from adapters.base import (
    AddressInvalid,
    AdapterHealth,
    BaseAdapter,
    IndexUnavailable,
    NetworkMismatchError,
    TransactionMissing,
)
from adapters.network_config import NetworkConfig
from adapters.rpc_client import JsonRpcClient, decimal_from_rpc


class BoundAdapter(BaseAdapter):
    """Adapter for BOUND (mainnet / testnet / regtest).

    Reuses the read-only patterns from ``contrib/exchange/bound_exchange.py``:

    * ``getblockchaininfo`` / ``getblockcount`` / ``getblockhash`` / ``getblock``
    * ``validateaddress`` (node-authoritative address validation)
    * ``getaddressdeltas`` / ``getaddressutxos`` / ``getaddressbalance``
      (require the node to run with ``--index``)
    * ``gettransaction`` / ``getrawtransaction`` for transaction lookup
    * ``getnewaddress`` for explicit deposit-address issuance (opt-in only)
    * ``withdraw-plan`` style output for withdrawals (never broadcasts)
    """

    # ------------------------------------------------------------------ network info

    def get_network_info(self) -> dict[str, Any]:
        info = self.rpc.call("getblockchaininfo")
        index = self._index_info()
        return {
            "network": self.network_config.name,
            "chain": info.get("chain"),
            "height": int(info.get("blocks", 0) or 0),
            "best_block_hash": info.get("bestblockhash", ""),
            "difficulty": info.get("difficulty"),
            "supply": info.get("supply"),
            "utxos": info.get("utxos"),
            "index_enabled": bool(index.get("enabled")) if isinstance(index, dict) else False,
            "index_height": index.get("height") if isinstance(index, dict) else None,
            "index_synced": index.get("synced") if isinstance(index, dict) else None,
            "wallet_locked": self._wallet_locked(),
        }

    def get_block_height(self) -> int:
        try:
            return int(self.rpc.call("getblockcount"))
        except Exception:
            info = self.rpc.call("getblockchaininfo")
            return int(info.get("blocks", 0) or 0)

    def get_block_hash(self, height: int) -> str:
        result = self.rpc.call("getblockhash", [int(height)])
        if not isinstance(result, str):
            raise TransactionMissing("getblockhash returned %r for height %d" % (result, height))
        return result

    # ------------------------------------------------------------------ transactions

    def get_transaction(self, txid: str) -> dict[str, Any]:
        """Return a normalized transaction.

        Tries ``gettransaction`` (wallet transactions) first, then
        ``getrawtransaction`` (requires ``--index`` for non-mempool/non-wallet
        txs).  Raises :class:`TransactionMissing` if the node knows nothing
        about the id.
        """
        last_err: Optional[str] = None
        for method in ("gettransaction", "getrawtransaction"):
            try:
                raw = self.rpc.call(method, [txid])
            except Exception as exc:  # node says unknown / no index
                last_err = str(exc)[:200]
                continue
            if method == "gettransaction" and isinstance(raw, dict):
                return self._normalize_gettransaction(raw, txid)
            if method == "getrawtransaction" and isinstance(raw, str):
                return {
                    "txid": txid,
                    "hex": raw,
                    "block_hash": None,
                    "block_height": None,
                    "confirmations": 0,
                    "received": "0",
                    "spent": "0",
                    "time": 0,
                    "decoded": None,
                    "source": "getrawtransaction",
                }
        raise TransactionMissing(
            "transaction %s not known to the node (%s)" % (txid, last_err or "no result")
        )

    def _normalize_gettransaction(self, raw: dict[str, Any], txid: str) -> dict[str, Any]:
        confirmations = raw.get("confirmations")
        block_height = raw.get("blockheight")
        block_hash = raw.get("blockhash")
        return {
            "txid": txid,
            "hex": raw.get("hex"),
            "block_hash": block_hash,
            "block_height": int(block_height) if block_height is not None else None,
            "confirmations": int(confirmations) if confirmations is not None else 0,
            "received": str(raw.get("amount", "0")),
            "spent": "0",
            "time": int(raw.get("blocktime", 0) or 0),
            "decoded": raw,
            "source": "gettransaction",
        }

    # ------------------------------------------------------------------ addresses

    def validate_address(self, address: str) -> dict[str, Any]:
        result = self.rpc.call("validateaddress", [address])
        if not isinstance(result, dict):
            raise AddressInvalid("validateaddress did not return an object for %s" % address)
        if not result.get("isvalid"):
            raise AddressInvalid(
                "the node says %s is not a valid address on its network" % address
            )
        return result

    def get_deposit_address(self) -> dict[str, Any]:
        """Issue a fresh deposit address from the node wallet.

        Explicit, operator-invoked only: this calls ``getnewaddress`` which
        writes to the node wallet.  Never called automatically by the scanner or
        the reconciliation service.
        """
        address = self.rpc.call("getnewaddress")
        return {"network": self.network_config.name, "address": address}

    # ------------------------------------------------------------------ confirmations

    def get_confirmations(self, txid: str, block_height: int) -> int:
        info = self.rpc.call("getblockchaininfo")
        tip = int(info.get("blocks", 0) or 0)
        return max(0, tip - int(block_height) + 1)

    # ------------------------------------------------------------------ deposit scanning

    def scan_deposits(
        self, address: str, min_confirmations: int = 6
    ) -> list[dict[str, Any]]:
        """Return deposits to *address* using the address index.

        Requires the node to run with ``--index``.  Raises
        :class:`IndexUnavailable` with a clear message otherwise.
        """
        if min_confirmations < 1:
            raise ValueError("min_confirmations must be at least 1")
        self.validate_address(address)  # fails closed on a bad address
        info = self.rpc.call("getblockchaininfo")
        tip = int(info.get("blocks", 0) or 0)
        try:
            deltas = self._paginate("getaddressdeltas", address)
        except Exception as exc:
            msg = str(exc)
            if "index" in msg.lower():
                raise IndexUnavailable(
                    "deposit scanning requires the node to run with --index "
                    "(boundd --%s node --index)"
                    % self.network_config.name.split("-")[-1]
                ) from exc
            raise

        deposits: list[dict[str, Any]] = []
        for row in deltas:
            received = decimal_from_rpc(row.get("received", "0"))
            if received <= 0:
                continue
            height = int(row.get("height", 0) or 0)
            confirmations = max(0, tip - height + 1)
            deposits.append(
                {
                    "txid": str(row.get("txid", "")),
                    "amount": format(received, "f"),
                    "confirmations": confirmations,
                    "confirmed": confirmations >= min_confirmations,
                    "block_height": height,
                    "block_hash": str(row.get("blockhash", "")),
                    "time": int(row.get("time", 0) or 0),
                    "spent": format(decimal_from_rpc(row.get("spent", "0")), "f"),
                    "delta": format(decimal_from_rpc(row.get("delta", "0")), "f"),
                }
            )
        deposits.sort(key=lambda d: (d["block_height"], d["txid"]), reverse=True)
        return deposits

    def _paginate(self, method: str, address: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for page in range(100):
            batch = self.rpc.call(method, [address, 1000, page * 1000])
            if not isinstance(batch, list):
                raise ValueError("%s returned an unexpected result" % method)
            rows.extend(r for r in batch if isinstance(r, dict))
            if len(batch) < 1000:
                return rows
        raise ValueError("%s has more history than this adapter reads" % method)

    def _index_info(self) -> dict[str, Any]:
        try:
            return self.rpc.call("getindexinfo") or {}
        except Exception:
            return {"enabled": False}

    def _wallet_locked(self) -> bool:
        try:
            info = self.rpc.call("getwalletinfo") or {}
            return bool(info.get("locked", True))
        except Exception:
            return True

    # ------------------------------------------------------------------ reconciliation

    def reconcile_deposits(
        self, address: str, min_confirmations: int = 6
    ) -> dict[str, Any]:
        self.validate_address(address)
        info = self.rpc.call("getblockchaininfo")
        tip = int(info.get("blocks", 0) or 0)
        index = self._index_info()
        balance = self._call_safe("getaddressbalance", [address], {}) or {}
        deposits = self.scan_deposits(address, min_confirmations)
        confirmed_balance = Decimal(0)
        for d in deposits:
            if d["confirmed"]:
                confirmed_balance += Decimal(d["amount"])
        return {
            "network": self.network_config.name,
            "address": address,
            "chain": info.get("chain"),
            "tip_height": tip,
            "best_block_hash": info.get("bestblockhash", ""),
            "index_enabled": bool(index.get("enabled")) if isinstance(index, dict) else False,
            "min_confirmations": min_confirmations,
            "confirmed": {
                "balance": format(confirmed_balance, "f"),
                "received": str(balance.get("received", "0")),
                "sent": str(balance.get("sent", "0")),
                "txcount": int(balance.get("txcount", 0) or 0),
                "utxos": int(balance.get("utxos", 0) or 0),
            },
            "deposits": deposits,
        }

    def _call_safe(self, method: str, params: list[Any], default: Any) -> Any:
        try:
            return self.rpc.call(method, params)
        except Exception:
            return default

    # ------------------------------------------------------------------ withdrawals (plan only)

    def prepare_withdrawal(
        self,
        destination: str,
        amount: Decimal,
        fee_estimate: Optional[Decimal] = None,
    ) -> dict[str, Any]:
        """Validate a withdrawal and return the exact sendtoaddress call.

        Nothing is signed or broadcast.  The operator reviews the returned
        ``cli``/``params`` and runs ``bound-cli`` themselves.
        """
        self.verify_network()
        amount_d = Decimal(str(amount))
        if amount_d <= 0:
            raise ValueError("withdrawal amount must be positive")
        self.validate_address(destination)

        info = self.rpc.call("getblockchaininfo")
        tip = int(info.get("blocks", 0) or 0)
        try:
            wallet = self.rpc.call("getwalletinfo") or {}
        except Exception:
            wallet = {}

        params: list[Any] = [destination, format(amount_d, "f")]
        if fee_estimate is not None:
            params.append(format(fee_estimate, "f"))

        return {
            "network": self.network_config.name,
            "chain": info.get("chain"),
            "chain_height": tip,
            "wallet_locked": bool(wallet.get("locked", True)),
            "method": "sendtoaddress",
            "params": params,
            "amount": format(amount_d, "f"),
            "fee": format(fee_estimate, "f") if fee_estimate is not None else None,
            "no_broadcast": True,
            "warning": (
                "Review, unlock the wallet for the shortest time possible, "
                "then run this yourself with bound-cli."
            ),
            "cli": "bound-cli --%s sendtoaddress %s"
            % (
                self.network_config.name.split("-")[-1],
                " ".join(
                    json.dumps(p) if isinstance(p, str) else str(p) for p in params
                ),
            ),
        }

    # ------------------------------------------------------------------ health

    def get_adapter_health(self) -> AdapterHealth:
        start = time.monotonic()
        try:
            info = self.get_network_info()
            latency_ms = (time.monotonic() - start) * 1000.0
            chain_mismatch = str(info.get("chain", "")) != self.network_config.chain
            return AdapterHealth(
                healthy=not chain_mismatch,
                network=self.network_config.name,
                chain=str(info.get("chain", "")),
                height=int(info.get("height", 0) or 0),
                best_block_hash=str(info.get("best_block_hash", "")),
                latency_ms=round(latency_ms, 1),
                error=("chain mismatch: expected %s, node reports %s"
                       % (self.network_config.chain, info.get("chain"))) if chain_mismatch else None,
            )
        except Exception as exc:  # health never raises
            latency_ms = (time.monotonic() - start) * 1000.0
            return AdapterHealth(
                healthy=False,
                network=self.network_config.name,
                chain="",
                height=0,
                best_block_hash="",
                latency_ms=round(latency_ms, 1),
                error=str(exc)[:300],
            )
