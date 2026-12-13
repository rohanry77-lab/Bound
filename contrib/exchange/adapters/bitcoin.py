"""Bitcoin Core blockchain adapter.

Implements the Phase 3 adapter interface over Bitcoin Core's JSON-RPC.
Native BTC only.  All calls are read-only; withdrawals are planned, never
broadcast.  Works with or without ``-addressindex`` / ``-txindex``: when an
address index is present it scans via ``getaddressdeltas``; otherwise it scans
recent blocks via ``getblock``/``getrawtransaction`` and skips transactions the
node cannot serve.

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
    TransactionMissing,
)
from adapters.network_config import NetworkConfig
from adapters.rpc_client import JsonRpcClient, JsonRpcError, decimal_from_rpc


class BitcoinAdapter(BaseAdapter):
    """Adapter for Bitcoin Core (mainnet / testnet / regtest)."""

    # How many blocks back to scan when no address index is available.
    DEFAULT_SCAN_LOOKBACK = 144  # ~1 day on Bitcoin mainnet

    # ------------------------------------------------------------------ network info

    def get_network_info(self) -> dict[str, Any]:
        info = self.rpc.call("getblockchaininfo")
        index = self._index_info()
        txindex = self._txindex_info()
        return {
            "network": self.network_config.name,
            "chain": info.get("chain"),
            "height": int(info.get("blocks", 0) or 0),
            "best_block_hash": info.get("bestblockhash", ""),
            "difficulty": info.get("difficulty"),
            "chainwork": info.get("chainwork"),
            "pruned": bool(info.get("pruned", False)),
            "index_enabled": bool(index.get("enabled")) if isinstance(index, dict) else False,
            "txindex_enabled": bool(txindex) if txindex is not None else None,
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
            raise TransactionMissing(
                "getblockhash returned %r for height %d" % (result, height)
            )
        return result

    # ------------------------------------------------------------------ transactions

    def get_transaction(self, txid: str) -> dict[str, Any]:
        """Return a normalized transaction.

        Uses ``getrawtransaction`` verbosity 2 (decoded, includes block info and
        confirmations) when available; falls back to the wallet's
        ``gettransaction``.  Raises TransactionMissing if unknown.
        """
        last_err: Optional[str] = None
        for method, params in (
            ("getrawtransaction", [txid, 2]),
            ("gettransaction", [txid]),
        ):
            try:
                raw = self.rpc.call(method, params)
            except Exception as exc:
                last_err = str(exc)[:200]
                continue
            if method == "getrawtransaction" and isinstance(raw, dict):
                return self._normalize_rawtx(raw, txid)
            if method == "gettransaction" and isinstance(raw, dict):
                tx = raw.get("transaction", raw)
                return self._normalize_rawtx(tx, txid)
        raise TransactionMissing(
            "transaction %s not known to the node (%s)" % (txid, last_err or "no result")
        )

    def _normalize_rawtx(self, raw: dict[str, Any], txid: str) -> dict[str, Any]:
        block_hash = raw.get("blockhash")
        block_height = raw.get("blockheight")
        confirmations = raw.get("confirmations")
        # Sum outputs belonging to watched addresses is done by the service;
        # here we report totals.
        total_out = Decimal(0)
        vout = raw.get("vout") or []
        for out in vout:
            try:
                total_out += Decimal(str(out.get("value", "0")))
            except Exception:
                pass
        return {
            "txid": txid,
            "hex": raw.get("hex"),
            "block_hash": block_hash,
            "block_height": int(block_height) if block_height is not None else None,
            "confirmations": int(confirmations) if confirmations is not None else 0,
            "received": str(total_out) if total_out else "0",
            "spent": "0",
            "time": int(raw.get("time", 0) or 0),
            "decoded": raw,
            "source": "getrawtransaction" if "blockhash" in raw else "gettransaction",
        }

    # ------------------------------------------------------------------ addresses

    def validate_address(self, address: str) -> dict[str, Any]:
        result = self.rpc.call("validateaddress", [address])
        if not isinstance(result, dict):
            raise AddressInvalid(
                "validateaddress did not return an object for %s" % address
            )
        if not result.get("isvalid"):
            raise AddressInvalid(
                "the node says %s is not a valid address on its network" % address
            )
        return result

    # ------------------------------------------------------------------ confirmations

    def get_confirmations(self, txid: str, block_height: int) -> int:
        info = self.rpc.call("getblockchaininfo")
        tip = int(info.get("blocks", 0) or 0)
        return max(0, tip - int(block_height) + 1)

    # ------------------------------------------------------------------ deposit scanning

    def scan_deposits(
        self, address: str, min_confirmations: int = 6
    ) -> list[dict[str, Any]]:
        if min_confirmations < 1:
            raise ValueError("min_confirmations must be at least 1")
        self.validate_address(address)
        info = self.rpc.call("getblockchaininfo")
        tip = int(info.get("blocks", 0) or 0)

        # Prefer the address index (fast, complete).
        try:
            deltas = self._paginate("getaddressdeltas", address)
            return self._deltas_to_deposits(deltas, tip, min_confirmations)
        except Exception as exc:
            msg = str(exc)
            if "index" not in msg.lower():
                raise

        # Fallback: scan recent blocks.  Without -txindex most historical
        # transactions are unavailable, so this reports what the node can serve.
        try:
            return self._scan_blocks_for_address(
                address, tip, min_confirmations
            )
        except Exception as exc:
            raise IndexUnavailable(
                "deposit scanning requires Bitcoin Core with -addressindex "
                "(or -txindex for block scanning); start bitcoind accordingly"
            ) from exc

    def _deltas_to_deposits(
        self, deltas: list[dict[str, Any]], tip: int, min_confirmations: int
    ) -> list[dict[str, Any]]:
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

    def _scan_blocks_for_address(
        self, address: str, tip: int, min_confirmations: int
    ) -> list[dict[str, Any]]:
        from_addr_cache: dict[str, list[dict[str, Any]]] = {}
        deposits: list[dict[str, Any]] = []
        start = max(0, tip - self.DEFAULT_SCAN_LOOKBACK + 1)
        for height in range(start, tip + 1):
            try:
                block_hash = self.get_block_hash(height)
                block = self.rpc.call("getblock", [block_hash, 1])  # verbose: tx ids
            except Exception:
                continue
            txids = block.get("tx") or []
            for txid in txids:
                tx = self._fetch_tx(txid)
                if not tx:
                    continue
                for out in tx.get("decoded", {}).get("vout", []) or []:
                    out_addr = None
                    try:
                        out_addr = (
                            (out.get("scriptPubKey") or {}).get("address")
                        ) or (
                            (out.get("scriptPubKey") or {}).get("addresses", [None])[0]
                        )
                    except Exception:
                        out_addr = None
                    if out_addr != address:
                        continue
                    try:
                        amount = Decimal(str(out.get("value", "0")))
                    except Exception:
                        amount = Decimal(0)
                    if amount <= 0:
                        continue
                    confirmations = max(0, tip - height + 1)
                    deposits.append(
                        {
                            "txid": txid,
                            "amount": format(amount, "f"),
                            "confirmations": confirmations,
                            "confirmed": confirmations >= min_confirmations,
                            "block_height": height,
                            "block_hash": block_hash,
                            "time": int(tx.get("time", 0) or 0),
                            "spent": "0",
                            "delta": format(amount, "f"),
                        }
                    )
        deposits.sort(key=lambda d: (d["block_height"], d["txid"]), reverse=True)
        return deposits

    def _fetch_tx(self, txid: str) -> Optional[dict[str, Any]]:
        try:
            return self.get_transaction(txid)
        except TransactionMissing:
            return None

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

    def _txindex_info(self) -> Optional[bool]:
        try:
            info = self.rpc.call("getblockchaininfo") or {}
            return bool(info.get("txindex"))
        except Exception:
            return None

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
            "min_confirmations": min_confirmations,
            "confirmed": {
                "balance": format(confirmed_balance, "f"),
                "txcount": len(deposits),
            },
            "deposits": deposits,
        }

    # ------------------------------------------------------------------ withdrawals (plan only)

    def prepare_withdrawal(
        self,
        destination: str,
        amount: Decimal,
        fee_estimate: Optional[Decimal] = None,
    ) -> dict[str, Any]:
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

        fee = fee_estimate if fee_estimate is not None else Decimal("0")
        params: list[Any] = [destination, format(amount_d, "f")]
        if fee_estimate is not None:
            params.append(format(fee, "f"))

        return {
            "network": self.network_config.name,
            "chain": info.get("chain"),
            "chain_height": tip,
            "wallet_locked": bool(wallet.get("locked", True)),
            "method": "sendtoaddress",
            "params": params,
            "amount": format(amount_d, "f"),
            "fee": format(fee, "f"),
            "no_broadcast": True,
            "warning": (
                "Review, unlock the wallet for the shortest time possible, "
                "then run this yourself with bitcoin-cli."
            ),
            "cli": "bitcoin-cli --%s sendtoaddress %s"
            % (
                self.network_config.name.split("-")[-1],
                " ".join(
                    json.dumps(p) if isinstance(p, str) else str(p) for p in params
                ),
            ),
        }

    # ------------------------------------------------------------------ fee estimation

    def estimate_fee(self, conf_target: int = 2) -> dict[str, Any]:
        """Return a fee estimate (BTC/kvB) without broadcasting."""
        try:
            result = self.rpc.call("estimatesmartfee", [int(conf_target)])
        except Exception as exc:
            raise JsonRpcError("fee estimate unavailable: %s" % exc) from exc
        if not isinstance(result, dict):
            raise JsonRpcError("estimatesmartfee returned an unexpected result")
        return {
            "conf_target": int(conf_target),
            "fee_rate": result.get("feerate"),
            "blocks": result.get("blocks"),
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
        except Exception as exc:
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



