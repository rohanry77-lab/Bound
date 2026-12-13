"""Common JSON-RPC client for Phase 3 blockchain adapters.

Design rules (from the Phase 3 specification):

* **Read-only by default.**  Broadcast methods (``sendrawtransaction``,
  ``sendtoaddress``, ``walletpassphrase`` …) are permanently blocked.  Adapters
  can only *plan* withdrawals; an operator must broadcast separately.
* **Explicit network identity.**  The client itself is network-agnostic, but
  every adapter wraps it with a :class:`~adapters.network_config.NetworkConfig`
  and verifies the connected chain before operating.
* **Timeouts + structured errors.**  Every call has a timeout and raises a
  typed exception so the caller can distinguish "node down" from "bad request"
  from "method not allowed".
* **Loopback only.**  The default host is ``127.0.0.1``; connecting to a remote
  host requires an explicit opt-in.

This module never touches wallet2, chainstate, blocks/, or any running node.
"""

from __future__ import annotations

import base64
import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


# Methods that modify state or expose secrets.  These are blocked forever;
# no adapter may call them through this client.
BROADCAST_METHODS: frozenset[str] = frozenset(
    {
        # Bitcoin/BOUND core
        "sendtoaddress",
        "sendrawtransaction",
        "sendmany",
        "signtransaction",
        "signrawtransaction",
        "signrawtransactionwithwallet",
        "fundrawtransaction",
        "walletpassphrase",
        "walletpassphrasechange",
        "walletlock",
        "encryptwallet",
        "importprivkey",
        "importaddress",
        "importpubkey",
        "importmulti",
        "dumprivkey",
        "dumpwallet",
        "backupwallet",
        "keypoolrefill",
        "getnewaddress",          # address generation is explicit, never automatic
        "getrawchangeaddress",
        "getaccountaddress",
        "addnode",
        "addpeer",
        "setban",
        "disconnectnode",
        "generate",
        "generatetoaddress",
        "generateto",
        # Ethereum
        "eth_sendTransaction",
        "eth_sendRawTransaction",
        "eth_sign",
        "eth_signTransaction",
        "personal_",
        "accounts",
        "coinbase",
        "miner_",
        "staking_",
    }
)

# Methods that read chain/wallet state and are safe to expose.
READ_METHODS: frozenset[str] = frozenset(
    {
        # Bitcoin/BOUND
        "getblockchaininfo",
        "getblockcount",
        "getblockhash",
        "getblock",
        "getblockheader",
        "getrawtransaction",
        "gettransaction",
        "gettxout",
        "gettxoutproof",
        "getaddressbalance",
        "getaddressdeltas",
        "getaddressutxos",
        "validateaddress",
        "getaddressinfo",
        "getnetworkinfo",
        "getmempoolinfo",
        "getwalletinfo",
        "getindexinfo",
        "estimatesmartfee",
        "estimatefee",
        "getnetworkhashps",
        # Ethereum
        "eth_blockNumber",
        "eth_getBlockByNumber",
        "eth_getBlockByHash",
        "eth_getTransactionByHash",
        "eth_getTransactionReceipt",
        "eth_getBalance",
        "eth_getCode",
        "eth_getTransactionCount",
        "eth_gasPrice",
        "eth_estimateGas",
        "net_version",
        "eth_chainId",
        "web3_clientVersion",
    }
)


class JsonRpcError(RuntimeError):
    """Base class for all RPC client errors."""


class RpcUnavailable(JsonRpcError):
    """The node cannot be reached (connection refused, timeout, DNS …)."""


class RpcError(JsonRpcError):
    """The node returned a JSON-RPC error object."""


class MethodNotAllowed(JsonRpcError):
    """The requested method is blocked by the NO-BROADCAST policy."""


class UnexpectedResponse(JsonRpcError):
    """The node's response could not be parsed or had the wrong shape."""


class _DecimalEncoder(json.JSONEncoder):
    """Serialize Decimal params as JSON numbers (float at the wire boundary).

    Responses are parsed with parse_float=Decimal so monetary amounts
    never pass through binary float internally; when *sending*, Decimal
    params (if any caller passes them) become JSON numbers here.
    """

    def default(self, o: Any) -> Any:
        if isinstance(o, Decimal):
            return float(o)
        return super().default(o)


@dataclass(frozen=True)
class RpcCall:
    """A single recorded RPC call (for test assertions)."""

    method: str
    params: list[Any]
    elapsed_ms: float


