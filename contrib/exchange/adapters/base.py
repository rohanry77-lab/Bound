"""Abstract base class and shared result types for Phase 3 adapters.

Every adapter implements the same 10-method interface (Step 2) and verifies the
connected node's chain identity before any deposit/withdrawal work (Step 7).

This module never touches wallet2, chainstate, blocks/, or any running node.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

from adapters.network_config import NetworkConfig
from adapters.rpc_client import JsonRpcError, MethodNotAllowed, RpcUnavailable


@dataclass(frozen=True)
class AdapterHealth:
    """Result of :meth:`BaseAdapter.get_adapter_health`."""

    healthy: bool
    network: str
    chain: str
    height: int
    best_block_hash: str
    latency_ms: float
    error: Optional[str] = None


class NetworkMismatchError(JsonRpcError):
    """The connected node is on a different chain than the adapter expects."""

    def __init__(self, expected: str, actual: str, network: str):
        self.expected = expected
        self.actual = actual
        self.network = network
        super().__init__(
            "network mismatch: adapter %r expects chain %r but the node reports %r; "
            "refusing to operate"
            % (network, expected, actual)
        )


class IndexUnavailable(JsonRpcError):
    """The node lacks the address index required for deposit scanning."""


class AddressInvalid(JsonRpcError):
    """An address failed the node's validateaddress check."""


class TransactionMissing(JsonRpcError):
    """A requested transaction is not known to the node."""


class BroadcastDisabled(JsonRpcError):
    """An operation would require broadcasting, which is disabled by default."""


class BaseAdapter(ABC):
    """Abstract base for all blockchain adapters.

    Subclasses must implement the ten interface methods.  The constructor binds
    the adapter to one :class:`~adapters.network_config.NetworkConfig` and one
    :class:`~adapters.rpc_client.JsonRpcClient`.
    """

    def __init__(
        self,
        network_config: NetworkConfig,
        rpc: JsonRpcClient,
        *,
        no_broadcast: bool = True,
        logger=None,
    ):
        self.network_config = network_config
        self.rpc = rpc
        self.no_broadcast = bool(no_broadcast)
        self.logger = logger or (lambda _msg: None)
        self._verified = False

    # ------------------------------------------------------------------ network identity

    def verify_network(self) -> bool:
        """Confirm the connected node is on the expected chain.

        Called before every operation.  Raises :class:`NetworkMismatchError` on
        mismatch so the adapter can never accidentally mix mainnet with regtest.
        """
        info = self.get_network_info()
        expected = self.network_config.chain
        actual = str(info.get("chain", ""))
        if actual != expected:
            self._log("network mismatch: expected %s, node reports %s" % (expected, actual))
            raise NetworkMismatchError(expected, actual, self.network_config.name)
        self._verified = True
        return True

    def _require_verified(self) -> None:
        if not self._verified:
            self.verify_network()

    def _log(self, message: str) -> None:
        self.logger("[%s] %s" % (self.network_config.name, message))

    # ------------------------------------------------------------------ required interface (Step 2)

    @abstractmethod
    def get_network_info(self) -> dict[str, Any]:
        """Return node/network identity: chain, height, best block hash, ..."""

    @abstractmethod
    def get_block_height(self) -> int:
        """Return the current chain tip height."""

    @abstractmethod
    def get_block_hash(self, height: int) -> str:
        """Return the block hash at *height*."""

    @abstractmethod
    def get_transaction(self, txid: str) -> dict[str, Any]:
        """Return a decoded transaction by id.  Raises TransactionMissing if unknown."""

    @abstractmethod
    def validate_address(self, address: str) -> dict[str, Any]:
        """Return the node's validateaddress result for *address*."""

    @abstractmethod
    def get_confirmations(self, txid: str, block_height: int) -> int:
        """Return confirmation count = tip - block_height + 1 (floor 0)."""

    @abstractmethod
    def scan_deposits(
        self, address: str, min_confirmations: int
    ) -> list[dict[str, Any]]:
        """Return confirmed-or-pending deposits to *address* since last scan."""

    @abstractmethod
    def reconcile_deposits(
        self, address: str, min_confirmations: int
    ) -> dict[str, Any]:
        """Return a full reconciliation report for *address*."""

    @abstractmethod
    def prepare_withdrawal(
        self,
        destination: str,
        amount: Decimal,
        fee_estimate: Optional[Decimal] = None,
    ) -> dict[str, Any]:
        """Plan a withdrawal without broadcasting.  Returns the RPC call for operator review."""

    @abstractmethod
    def get_adapter_health(self) -> AdapterHealth:
        """Return structured health (no exceptions on failure)."""

    # ------------------------------------------------------------------ helpers

    def _confirmations(self, tip: int, block_height: Optional[int]) -> int:
        if block_height is None or block_height <= 0:
            return 0
        return max(0, int(tip) - int(block_height) + 1)

    def _as_decimal(self, value: Any) -> Decimal:
        try:
            return Decimal(str(value))
        except (ValueError, TypeError, Exception):  # Decimal.InvalidOperation is a ValueError
            return Decimal(0)
