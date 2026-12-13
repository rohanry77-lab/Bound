"""Deposit scanning, reconciliation and withdrawal planning backed by exchange_db.py.

This service ties a set of blockchain adapters to the Phase 2 ledger:

* deposits are recorded idempotently (``exchange_db.record_deposit`` guards on
  ``UNIQUE(tx_id, asset_id, network)``);
* a deposit is credited exactly once, when its confirmation threshold is reached
  (``exchange_db.update_deposit_confirmations`` skips re-credits via
  ``deposits.credited_at``);
* reorgs reverse credited deposits through compensating, balanced ledger entries
  and clear ``credited_at`` so the deposit can be re-credited on the new chain;
* withdrawals are planned only — the adapter returns the RPC call; the service
  reserves funds in the ledger but never signs or broadcasts.

Nothing here touches wallet2, chainstate, blocks/, or any running node, and no
broadcast method is ever called.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

try:
    from exchange_db import ExchangeDB  # type: ignore
except ImportError:  # allow importing the service from anywhere on sys.path
    import importlib.util
    from pathlib import Path

    _root = Path(__file__).resolve().parents[3] / "exchange_db.py"
    _spec = importlib.util.spec_from_file_location("exchange_db", _root)
    _module = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
    _spec.loader.exec_module(_module)  # type: ignore[union-attr]
    ExchangeDB = _module.ExchangeDB  # type: ignore[assignment]

from adapters.base import (
    AdapterHealth,
    BaseAdapter,
    IndexUnavailable,
    NetworkMismatchError,
)
from adapters.rpc_client import RpcUnavailable


class DepositScanService:
    """Coordinates deposit scanning and reconciliation across adapters.

    Parameters:
        db: an initialized :class:`ExchangeDB` (Phase 2 ledger).
        adapters: mapping ``network_name -> BaseAdapter``.  The network name
            must match a :class:`~adapters.network_config.NetworkConfig.name`.
        min_confirmations: default confirmation threshold per network (overridden
            by the network config's default when not given).
    """

    def __init__(
        self,
        db: ExchangeDB,
        adapters: dict[str, BaseAdapter],
        min_confirmations: Optional[dict[str, int]] = None,
        logger=None,
    ):
        self.db = db
        self.adapters = dict(adapters)
        self.min_confirmations = dict(min_confirmations or {})
        self.logger = logger or (lambda _msg: None)

        # In-memory registry of monitored deposit addresses:
        #   address -> {user_id, asset_id, network, coin}
        # Persistence of this registry is a Phase 4 concern; here it lives in
        # memory and is rebuilt by register_deposit_address().
        self.address_registry: dict[str, dict[str, Any]] = {}

        # In-memory record of credits already applied to the ledger:
        #   tx_id -> {user_id, asset_id, network, amount, block_height,
        #             block_hash, deposit_id, credited}
        # Used to detect reorgs and to avoid double-crediting.
        self.credits: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ registration

    def register_adapter(self, network: str, adapter: BaseAdapter) -> None:
        self.adapters[network] = adapter

    def adapter_for(self, network: str) -> BaseAdapter:
        if network not in self.adapters:
            raise KeyError("no adapter registered for network %r" % network)
        return self.adapters[network]

    def register_deposit_address(
        self,
        address: str,
        user_id: Any,
        asset_id: Any,
        network: str,
        coin: Optional[str] = None,
    ) -> None:
        """Record that *address* is a deposit address for *user_id*/*asset_id*.

        Validates the address against the connected node (fails closed on a bad
        address or an unreachable node).
        """
        adapter = self.adapter_for(network)
        adapter.validate_address(address)
        self.address_registry[address] = {
            "user_id": user_id,
            "asset_id": asset_id,
            "network": network,
            "coin": coin or adapter.network_config.coin,
        }
        self.logger(
            "registered deposit address %s for user %s asset %s on %s"
            % (address, user_id, asset_id, network)
        )

    # ------------------------------------------------------------------ scanning

    def _confirmations_for(self, network: str) -> int:
        return int(self.min_confirmations.get(network, 6))

    def scan_address(self, address: str) -> list[dict[str, Any]]:
        """Scan one deposit address and record any new deposits.

        Returns the list of deposit events (newly recorded deposits).
        """
        info = self.address_registry.get(address)
        if not info:
            return []
        network = info["network"]
        adapter = self.adapter_for(network)
        min_conf = self._confirmations_for(network)

        try:
            deposits = adapter.scan_deposits(address, min_conf)
        except IndexUnavailable as exc:
            self.logger("scan %s: %s" % (address, exc))
            return []
        except NetworkMismatchError as exc:
            self.logger("scan %s: %s" % (address, exc))
            return []
        except RpcUnavailable as exc:
            self.logger("scan %s: node unavailable (%s)" % (address, exc))
            return []

        events: list[dict[str, Any]] = []
        asset_id = info["asset_id"]
        user_id = info["user_id"]

        for dep in deposits:
            txid = dep["txid"]
            amount = Decimal(dep["amount"])
            block_height = dep.get("block_height") or 0
            block_hash = dep.get("block_hash") or ""

            if txid in self.credits:
                # Already known: update confirmation state only if it changed.
                existing = self.credits[txid]
                if existing["block_height"] != block_height or existing["block_hash"] != block_hash:
                    self.logger(
                        "deposit %s block changed (%s -> %s); possible reorg"
                        % (txid, existing["block_hash"], block_hash)
                    )
                continue

            # New deposit: record idempotently in the ledger (no balance change yet).
            try:
                recorded = self.db.record_deposit(
                    tx_id=txid,
                    asset_id=asset_id,
                    network=network,
                    deposit_address_id=user_id,
                    amount=amount,
                    confirmations_required=min_conf,
                )
            except Exception as exc:
                self.logger("record_deposit %s failed: %s" % (txid, exc))
                continue

            self.credits[txid] = {
                "user_id": user_id,
                "asset_id": asset_id,
                "network": network,
                "amount": amount,
                "block_height": block_height,
                "block_hash": block_hash,
                "deposit_id": recorded["id"],
                "credited": False,
            }
            events.append(
                {
                    "event": "deposit_recorded",
                    "txid": txid,
                    "amount": str(amount),
                    "confirmations": dep["confirmations"],
                    "confirmed": dep["confirmed"],
                }
            )
            self.logger(
                "recorded deposit %s (%s %s) %d confirmations"
                % (txid, amount, adapter.network_config.coin, dep["confirmations"])
            )
        return events

    def scan_all(self) -> list[dict[str, Any]]:
        """Scan every registered deposit address."""
        events: list[dict[str, Any]] = []
        for address in list(self.address_registry):
            events.extend(self.scan_address(address))
        return events

    # ------------------------------------------------------------------ reconciliation

    def reconcile_address(self, address: str) -> dict[str, Any]:
        """Reconcile one address: credit confirmed deposits, detect reorgs."""
        info = self.address_registry.get(address)
        if not info:
            return {"address": address, "skipped": "not registered"}
        network = info["network"]
        adapter = self.adapter_for(network)
        min_conf = self._confirmations_for(network)

        try:
            report = adapter.reconcile_deposits(address, min_conf)
        except IndexUnavailable as exc:
            return {"address": address, "skipped": str(exc)}
        except NetworkMismatchError as exc:
            return {"address": address, "skipped": str(exc)}
        except RpcUnavailable as exc:
            return {"address": address, "skipped": "node unavailable: %s" % exc}

        credited: list[dict[str, Any]] = []
        reversed_: list[dict[str, Any]] = []

        # 1. Credit deposits that have reached the threshold (exactly once).
        for dep in report.get("deposits", []):
            txid = dep["txid"]
            amount = Decimal(dep["amount"])
            confirmations = int(dep.get("confirmations", 0))
            block_height = dep.get("block_height") or 0
            block_hash = dep.get("block_hash") or ""

            if txid not in self.credits:
                # Discovered via reconcile rather than scan; record first.
                try:
                    recorded = self.db.record_deposit(
                        tx_id=txid,
                        asset_id=info["asset_id"],
                        network=network,
                        deposit_address_id=info["user_id"],
                        amount=amount,
                        confirmations_required=min_conf,
                    )
                    self.credits[txid] = {
                        "user_id": info["user_id"],
                        "asset_id": info["asset_id"],
                        "network": network,
                        "amount": amount,
                        "block_height": block_height,
                        "block_hash": block_hash,
                        "deposit_id": recorded["id"],
                        "credited": False,
                    }
                except Exception as exc:
                    self.logger("reconcile record_deposit %s failed: %s" % (txid, exc))
                    continue

            credit = self.credits[txid]
            if credit["credited"]:
                continue
            if confirmations >= min_conf:
                self._apply_credit(credit, txid, confirmations, block_height, block_hash)
                credit["credited"] = True
                credited.append(
                    {
                        "txid": txid,
                        "amount": str(amount),
                        "user_id": credit["user_id"],
                        "asset_id": credit["asset_id"],
                    }
                )

        # 2. Detect reorgs: a credited deposit whose block is no longer on the
        #    best chain, or whose recorded hash no longer matches.
        for txid, credit in list(self.credits.items()):
            if not credit["credited"]:
                continue
            current = next(
                (d for d in report.get("deposits", []) if d["txid"] == txid), None
            )
            reorged = False
            if current is None:
                # Transaction disappeared from the confirmed index.
                reorged = True
            elif (
                int(current.get("confirmations", 0)) < min_conf
                and current.get("block_height") != credit["block_height"]
            ):
                reorged = True
            elif current.get("block_hash") and current.get("block_hash") != credit["block_hash"]:
                reorged = True

            if reorged:
                self._reverse_credit(credit, txid)
                reversed_.append(
                    {
                        "txid": txid,
                        "amount": str(credit["amount"]),
                        "user_id": credit["user_id"],
                        "asset_id": credit["asset_id"],
                    }
                )

        return {
            "address": address,
            "network": network,
            "tip_height": report.get("tip_height"),
            "credited": credited,
            "reversed": reversed_,
            "confirmed_balance": report.get("confirmed", {}).get("balance"),
        }

    def reconcile_all(self) -> dict[str, dict[str, Any]]:
        """Reconcile every registered address."""
        results: dict[str, dict[str, Any]] = {}
        for address in list(self.address_registry):
            results[address] = self.reconcile_address(address)
        return results

    # ------------------------------------------------------------------ credit / reversal (atomic)

    def _apply_credit(
        self,
        credit: dict[str, Any],
        txid: str,
        confirmations: int,
        block_height: int,
        block_hash: str,
    ) -> None:
        """Credit a confirmed deposit exactly once, atomically.

        ``ExchangeDB.update_deposit_confirmations`` is the single source of
        truth for the balance credit: it credits ``available + total`` and posts
        a balanced double-entry ledger pair, gated by ``deposits.credited_at``
        so a repeat call cannot credit twice.  This method only triggers that
        path and marks the in-memory credit record.
        """
        user_id = credit["user_id"]
        asset_id = credit["asset_id"]
        amount = credit["amount"]
        deposit_id = credit["deposit_id"]

        with self.db._tx():
            # Force the credit path: confirmations far above the threshold.
            # update_deposit_confirmations skips the balance movement if the
            # deposit was already credited (credited_at is set).
            self.db.update_deposit_confirmations(
                tx_id=txid,
                asset_id=asset_id,
                network=credit["network"],
                confirmations=confirmations,
                status="confirmed",
                block_height=block_height,
                block_hash=block_hash,
            )
        credit["credited"] = True
        self.logger(
            "credited deposit %s (%s %s) to user %s"
            % (txid, amount, self.adapter_for(credit["network"]).network_config.coin, user_id)
        )

    def _reverse_credit(self, credit: dict[str, Any], txid: str) -> None:
        """Reverse a credited deposit after a reorg, atomically.

        Posts compensating balanced ledger entries, reduces the user's
        available + total balance, and clears ``credited_at`` so the deposit can
        be re-credited if it reappears on the new chain.
        """
        user_id = credit["user_id"]
        asset_id = credit["asset_id"]
        amount = credit["amount"]
        deposit_id = credit["deposit_id"]
        network = credit["network"]

        with self.db._tx():
            # Mark the deposit reorged (no balance movement from this call).
            self.db.update_deposit_confirmations(
                tx_id=txid,
                asset_id=asset_id,
                network=network,
                confirmations=0,
                status="reorged",
            )
            # Reverse the balance exactly once: total -= amount, taken
            # from available first and then from locked.  _adjust_balance
            # (not update_balance) is used so the only ledger movement is
            # the single reorg_reversal pair below -- update_balance would
            # post its own balance_adjustment pair and double-count the
            # reversal, breaking the ledger==balances invariant.  If the
            # credited funds were already spent/withdrawn (amount > total)
            # we fail closed and roll back instead of clamping: silently
            # clamping (the old behavior) either corrupted the invariant
            # (available+locked != total) or left the ledger overstated.
            # The caller surfaces the error; the deposit stays credited
            # for manual incident handling.
            bal = self.db.get_balance(user_id, asset_id)
            amount_d = Decimal(str(amount))
            if amount_d > bal["total"]:
                raise ValueError(
                    "cannot reverse reorged deposit %s of %s: user total "
                    "balance is only %s (funds already spent or withdrawn)"
                    % (txid, amount_d, bal["total"])
                )
            available_cut = min(bal["available"], amount_d)
            locked_cut = amount_d - available_cut
            if locked_cut > bal["locked"]:
                raise ValueError(
                    "cannot reverse reorged deposit %s of %s: locked "
                    "balance %s below required %s"
                    % (txid, amount_d, bal["locked"], locked_cut)
                )
            new_total = bal["total"] - amount_d
            self.db._adjust_balance(
                user_id, asset_id,
                total_delta=-amount_d,
                available_delta=-available_cut,
                locked_delta=-locked_cut,
            )
            # Allow re-credit on the new chain.
            self.db.conn.execute(
                'UPDATE "deposits" SET credited_at=NULL WHERE id=?', (deposit_id,)
            )
            # Compensating balanced ledger pair.
            self.db._post_ledger(
                "reorg_reversal",
                deposit_id,
                asset_id,
                [
                    {
                        "user_id": user_id,
                        "amount": -amount,
                        "balance_before": bal["total"],
                        "balance_after": new_total,
                        "description": "reorg reversal: deposit uncredited",
                    },
                    {
                        "user_id": None,
                        "amount": amount,
                        "balance_before": Decimal(0),
                        "balance_after": Decimal(0),
                        "description": "reorg clearing",
                    },
                ],
            )
            credit["credited"] = False
        self.logger(
            "reversed credit for deposit %s (%s %s) from user %s after reorg"
            % (txid, amount, self.adapter_for(network).network_config.coin, user_id)
        )

    # ------------------------------------------------------------------ withdrawals (plan only)

    def plan_withdrawal(
        self,
        network: str,
        destination: str,
        amount: Decimal,
        user_id: Any,
        asset_id: Any,
        fee_estimate: Optional[Decimal] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Plan a withdrawal: validate, then reserve via ExchangeDB.

        The adapter validates the address (and amount) read-only; the
        reservation itself is a single ``withdrawals`` row created by
        :meth:`ExchangeDB.request_withdrawal` (available -> locked,
        audit-trailed, no total-changing ledger entry).  Nothing is
        signed or broadcast here — approval and broadcast are separate,
        explicit steps.  (Kept in parity with
        ``PersistentDepositScanService.plan_withdrawal``.)
        """
        amount_d = Decimal(str(amount))
        adapter = self.adapter_for(network)
        asset_symbol = adapter.network_config.coin

        asset_row = self.db.conn.execute(
            'SELECT symbol, status FROM "assets" WHERE id=?', (asset_id,)
        ).fetchone()
        if not asset_row:
            raise ValueError("unknown asset: %s" % (asset_id,))
        if asset_row[0] != asset_symbol:
            raise ValueError(
                "asset %s does not match network %s (%s)"
                % (asset_row[0], network, asset_symbol)
            )
        if asset_row[1] != "active":
            raise ValueError(
                "asset %s is not active (status=%s)" % (asset_row[0], asset_row[1])
            )

        plan = adapter.prepare_withdrawal(
            destination=destination, amount=amount_d, fee_estimate=fee_estimate
        )

        fee_d = Decimal(str(fee_estimate)) if fee_estimate is not None else Decimal(0)
        result = self.db.request_withdrawal(
            user_id, asset_id, destination, amount_d,
            fee=fee_d, idempotency_key=idempotency_key,
        )
        need = amount_d + fee_d
        return {
            "network": network,
            "asset": asset_symbol,
            "status": result["status"],
            "no_broadcast": True,
            "plan": plan,
            "withdrawal_id": result["withdrawal_id"],
            "idempotent_replay": result.get("idempotent_replay", False),
            "reserved": str(need),
            "available_after": str(self.db.get_balance(user_id, asset_id)["available"]),
            "locked_after": str(self.db.get_balance(user_id, asset_id)["locked"]),
        }

    # ------------------------------------------------------------------ health

    def health(self) -> dict[str, AdapterHealth]:
        """Return health for every registered adapter (never raises)."""
        return {
            network: adapter.get_adapter_health()
            for network, adapter in self.adapters.items()
        }

    def all_healthy(self) -> bool:
        return all(h.healthy for h in self.health().values())
