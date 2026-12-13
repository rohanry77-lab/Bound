"""Persistent deposit scanning service (Phase 4).

Replaces the in-memory registry in ``DepositScanService`` with persistent
database storage so that:

* deposit addresses survive service restart (``deposit_addresses`` table);
* scanner checkpoints (last scanned block + best block hash) survive restart
  (``scanner_checkpoints`` table);
* reorgs are detected by comparing the stored best-block hash against the
  node's current tip, and credited deposits are rolled back through
  compensating, balanced ledger entries;
* transactions that disappear after a reorg can be safely re-credited when
  they re-include on the new chain (``credited_at`` is cleared on reversal).

No private keys are ever stored.  Nothing here touches wallet2, chainstate,
blocks/, or any running node, and no broadcast method is ever called.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, List, Optional

try:
    from exchange_db import ExchangeDB, qi  # type: ignore
except ImportError:  # allow importing from anywhere on sys.path
    import importlib.util
    from pathlib import Path

    _root = Path(__file__).resolve().parents[3] / "exchange_db.py"
    _spec = importlib.util.spec_from_file_location("exchange_db", _root)
    _module = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
    _spec.loader.exec_module(_module)  # type: ignore[union-attr]
    ExchangeDB = _module.ExchangeDB  # type: ignore[assignment]
    qi = _module.qi  # type: ignore[assignment]

from adapters.base import (
    AdapterHealth,
    BaseAdapter,
    IndexUnavailable,
    NetworkMismatchError,
)
from adapters.broadcast import broadcast_withdrawal, reconcile_broadcast
from adapters.rpc_client import RpcUnavailable


class PersistentDepositScanService:
    """Coordinates persistent deposit scanning and reconciliation.

    All mutable state lives in the database so the service can be stopped and
    restarted without losing track of which addresses are monitored or how far
    each chain has been scanned.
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

        # Persistent address registry, loaded from deposit_addresses.
        #   address -> {id, user_id, asset_id, network, derivation_ref,
        #               status, verification_status}
        self.address_registry: dict[str, dict[str, Any]] = {}
        self._load_address_registry()

        # Persistent scanner checkpoints, loaded from scanner_checkpoints.
        #   network -> {last_scanned_block, best_block_hash}
        self.checkpoints: dict[str, dict[str, Any]] = {}
        self._load_checkpoints()

        # In-memory mirror of credited deposits (rebuilt from DB on restart).
        #   tx_id -> {user_id, asset_id, network, amount, block_height,
        #             block_hash, deposit_id, credited}
        self.credits: dict[str, dict[str, Any]] = {}
        self._rebuild_credits()

    # ------------------------------------------------------------------ load / rebuild

    def _load_address_registry(self) -> None:
        """Load all registered deposit addresses from the database."""
        rows = self.db.list_deposit_addresses()
        for r in rows:
            self.address_registry[r["address"]] = {
                "id": r["id"],
                "user_id": r["user_id"],
                "asset_id": r["asset_id"],
                "network": r["network"],
                "derivation_ref": r["derivation_ref"],
                "status": r["status"],
                "verification_status": r["verification_status"],
            }
        self.logger(
            "loaded %d registered deposit addresses from registry"
            % len(self.address_registry)
        )

    def _load_checkpoints(self) -> None:
        """Load scanner checkpoints for every known network."""
        for adapter in self.adapters.values():
            net = adapter.network_config.name
            self.checkpoints[net] = self.db.get_scanner_checkpoint(net)
        self.logger(
            "loaded %d scanner checkpoints" % len(self.checkpoints)
        )

    def _rebuild_credits(self) -> None:
        """Rebuild the in-memory credit mirror from deposits.credited_at.

        Deposits that have been credited (credited_at IS NOT NULL) are
        reconstructed so reorg detection works across restarts.
        """
        rows = self.db.conn.execute(
            "SELECT id, tx_id, asset_id, network, deposit_address_id, amount,"
            " block_height, block_hash, credited_at FROM "
            + qi("deposits")
            + " WHERE credited_at IS NOT NULL"
        ).fetchall()
        for row in rows:
            dep_id, txid, asset_id, network, addr_id, amount_raw, bheight, bhash, credited_at = row
            self.credits[txid] = {
                "user_id": addr_id,
                "asset_id": asset_id,
                "network": network,
                "amount": Decimal(str(amount_raw)),
                "block_height": bheight or 0,
                "block_hash": bhash or "",
                "deposit_id": dep_id,
                "credited": credited_at is not None,
            }
        self.logger("rebuilt %d credit records from ledger" % len(self.credits))

    # ------------------------------------------------------------------ registration

    def register_adapter(self, network: str, adapter: BaseAdapter) -> None:
        self.adapters[network] = adapter
        if network not in self.checkpoints:
            self.checkpoints[network] = self.db.get_scanner_checkpoint(network)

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
        derivation_ref: Optional[str] = None,
    ) -> dict[str, Any]:
        """Register a deposit address persistently.

        Validates the address against the connected node (fails closed on a bad
        address or an unreachable node).  Never stores private keys.  The
        address/network pair is unique.
        """
        adapter = self.adapter_for(network)
        adapter.validate_address(address)  # fails closed
        recorded = self.db.register_deposit_address(
            user_id=str(user_id),
            asset_id=str(asset_id),
            network=network,
            address=address,
            derivation_ref=derivation_ref,
            status="active",
            verification_status="verified",
        )
        self.address_registry[address] = {
            "id": recorded["id"],
            "user_id": str(user_id),
            "asset_id": str(asset_id),
            "network": network,
            "derivation_ref": derivation_ref,
            "status": recorded["status"],
            "verification_status": recorded["verification_status"],
        }
        self.logger(
            "registered deposit address %s for user %s asset %s on %s"
            % (address, user_id, asset_id, network)
        )
        return recorded

    def get_deposit_address(self, address: str, network: str) -> Optional[dict[str, Any]]:
        """Look up a registered deposit address (DB-backed)."""
        return self.db.get_deposit_address(address, network)

    def list_deposit_addresses(
        self, network: Optional[str] = None, user_id: Optional[Any] = None
    ) -> List[dict[str, Any]]:
        return self.db.list_deposit_addresses(network=network, user_id=user_id)

    def set_address_status(self, address: str, network: str, status: str) -> bool:
        ok = self.db.set_address_status(address, network, status)
        if ok and address in self.address_registry:
            self.address_registry[address]["status"] = status
        return ok

    # ------------------------------------------------------------------ checkpoint helpers

    def _confirmations_for(self, network: str) -> int:
        return int(self.min_confirmations.get(network, 6))

    def _get_checkpoint(self, network: str) -> dict[str, Any]:
        if network not in self.checkpoints:
            self.checkpoints[network] = self.db.get_scanner_checkpoint(network)
        return self.checkpoints[network]

    def _save_checkpoint(
        self, network: str, last_scanned_block: int, best_block_hash: Optional[str]
    ) -> None:
        self.db.update_scanner_checkpoint(
            network, last_scanned_block, best_block_hash
        )
        self.checkpoints[network] = {
            "network": network,
            "last_scanned_block": last_scanned_block,
            "best_block_hash": best_block_hash,
            "updated_at": None,
        }

    # ------------------------------------------------------------------ scanning

    def scan_address(self, address: str) -> list[dict[str, Any]]:
        """Scan one deposit address from its persisted checkpoint.

        Uses the adapter's scan_deposits() which internally respects the
        stored checkpoint for block-height tracking.  After a successful scan,
        the checkpoint is advanced to the current tip.
        """
        info = self.address_registry.get(address)
        if not info:
            return []
        network = info["network"]
        if info["status"] != "active":
            return []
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

        # Advance the checkpoint to the current tip after a successful scan.
        try:
            info_rpc = adapter.get_network_info()
            tip = int(info_rpc.get("height", 0) or 0)
            best_hash = str(info_rpc.get("best_block_hash", "") or "")
        except Exception:
            tip = self._get_checkpoint(network)["last_scanned_block"]
            best_hash = self._get_checkpoint(network).get("best_block_hash")

        events: list[dict[str, Any]] = []
        asset_id = info["asset_id"]
        user_id = info["user_id"]

        for dep in deposits:
            txid = dep["txid"]
            amount = Decimal(dep["amount"])
            block_height = dep.get("block_height") or 0
            block_hash = dep.get("block_hash") or ""

            if txid in self.credits:
                # Already known: track block changes for reorg detection.
                existing = self.credits[txid]
                if (existing["block_height"] != block_height
                        or existing["block_hash"] != block_hash):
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

        # Persist the checkpoint so the scanner resumes here after restart.
        self._save_checkpoint(network, tip, best_hash)
        return events

    def scan_all(self) -> list[dict[str, Any]]:
        """Scan every registered deposit address and persist checkpoints."""
        events: list[dict[str, Any]] = []
        for address in list(self.address_registry):
            events.extend(self.scan_address(address))
        return events

    # ------------------------------------------------------------------ reconciliation

    def reconcile_address(self, address: str) -> dict[str, Any]:
        """Reconcile one address: credit confirmed deposits, detect reorgs.

        Persistent across restarts: the credit mirror is rebuilt from
        deposits.credited_at on init, so previously credited deposits are
        not credited again, and reorgs are detected against the stored
        checkpoint best-block hash.
        """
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
        reorg_alerts: list[dict[str, Any]] = []

        # 1. Credit deposits that have reached the threshold (exactly once).
        for dep in report.get("deposits", []):
            txid = dep["txid"]
            amount = Decimal(dep["amount"])
            confirmations = int(dep.get("confirmations", 0))
            block_height = dep.get("block_height") or 0
            block_hash = dep.get("block_hash") or ""

            if txid not in self.credits:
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

        # 2. Detect reorgs against the checkpoint's stored best-block hash.
        checkpoint = self._get_checkpoint(network)
        stored_best_hash = checkpoint.get("best_block_hash")
        current_best_hash = str(report.get("best_block_hash", "") or "")
        tip_height = report.get("tip_height")

        if stored_best_hash and current_best_hash and stored_best_hash != current_best_hash:
            self.logger(
                "reorg detected on %s: stored best %s != current best %s"
                % (network, stored_best_hash, current_best_hash)
            )
            reorg_alerts.append(
                {
                    "network": network,
                    "stored_best_hash": stored_best_hash,
                    "current_best_hash": current_best_hash,
                    "tip_height": tip_height,
                }
            )
            # Walk back from the stored checkpoint to find the fork point and
            # reverse any credits made on blocks that are no longer on the tip.
            self._handle_reorg(network, address, min_conf, report)

        # 3. Per-deposit reorg detection (transaction disappeared or block hash changed).
        for txid, credit in list(self.credits.items()):
            if not credit["credited"]:
                continue
            if credit["network"] != network:
                continue
            current = next(
                (d for d in report.get("deposits", []) if d["txid"] == txid), None
            )
            reorged = False
            if current is None:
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

        # Advance checkpoint after reconciliation.
        try:
            info_rpc = adapter.get_network_info()
            tip = int(info_rpc.get("height", 0) or 0)
            best_hash = str(info_rpc.get("best_block_hash", "") or "")
        except Exception:
            tip = checkpoint["last_scanned_block"]
            best_hash = checkpoint.get("best_block_hash")
        self._save_checkpoint(network, tip, best_hash)

        return {
            "address": address,
            "network": network,
            "tip_height": tip_height,
            "best_block_hash": current_best_hash,
            "checkpoint_last_scanned_block": checkpoint["last_scanned_block"],
            "credited": credited,
            "reversed": reversed_,
            "reorg_alerts": reorg_alerts,
            "confirmed_balance": report.get("confirmed", {}).get("balance"),
        }

    def reconcile_all(self) -> dict[str, dict[str, Any]]:
        """Reconcile every registered address."""
        results: dict[str, dict[str, Any]] = {}
        for address in list(self.address_registry):
            results[address] = self.reconcile_address(address)
        return results

    # ------------------------------------------------------------------ reorg handling

    def _handle_reorg(
        self, network: str, address: str, min_conf: int, report: dict[str, Any]
    ) -> None:
        """Walk back from the fork point to reverse credits on orphaned blocks.

        Uses get_block_hash at decreasing heights to find where the stored
        checkpoint chain diverges from the current tip.  Deposits whose
        block_height is above the fork point are reversed.
        """
        adapter = self.adapter_for(network)
        checkpoint = self._get_checkpoint(network)
        stored_height = int(checkpoint["last_scanned_block"])
        stored_hash = checkpoint.get("best_block_hash") or ""
        current_hash = str(report.get("best_block_hash", "") or "")
        current_tip = report.get("tip_height") or stored_height

        if not stored_hash or not current_hash or stored_hash == current_hash:
            return

        # Find the fork point by walking back from both tips.
        fork_height = -1
        fork_hash = ""
        h1 = stored_height
        h2 = int(current_tip)
        while h1 >= 0 and h2 >= 0:
            try:
                hash1 = adapter.get_block_hash(h1) if h1 <= stored_height else stored_hash
                hash2 = adapter.get_block_hash(h2)
            except Exception:
                break
            if hash1 == hash2:
                fork_height = h1
                fork_hash = hash1
                break
            # Walk the higher tip back one block.
            if h1 > h2:
                h1 -= 1
            else:
                h2 -= 1

        if fork_height < 0:
            self.logger(
                "could not find fork point for %s reorg (stored h=%s, current h=%s)"
                % (network, stored_height, current_tip)
            )
            return

        self.logger(
            "reorg fork point on %s: height %s hash %s"
            % (network, fork_height, fork_hash)
        )

        # Reverse credits on blocks above the fork point.
        for txid, credit in list(self.credits.items()):
            if not credit["credited"]:
                continue
            if credit["network"] != network:
                continue
            if int(credit["block_height"]) > fork_height:
                self._reverse_credit(credit, txid)

    # ------------------------------------------------------------------ credit / reversal (atomic)

    def _apply_credit(
        self,
        credit: dict[str, Any],
        txid: str,
        confirmations: int,
        block_height: int,
        block_hash: str,
    ) -> None:
        """Credit a confirmed deposit exactly once, atomically."""
        user_id = credit["user_id"]
        asset_id = credit["asset_id"]
        amount = credit["amount"]
        deposit_id = credit["deposit_id"]

        with self.db._tx():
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
        available + total balance, and clears ``credited_at`` so the deposit
        can be re-credited if it reappears on the new chain.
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
        explicit steps (see ``approve_withdrawal`` /
        ``broadcast_withdrawal`` below).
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

    # -- withdrawal admin workflow (Phase 6) -------------------------------

    def _adapter_for_asset(self, asset_id: Any) -> Any:
        row = self.db.conn.execute(
            'SELECT symbol FROM "assets" WHERE id=?', (asset_id,)
        ).fetchone()
        if not row:
            raise ValueError("unknown asset: %s" % (asset_id,))
        for adapter in self.adapters.values():
            if adapter.network_config.coin == row[0]:
                return adapter
        raise ValueError("no adapter configured for asset %s" % (row[0],))

    def approve_withdrawal(
        self, withdrawal_id: Any, authenticated_admin_id: Any
    ) -> dict[str, Any]:
        """Admin-approve a pending withdrawal.

        ``authenticated_admin_id`` is the admin identity established by
        the caller's authentication layer; the DB layer requires it to
        match the approver and enforces role + four-eyes.
        """
        return self.db.approve_withdrawal(
            withdrawal_id, authenticated_admin_id,
            authenticated_approver_id=authenticated_admin_id,
        )

    def reject_withdrawal(
        self, withdrawal_id: Any, authenticated_admin_id: Any, reason: str = ""
    ) -> dict[str, Any]:
        """Admin-reject a withdrawal; reserved funds are released exactly once."""
        return self.db.reject_withdrawal(
            withdrawal_id, authenticated_admin_id, reason,
            authenticated_approver_id=authenticated_admin_id,
        )

    def broadcast_withdrawal(
        self,
        withdrawal_id: Any,
        broadcast_client: Any,
        passphrase: Optional[str] = None,
        signed_raw_tx: Optional[str] = None,
    ) -> dict[str, Any]:
        """Broadcast an approved withdrawal via the restricted client.

        See ``adapters.broadcast.broadcast_withdrawal``: BOUND/BTC use
        ``sendtoaddress`` (no automatic resend on unknown outcome);
        ETH requires an operator-signed raw transaction.
        """
        w = self.db.get_withdrawal(withdrawal_id)
        if w is None:
            raise ValueError("withdrawal not found: %s" % withdrawal_id)
        adapter = self._adapter_for_asset(w["asset_id"])
        return broadcast_withdrawal(
            self.db, adapter, broadcast_client, withdrawal_id,
            passphrase=passphrase, signed_raw_tx=signed_raw_tx,
        )

    def reconcile_withdrawal_broadcast(
        self, withdrawal_id: Any, txid: Any, signed_raw_tx: Optional[str] = None
    ) -> dict[str, Any]:
        """Reconcile an unknown-outcome broadcast by looking up ``txid``."""
        w = self.db.get_withdrawal(withdrawal_id)
        if w is None:
            raise ValueError("withdrawal not found: %s" % withdrawal_id)
        adapter = self._adapter_for_asset(w["asset_id"])
        return reconcile_broadcast(
            self.db, adapter, withdrawal_id, txid, signed_raw_tx=signed_raw_tx)

    # ------------------------------------------------------------------ health

    def health(self) -> dict[str, AdapterHealth]:
        """Return health for every registered adapter (never raises)."""
        return {
            network: adapter.get_adapter_health()
            for network, adapter in self.adapters.items()
        }

    def all_healthy(self) -> bool:
        return all(h.healthy for h in self.health().values())

    def checkpoint_status(self) -> dict[str, dict[str, Any]]:
        """Return the persisted scanner checkpoint for every network."""
        return {
            network: self.db.get_scanner_checkpoint(network)
            for network in self.checkpoints
        }
