"""Network configuration for Phase 3 blockchain adapters.

Every supported network is described by a :class:`NetworkConfig`.  Adapters use
it to (a) pick the right RPC endpoint and (b) verify the connected node is on
the expected chain *before* doing any deposit/withdrawal work.  This is the
"explicit network selection + network identity verification" safety control from
Step 7.

Nothing here touches wallet2, chainstate, blocks/, or any running node.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class NetworkConfig:
    """Immutable description of one chain/network.

    Attributes:
        name:        canonical adapter name, e.g. ``"bound-regtest"``.
        chain:       value the node's ``getblockchaininfo``/``net_version``
                     must return, or the adapter refuses to operate.
        rpc_port:    default RPC port (overridable per deployment).
        coin:        asset symbol, e.g. ``"BOUND"``, ``"BTC"``, ``"ETH"``.
        coin_decimals: smallest unit exponent (8 for BOUND/BTC, 18 for ETH).
        address_prefix: expected first character(s) of a valid address on this
                     network.  Used only as a hint; the node's
                     ``validateaddress`` is authoritative.
        coinbase_maturity: confirmations before a coinbase output is spendable.
        default_confirmations: default confirmation threshold for deposits.
        genesis_hash: expected genesis block hash (None = not pinned).
        chain_id: numeric EVM chain ID for Ethereum networks (None for
            non-EVM networks and for local dev chains, whose IDs vary;
            when set, the ETH adapter refuses any node reporting a
            different ``eth_chainId``).
    """

    name: str
    chain: str
    rpc_port: int
    coin: str
    coin_decimals: int
    address_prefix: tuple[str, ...]
    coinbase_maturity: int = 100
    default_confirmations: int = 6
    genesis_hash: Optional[str] = None
    chain_id: Optional[int] = None


# ---------------------------------------------------------------------------
# BOUND networks (chain params from src/core/params.cpp; ports from docs)
# ---------------------------------------------------------------------------

BOUND_MAINNET = NetworkConfig(
    name="bound-mainnet",
    chain="mainnet",
    rpc_port=7332,
    coin="BOUND",
    coin_decimals=8,
    address_prefix=("B",),
    coinbase_maturity=100,
    default_confirmations=6,
    genesis_hash="be44789ea517f65d9c690a4690e45ac5189777ff1d34b1ced3d73c3c20674bad",
)

BOUND_TESTNET = NetworkConfig(
    name="bound-testnet",
    chain="testnet",
    rpc_port=18332,
    coin="BOUND",
    coin_decimals=8,
    address_prefix=("9",),
    coinbase_maturity=100,
    default_confirmations=6,
    genesis_hash="019fd113f42b4265bd706686e723bb46282772e655334b9c024f5c960e7ae8d1",
)

BOUND_REGTEST = NetworkConfig(
    name="bound-regtest",
    chain="regtest",
    rpc_port=18543,
    coin="BOUND",
    coin_decimals=8,
    address_prefix=("9",),
    coinbase_maturity=100,
    default_confirmations=6,
    genesis_hash="50c65d2c8b59bc4dd295e7afa6d42c52a138df9a3b02df467db4c4693d2e0456",
)

# ---------------------------------------------------------------------------
# Bitcoin networks
# ---------------------------------------------------------------------------

BITCOIN_MAINNET = NetworkConfig(
    name="bitcoin-mainnet",
    chain="mainnet",
    rpc_port=8332,
    coin="BTC",
    coin_decimals=8,
    address_prefix=("1", "3", "bc1"),
    coinbase_maturity=100,
    default_confirmations=6,
    genesis_hash="6fe28c0ab6f1b372c1a6a246ae63f74f931e8365e15a089c68d6190000000000",
)

BITCOIN_TESTNET = NetworkConfig(
    name="bitcoin-testnet",
    chain="testnet",
    rpc_port=18332,
    coin="BTC",
    coin_decimals=8,
    address_prefix=("2", "3", "tb1"),
    coinbase_maturity=100,
    default_confirmations=6,
)

BITCOIN_REGTEST = NetworkConfig(
    name="bitcoin-regtest",
    chain="regtest",
    rpc_port=18444,
    coin="BTC",
    coin_decimals=8,
    address_prefix=("2", "3", "bcrt"),
    coinbase_maturity=100,
    default_confirmations=6,
)

# ---------------------------------------------------------------------------
# Ethereum networks (native ETH only; no ERC-20 in Phase 3)
# ---------------------------------------------------------------------------

ETHEREUM_MAINNET = NetworkConfig(
    name="ethereum-mainnet",
    chain="ethereum-mainnet",
    rpc_port=8545,
    coin="ETH",
    coin_decimals=18,
    address_prefix=("0x",),
    coinbase_maturity=0,
    default_confirmations=12,
    chain_id=1,
)

ETHEREUM_SEPOLIA = NetworkConfig(
    name="ethereum-sepolia",
    chain="ethereum-sepolia",
    rpc_port=8545,
    coin="ETH",
    coin_decimals=18,
    address_prefix=("0x",),
    coinbase_maturity=0,
    default_confirmations=16,
    chain_id=11155111,
)

ETHEREUM_LOCAL = NetworkConfig(
    name="ethereum-local",
    chain="ethereum-local",
    rpc_port=8545,
    coin="ETH",
    coin_decimals=18,
    address_prefix=("0x",),
    coinbase_maturity=0,
    default_confirmations=2,
)

# Name -> config, used by the adapter factory.
NETWORK_CONFIGS: dict[str, NetworkConfig] = {}
for _cfg in (
    BOUND_MAINNET,
    BOUND_TESTNET,
    BOUND_REGTEST,
    BITCOIN_MAINNET,
    BITCOIN_TESTNET,
    BITCOIN_REGTEST,
    ETHEREUM_MAINNET,
    ETHEREUM_SEPOLIA,
    ETHEREUM_LOCAL,
):
    NETWORK_CONFIGS[_cfg.name] = _cfg


def network_config(name: str) -> NetworkConfig:
    """Return the config for *name*, raising KeyError if unknown."""
    if name not in NETWORK_CONFIGS:
        raise KeyError(
            "unknown network %r; known: %s" % (name, sorted(NETWORK_CONFIGS))
        )
    return NETWORK_CONFIGS[name]


def is_bound_network(name: str) -> bool:
    return name.startswith("bound-")


def is_bitcoin_network(name: str) -> bool:
    return name.startswith("bitcoin-")


def is_ethereum_network(name: str) -> bool:
    return name.startswith("ethereum-")
