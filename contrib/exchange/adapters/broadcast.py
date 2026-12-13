"""Authorized withdrawal broadcast (Phase 6).

This is the *only* module allowed to broadcast transactions, and it is
deliberately separate from the read-only adapters:

* :class:`JsonRpcClient` (the unit every adapter uses) permanently
  blocks broadcast methods; that policy is unchanged.
* :class:`BroadcastClient` subclasses it and allows exactly
  ``sendtoaddress``, ``walletpassphrase``, ``walletlock`` and
  ``eth_sendRawTransaction`` — read methods still go through the
  parent's allow-list logic.
* Claim before send: :func:`broadcast_withdrawal` first atomically
  claims the withdrawal (``ExchangeDB.claim_broadcast``:
  ``signed -> broadcasting`` with a claim token).  Only the claim
  holder may send, so concurrent broadcast attempts cannot double-pay.
* No blind retries: a timeout/connection failure on a send raises
  :class:`BroadcastUnknownError` and records a ``broadcast_unknown``
  audit event; the withdrawal stays ``broadcasting`` (funds locked,
  unresendable) until :func:`reconcile_broadcast` verifies it by txid.
  A definitive node rejection releases the claim back to ``signed``
  (``broadcast_failed`` audit event) for an explicit operator retry.
* Fee semantics: the reserved fee is an accounting reservation
  (amount + fee locked, debited at completion).  It is **never** passed
  to ``sendtoaddress`` — that node's third parameter is a fee *rate*,
  not an amount, so sends use `[destination, amount]` and let the node
  estimate its fee.
* ETH: no key custody anywhere in this codebase.  The operator signs
  externally; before sending, the signed payload is RLP-decoded and its
  chain id / recipient / value are verified against the withdrawal, its
  Keccak-256 hash is computed locally (``adapters.keccak`` — original
  Keccak padding, not SHA3-256) and must equal the node-returned hash,
  and the sent transaction is then looked up and re-verified
  (recipient, value, and successful receipt status) before recording.
* BOUND/BTC wallet unlock, when a passphrase is supplied by the
  operator, is attempted with re-lock in a ``finally`` block — including
  when the unlock call itself times out.  Passphrases are never stored.

Nothing here touches wallet2, chainstate, or any running node beyond
the configured RPC endpoint.
"""

from __future__ import annotations

import sqlite3
import socket
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

try:
    from exchange_db import ExchangeDB  # type: ignore
except ImportError:  # pragma: no cover
    ExchangeDB = Any  # type: ignore

from adapters.base import TransactionMissing
from adapters.keccak import keccak256
from adapters.rpc_client import (
    READ_METHODS,
    JsonRpcClient,
    MethodNotAllowed,
    RpcError,
    RpcUnavailable,
)

BROADCAST_ALLOWED = frozenset(
    {
        "sendtoaddress",
        "walletpassphrase",
        "walletlock",
        "eth_sendRawTransaction",
    }
)


class BroadcastUnknownError(RuntimeError):
    """A broadcast attempt had an unknown outcome (timeout/no response).

    The transaction may or may not have been sent.  Do NOT resend;
    reconcile first (see :func:`reconcile_broadcast`).
    """


class BroadcastRejectedError(RuntimeError):
    """The node definitively rejected the broadcast.

    Nothing was sent; the claim is released (status ``signed``) so an
    operator may fix the cause and explicitly retry.
    """


class BroadcastVerificationError(RuntimeError):
    """A sent/looked-up transaction does not match the withdrawal.

    Raised for ETH recipient/value/chain mismatches and reverted
    transactions.  The withdrawal is left claimed (``broadcasting``)
    with a ``broadcast_verification_failed`` audit event for operator
    incident handling; it must not be completed from this txid.
    """


class BroadcastClient(JsonRpcClient):
    """JSON-RPC client restricted to read methods plus explicit broadcast.

    Read methods delegate to the parent (which enforces its read-only
    allow-list).  The four broadcast methods in ``BROADCAST_ALLOWED``
    are executed exactly once — never retried automatically — and a
    connection failure/timeout surfaces as :class:`BroadcastUnknownError`
    instead of a generic unavailable error, because for a send the
    outcome is genuinely unknown.
    """

    def call(self, method: str, params: Optional[list[Any]] = None) -> Any:
        params = params or []
        if method in READ_METHODS:
            return super().call(method, params)
        if method not in BROADCAST_ALLOWED:
            raise MethodNotAllowed(
                "method %r is not allowed by BroadcastClient" % method
            )
        try:
            return self._call_once(method, params)
        except (RpcUnavailable, socket.timeout, TimeoutError) as exc:
            raise BroadcastUnknownError(
                "%s outcome unknown (no response): %s" % (method, exc)
            ) from exc