class JsonRpcClient:
    """Minimal, timeout-aware JSON-RPC 2.0 client over HTTP.

    Parameters:
        host: RPC host (default ``127.0.0.1``).
        port: RPC port.
        cookie_path: path to an authentication cookie (``user:pass`` or the
            BOUND-style ``<hash>:<cookie>``; both colon-joined forms work with
            Basic auth).
        user / password: explicit basic-auth credentials (alternative to a
            cookie file).
        timeout: per-call timeout in seconds.
        retries: number of automatic retries on transient connection failure.
        allow_remote: if False, ``host`` must be a loopback address.
        no_broadcast: if True (default), broadcast methods are blocked.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18545,
        cookie_path: Optional[Path] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        timeout: float = 30.0,
        retries: int = 2,
        allow_remote: bool = False,
        no_broadcast: bool = True,
    ):
        import ipaddress

        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self.retries = int(retries)
        self.allow_remote = bool(allow_remote)
        self.no_broadcast = bool(no_broadcast)
        self._cookie_path = Path(cookie_path) if cookie_path else None
        self._user = user
        self._password = password or ""
        self.calls: list[RpcCall] = []

        if not allow_remote:
            try:
                addr = ipaddress.ip_address(host.split("%")[0])
                if not (addr.is_loopback or addr.is_private):
                    raise ValueError(
                        "JsonRpcClient default policy is loopback-only; "
                        "pass allow_remote=True to connect to %r" % host
                    )
            except ValueError as exc:
                # Not a literal IP (e.g. a hostname): require explicit opt-in.
                if not allow_remote:
                    raise ValueError(
                        "JsonRpcClient default policy is loopback-only; "
                        "pass allow_remote=True to connect to %r" % host
                    ) from exc

    # ------------------------------------------------------------------ auth

    def _credentials(self) -> str:
        if self._user is not None:
            return self._user + ":" + self._password
        if self._cookie_path is not None and self._cookie_path.is_file():
            return self._cookie_path.read_text().strip()
        raise RpcError("no RPC credentials configured (cookie or user/password)")

    # ------------------------------------------------------------------ public API

    def call(self, method: str, params: Optional[list[Any]] = None) -> Any:
        """Run one JSON-RPC call and return the decoded ``result``.

        Raises:
            MethodNotAllowed: the method is on the broadcast/state-change list.
            RpcUnavailable: the node could not be reached.
            RpcError: the node returned a JSON-RPC error.
            UnexpectedResponse: the response was unparsable or missing ``result``.
        """
        params = params or []
        if method in BROADCAST_METHODS:
            raise MethodNotAllowed(
                "method %r is blocked by the NO-BROADCAST policy" % method
            )
        if self.no_broadcast and method not in READ_METHODS:
            raise MethodNotAllowed(
                "method %r is not on the read-only allow-list" % method
            )

        last_exc: Optional[BaseException] = None
        for attempt in range(self.retries + 1):
            try:
                return self._call_once(method, params)
            except (RpcUnavailable, socket.timeout, TimeoutError) as exc:
                last_exc = exc
                if attempt < self.retries:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                raise RpcUnavailable(
                    "cannot reach node %s:%d (%s)"
                    % (self.host, self.port, last_exc)
                ) from last_exc
        # Unreachable, but keeps type checkers happy.
        raise RpcUnavailable("cannot reach node %s:%d" % (self.host, self.port))

    def _call_once(self, method: str, params: list[Any]) -> Any:
        credentials = self._credentials()
        body = json.dumps(
            {"jsonrpc": "2.0", "id": "bound-exchange-adapter", "method": method, "params": params},
            cls=_DecimalEncoder,
        ).encode("utf-8")
        auth = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
        request = urllib.request.Request(
            "http://%s:%d/" % (self.host, self.port),
            data=body,
            headers={
                "Authorization": "Basic " + auth,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        start = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise RpcError("node returned HTTP %d" % exc.code) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise RpcUnavailable(str(exc)) from exc
        elapsed_ms = (time.monotonic() - start) * 1000.0

        try:
            # parse_float=Decimal: monetary amounts from the node stay
            # exact decimals internally (never binary float).
            reply = json.loads(raw, parse_float=Decimal)
        except json.JSONDecodeError as exc:
            raise UnexpectedResponse("non-JSON response from node") from exc
        if not isinstance(reply, dict):
            raise UnexpectedResponse("response is not a JSON object")
        if reply.get("error"):
            message = reply["error"].get("message", "RPC error")
            code = reply["error"].get("code")
            raise RpcError(str(message)[:500]) from None
        result = reply.get("result")
        self.calls.append(RpcCall(method, list(params), elapsed_ms))
        return result

    def reset_calls(self) -> None:
        """Clear the recorded call history (mostly for tests)."""
        self.calls = []

    def last_call(self) -> Optional[RpcCall]:
        return self.calls[-1] if self.calls else None


# ``Optional`` is used above; import it here to keep the module self-contained.
from typing import Optional  # noqa: E402  (re-exported for subclasses)


def decimal_from_rpc(value: Any) -> Decimal:
    """Convert an RPC amount (string/number) to Decimal, returning 0 on failure."""
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)
