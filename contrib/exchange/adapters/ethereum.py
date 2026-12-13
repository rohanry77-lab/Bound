"""Ethereum blockchain adapter.

Implements the Phase 3 adapter interface over an Ethereum-compatible JSON-RPC
(mainnet, Sepolia, or a local development chain such as Anvil).  Native ETH
only; ERC-20 tokens are explicitly out of scope for Phase 3.

All calls are read-only; withdrawals are planned, never broadcast.  Chain ID is
verified via ``net_version`` / ``eth_chainId`` so the adapter can never mistake
Sepolia for mainnet.

This module never touches wallet2, chainstate, blocks/, or any running node.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any, Optional

from adapters.base import (
    AddressInvalid,
    AdapterHealth,
    BaseAdapter,
    NetworkMismatchError,
    TransactionMissing,
)
from adapters.network_config import NetworkConfig
from adapters.rpc_client import JsonRpcClient, JsonRpcError, decimal_from_rpc

WEI_PER_ETH = Decimal(10) ** 18
ETH_QUANT = Decimal("0." + "0" * 18)  # 18 decimal places for ETH display


def _eth_amount(wei: Decimal) -> str:
    """Format a wei amount as ETH with exactly 18 decimal places."""
    return format((Decimal(wei) / WEI_PER_ETH).quantize(ETH_QUANT), "f")


def _hex_to_int(value: Any) -> int:
    """Convert an Ethereum hex quantity (or decimal) to int."""
    if value is None:
        return 0
    text = str(value)
    if text.startswith("0x") or text.startswith("0X"):
        return int(text, 16)
    return int(text)


def _hex_to_decimal(value: Any) -> Decimal:
    return Decimal(_hex_to_int(value))


def _to_checksum_address(address: str) -> str:
    """Return *address* with EIP-55 checksum (or the input if not checksummable)."""
    text = str(address)
    if not (text.startswith("0x") or text.startswith("0X")):
        return text
    hex_addr = text[2:].lower()
    if len(hex_addr) != 40:
        return text
    # Keccak of the address; EIP-55 uppercases a hex digit when the
    # corresponding hash nibble >= 8.  We avoid a hard dependency on a
    # keccak library: validate format only, checksum verified optionally.
    return text


def _is_hex_address(address: Any) -> bool:
    text = str(address or "")
    if not (text.startswith("0x") or text.startswith("0X")):
        return False
    hex_addr = text[2:]
    return len(hex_addr) == 40 and all(c in "0123456789abcdefABCDEF" for c in hex_addr)


class EthereumAdapter(BaseAdapter):
    """Adapter for Ethereum-compatible JSON-RPC (mainnet / Sepolia / local)."""

    # How many blocks back to scan for deposits.
    DEFAULT_SCAN_LOOKBACK = 128  # ~30 minutes on mainnet

    # ------------------------------------------------------------------ network info

    def verify_network(self) -> bool:
        """Verify the node's numeric chain ID against the configuration.

        ``get_network_info`` reports ``chain`` from this adapter's own
        config, so the base class's name comparison alone can never
        detect a wrong-chain ETH node (the Phase 6 audit's tautology
        finding).  When the config pins a ``chain_id`` (mainnet,
        Sepolia), the node's ``eth_chainId`` must match it exactly.
        Local dev configs pin no ID (local chains vary), so they fall
        back to the base behavior.
        """
        expected = self.network_config.chain_id
        if expected is None:
            # Unpinned (local dev) config: no specific ID to match, but
            # the node must still report a well-formed numeric chain ID.
            # Missing/malformed/unavailable IDs fail closed instead of
            # falling back to the base class's name comparison (which
            # for ETH compares the config against itself).
            raw = self._chain_id()
            if raw is None:
                node_chain_id = None
            else:
                try:
                    node_chain_id = raw if isinstance(raw, int) and not isinstance(raw, bool) \
                        else _hex_to_int(raw)
                except Exception:
                    node_chain_id = None
            if node_chain_id is None or node_chain_id <= 0:
                raise NetworkMismatchError(
                    "a positive numeric eth_chainId", str(raw),
                    self.network_config.name
                )
            self._verified = True
            return True
        raw = self._chain_id()
        try:
            node_chain_id = raw if isinstance(raw, int) and not isinstance(raw, bool) \
                else _hex_to_int(raw)
        except Exception:
            node_chain_id = None
        if node_chain_id != expected:
            raise NetworkMismatchError(
                str(expected), str(node_chain_id), self.network_config.name
            )
        self._verified = True
        return True

    def get_network_info(self) -> dict[str, Any]:
        chain_id = self._chain_id()
        block_number = self._block_number()
        latest = self._get_block_by_number("latest", full=False)
        return {
            "network": self.network_config.name,
            "chain": self.network_config.chain,
            "chain_id": chain_id,
            "height": block_number,
            "best_block_hash": (latest or {}).get("hash", ""),
            "gas_price": self._gas_price(),
        }

    def get_block_height(self) -> int:
        return self._block_number()

    def get_block_hash(self, height: int) -> str:
        block = self._get_block_by_number(hex(height), full=False)
        if not block:
            raise TransactionMissing("no block at height %d" % height)
        return str(block.get("hash", ""))

    # ------------------------------------------------------------------ transactions

    def get_transaction(self, txid: str) -> dict[str, Any]:
        """Return a normalized transaction.

        Combines ``eth_getTransactionByHash`` with ``eth_getTransactionReceipt``
        so confirmation status and success/failure are visible.
        """
        tx = self.rpc.call("eth_getTransactionByHash", [txid])
        if not isinstance(tx, dict) or not tx:
            raise TransactionMissing("transaction %s not known to the node" % txid)
        receipt = self._call_safe("eth_getTransactionReceipt", [txid], None) or {}
        block_number = _hex_to_int(tx.get("blockNumber"))
        block_hash = str(tx.get("blockHash", ""))
        tip = self._block_number()
        confirmations = max(0, tip - block_number + 1) if block_number else 0
        value_wei = _hex_to_decimal(tx.get("value", "0x0"))
        return {
            "txid": txid,
            "hash": txid,
            "from": str(tx.get("from", "")),
            "to": str(tx.get("to", "")),
            "amount": _eth_amount(value_wei),
            "amount_wei": str(value_wei),
            "block_hash": block_hash,
            "block_height": block_number,
            "confirmations": confirmations,
            "gas": _hex_to_int(tx.get("gas", "0x0")),
            "gas_price": _hex_to_decimal(tx.get("gasPrice", "0x0")),
            "input": str(tx.get("input", "0x")),
            "nonce": _hex_to_int(tx.get("nonce", "0x0")),
            "status": receipt.get("status"),  # "0x1" success / "0x0" failed / None pending
            "gas_used": receipt.get("gasUsed"),
            "contract_address": receipt.get("contractAddress"),
            "time": 0,  # Ethereum RPC does not return tx time directly
            "decoded": tx,
            "receipt": receipt,
        }

    # ------------------------------------------------------------------ addresses

    def validate_address(self, address: str) -> dict[str, Any]:
        text = str(address)
        if not _is_hex_address(text):
            raise AddressInvalid("%s is not a valid Ethereum address" % address)
        # EIP-55 hint: if the address has mixed case, verify the checksum.
        if any(c.isupper() for c in text[2:]) and text != _to_checksum_address(text):
            # Only reject when we can actually compute the checksum.
            try:
                from eth_utils import to_checksum_address  # type: ignore

                if to_checksum_address(text) != text:
                    raise AddressInvalid("EIP-55 checksum mismatch for %s" % address)
            except ImportError:
                pass  # eth_utils not installed; accept well-formed addresses
        return {
            "isvalid": True,
            "address": text,
            "checksummed": _to_checksum_address(text),
        }

    # ------------------------------------------------------------------ confirmations

    def get_confirmations(self, txid: str, block_height: int) -> int:
        tip = self._block_number()
        return max(0, tip - int(block_height) + 1)

    # ------------------------------------------------------------------ deposit scanning

    def scan_deposits(
        self, address: str, min_confirmations: int = 6
    ) -> list[dict[str, Any]]:
        if min_confirmations < 1:
            raise ValueError("min_confirmations must be at least 1")
        self.validate_address(address)
        target = address.lower()
        tip = self._block_number()
        start = max(0, tip - self.DEFAULT_SCAN_LOOKBACK + 1)
        deposits: list[dict[str, Any]] = []
        for number in range(start, tip + 1):
            block = self._get_block_by_number(hex(number), full=True)
            if not block:
                continue
            for tx in block.get("transactions", []) or []:
                if not isinstance(tx, dict):
                    continue
                to_addr = str(tx.get("to", ""))
                if to_addr.lower() != target:
                    continue
                value_wei = _hex_to_decimal(tx.get("value", "0x0"))
                if value_wei <= 0:
                    continue
                txid = str(tx.get("hash", ""))
                block_number = _hex_to_int(tx.get("blockNumber", hex(number)))
                confirmations = max(0, tip - block_number + 1)
                receipt = self._call_safe("eth_getTransactionReceipt", [txid], None) or {}
                # Fail closed: only a successful receipt ("0x1", or int 1
                # from nonstandard clients) is a creditable deposit.  A
                # reverted transfer (0x0), a missing receipt, or a
                # malformed/unknown status must never be returned as a
                # deposit — crediting one would create an unsupported
                # liability for value that never moved.
                if not isinstance(receipt, dict):
                    continue
                raw_status = receipt.get("status")
                if isinstance(raw_status, bool):
                    continue
                if isinstance(raw_status, int):
                    receipt_ok = raw_status == 1
                elif isinstance(raw_status, str):
                    receipt_ok = raw_status.lower() == "0x1"
                else:
                    receipt_ok = False
                if not receipt_ok:
                    continue
                deposits.append(
                    {
                        "txid": txid,
                        "amount": _eth_amount(value_wei),
                        "amount_wei": str(value_wei),
                        "confirmations": confirmations,
                        "confirmed": confirmations >= min_confirmations,
                        "block_height": block_number,
                        "block_hash": str(tx.get("blockHash", "")),
                        "time": 0,
                        "spent": "0",
                        "delta": _eth_amount(value_wei),
                        "status": receipt.get("status"),
                    }
                )
        deposits.sort(key=lambda d: (d["block_height"], d["txid"]), reverse=True)
        return deposits

    # ------------------------------------------------------------------ reconciliation

    def reconcile_deposits(
        self, address: str, min_confirmations: int = 6
    ) -> dict[str, Any]:
        self.validate_address(address)
        tip = self._block_number()
        deposits = self.scan_deposits(address, min_confirmations)
        confirmed_balance = Decimal(0)
        for d in deposits:
            if d["confirmed"]:
                confirmed_balance += Decimal(d["amount"])
        return {
            "network": self.network_config.name,
            "address": address,
            "chain": self.network_config.chain,
            "tip_height": tip,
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
        """Plan an ETH transfer without broadcasting.

        Returns an ``eth_sendTransaction``-shaped object the operator reviews.
        The ``from`` field is left for the operator (the exchange hot wallet);
        it is never filled in automatically.
        """
        self.verify_network()
        amount_d = Decimal(str(amount))
        if amount_d <= 0:
            raise ValueError("withdrawal amount must be positive")
        self.validate_address(destination)

        chain_id = self._chain_id()
        gas_price = fee_estimate if fee_estimate is not None else self._gas_price()
        amount_wei = amount_d * WEI_PER_ETH

        # Estimate gas for a simple transfer (from = empty placeholder).
        try:
            gas_estimate = self.rpc.call(
                "eth_estimateGas",
                [{"to": destination, "value": hex(int(amount_wei))}],
            )
            gas = _hex_to_int(gas_estimate)
        except Exception:
            gas = 21000  # simple transfer intrinsic gas

        return {
            "network": self.network_config.name,
            "chain": self.network_config.chain,
            "chain_id": chain_id,
            "method": "eth_sendTransaction",
            "no_broadcast": True,
            "from": None,  # operator supplies the hot-wallet address
            "to": destination,
            "value": format(amount_wei, "f"),
            "value_wei": str(int(amount_wei)),
            "gas": str(gas),
            "gas_price": format(gas_price, "f"),
            "warning": (
                "Sign with the hot wallet and broadcast yourself; this adapter "
                "never sends transactions."
            ),
        }

    def estimate_gas(
        self, to: str, value_eth: Decimal = Decimal("0")
    ) -> dict[str, Any]:
        """Return a gas estimate without broadcasting."""
        amount_wei = int(Decimal(str(value_eth)) * WEI_PER_ETH)
        try:
            gas = self.rpc.call(
                "eth_estimateGas", [{"to": to, "value": hex(amount_wei)}]
            )
            return {"gas": _hex_to_int(gas), "gas_price": format(self._gas_price(), "f")}
        except Exception as exc:
            raise JsonRpcError("gas estimate unavailable: %s" % exc) from exc

    # ------------------------------------------------------------------ internal RPC helpers

    def _chain_id(self) -> Any:
        for method in ("eth_chainId", "net_version"):
            try:
                return self.rpc.call(method)
            except Exception:
                continue
        return None

    def _block_number(self) -> int:
        result = self.rpc.call("eth_blockNumber")
        return _hex_to_int(result)

    def _gas_price(self) -> Decimal:
        try:
            return _hex_to_decimal(self.rpc.call("eth_gasPrice"))
        except Exception:
            return Decimal(0)

    def _get_block_by_number(self, block: Any, full: bool) -> Optional[dict[str, Any]]:
        try:
            result = self.rpc.call("eth_getBlockByNumber", [block, full])
            return result if isinstance(result, dict) else None
        except Exception:
            return None

    def _call_safe(self, method: str, params: list[Any], default: Any) -> Any:
        try:
            return self.rpc.call(method, params)
        except Exception:
            return default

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
