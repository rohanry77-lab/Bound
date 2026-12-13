"""Deposit monitoring dashboard API (Phase 4).

Provides read-only aggregate views over the persistent deposit ledger:

* total / pending / confirmed / failed deposits per asset;
* last scanned block and node synchronization status per network;
* reorg alerts;
* scanner health.

All methods are read-only: no balance modifications, no broadcasts.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

try:
    from exchange_db import ExchangeDB, _dec_str, qi  # type: ignore
except ImportError:  # allow importing from anywhere on sys.path
    import importlib.util
    from pathlib import Path

    _root = Path(__file__).resolve().parents[3] / "exchange_db.py"
    _spec = importlib.util.spec_from_file_location("exchange_db", _root)
    _module = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
    _spec.loader.exec_module(_module)  # type: ignore[union-attr]
    ExchangeDB = _module.ExchangeDB  # type: ignore[assignment]
    _dec_str = _module._dec_str  # type: ignore[assignment]
    qi = _module.qi  # type: ignore[assignment]


class DepositDashboard:
    """Read-only dashboard for the persistent deposit system."""

    def __init__(self, db: ExchangeDB, scanner=None):
        self.db = db
        self.scanner = scanner  # optional PersistentDepositScanService

    # ------------------------------------------------------------------ deposit aggregates

    def get_deposit_stats(self) -> dict[str, Any]:
        """Return total / pending / confirmed / failed deposits per asset.

        Counts and amounts are aggregated in Python with Decimal, not
        SQL SUM(): deposits.amount is exact-decimal TEXT (migration
        14), and SQLite SUM() over it converts through REAL/float
        (0.1 + 0.2 reported as 0.30000000000000004).  Amounts are
        formatted with the repository's canonical plain-decimal
        ``_dec_str`` (never scientific notation).
        """
        rows = self.db.conn.execute(
            "SELECT d.asset_id, a.symbol, a.network, a.decimals,"
            " d.status, d.amount"
            " FROM " + qi("deposits") + " d"
            + " JOIN " + qi("assets") + " a ON d.asset_id = a.id"
            " ORDER BY a.symbol"
        ).fetchall()
        result = []
        by_key = {}
        for r in rows:
            key = (r[0], r[1], r[2], r[3])
            entry = by_key.get(key)
            if entry is None:
                entry = {
                    "asset_id": r[0], "symbol": r[1], "network": r[2],
                    "decimals": r[3], "total": 0, "pending": 0,
                    "confirmed": 0, "failed": 0,
                    "_confirmed_amount": Decimal("0"),
                    "_pending_amount": Decimal("0"),
                }
                by_key[key] = entry
                result.append(entry)
            entry["total"] += 1
            if r[4] == "confirmed":
                entry["confirmed"] += 1
                entry["_confirmed_amount"] += Decimal(str(r[5]))
            elif r[4] == "pending":
                entry["pending"] += 1
                entry["_pending_amount"] += Decimal(str(r[5]))
            elif r[4] in ("reorged", "failed"):
                entry["failed"] += 1
            # Any other status counts toward total only (as before).
        for entry in result:
            entry["confirmed_amount"] = _dec_str(entry.pop("_confirmed_amount"))
            entry["pending_amount"] = _dec_str(entry.pop("_pending_amount"))
        return {"by_asset": result}

    def get_pending_deposits(self) -> list[dict[str, Any]]:
        """Return all deposits not yet credited."""
        rows = self.db.conn.execute(
            "SELECT id, tx_id, asset_id, network, deposit_address_id, amount,"
            " confirmations_required, confirmations_achieved, status,"
            " block_height, block_hash, received_at, credited_at, reorg_noted, audit_trail"
            + " FROM " + qi("deposits")
            + " WHERE status='pending' OR credited_at IS NULL"
            + " ORDER BY received_at"
        ).fetchall()
        return [self._deposit_row_dict(r) for r in rows]

    def get_confirmed_deposits(self) -> list[dict[str, Any]]:
        """Return all confirmed (credited) deposits."""
        rows = self.db.conn.execute(
            "SELECT id, tx_id, asset_id, network, deposit_address_id, amount,"
            " confirmations_required, confirmations_achieved, status,"
            " block_height, block_hash, received_at, credited_at, reorg_noted, audit_trail"
            + " FROM " + qi("deposits")
            + " WHERE status='confirmed' AND credited_at IS NOT NULL"
            + " ORDER BY credited_at"
        ).fetchall()
        return [self._deposit_row_dict(r) for r in rows]

    def get_failed_deposits(self) -> list[dict[str, Any]]:
        """Return deposits flagged as reorged or failed."""
        rows = self.db.conn.execute(
            "SELECT id, tx_id, asset_id, network, deposit_address_id, amount,"
            " confirmations_required, confirmations_achieved, status,"
            " block_height, block_hash, received_at, credited_at, reorg_noted, audit_trail"
            + " FROM " + qi("deposits")
            + " WHERE status IN ('reorged', 'failed')"
            + " ORDER BY received_at"
        ).fetchall()
        return [self._deposit_row_dict(r) for r in rows]

    def get_deposit_history(
        self, network: Optional[str] = None, asset_id: Optional[Any] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return deposit history, optionally filtered by network/asset."""
        sql = (
            "SELECT id, tx_id, asset_id, network, deposit_address_id, amount,"
            " confirmations_required, confirmations_achieved, status,"
            " block_height, block_hash, received_at, credited_at, reorg_noted, audit_trail"
            + " FROM " + qi("deposits")
        )
        params: list[Any] = []
        conditions: list[str] = []
        if network is not None:
            conditions.append("network=?")
            params.append(network)
        if asset_id is not None:
            conditions.append("asset_id=?")
            params.append(asset_id)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY received_at DESC LIMIT ?"
        params.append(int(limit))
        rows = self.db.conn.execute(sql, params).fetchall()
        return [self._deposit_row_dict(r) for r in rows]

    def get_transaction(self, tx_id: str, asset_id: Any, network: str) -> Optional[dict[str, Any]]:
        """Look up a single deposit transaction by id + asset + network."""
        row = self.db.conn.execute(
            "SELECT id, tx_id, asset_id, network, deposit_address_id, amount,"
            " confirmations_required, confirmations_achieved, status,"
            " block_height, block_hash, received_at, credited_at, reorg_noted, audit_trail"
            + " FROM " + qi("deposits")
            + " WHERE tx_id=? AND asset_id=? AND network=?",
            (tx_id, asset_id, network),
        ).fetchone()
        if not row:
            return None
        return self._deposit_row_dict(row)

    @staticmethod
    def _deposit_row_dict(row: tuple) -> dict[str, Any]:
        import json
        return {
            "id": row[0], "tx_id": row[1], "asset_id": row[2], "network": row[3],
            "deposit_address_id": row[4], "amount": _dec_str(row[5]),
            "confirmations_required": row[6], "confirmations_achieved": row[7],
            "status": row[8], "block_height": row[9], "block_hash": row[10],
            "received_at": row[11], "credited_at": row[12],
            "reorg_noted": bool(row[13]),
            "audit_trail": json.loads(row[14] or "[]"),
        }

    # ------------------------------------------------------------------ scanner status

    def get_scanner_checkpoints(self) -> dict[str, dict[str, Any]]:
        """Return last scanned block + best block hash per network."""
        if self.scanner is not None:
            return self.scanner.checkpoint_status()
        return {}

    def get_scanner_health(self) -> dict[str, Any]:
        """Return adapter health for every registered network."""
        if self.scanner is None:
            return {}
        health = self.scanner.health()
        return {
            net: {
                "healthy": h.healthy, "network": h.network, "chain": h.chain,
                "height": h.height, "best_block_hash": h.best_block_hash,
                "latency_ms": h.latency_ms, "error": h.error,
            }
            for net, h in health.items()
        }

    def get_node_sync_status(self) -> dict[str, Any]:
        """Return whether each node is reachable and on the expected chain."""
        if self.scanner is None:
            return {}
        result: dict[str, Any] = {}
        for net, h in self.scanner.health().items():
            result[net] = {
                "reachable": h.healthy,
                "chain": h.chain,
                "height": h.height,
                "best_block_hash": h.best_block_hash,
                "error": h.error,
            }
        return result

    # ------------------------------------------------------------------ reorg alerts

    def get_reorg_alerts(self) -> list[dict[str, Any]]:
        """Return deposits flagged as reorged (need manual review)."""
        return self.get_failed_deposits()

    # ------------------------------------------------------------------ overall summary

    def get_summary(self) -> dict[str, Any]:
        """Return a single consolidated dashboard view."""
        stats = self.get_deposit_stats()
        totals = {
            "total": 0, "pending": 0, "confirmed": 0, "failed": 0,
            "confirmed_amount": Decimal("0"), "pending_amount": Decimal("0"),
        }
        for entry in stats["by_asset"]:
            totals["total"] += entry["total"]
            totals["pending"] += entry["pending"]
            totals["confirmed"] += entry["confirmed"]
            totals["failed"] += entry["failed"]
            totals["confirmed_amount"] += Decimal(entry["confirmed_amount"])
            totals["pending_amount"] += Decimal(entry["pending_amount"])
        return {
            "deposits": stats,
            "totals": {
                "total": totals["total"], "pending": totals["pending"],
                "confirmed": totals["confirmed"], "failed": totals["failed"],
                "confirmed_amount": _dec_str(totals["confirmed_amount"]),
                "pending_amount": _dec_str(totals["pending_amount"]),
            },
            "scanner_checkpoints": self.get_scanner_checkpoints(),
            "scanner_health": self.get_scanner_health(),
            "node_sync_status": self.get_node_sync_status(),
            "reorg_alerts": self.get_reorg_alerts(),
        }
