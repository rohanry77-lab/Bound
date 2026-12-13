"""Phase 3 blockchain adapters package.

Modules:
    network_config   - immutable network definitions (BOUND, Bitcoin, Ethereum)
    rpc_client       - common read-only JSON-RPC client with NO-BROADCAST policy
    base             - abstract adapter interface (10 methods) + health
    bound            - BOUND mainnet/testnet/regtest adapter
    bitcoin          - Bitcoin Core mainnet/testnet/regtest adapter
    ethereum         - Ethereum mainnet/Sepolia/local adapter (native ETH only)
    service          - deposit scanning / reconciliation backed by exchange_db.py

Safety defaults:
    * Adapters are read-only; withdrawals are planned, never broadcast.
    * Every adapter verifies the connected node's chain before operating.
    * No private keys, seeds, RPC cookies, or passwords are ever stored or logged.
"""

from adapters.network_config import (
    BITCOIN_MAINNET,
    BITCOIN_REGTEST,
    BITCOIN_TESTNET,
    BOUND_MAINNET,
    BOUND_REGTEST,
    BOUND_TESTNET,
    ETHEREUM_LOCAL,
    ETHEREUM_MAINNET,
    ETHEREUM_SEPOLIA,
    NetworkConfig,
    is_bitcoin_network,
    is_bound_network,
    is_ethereum_network,
    network_config,
)
from adapters.rpc_client import (
    BROADCAST_METHODS,
    JsonRpcClient,
    JsonRpcError,
    MethodNotAllowed,
    RpcError,
    RpcUnavailable,
    UnexpectedResponse,
)
from adapters.base import (
    AddressInvalid,
    AdapterHealth,
    BaseAdapter,
    BroadcastDisabled,
    IndexUnavailable,
    NetworkMismatchError,
    TransactionMissing,
)
from adapters.bound import BoundAdapter
from adapters.bitcoin import BitcoinAdapter
from adapters.ethereum import EthereumAdapter

__all__ = [
    "NetworkConfig",
    "network_config",
    "is_bound_network",
    "is_bitcoin_network",
    "is_ethereum_network",
    "BOUND_MAINNET",
    "BOUND_TESTNET",
    "BOUND_REGTEST",
    "BITCOIN_MAINNET",
    "BITCOIN_TESTNET",
    "BITCOIN_REGTEST",
    "ETHEREUM_MAINNET",
    "ETHEREUM_SEPOLIA",
    "ETHEREUM_LOCAL",
    "JsonRpcClient",
    "JsonRpcError",
    "RpcUnavailable",
    "RpcError",
    "UnexpectedResponse",
    "MethodNotAllowed",
    "BROADCAST_METHODS",
    "BaseAdapter",
    "AdapterHealth",
    "NetworkMismatchError",
    "IndexUnavailable",
    "AddressInvalid",
    "TransactionMissing",
    "BroadcastDisabled",
    "BoundAdapter",
    "BitcoinAdapter",
    "EthereumAdapter",
]