def _asset_symbol(db: "ExchangeDB", withdrawal: dict[str, Any]) -> Optional[str]:
    row = db.conn.execute(
        'SELECT symbol FROM "assets" WHERE id=?', (withdrawal["asset_id"],)
    ).fetchone()
    return row[0] if row else None


def _audit_best_effort(fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def _is_credentials_error(exc: BaseException) -> bool:
    return "credential" in str(exc).lower()


# ---------------------------------------------------------------------------
# Minimal RLP decoding for ETH signed-transaction verification
# ---------------------------------------------------------------------------

def _rlp_decode(data: bytes, pos: int = 0):
    if pos >= len(data):
        raise ValueError("malformed RLP: unexpected end")
    prefix = data[pos]
    if prefix < 0x80:
        return bytes([prefix]), pos + 1
    if prefix <= 0xB7:
        length = prefix - 0x80
        start = pos + 1
        end = start + length
        if end > len(data):
            raise ValueError("malformed RLP: truncated string")
        return data[start:end], end
    if prefix <= 0xBF:
        len_len = prefix - 0xB7
        if pos + 1 + len_len > len(data):
            raise ValueError("malformed RLP: truncated length")
        length = int.from_bytes(data[pos + 1: pos + 1 + len_len], "big")
        start = pos + 1 + len_len
        end = start + length
        if end > len(data):
            raise ValueError("malformed RLP: truncated long string")
        return data[start:end], end
    if prefix <= 0xF7:
        length = prefix - 0xC0
        start = pos + 1
        end = start + length
        if end > len(data):
            raise ValueError("malformed RLP: truncated list")
        items = []
        cursor = start
        while cursor < end:
            item, cursor = _rlp_decode(data, cursor)
            items.append(item)
        if cursor != end:
            raise ValueError("malformed RLP: list length mismatch")
        return items, end
    len_len = prefix - 0xF7
    if pos + 1 + len_len > len(data):
        raise ValueError("malformed RLP: truncated long list length")
    length = int.from_bytes(data[pos + 1: pos + 1 + len_len], "big")
    start = pos + 1 + len_len
    end = start + length
    if end > len(data):
        raise ValueError("malformed RLP: truncated long list")
    items = []
    cursor = start
    while cursor < end:
        item, cursor = _rlp_decode(data, cursor)
        items.append(item)
    if cursor != end:
        raise ValueError("malformed RLP: long list length mismatch")
    return items, end


def _decode_signed_raw(raw_hex: Any) -> dict[str, Any]:
    """Decode a signed legacy/type-1/type-2 ETH tx's routing fields.

    Returns {"chain_id": int|None, "to": str|None, "value_wei": int}.
    Raises ValueError on malformed/unsupported payloads.
    """
    if not isinstance(raw_hex, str) or not raw_hex.startswith("0x"):
        raise ValueError("signed raw transaction must be 0x-prefixed hex")
    try:
        data = bytes.fromhex(raw_hex[2:])
    except ValueError as exc:
        raise ValueError("signed raw transaction is not valid hex") from exc
    if not data:
        raise ValueError("signed raw transaction is empty")
    tx_type = data[0]
    if tx_type in (0x01, 0x02):
        fields, _ = _rlp_decode(data[1:])
        if not isinstance(fields, list) or len(fields) < 6:
            raise ValueError("malformed typed transaction payload")
        chain_id = int.from_bytes(fields[0] or b"\x00", "big")
        # Type 1: [chainId, nonce, gasPrice, gasLimit, to, value, ...]
        # Type 2: [chainId, nonce, maxPriority, maxFee, gasLimit, to,
        #          value, ...]
        to_index, value_index = (5, 6) if tx_type == 0x02 else (4, 5)
        if len(fields) <= value_index:
            raise ValueError("malformed typed transaction payload")
        to_field, value_field = fields[to_index], fields[value_index]
    else:
        # Legacy transaction: RLP list is the whole payload.  A first
        # byte >= 0xc0 starts the list; a first byte < 0x80 cannot be a
        # transaction list at all.
        if tx_type < 0xC0:
            raise ValueError("unsupported transaction type byte 0x%02x" % tx_type)
        fields, _ = _rlp_decode(data)
        if not isinstance(fields, list) or len(fields) < 7:
            raise ValueError("malformed legacy transaction payload")
        to_field, value_field = fields[3], fields[4]
        v = int.from_bytes(fields[6] or b"\x00", "big")
        chain_id = (v - 35) // 2 if v >= 35 else None
    if not isinstance(to_field, (bytes, bytearray)):
        raise ValueError("malformed transaction: recipient is not bytes")
    if not isinstance(value_field, (bytes, bytearray)):
        raise ValueError("malformed transaction: value is not bytes")
    return {
        "chain_id": chain_id,
        "to": ("0x" + bytes(to_field).hex()) if to_field else None,
        "value_wei": int.from_bytes(value_field or b"\x00", "big"),
    }


def _parse_chain_id(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value, 16) if value.startswith("0x") else int(value)
        except ValueError:
            return None
    return None


def _expected_wei(withdrawal: dict[str, Any]) -> int:
    scaled = Decimal(withdrawal["amount"]) * (Decimal(10) ** 18)
    if scaled != scaled.to_integral_value():
        raise BroadcastVerificationError(
            "withdrawal amount %s is not representable in wei"
            % withdrawal["amount"]
        )
    return int(scaled)


def _expected_eth_hash(signed_raw_tx: Any) -> str:
    """Canonical Keccak-256 hash of the exact signed raw transaction bytes."""
    if not isinstance(signed_raw_tx, str) or not signed_raw_tx.startswith("0x"):
        raise BroadcastVerificationError(
            "signed raw transaction must be 0x-prefixed hex"
        )
    try:
        raw_bytes = bytes.fromhex(signed_raw_tx[2:])
    except ValueError as exc:
        raise BroadcastVerificationError(
            "signed raw transaction is not valid hex: %s" % exc
        ) from exc
    if not raw_bytes:
        raise BroadcastVerificationError("signed raw transaction is empty")
    return "0x" + keccak256(raw_bytes).hex()


def _verify_eth_payload(db, adapter, w, signed_raw_tx) -> str:
    """Pre-send verification of an operator-signed ETH payload.

    Returns the locally computed Keccak-256 transaction hash, which the
    caller must compare against the node-returned hash before recording.
    """
    try:
        decoded = _decode_signed_raw(signed_raw_tx)
        expected_hash = _expected_eth_hash(signed_raw_tx)
    except ValueError as exc:
        raise BroadcastVerificationError(
            "signed raw transaction cannot be verified: %s" % exc
        ) from exc
    problems = []
    if not decoded["to"] or decoded["to"].lower() != str(
        w["destination_address"]
    ).lower():
        problems.append(
            "recipient %r does not match withdrawal destination %r"
            % (decoded["to"], w["destination_address"])
        )
    if decoded["value_wei"] != _expected_wei(w):
        problems.append(
            "value %s wei does not match withdrawal amount %s"
            % (decoded["value_wei"], w["amount"])
        )
    node_chain_id = None
    chain_id_fn = getattr(adapter, "_chain_id", None)
    if callable(chain_id_fn):
        try:
            node_chain_id = _parse_chain_id(chain_id_fn())
        except Exception:
            node_chain_id = None
    tx_chain_id = decoded["chain_id"]
    if tx_chain_id is not None and node_chain_id is not None \
            and tx_chain_id != node_chain_id:
        problems.append(
            "tx chain id %s does not match node chain id %s"
            % (tx_chain_id, node_chain_id)
        )
    if tx_chain_id is None and node_chain_id not in (None, 1):
        problems.append(
            "unprotected legacy transaction (no chain id) refused for "
            "non-mainnet chain id %s" % node_chain_id
        )
    if problems:
        detail = "; ".join(problems)
        _audit_best_effort(
            db.record_broadcast_failure,
            w["id"], "pre-send verification failed: " + detail,
        )
        raise BroadcastVerificationError(detail)
    return expected_hash


def _verify_eth_lookup(adapter, w, txid, tx=None) -> None:
    """Post-send verification by txid lookup (before recording)."""
    if tx is None:
        tx = adapter.get_transaction(str(txid))  # TransactionMissing propagates
    problems = []
    tx_to = tx.get("to") or tx.get("address")
    if not tx_to or str(tx_to).lower() != str(w["destination_address"]).lower():
        problems.append(
            "transaction recipient %r does not match withdrawal "
            "destination %r" % (tx_to, w["destination_address"])
        )
    if tx.get("amount") is not None:
        try:
            tx_amount = Decimal(str(tx["amount"]))
        except (InvalidOperation, ValueError, TypeError):
            tx_amount = None
        if tx_amount is not None and tx_amount != Decimal(w["amount"]):
            problems.append(
                "transaction amount %s does not match withdrawal amount %s"
                % (tx_amount, w["amount"])
            )
    if tx.get("status") == "0x0":
        problems.append("transaction reverted on-chain (receipt status 0x0)")
    if problems:
        raise BroadcastVerificationError("; ".join(problems))


def broadcast_withdrawal(
    db: "ExchangeDB",
    adapter: Any,
    client: BroadcastClient,
    withdrawal_id: Any,
    passphrase: Optional[str] = None,
    signed_raw_tx: Optional[str] = None,
) -> dict[str, Any]:
    """Broadcast one approved (``signed``) withdrawal exactly once.

    Enforces chain identity, atomically claims the withdrawal before
    any network send, and records the result under the claim token.
    BOUND/BTC: ``sendtoaddress`` via the node wallet (brief unlock when
    ``passphrase`` is supplied; the reserved fee is accounting-only and
    is never passed as the node's fee-rate parameter).  ETH:
    ``eth_sendRawTransaction`` of an operator-signed payload (required;
    this code never holds keys), verified before sending and by lookup
    after sending.
    """
    w = db.get_withdrawal(withdrawal_id)
    if w is None:
        raise ValueError("withdrawal not found: %s" % withdrawal_id)
    if w["status"] != "signed":
        raise ValueError(
            "withdrawal %s is not signed (status=%s); "
            "broadcast requires admin approval first"
            % (withdrawal_id, w["status"])
        )
    coin = adapter.network_config.coin
    symbol = _asset_symbol(db, w)
    if symbol is None:
        raise ValueError("withdrawal %s references unknown asset" % withdrawal_id)
    if symbol != coin:
        raise ValueError(
            "asset %s does not match adapter coin %s" % (symbol, coin)
        )
    expected_eth_hash = None
    if coin == "ETH":
        if not signed_raw_tx:
            raise ValueError(
                "operator-signed raw transaction required for ETH broadcast "
                "(this code never holds private keys)"
            )
        expected_eth_hash = _verify_eth_payload(db, adapter, w, signed_raw_tx)
    elif coin not in ("BOUND", "BTC"):
        raise ValueError("unsupported asset for broadcast: %s" % coin)

    # Chain identity must match the configured network before anything
    # is claimed or sent.
    verify_network = getattr(adapter, "verify_network", None)
    if callable(verify_network):
        verify_network()

    claimed = db.claim_broadcast(withdrawal_id)
    token = claimed.get("claim_token")
    try:
        if coin in ("BOUND", "BTC"):
            txid = _broadcast_via_sendtoaddress(db, client, w, passphrase)
        else:
            txid = _broadcast_via_signed_raw(db, client, w, signed_raw_tx)
    except BroadcastVerificationError:
        raise
    if not txid or not isinstance(txid, str):
        _audit_best_effort(
            db.mark_broadcast_unknown,
            withdrawal_id, "node returned no txid for broadcast",
        )
        raise BroadcastUnknownError(
            "node returned no txid; outcome recorded as broadcast_unknown "
            "— reconcile before any resend"
        )
    if coin == "ETH":
        # Compare the node-returned hash against the locally computed
        # Keccak-256 of the exact signed bytes before any recording.
        if str(txid).lower() != expected_eth_hash:
            detail = (
                "tx hash mismatch: node returned %s, computed %s from "
                "signed raw transaction" % (txid, expected_eth_hash)
            )
            _audit_best_effort(
                db.record_broadcast_failure,
                withdrawal_id, "post-send verification failed: " + detail,
            )
            raise BroadcastVerificationError(detail)
        try:
            _verify_eth_lookup(adapter, w, txid)
        except TransactionMissing as exc:
            _audit_best_effort(
                db.mark_broadcast_unknown,
                withdrawal_id,
                "post-send lookup missing for %s: %s" % (txid, exc),
            )
            raise BroadcastUnknownError(
                "sent tx %s not yet visible to lookup; recorded as "
                "broadcast_unknown — reconcile before any resend" % txid
            ) from exc
        except BroadcastVerificationError as exc:
            _audit_best_effort(
                db.record_broadcast_failure,
                withdrawal_id, "post-send verification failed: %s" % exc,
            )
            raise
    try:
        return db.record_broadcast(withdrawal_id, txid, claim_token=token)
    except sqlite3.IntegrityError as exc:
        _audit_best_effort(
            db.record_broadcast_failure,
            withdrawal_id,
            "duplicate txid refused at recording: %s" % exc,
        )
        raise BroadcastVerificationError(
            "txid %s refused at recording (%s); withdrawal left claimed "
            "for incident handling — do not resend" % (txid, exc)
        ) from exc


def _broadcast_via_sendtoaddress(db, client, w, passphrase):
    unlock_attempted = False
    try:
        if passphrase is not None:
            unlock_attempted = True
            try:
                client.call("walletpassphrase", [passphrase, 120])
            except BroadcastUnknownError as exc:
                # The unlock may have taken effect despite the timeout:
                # release the claim (nothing was sent) and let the
                # finally block re-lock best-effort.
                _audit_best_effort(
                    db.release_broadcast_claim, w["id"],
                    "wallet unlock outcome unknown; nothing sent: %s" % exc,
                )
                raise
            except RpcError as exc:
                _audit_best_effort(
                    db.release_broadcast_claim, w["id"],
                    "wallet unlock refused; nothing sent: %s" % exc,
                )
                raise
        # NOTE: the reserved fee is an accounting reservation only.  The
        # node's third sendtoaddress parameter is a fee *rate*, so it is
        # deliberately not passed; the node estimates the actual fee.
        params: list[Any] = [
            w["destination_address"],
            format(Decimal(w["amount"]), "f"),
        ]
        try:
            return client.call("sendtoaddress", params)
        except BroadcastUnknownError as exc:
            _audit_best_effort(
                db.mark_broadcast_unknown,
                w["id"], "sendtoaddress outcome unknown: %s" % exc,
            )
            raise
        except RpcError as exc:
            _audit_best_effort(
                db.release_broadcast_claim, w["id"],
                "sendtoaddress rejected: %s" % exc,
            )
            if _is_credentials_error(exc):
                raise
            raise BroadcastRejectedError(str(exc)) from exc
    finally:
        if unlock_attempted:
            try:
                client.call("walletlock", [])
            except Exception:
                pass


def _broadcast_via_signed_raw(db, client, w, signed_raw_tx):
    try:
        return client.call("eth_sendRawTransaction", [signed_raw_tx])
    except BroadcastUnknownError as exc:
        _audit_best_effort(
            db.mark_broadcast_unknown,
            w["id"], "eth_sendRawTransaction outcome unknown: %s" % exc,
        )
        raise
    except RpcError as exc:
        _audit_best_effort(
            db.release_broadcast_claim, w["id"],
            "eth_sendRawTransaction rejected: %s" % exc,
        )
        if _is_credentials_error(exc):
            raise
        raise BroadcastRejectedError(str(exc)) from exc


def reconcile_broadcast(
    db: "ExchangeDB",
    adapter: Any,
    withdrawal_id: Any,
    txid: Any,
    signed_raw_tx: Optional[str] = None,
) -> dict[str, Any]:
    """Reconcile an unknown-outcome broadcast by txid lookup.

    Accepts withdrawals in ``signed`` or ``broadcasting`` (claimed)
    state.  The transaction is verified against the withdrawal
    (recipient, and for ETH amount and successful receipt status)
    before anything is recorded; a reverted or mismatched transaction
    raises :class:`BroadcastVerificationError` and records nothing.
    Raises whatever ``adapter.get_transaction`` raises
    (``TransactionMissing``) when the node does not know the txid.
    When ``signed_raw_tx`` is supplied for ETH, its locally computed
    Keccak-256 hash must also equal ``txid`` before recording.
    """
    w = db.get_withdrawal(withdrawal_id)
    if w is None:
        raise ValueError("withdrawal not found: %s" % withdrawal_id)
    if w["status"] == "broadcast" and w["tx_id"] == str(txid):
        return w
    if w["status"] not in ("signed", "broadcasting"):
        raise ValueError(
            "withdrawal %s is not signed (status=%s)"
            % (withdrawal_id, w["status"])
        )
    if adapter.network_config.coin == "ETH" and signed_raw_tx is not None:
        expected_hash = _expected_eth_hash(signed_raw_tx)
        if str(txid).lower() != expected_hash:
            raise BroadcastVerificationError(
                "tx hash mismatch: reconcile txid %s != computed %s from "
                "signed raw transaction" % (txid, expected_hash)
            )
    tx = adapter.get_transaction(str(txid))
    if adapter.network_config.coin == "ETH":
        _verify_eth_lookup(adapter, w, str(txid), tx=tx)
    else:
        dest = tx.get("to") or tx.get("address")
        if dest and str(dest).lower() != str(w["destination_address"]).lower():
            raise BroadcastVerificationError(
                "transaction %s destination %r does not match withdrawal %s"
                " destination %r" % (txid, dest, withdrawal_id,
                                     w["destination_address"])
            )
    return db.record_broadcast(withdrawal_id, str(txid))
