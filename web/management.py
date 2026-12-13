"""BOUND mining management store.

This module owns a *separate* SQLite database for mining-address management. It never
opens, copies or writes the wallet database, the chain database, wallet.dat, seeds, RPC
cookies, passwords or private keys. Addresses are public keys only.

The BOUND node is the source of truth for chain and wallet data. This store records
what the node exposes plus an audit trail of management actions.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable

COINBASE_MATURITY = 100
DEFAULT_SCAN_LIMIT = 1000
MAX_SCAN_LIMIT = 5000
MAX_PAGE = 500
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
BACKUP_RE = re.compile(r"^management-[A-Za-z0-9._-]+\.db$")


class ManagementError(Exception):
    """A safe, user-facing error. Never carries credentials."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_epoch() -> int:
    return int(datetime.now(timezone.utc).timestamp())


class _DecimalEncoder(json.JSONEncoder):
    """Serialize Decimal values as JSON numbers (float at the boundary)."""

    def default(self, o: Any) -> Any:
        if isinstance(o, Decimal):
            return float(o)
        return super().default(o)


def _money_decimal(value: Any) -> Decimal:
    """Exact Decimal for a stored/RPC money amount (0 when unparseable)."""
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


def _money_float(value: Any) -> float:
    """API-boundary conversion: exact Decimal sum, rounded to 8dp as float.

    Aggregates are computed in Decimal and converted to float only here,
    preserving the historical JSON-number output shape while removing
    float accumulation error from every sum.
    """
    return round(float(_money_decimal(value)), 8)


def _money_text(value: Any) -> str:
    """Canonical plain-decimal TEXT for storing a money amount in SQLite."""
    dec = _money_decimal(value)
    if dec == 0:
        return "0"
    text = format(dec, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _sum_money(values: Iterable[Any]) -> Decimal:
    total = Decimal("0")
    for value in values:
        total += _money_decimal(value)
    return total


def _status_sums(rows: Iterable[tuple[Any, Any]]) -> dict[str, Decimal]:
    """Sum (status, amount) rows into total/confirmed/pending/orphaned."""
    sums = {
        "total": Decimal("0"), "confirmed": Decimal("0"),
        "pending": Decimal("0"), "orphaned": Decimal("0"),
    }
    for status, amount in rows:
        dec = _money_decimal(amount)
        sums["total"] += dec
        if status == "confirmed":
            sums["confirmed"] += dec
        elif status == "pending":
            sums["pending"] += dec
        elif status == "orphan":
            sums["orphaned"] += dec
    return sums


def _iso_from_epoch(value: int | float | None) -> str | None:
    if value is None:
        return None
    try:
        return (
            datetime.fromtimestamp(float(value), timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    except (OverflowError, OSError, ValueError):
        return None


def _date_from_row(row: dict[str, Any]) -> str:
    if row.get("block_time") is not None:
        iso = _iso_from_epoch(row["block_time"])
        if iso:
            return iso
    return str(row.get("recorded_at") or "")


def _safe_label(value: Any, fallback: str = "", maximum: int = 80) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    text = re.sub(r"\s+", " ", text)
    if not text:
        text = fallback
    return text[:maximum]


def _int(value: Any, name: str, low: int, high: int, default: int | None = None) -> int:
    if value is None:
        if default is None:
            raise ManagementError(f"{name} is required")
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ManagementError(f"{name} must be a whole number")
    if number < low or number > high:
        raise ManagementError(f"{name} must be between {low} and {high}")
    return number


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _short(address: str) -> str:
    return f"{address[:9]}…{address[-6:]}" if len(address) > 18 else address


MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        "initial mining management schema",
        """
        CREATE TABLE mining_addresses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL,
            is_wallet_owned INTEGER NOT NULL DEFAULT 0,
            is_watch_only INTEGER NOT NULL DEFAULT 1,
            is_archived INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE mining_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address_id INTEGER NOT NULL REFERENCES mining_addresses(id) ON DELETE CASCADE,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            threads INTEGER NOT NULL DEFAULT 1 CHECK (threads BETWEEN 1 AND 1024),
            is_default INTEGER NOT NULL DEFAULT 0,
            is_selected INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE mining_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id INTEGER REFERENCES mining_profiles(id) ON DELETE SET NULL,
            address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            address TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            threads INTEGER NOT NULL DEFAULT 1,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            start_height INTEGER,
            end_height INTEGER,
            last_height INTEGER,
            last_hashrate REAL NOT NULL DEFAULT 0,
            avg_hashrate REAL NOT NULL DEFAULT 0,
            hashrate_samples INTEGER NOT NULL DEFAULT 0,
            blocks_found INTEGER NOT NULL DEFAULT 0,
            rewards_observed REAL NOT NULL DEFAULT 0,
            stop_reason TEXT,
            notes TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE mining_rewards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            txid TEXT NOT NULL UNIQUE,
            address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            address TEXT NOT NULL,
            session_id INTEGER REFERENCES mining_sessions(id) ON DELETE SET NULL,
            block_height INTEGER,
            confirmations INTEGER NOT NULL DEFAULT 0,
            amount TEXT NOT NULL,
            category TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            block_time INTEGER,
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE payout_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reward_id INTEGER REFERENCES mining_rewards(id) ON DELETE SET NULL,
            address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            address TEXT NOT NULL,
            txid TEXT NOT NULL UNIQUE,
            block_height INTEGER,
            confirmations INTEGER NOT NULL DEFAULT 0,
            amount TEXT NOT NULL,
            status TEXT NOT NULL,
            block_time INTEGER,
            recorded_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE mining_statistics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at TEXT NOT NULL,
            address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            address TEXT,
            height INTEGER,
            difficulty REAL,
            hashrate REAL,
            threads INTEGER,
            mining INTEGER NOT NULL DEFAULT 0,
            blocks_found_global INTEGER,
            mempool_size INTEGER,
            network_hashrate REAL,
            peers INTEGER,
            address_balance TEXT,
            index_enabled INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'rpc'
        );
        CREATE TABLE address_switch_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            to_address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            from_address TEXT,
            to_address TEXT NOT NULL,
            profile_id INTEGER REFERENCES mining_profiles(id) ON DELETE SET NULL,
            switched_at TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            confirmed INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE mining_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'info',
            address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            session_id INTEGER REFERENCES mining_sessions(id) ON DELETE SET NULL,
            message TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE TABLE user_preferences (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """,
    ),
    (
        2,
        "indexes and event acknowledgement",
        """
        ALTER TABLE mining_events ADD COLUMN acknowledged INTEGER NOT NULL DEFAULT 0;
        CREATE INDEX idx_mining_addresses_address ON mining_addresses(address);
        CREATE INDEX idx_mining_profiles_address ON mining_profiles(address_id);
        CREATE INDEX idx_mining_sessions_address ON mining_sessions(address_id, started_at);
        CREATE INDEX idx_mining_sessions_status ON mining_sessions(status);
        CREATE INDEX idx_mining_rewards_address ON mining_rewards(address_id, status);
        CREATE INDEX idx_mining_rewards_height ON mining_rewards(block_height);
        CREATE INDEX idx_payout_history_address ON payout_history(address_id, status);
        CREATE INDEX idx_payout_history_time ON payout_history(block_time);
        CREATE INDEX idx_mining_statistics_time ON mining_statistics(recorded_at);
        CREATE INDEX idx_mining_statistics_address ON mining_statistics(address_id, recorded_at);
        CREATE INDEX idx_mining_events_created ON mining_events(created_at);
        CREATE INDEX idx_mining_events_ack ON mining_events(acknowledged);
        CREATE INDEX idx_switch_history_time ON address_switch_history(switched_at);
        """,
    ),
    (
        3,
        "sync state",
        """
        CREATE TABLE sync_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """,
    ),
    (
        4,
        "exact TEXT session rewards",
        """
        PRAGMA foreign_keys=OFF;
        PRAGMA legacy_alter_table=ON;
        BEGIN TRANSACTION;
        DROP TABLE IF EXISTS mining_sessions_new;
        CREATE TABLE mining_sessions_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id INTEGER REFERENCES mining_profiles(id) ON DELETE SET NULL,
            address_id INTEGER REFERENCES mining_addresses(id) ON DELETE SET NULL,
            address TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            threads INTEGER NOT NULL DEFAULT 1,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            start_height INTEGER,
            end_height INTEGER,
            last_height INTEGER,
            last_hashrate REAL NOT NULL DEFAULT 0,
            avg_hashrate REAL NOT NULL DEFAULT 0,
            hashrate_samples INTEGER NOT NULL DEFAULT 0,
            blocks_found INTEGER NOT NULL DEFAULT 0,
            rewards_observed TEXT NOT NULL DEFAULT '0',
            stop_reason TEXT,
            notes TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO mining_sessions_new (
            id, profile_id, address_id, address, status, threads, started_at,
            ended_at, start_height, end_height, last_height, last_hashrate,
            avg_hashrate, hashrate_samples, blocks_found, rewards_observed,
            stop_reason, notes
        )
        SELECT id, profile_id, address_id, address, status, threads, started_at,
            ended_at, start_height, end_height, last_height, last_hashrate,
            avg_hashrate, hashrate_samples, blocks_found,
            CAST(rewards_observed AS TEXT), stop_reason, notes
        FROM mining_sessions;
        DROP TABLE mining_sessions;
        ALTER TABLE mining_sessions_new RENAME TO mining_sessions;
        CREATE INDEX IF NOT EXISTS idx_mining_sessions_address
            ON mining_sessions(address_id, started_at);
        CREATE INDEX IF NOT EXISTS idx_mining_sessions_status
            ON mining_sessions(status);
        COMMIT;
        PRAGMA legacy_alter_table=OFF;
        PRAGMA foreign_keys=ON;
        """,
    ),
]

PREFERENCE_DEFAULTS = {
    "default_threads": "1",
    "notifications_enabled": "1",
    "auto_backup_hours": "24",
    "sync_interval_seconds": "60",
    "reward_scan_limit": str(DEFAULT_SCAN_LIMIT),
    "selected_profile_id": "",
    "last_auto_backup": "",
}

REQUIRED_TABLES = {
    "mining_addresses",
    "mining_profiles",
    "mining_sessions",
    "mining_rewards",
    "payout_history",
    "mining_statistics",
    "address_switch_history",
    "mining_events",
    "user_preferences",
    "database_migrations",
}


class ManagementStore:
    """SQLite-backed mining management store.

    `rpc` is a callable (method, params) -> result that returns JSON-decoded node data.
    Keeping it injected makes this module testable without a running node and guarantees
    the store itself never reads the RPC cookie.
    """

    def __init__(
        self,
        db_path: str | Path,
        backup_dir: str | Path | None = None,
        rpc: Callable[[str, list[Any]], Any] | None = None,
        auto_backup: bool = True,
        logger: Callable[[str], None] | None = None,
    ):
        self.db_path = Path(db_path)
        self.backup_dir = Path(backup_dir) if backup_dir else self.db_path.parent / "backups"
        self.rpc = rpc
        self.auto_backup = auto_backup
        self.logger = logger or (lambda _msg: None)
        self._lock = threading.RLock()
        self._initialized = False

    # ------------------------------------------------------------------ database

    @contextlib.contextmanager
    def _db(self):
        conn = sqlite3.connect(str(self.db_path), timeout=20)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 20000")
        try:
            yield conn
        finally:
            conn.close()

    def _prepare_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
            os.chmod(self.backup_dir, 0o700)
        except OSError:
            pass

    def initialize(self) -> None:
        with self._lock:
            if self._initialized:
                return
            self._prepare_dirs()
            fresh = not self.db_path.exists() or self.db_path.stat().st_size == 0
            if not fresh:
                status = self.integrity_check()
                if not status["ok"]:
                    raise ManagementError(
                        "The management database failed its integrity check. "
                        "Use a verified backup to restore it. Details: "
                        + "; ".join(status["messages"][:3]),
                        500,
                    )
            with self._db() as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS database_migrations (
                        version INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        applied_at TEXT NOT NULL,
                        checksum TEXT NOT NULL
                    )
                    """
                )
                current = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM database_migrations"
                ).fetchone()[0]
                pending = [m for m in MIGRATIONS if m[0] > int(current)]
                if pending and not fresh and self.auto_backup:
                    self._backup_locked("pre-migration")
                for version, name, sql in pending:
                    checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
                    conn.executescript(sql)
                    if version == 4:
                        self._canonicalize_session_rewards(conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO database_migrations(version, name, applied_at, checksum) "
                        "VALUES (?, ?, ?, ?)",
                        (version, name, utc_now(), checksum),
                    )
                    conn.commit()
                    self._write_event_locked(
                        conn,
                        "database_migration",
                        f"Applied database migration {version}: {name}",
                        "info",
                        metadata={"version": version, "name": name},
                    )
                conn.commit()
                self._seed_preferences_locked(conn)
                conn.execute(f"PRAGMA user_version = {MIGRATIONS[-1][0]}")
                conn.commit()
                self._verify_tables_locked(conn)
                if self.auto_backup:
                    self._ensure_daily_backup_locked(conn)
                if not conn.execute(
                    "SELECT 1 FROM mining_events WHERE type = 'management_initialized' LIMIT 1"
                ).fetchone():
                    self._write_event_locked(
                        conn,
                        "management_initialized",
                        "Mining management database initialized. Wallet and chain data were not modified.",
                        "info",
                    )
                conn.commit()
            self._initialized = True
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def _verify_tables_locked(self, conn: sqlite3.Connection) -> None:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        missing = REQUIRED_TABLES - names
        if missing:
            raise ManagementError(
                "The management database is missing required tables: "
                + ", ".join(sorted(missing)),
                500,
            )

    def _seed_preferences_locked(self, conn: sqlite3.Connection) -> None:
        now = utc_now()
        for key, value in PREFERENCE_DEFAULTS.items():
            conn.execute(
                "INSERT OR IGNORE INTO user_preferences(key, value, updated_at) VALUES (?, ?, ?)",
                (key, value, now),
            )

    def integrity_check(self) -> dict[str, Any]:
        with self._lock:
            if not self.db_path.exists():
                return {"ok": False, "messages": ["database file does not exist"]}
            messages: list[str] = []
            ok = True
            try:
                with self._db() as conn:
                    rows = conn.execute("PRAGMA integrity_check").fetchall()
                    messages.extend(str(row[0]) for row in rows)
                    ok = bool(rows) and str(rows[0][0]).lower() == "ok"
                    try:
                        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
                        if fk:
                            ok = False
                            messages.append(f"{len(fk)} foreign-key violation(s)")
                    except sqlite3.DatabaseError as exc:
                        ok = False
                        messages.append(f"foreign-key check failed: {exc}")
            except sqlite3.DatabaseError as exc:
                return {"ok": False, "messages": [f"integrity check failed: {exc}"]}
            return {
                "ok": ok,
                "messages": messages or ["ok"],
                "db_path": str(self.db_path),
                "size": self.db_path.stat().st_size,
                "checked_at": utc_now(),
            }

    def _backup_locked(self, reason: str) -> dict[str, Any]:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", reason).strip("-")[:40] or "manual"
        name = f"management-{stamp}-{safe}.db"
        destination = self.backup_dir / name
        counter = 1
        while destination.exists():
            name = f"management-{stamp}-{safe}-{counter}.db"
            destination = self.backup_dir / name
            counter += 1
        with self._db() as source, sqlite3.connect(str(destination)) as target:
            source.backup(target)
        try:
            os.chmod(destination, 0o600)
        except OSError:
            pass
        self._prune_backups_locked()
        return {
            "name": name,
            "size": destination.stat().st_size,
            "created_at": datetime.fromtimestamp(
                destination.stat().st_mtime, timezone.utc
            )
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        }

    def _prune_backups_locked(self, keep: int = 20) -> None:
        files = sorted(
            (p for p in self.backup_dir.glob("management-*.db") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[keep:]:
            try:
                old.unlink()
            except OSError:
                pass

    def _ensure_daily_backup_locked(self, conn: sqlite3.Connection) -> None:
        try:
            raw = conn.execute(
                "SELECT value FROM user_preferences WHERE key = 'last_auto_backup'"
            ).fetchone()
            hours = int(self._pref_locked(conn, "auto_backup_hours", "24"))
            last = float(raw[0]) if raw and raw[0] else 0.0
            if utc_epoch() - last >= max(1, hours) * 3600:
                info = self._backup_locked("daily")
                conn.execute(
                    "UPDATE user_preferences SET value = ?, updated_at = ? WHERE key = 'last_auto_backup'",
                    (str(utc_epoch()), utc_now()),
                )
                conn.commit()
                self._write_event_locked(
                    conn,
                    "backup_created",
                    f"Automatic management database backup created ({info['name']}).",
                    "success",
                    metadata={"backup": info["name"], "automatic": True},
                )
                conn.commit()
        except (OSError, sqlite3.DatabaseError) as exc:
            self._write_event_locked(
                conn,
                "backup_failed",
                "Automatic management database backup failed. Wallet and chain data are unaffected.",
                "warning",
                metadata={"error": str(exc)[:200]},
            )

    # ------------------------------------------------------------------ prefs / state

    def _pref_locked(self, conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute(
            "SELECT value FROM user_preferences WHERE key = ?", (key,)
        ).fetchone()
        return str(row[0]) if row else default

    def _set_pref_locked(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO user_preferences(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, str(value), utc_now()),
        )

    def preferences(self) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            rows = conn.execute(
                "SELECT key, value FROM user_preferences ORDER BY key"
            ).fetchall()
            return {str(row["key"]): str(row["value"]) for row in rows}

    def update_preferences(self, values: dict[str, Any]) -> dict[str, Any]:
        allowed: dict[str, tuple[str, int, int]] = {
            "default_threads": ("int", 1, 1024),
            "auto_backup_hours": ("int", 1, 168),
            "sync_interval_seconds": ("int", 15, 3600),
            "reward_scan_limit": ("int", 100, MAX_SCAN_LIMIT),
        }
        with self._lock, self._db() as conn:
            for key, raw in values.items():
                if key == "notifications_enabled":
                    self._set_pref_locked(conn, key, "1" if _bool(raw) else "0")
                    continue
                if key not in allowed:
                    continue
                kind, low, high = allowed[key]
                number = _int(raw, key.replace("_", " "), low, high)
                self._set_pref_locked(conn, key, str(number))
            conn.commit()
            self._write_event_locked(conn, "preferences_updated", "Preferences updated.", "info")
            return self.preferences()

    def _state(self, key: str, default: str = "") -> str:
        with self._lock, self._db() as conn:
            row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
            return str(row[0]) if row else default

    def _state_value_locked(self, conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else default

    def _set_state_locked(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO sync_state(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, str(value), utc_now()),
        )

    def _write_event_locked(
        self,
        conn: sqlite3.Connection,
        kind: str,
        message: str,
        severity: str = "info",
        address_id: int | None = None,
        session_id: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        severity = severity if severity in {"info", "success", "warning", "error"} else "info"
        cursor = conn.execute(
            "INSERT INTO mining_events(type, severity, address_id, session_id, message, "
            "metadata_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                str(kind)[:80],
                severity,
                address_id,
                session_id,
                str(message)[:600],
                json.dumps(metadata or {}, ensure_ascii=False, cls=_DecimalEncoder)[:4000],
                utc_now(),
            ),
        )
        return int(cursor.lastrowid)

    def event(
        self,
        kind: str,
        message: str,
        severity: str = "info",
        address_id: int | None = None,
        session_id: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        with self._lock, self._db() as conn:
            ident = self._write_event_locked(
                conn, kind, message, severity, address_id, session_id, metadata
            )
            conn.commit()
            return ident

    # ------------------------------------------------------------------ backups / restore

    def list_backups(self) -> list[dict[str, Any]]:
        with self._lock:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            result = []
            for path in sorted(
                (p for p in self.backup_dir.glob("management-*.db") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ):
                stat = path.stat()
                result.append(
                    {
                        "name": path.name,
                        "size": stat.st_size,
                        "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                )
            return result

    def create_backup(self, reason: str = "manual") -> dict[str, Any]:
        with self._lock, self._db() as conn:
            info = self._backup_locked(reason)
            self._write_event_locked(
                conn,
                "backup_created",
                f"Management database backup created ({info['name']}).",
                "success",
                metadata={"backup": info["name"], "automatic": False},
            )
            conn.commit()
            return info

    def restore_backup(self, name: str, confirm: str) -> dict[str, Any]:
        if confirm != "RESTORE":
            raise ManagementError("Type RESTORE exactly to confirm restoring a backup")
        if not BACKUP_RE.match(str(name)) or "/" in str(name) or "\\" in str(name):
            raise ManagementError("Invalid backup name")
        source_path = self.backup_dir / name
        if not source_path.is_file():
            raise ManagementError("Backup not found", 404)
        with self._lock:
            source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
            try:
                rows = source.execute("PRAGMA integrity_check").fetchall()
                if not rows or str(rows[0][0]).lower() != "ok":
                    raise ManagementError("The selected backup failed its integrity check")
                tables = {
                    row[0]
                    for row in source.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                missing = REQUIRED_TABLES - tables
                if missing:
                    raise ManagementError(
                        "The selected backup is not a management database: missing "
                        + ", ".join(sorted(missing))
                    )
                pre = self._backup_locked("pre-restore")
                with self._db() as live:
                    source.backup(live)
                    live.commit()
                    live.execute("PRAGMA journal_mode = WAL")
                    live.execute("PRAGMA synchronous = NORMAL")
                    live.commit()
            finally:
                source.close()
            # Re-apply any migrations that the restored file may not have.
            with self._db() as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS database_migrations (
                        version INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        applied_at TEXT NOT NULL,
                        checksum TEXT NOT NULL
                    )
                    """
                )
                current = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM database_migrations"
                ).fetchone()[0]
                for version, migration_name, sql in [m for m in MIGRATIONS if m[0] > int(current)]:
                    conn.executescript(sql)
                    if version == 4:
                        self._canonicalize_session_rewards(conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO database_migrations(version, name, applied_at, checksum) "
                        "VALUES (?, ?, ?, ?)",
                        (
                            version,
                            migration_name,
                            utc_now(),
                            hashlib.sha256(sql.encode("utf-8")).hexdigest(),
                        ),
                    )
                conn.commit()
                self._seed_preferences_locked(conn)
                conn.commit()
                self._verify_tables_locked(conn)
                self._write_event_locked(
                    conn,
                    "backup_restored",
                    f"Management database restored from {name}. Pre-restore backup: {pre['name']}.",
                    "warning",
                    metadata={"backup": name, "pre_restore": pre["name"]},
                )
                conn.commit()
            status = self.integrity_check()
            if not status["ok"]:
                raise ManagementError(
                    "Restore completed but the integrity check failed: "
                    + "; ".join(status["messages"][:3]),
                    500,
                )
            return {"restored": name, "pre_restore": pre, "integrity": status}

    # ------------------------------------------------------------------ generic RPC

    def _require_rpc(self) -> None:
        if self.rpc is None:
            raise ManagementError("The node RPC connection is not configured", 503)

    def _call(self, method: str, params: list[Any] | None = None, required: bool = False) -> Any:
        self._require_rpc()
        try:
            return self.rpc(method, params or [])  # type: ignore[misc]
        except Exception as exc:  # the RPC layer raises only safe messages
            if required:
                raise ManagementError(f"Node RPC failed: {str(exc)[:300]}", 502)
            return None

    def capabilities(self) -> dict[str, Any]:
        index = self._call("getindexinfo") or {}
        scan_limit = int(self.preferences().get("reward_scan_limit", DEFAULT_SCAN_LIMIT))
        enabled = bool(index.get("enabled")) if isinstance(index, dict) else False
        return {
            "node_rpc": self.rpc is not None,
            "address_index": enabled,
            "address_balance": enabled,
            "unspent_coinbase_history": enabled,
            "full_spent_coinbase_history": False,
            "per_address_hashrate": False,
            "per_address_blocks_found": False,
            "global_mining_stats": True,
            "wallet_reward_scan_limit": scan_limit,
            "coinbase_maturity": COINBASE_MATURITY,
        }

    def limitations(self) -> list[str]:
        caps = self.capabilities()
        scan = caps["wallet_reward_scan_limit"]
        notes = [
            "The BOUND mining engine exposes one global hash rate, one thread count and one "
            "blocks-found counter. They are shown as node-wide values and are never attributed "
            "to addresses that are not currently mining.",
            f"Per-address mining rewards come from the wallet's most recent {scan} transactions. "
            "Older spent coinbase history is not exposed by the current RPC, so totals may be "
            "incomplete for old addresses.",
            "No private keys, seeds, wallet passwords, RPC cookies or API tokens are stored in "
            "this management database.",
        ]
        if not caps["address_index"]:
            notes.append(
                "The node address index is disabled (getindexinfo: enabled=false). Watch-only "
                "addresses have no chain history, and no address balance can be verified, until "
                "the node is restarted with --index. That requires an explicit operator decision."
            )
        else:
            notes.append(
                "The address index provides address balances and unspent coinbase outputs. The "
                "RPC does not identify spent coinbase rewards, so full spent-reward history still "
                "depends on wallet history."
            )
        notes.append(
            "Switching the payout address changes where future blocks pay. It does not move "
            "already mined coins and does not create a new wallet address."
        )
        return notes

    # ------------------------------------------------------------------ addresses

    def _address_row_locked(self, conn: sqlite3.Connection, address_id: int) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM mining_addresses WHERE id = ?", (int(address_id),)
        ).fetchone()

    def _address_by_text_locked(self, conn: sqlite3.Connection, address: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM mining_addresses WHERE address = ?", (str(address),)
        ).fetchone()

    def _profile_for_address_locked(
        self, conn: sqlite3.Connection, address_id: int
    ) -> sqlite3.Row | None:
        row = conn.execute(
            "SELECT * FROM mining_profiles WHERE address_id = ? ORDER BY is_selected DESC, "
            "is_default DESC, id ASC LIMIT 1",
            (int(address_id),),
        ).fetchone()
        return row

    def _selected_profile_locked(self, conn: sqlite3.Connection) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT p.*, a.address, a.label AS address_label, a.is_archived "
            "FROM mining_profiles p JOIN mining_addresses a ON a.id = p.address_id "
            "WHERE p.is_selected = 1 LIMIT 1"
        ).fetchone()

    def _link_unattributed_locked(self, conn: sqlite3.Connection, address_id: int, address: str) -> None:
        conn.execute(
            "UPDATE mining_rewards SET address_id = ? WHERE address = ? AND address_id IS NULL",
            (int(address_id), address),
        )
        conn.execute(
            "UPDATE payout_history SET address_id = ? WHERE address = ? AND address_id IS NULL",
            (int(address_id), address),
        )
        # Sessions may have been opened while the node mined an address that was
        # not managed yet. Link them now so per-address session history is complete.
        conn.execute(
            "UPDATE mining_sessions SET address_id = ? WHERE address = ? AND address_id IS NULL",
            (int(address_id), address),
        )

    def import_address(
        self,
        address: str,
        label: str = "",
        profile_name: str = "",
        threads: int | None = None,
        create_profile: bool = True,
        allow_external: bool = True,
    ) -> dict[str, Any]:
        address = str(address or "").strip()
        if not address or len(address) > 128 or re.search(r"\s", address):
            raise ManagementError("Enter a valid BOUND address")
        threads_value = _int(
            threads, "threads", 1, 1024, int(self.preferences().get("default_threads", "1"))
        )
        info = self._call("validateaddress", [address], required=True)
        if not isinstance(info, dict) or not info.get("isvalid"):
            raise ManagementError("The node says this is not a valid BOUND address")
        is_mine = bool(info.get("ismine"))
        if not is_mine and not allow_external:
            raise ManagementError("This address is not part of this wallet")
        entered_label = _safe_label(label)
        fallback = f"Wallet {_short(address)}" if is_mine else f"Address {_short(address)}"
        final_label = entered_label or fallback
        with self._lock, self._db() as conn:
            existing = self._address_by_text_locked(conn, address)
            now = utc_now()
            created = existing is None
            if existing is None:
                cursor = conn.execute(
                    "INSERT INTO mining_addresses(address, label, is_wallet_owned, is_watch_only, "
                    "notes, created_at, updated_at) VALUES (?, ?, ?, ?, '', ?, ?)",
                    (address, final_label, 1 if is_mine else 0, 0 if is_mine else 1, now, now),
                )
                address_id = int(cursor.lastrowid)
            else:
                address_id = int(existing["id"])
                new_label = entered_label or str(existing["label"])
                conn.execute(
                    "UPDATE mining_addresses SET label = ?, is_wallet_owned = ?, is_watch_only = ?, "
                    "is_archived = 0, updated_at = ? WHERE id = ?",
                    (new_label, 1 if is_mine else 0, 0 if is_mine else 1, now, address_id),
                )
            self._link_unattributed_locked(conn, address_id, address)
            profile_created = False
            if create_profile and self._profile_for_address_locked(conn, address_id) is None:
                name = _safe_label(profile_name, final_label)
                if conn.execute(
                    "SELECT 1 FROM mining_profiles WHERE name = ? COLLATE NOCASE", (name,)
                ).fetchone():
                    name = f"{name} ({_short(address)})"[:80]
                has_selected = conn.execute(
                    "SELECT 1 FROM mining_profiles WHERE is_selected = 1 LIMIT 1"
                ).fetchone()
                is_first = not conn.execute(
                    "SELECT 1 FROM mining_profiles WHERE address_id = ? LIMIT 1", (address_id,)
                ).fetchone()
                cursor = conn.execute(
                    "INSERT INTO mining_profiles(address_id, name, threads, is_default, is_selected, "
                    "notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, '', ?, ?)",
                    (
                        address_id,
                        name,
                        threads_value,
                        1 if is_first else 0,
                        0 if has_selected else 1,
                        now,
                        now,
                    ),
                )
                profile_created = True
                if not has_selected:
                    self._set_pref_locked(conn, "selected_profile_id", str(cursor.lastrowid))
            self._write_event_locked(
                conn,
                "address_imported" if created else "address_updated",
                (
                    f"Imported existing {'wallet' if is_mine else 'watch-only'} address {final_label}."
                    if created
                    else f"Updated address {final_label}."
                ),
                "success",
                address_id=address_id,
                metadata={"address": address, "wallet_owned": is_mine, "profile_created": profile_created},
            )
            conn.commit()
        return self.get_address(address_id)

    def discover_wallet_addresses(self, limit: int = 200) -> dict[str, Any]:
        limit = _int(limit, "limit", 1, MAX_PAGE, 200)
        coins = self._call("listunspent", []) or []
        txs = self._call("listtransactions", [1000]) or []
        found: dict[str, dict[str, Any]] = {}
        amount_dec: dict[str, Decimal] = {}
        for coin in coins if isinstance(coins, list) else []:
            address = str(coin.get("address") or "")
            if not address:
                continue
            item = found.setdefault(
                address,
                {"address": address, "coins": 0, "amount": 0.0, "confirmations": None},
            )
            item["coins"] += 1
            amount_dec[address] = amount_dec.get(address, Decimal("0")) + _money_decimal(
                coin.get("amount") or 0)
            confirmations = int(coin.get("confirmations") or 0)
            if item["confirmations"] is None or confirmations < item["confirmations"]:
                item["confirmations"] = confirmations
        for tx in txs if isinstance(txs, list) else []:
            if tx.get("category") not in {"generate", "immature", "receive"}:
                continue
            address = str(tx.get("address") or "")
            if not address:
                continue
            item = found.setdefault(
                address,
                {"address": address, "coins": 0, "amount": 0.0, "confirmations": None},
            )
            time_value = int(tx.get("time") or 0)
            item["last_time"] = max(int(item.get("last_time") or 0), time_value)
        with self._lock, self._db() as conn:
            imported = {
                str(row["address"]): int(row["id"])
                for row in conn.execute(
                    "SELECT id, address FROM mining_addresses"
                ).fetchall()
            }
        items = []
        for address, item in found.items():
            item = dict(item)
            item["amount"] = _money_float(amount_dec.get(address, Decimal("0")))
            item["is_wallet_owned"] = True
            item["imported"] = address in imported
            item["address_id"] = imported.get(address)
            item["short"] = _short(address)
            items.append(item)
        items.sort(
            key=lambda item: (
                0 if not item["imported"] else 1,
                -(int(item.get("last_time") or 0)),
                int(item.get("confirmations") or 0),
            )
        )
        return {
            "total_discovered": len(items),
            "returned": min(limit, len(items)),
            "items": items[:limit],
            "note": "Discovery is read-only. It never calls getnewaddress and never imports automatically.",
        }

    def list_addresses(
        self, search: str = "", include_archived: bool = False
    ) -> list[dict[str, Any]]:
        search = _safe_label(search, "", 120)
        active = self._state("active_address")
        with self._lock, self._db() as conn:
            where = []
            params: list[Any] = []
            if not include_archived:
                where.append("a.is_archived = 0")
            if search:
                where.append("(a.address LIKE ? ESCAPE '\\' OR a.label LIKE ? ESCAPE '\\')")
                params.extend([_like(search), _like(search)])
            clause = ("WHERE " + " AND ".join(where)) if where else ""
            rows = conn.execute(
                f"""
                SELECT a.*,
                    (SELECT COUNT(*) FROM mining_profiles p WHERE p.address_id = a.id) AS profile_count,
                    (SELECT p.id FROM mining_profiles p WHERE p.address_id = a.id
                        ORDER BY p.is_selected DESC, p.is_default DESC, p.id ASC LIMIT 1) AS primary_profile_id,
                    (SELECT p.name FROM mining_profiles p WHERE p.address_id = a.id
                        ORDER BY p.is_selected DESC, p.is_default DESC, p.id ASC LIMIT 1) AS primary_profile_name,
                    (SELECT COUNT(*) FROM payout_history ph WHERE ph.address_id = a.id) AS payout_count,
                    (SELECT MAX(ph.block_height) FROM payout_history ph
                        WHERE ph.address_id = a.id) AS last_block,
                    (SELECT MAX(ph.block_time) FROM payout_history ph
                        WHERE ph.address_id = a.id) AS last_block_time
                FROM mining_addresses a
                {clause}
                ORDER BY a.is_archived ASC, a.created_at DESC, a.id DESC
                """,
                params,
            ).fetchall()
            # Exact Decimal reward sums per address (no SQL float SUM).
            reward_sums: dict[Any, dict[str, Decimal]] = {}
            address_ids = [row["id"] for row in rows]
            if address_ids:
                placeholders = ",".join("?" for _ in address_ids)
                for aid, status, amount in conn.execute(
                    "SELECT address_id, status, amount FROM payout_history "
                    f"WHERE address_id IN ({placeholders})",
                    address_ids,
                ).fetchall():
                    bucket = reward_sums.setdefault(aid, _status_sums([]))
                    dec = _money_decimal(amount)
                    bucket["total"] += dec
                    if status == "confirmed":
                        bucket["confirmed"] += dec
                    elif status == "pending":
                        bucket["pending"] += dec
                    elif status == "orphan":
                        bucket["orphaned"] += dec
        index_enabled = bool(self.capabilities().get("address_index"))
        result = []
        for row in rows:
            item = dict(row)
            item["is_active"] = bool(active) and item["address"] == active
            item["source"] = self._address_source(item, index_enabled)
            sums = reward_sums.get(item["id"])
            item["rewards_total"] = _money_float(sums["total"]) if sums else 0.0
            item["rewards_confirmed"] = _money_float(sums["confirmed"]) if sums else 0.0
            item["rewards_pending"] = _money_float(sums["pending"]) if sums else 0.0
            item["last_reward_at"] = _iso_from_epoch(item.get("last_block_time"))
            result.append(item)
        return result

    def _address_source(self, item: dict[str, Any], index_enabled: bool) -> str:
        if index_enabled:
            return "wallet history + address index"
        if item.get("is_wallet_owned"):
            return "wallet history (recent transactions)"
        return "unavailable (address index disabled)"

    def get_address(self, address_id: int) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            row = self._address_row_locked(conn, address_id)
            if row is None:
                raise ManagementError("Address not found", 404)
            item = dict(row)
            profiles = [
                dict(profile)
                for profile in conn.execute(
                    "SELECT * FROM mining_profiles WHERE address_id = ? ORDER BY is_selected DESC, "
                    "is_default DESC, id ASC",
                    (int(address_id),),
                ).fetchall()
            ]
            payout_rows = conn.execute(
                "SELECT status, amount, block_height, block_time "
                "FROM payout_history WHERE address_id = ?",
                (int(address_id),),
            ).fetchall()
            _sums = _status_sums((r[0], r[1]) for r in payout_rows)
            totals = {
                "payout_count": len(payout_rows),
                "total": _sums["total"],
                "confirmed": _sums["confirmed"],
                "pending": _sums["pending"],
                "orphaned": _sums["orphaned"],
                "last_block": max(
                    (r[2] for r in payout_rows if r[2] is not None), default=None
                ),
                "last_block_time": max(
                    (r[3] for r in payout_rows if r[3] is not None), default=None
                ),
            }
            recent = [
                self._payout_item(dict(reward))
                for reward in conn.execute(
                    "SELECT * FROM payout_history WHERE address_id = ? "
                    "ORDER BY COALESCE(block_time, 0) DESC, id DESC LIMIT 10",
                    (int(address_id),),
                ).fetchall()
            ]
            sessions = [
                self._session_item(dict(session))
                for session in conn.execute(
                    "SELECT * FROM mining_sessions WHERE address_id = ? ORDER BY id DESC LIMIT 10",
                    (int(address_id),),
                ).fetchall()
            ]
            stats = [
                dict(point)
                for point in conn.execute(
                    "SELECT * FROM mining_statistics WHERE address_id = ? ORDER BY id DESC LIMIT 200",
                    (int(address_id),),
                ).fetchall()
            ]
            stats.reverse()
        caps = self.capabilities()
        active_address = self._state("active_address")
        mining = self._call("getmininginfo") or {}
        active = bool(active_address) and active_address == item["address"]
        item.update(
            {
                "profiles": profiles,
                "rewards": {
                    "count": int(totals.get("payout_count") or 0),
                    "total": _money_float(totals.get("total") or 0),
                    "confirmed": _money_float(totals.get("confirmed") or 0),
                    "pending": _money_float(totals.get("pending") or 0),
                    "orphaned": _money_float(totals.get("orphaned") or 0),
                    "last_block": totals.get("last_block"),
                    "last_reward_at": _iso_from_epoch(totals.get("last_block_time")),
                },
                "recent_payouts": recent,
                "recent_sessions": sessions,
                "statistics": stats,
                "is_active": active,
                "active_now": bool(mining.get("mining")) and active,
                "active_hashrate": (
                    float(mining.get("hashespersec") or 0) if active and mining.get("mining") else None
                ),
                "active_threads": (
                    int(mining.get("threads") or 0) if active and mining.get("mining") else None
                ),
                "global_blocks_found": (
                    int(mining.get("blocksfound") or 0) if mining.get("mining") else None
                ),
                "observed_reward_count": int(totals.get("payout_count") or 0),
                "source": self._address_source(item, bool(caps.get("address_index"))),
                "capabilities": caps,
                "limitations": self.limitations(),
            }
        )
        if caps.get("address_index"):
            balance = self._call("getaddressbalance", [item["address"]])
            if isinstance(balance, dict):
                item["index_balance"] = balance
            utxos = self._call("getaddressutxos", [item["address"], 200, 0])
            if isinstance(utxos, list):
                item["index_coinbase_utxos"] = [
                    {
                        "txid": utxo.get("txid"),
                        "vout": utxo.get("vout"),
                        "amount": utxo.get("amount"),
                        "height": utxo.get("height"),
                        "confirmations": utxo.get("confirmations"),
                        "coinbase": bool(utxo.get("coinbase")),
                    }
                    for utxo in utxos
                    if utxo.get("coinbase")
                ]
        return item

    def rename_address(self, address_id: int, label: str) -> dict[str, Any]:
        label = _safe_label(label)
        if not label:
            raise ManagementError("Enter a name for this address")
        with self._lock, self._db() as conn:
            row = self._address_row_locked(conn, address_id)
            if row is None:
                raise ManagementError("Address not found", 404)
            conn.execute(
                "UPDATE mining_addresses SET label = ?, updated_at = ? WHERE id = ?",
                (label, utc_now(), int(address_id)),
            )
            self._write_event_locked(
                conn,
                "address_renamed",
                f"Renamed address profile to {label}.",
                "info",
                address_id=int(address_id),
                metadata={"label": label},
            )
            conn.commit()
        return self.get_address(address_id)

    def archive_address(self, address_id: int, archived: bool = True) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            row = self._address_row_locked(conn, address_id)
            if row is None:
                raise ManagementError("Address not found", 404)
            conn.execute(
                "UPDATE mining_addresses SET is_archived = ?, updated_at = ? WHERE id = ?",
                (1 if archived else 0, utc_now(), int(address_id)),
            )
            if archived:
                conn.execute(
                    "UPDATE mining_profiles SET is_selected = 0 WHERE address_id = ?",
                    (int(address_id),),
                )
                if self._pref_locked(conn, "selected_profile_id", "") in {
                    str(p["id"]) for p in conn.execute(
                        "SELECT id FROM mining_profiles WHERE address_id = ?", (int(address_id),)
                    ).fetchall()
                }:
                    self._set_pref_locked(conn, "selected_profile_id", "")
            conn.commit()
            self._write_event_locked(
                conn,
                "address_restored" if not archived else "address_archived",
                f"{'Restored' if not archived else 'Archived'} address {row['label']}.",
                "info",
                address_id=int(address_id),
            )
            conn.commit()
            active = self._state_value_locked(conn, "active_address")
            warning = (
                "This address is still the active mining payout address until you switch it."
                if archived and active == row["address"]
                else ""
            )
        result = self.get_address(address_id)
        result["warning"] = warning
        return result

    # ------------------------------------------------------------------ profiles

    def list_profiles(self) -> list[dict[str, Any]]:
        active = self._state("active_address")
        with self._lock, self._db() as conn:
            rows = conn.execute(
                """
                SELECT p.*, a.address, a.label AS address_label, a.is_archived,
                    a.is_wallet_owned,
                    (SELECT COUNT(*) FROM mining_sessions s WHERE s.profile_id = p.id) AS session_count
                FROM mining_profiles p
                JOIN mining_addresses a ON a.id = p.address_id
                ORDER BY p.is_selected DESC, p.is_default DESC, p.id ASC
                """
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["is_active_payout"] = bool(active) and item["address"] == active
            result.append(item)
        return result

    def _profile_or_error(self, conn: sqlite3.Connection, profile_id: int) -> sqlite3.Row:
        row = conn.execute(
            "SELECT p.*, a.address, a.label AS address_label, a.is_archived, a.is_wallet_owned "
            "FROM mining_profiles p JOIN mining_addresses a ON a.id = p.address_id "
            "WHERE p.id = ?",
            (int(profile_id),),
        ).fetchone()
        if row is None:
            raise ManagementError("Mining profile not found", 404)
        return row

    def create_profile(
        self,
        address_id: int,
        name: str,
        threads: int | None = None,
        is_default: bool = False,
        select: bool = False,
    ) -> dict[str, Any]:
        label = _safe_label(name)
        if not label:
            raise ManagementError("Enter a name for the mining profile")
        threads_value = _int(threads, "threads", 1, 1024, 1)
        with self._lock, self._db() as conn:
            address = self._address_row_locked(conn, address_id)
            if address is None:
                raise ManagementError("Address not found", 404)
            if conn.execute(
                "SELECT 1 FROM mining_profiles WHERE name = ? COLLATE NOCASE", (label,)
            ).fetchone():
                raise ManagementError("A mining profile with that name already exists")
            first = not conn.execute(
                "SELECT 1 FROM mining_profiles WHERE address_id = ? LIMIT 1", (int(address_id),)
            ).fetchone()
            has_selected = conn.execute(
                "SELECT 1 FROM mining_profiles WHERE is_selected = 1 LIMIT 1"
            ).fetchone()
            cursor = conn.execute(
                "INSERT INTO mining_profiles(address_id, name, threads, is_default, is_selected, "
                "notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, '', ?, ?)",
                (
                    int(address_id),
                    label,
                    threads_value,
                    1 if (is_default or first) else 0,
                    1 if (select or not has_selected) else 0,
                    utc_now(),
                    utc_now(),
                ),
            )
            profile_id = int(cursor.lastrowid)
            if select or not has_selected:
                conn.execute("UPDATE mining_profiles SET is_selected = 0 WHERE id != ?", (profile_id,))
                self._set_pref_locked(conn, "selected_profile_id", str(profile_id))
            conn.commit()
            self._write_event_locked(
                conn,
                "profile_created",
                f"Created mining profile {label}.",
                "info",
                address_id=int(address_id),
                metadata={"profile_id": profile_id},
            )
            conn.commit()
        return self.get_profile(profile_id)

    def get_profile(self, profile_id: int) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            row = self._profile_or_error(conn, profile_id)
            return dict(row)

    def update_profile(
        self,
        profile_id: int,
        name: str | None = None,
        threads: int | None = None,
        is_default: bool | None = None,
        select: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            row = self._profile_or_error(conn, profile_id)
            new_name = _safe_label(name, str(row["name"])) if name is not None else str(row["name"])
            if not new_name:
                raise ManagementError("Profile name cannot be empty")
            new_threads = _int(
                threads, "threads", 1, 1024, int(row["threads"])
            ) if threads is not None else int(row["threads"])
            try:
                conn.execute(
                    "UPDATE mining_profiles SET name = ?, threads = ?, updated_at = ? WHERE id = ?",
                    (new_name, new_threads, utc_now(), int(profile_id)),
                )
            except sqlite3.IntegrityError:
                raise ManagementError("A mining profile with that name already exists")
            if is_default:
                conn.execute(
                    "UPDATE mining_profiles SET is_default = 0 WHERE address_id = ?",
                    (int(row["address_id"]),),
                )
                conn.execute(
                    "UPDATE mining_profiles SET is_default = 1 WHERE id = ?", (int(profile_id),)
                )
            if select:
                conn.execute("UPDATE mining_profiles SET is_selected = 0")
                conn.execute(
                    "UPDATE mining_profiles SET is_selected = 1 WHERE id = ?", (int(profile_id),)
                )
                self._set_pref_locked(conn, "selected_profile_id", str(profile_id))
            conn.commit()
            self._write_event_locked(
                conn,
                "profile_updated",
                f"Updated mining profile {new_name}.",
                "info",
                address_id=int(row["address_id"]),
                metadata={"profile_id": int(profile_id), "threads": new_threads},
            )
            conn.commit()
            return dict(self._profile_or_error(conn, profile_id))

    def select_profile(self, profile_id: int) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            row = self._profile_or_error(conn, profile_id)
            if row["is_archived"]:
                raise ManagementError("Restore this address before selecting its profile")
            conn.execute("UPDATE mining_profiles SET is_selected = 0")
            conn.execute(
                "UPDATE mining_profiles SET is_selected = 1 WHERE id = ?", (int(profile_id),)
            )
            self._set_pref_locked(conn, "selected_profile_id", str(profile_id))
            conn.commit()
            self._write_event_locked(
                conn,
                "profile_selected",
                f"Selected mining profile {row['name']} for the next mining action.",
                "info",
                address_id=int(row["address_id"]),
                metadata={"profile_id": int(profile_id), "address": row["address"]},
            )
            conn.commit()
            return dict(self._profile_or_error(conn, profile_id))

    def delete_profile(self, profile_id: int) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            row = self._profile_or_error(conn, profile_id)
            running = conn.execute(
                "SELECT 1 FROM mining_sessions WHERE profile_id = ? AND status = 'running' LIMIT 1",
                (int(profile_id),),
            ).fetchone()
            if running:
                raise ManagementError("Stop mining for this profile before deleting it", 409)
            conn.execute("DELETE FROM mining_profiles WHERE id = ?", (int(profile_id),))
            if str(profile_id) == self._pref_locked(conn, "selected_profile_id", ""):
                self._set_pref_locked(conn, "selected_profile_id", "")
            conn.commit()
            self._write_event_locked(
                conn,
                "profile_deleted",
                f"Deleted mining profile {row['name']} (the address and its history were kept).",
                "warning",
                address_id=int(row["address_id"]),
                metadata={"profile_id": int(profile_id), "address": row["address"]},
            )
            conn.commit()
        return {"deleted": int(profile_id), "address_id": int(row["address_id"])}

    # ------------------------------------------------------------------ sessions / events

    def list_sessions(
        self,
        address_id: int | None = None,
        status: str = "",
        limit: int = 50,
        offset: int = 0,
        max_limit: int = MAX_PAGE,
    ) -> dict[str, Any]:
        limit = _int(limit, "limit", 1, max_limit, 50)
        offset = _int(offset, "offset", 0, 1000000, 0)
        where: list[str] = []
        params: list[Any] = []
        if address_id is not None:
            where.append("s.address_id = ?")
            params.append(int(address_id))
        if status in {"running", "stopped", "switched", "error"}:
            where.append("s.status = ?")
            params.append(status)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self._lock, self._db() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM mining_sessions s {clause}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT s.*, a.label AS address_label, p.name AS profile_name,
                    CASE WHEN s.ended_at IS NULL THEN NULL ELSE
                        CAST(strftime('%s', s.ended_at) AS INTEGER) - CAST(strftime('%s', s.started_at) AS INTEGER)
                    END AS duration_seconds
                FROM mining_sessions s
                LEFT JOIN mining_addresses a ON a.id = s.address_id
                LEFT JOIN mining_profiles p ON p.id = s.profile_id
                {clause}
                ORDER BY s.id DESC LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()
        return {"total": int(total), "limit": limit, "offset": offset,
                "items": [self._session_item(dict(r)) for r in rows]}

    def list_events(
        self,
        severity: str = "",
        kind: str = "",
        search: str = "",
        acknowledged: bool | None = None,
        limit: int = 50,
        offset: int = 0,
        max_limit: int = MAX_PAGE,
    ) -> dict[str, Any]:
        limit = _int(limit, "limit", 1, max_limit, 50)
        offset = _int(offset, "offset", 0, 1000000, 0)
        where: list[str] = []
        params: list[Any] = []
        if severity in {"info", "success", "warning", "error"}:
            where.append("e.severity = ?")
            params.append(severity)
        if kind:
            where.append("e.type = ?")
            params.append(_safe_label(kind, "", 80))
        if search:
            where.append("e.message LIKE ? ESCAPE '\\'")
            params.append(_like(_safe_label(search, "", 120)))
        if acknowledged is not None:
            where.append("e.acknowledged = ?")
            params.append(1 if acknowledged else 0)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self._lock, self._db() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM mining_events e {clause}", params).fetchone()[0]
            unread = conn.execute(
                "SELECT COUNT(*) FROM mining_events WHERE acknowledged = 0"
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT e.*, a.label AS address_label, a.address AS address_text
                FROM mining_events e
                LEFT JOIN mining_addresses a ON a.id = e.address_id
                {clause}
                ORDER BY e.id DESC LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                try:
                    item["metadata"] = json.loads(item.get("metadata_json") or "{}")
                except json.JSONDecodeError:
                    item["metadata"] = {}
                items.append(item)
        return {
            "total": int(total),
            "unread": int(unread),
            "limit": limit,
            "offset": offset,
            "items": items,
        }

    def acknowledge_events(self, event_ids: list[int] | None = None, all_events: bool = False) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            if all_events:
                cursor = conn.execute("UPDATE mining_events SET acknowledged = 1 WHERE acknowledged = 0")
            elif event_ids:
                placeholders = ",".join("?" for _ in event_ids)
                cursor = conn.execute(
                    f"UPDATE mining_events SET acknowledged = 1 WHERE id IN ({placeholders})",
                    [int(value) for value in event_ids[:500]],
                )
            else:
                raise ManagementError("Choose events to acknowledge")
            conn.commit()
            unread = conn.execute(
                "SELECT COUNT(*) FROM mining_events WHERE acknowledged = 0"
            ).fetchone()[0]
        return {"updated": int(cursor.rowcount), "unread": int(unread)}

    # ------------------------------------------------------------------ payouts / statistics / reports

    @staticmethod
    def _canonicalize_session_rewards(conn: sqlite3.Connection) -> None:
        """Rewrite migrated session rewards in canonical plain-decimal TEXT.

        Migration 4's CAST leaves REAL artifacts such as '1.0e-08' or
        '150.0'; normalize every row through _money_text so stored values
        match what writers produce today.  Idempotent: canonical values
        rewrite to themselves, so a retry after a crash between the
        rebuild commit and the version row is safe.
        """
        for session_id, value in conn.execute(
            "SELECT id, rewards_observed FROM mining_sessions"
        ).fetchall():
            conn.execute(
                "UPDATE mining_sessions SET rewards_observed = ? WHERE id = ?",
                (_money_text(value), session_id),
            )

    @staticmethod
    def _session_item(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        if "rewards_observed" in item:
            # Stored as exact TEXT (migration 4); API keeps the
            # historical float shape at the boundary.
            item["rewards_observed"] = _money_float(item["rewards_observed"])
        return item

    def _payout_item(self, row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["amount"] = str(item.get("amount") or "0")
        item["date"] = _date_from_row(item)
        if item.get("block_time") is not None:
            item["date_epoch"] = int(item["block_time"])
        return item

    def _payout_where(
        self,
        address_id: int | None = None,
        search: str = "",
        status: str = "",
        date_from: str = "",
        date_to: str = "",
        category: str = "",
    ) -> tuple[str, list[Any]]:
        where: list[str] = []
        params: list[Any] = []
        if address_id is not None:
            where.append("ph.address_id = ?")
            params.append(int(address_id))
        if search:
            term = _safe_label(search, "", 160)
            where.append("(ph.txid LIKE ? ESCAPE '\\' OR ph.address LIKE ? ESCAPE '\\' "
                         "OR COALESCE(a.label, '') LIKE ? ESCAPE '\\')")
            params.extend([_like(term), _like(term), _like(term)])
        if status in {"pending", "confirmed", "orphan"}:
            where.append("ph.status = ?")
            params.append(status)
        if category in {"generate", "immature", "orphan", "receive"}:
            where.append("COALESCE(r.category, '') = ?")
            params.append(category)
        if date_from:
            if not DATE_RE.match(date_from):
                raise ManagementError("date_from must be YYYY-MM-DD")
            where.append(
                "date(CASE WHEN ph.block_time IS NOT NULL THEN datetime(ph.block_time, 'unixepoch') "
                "ELSE ph.recorded_at END) >= ?"
            )
            params.append(date_from)
        if date_to:
            if not DATE_RE.match(date_to):
                raise ManagementError("date_to must be YYYY-MM-DD")
            where.append(
                "date(CASE WHEN ph.block_time IS NOT NULL THEN datetime(ph.block_time, 'unixepoch') "
                "ELSE ph.recorded_at END) <= ?"
            )
            params.append(date_to)
        return (("WHERE " + " AND ".join(where)) if where else "", params)

    def _query_payouts(
        self,
        address_id: int | None = None,
        search: str = "",
        status: str = "",
        date_from: str = "",
        date_to: str = "",
        category: str = "",
        limit: int = 50,
        offset: int = 0,
        sort: str = "time_desc",
        max_limit: int = MAX_PAGE,
    ) -> dict[str, Any]:
        limit = _int(limit, "limit", 1, max_limit, min(50, max_limit))
        offset = _int(offset, "offset", 0, 1000000, 0)
        clause, params = self._payout_where(
            address_id, search, status, date_from, date_to, category
        )
        # Amount sorts are applied in Python over Decimal(amount): SQL
        # ordering by CAST(amount AS REAL) is float ordering.
        amount_sort = sort in ("amount_desc", "amount_asc")
        order = {
            "time_desc": "COALESCE(ph.block_time, 0) DESC, ph.id DESC",
            "time_asc": "COALESCE(ph.block_time, 0) ASC, ph.id ASC",
            "amount_desc": "ph.id DESC",
            "amount_asc": "ph.id ASC",
            "height_desc": "COALESCE(ph.block_height, -1) DESC, ph.id DESC",
        }.get(sort, "COALESCE(ph.block_time, 0) DESC, ph.id DESC")
        with self._lock, self._db() as conn:
            totals_rows = conn.execute(
                f"""
                SELECT ph.status, ph.amount, ph.block_height
                FROM payout_history ph
                LEFT JOIN mining_addresses a ON a.id = ph.address_id
                LEFT JOIN mining_rewards r ON r.txid = ph.txid
                {clause}
                """,
                params,
            ).fetchall()
            _sums = _status_sums((r[0], r[1]) for r in totals_rows)
            totals = {
                "count": len(totals_rows),
                "total": _sums["total"],
                "confirmed": _sums["confirmed"],
                "pending": _sums["pending"],
                "orphaned": _sums["orphaned"],
                "last_block": max(
                    (r[2] for r in totals_rows if r[2] is not None), default=None
                ),
            }
            if amount_sort:
                all_rows = conn.execute(
                    f"""
                    SELECT ph.*, COALESCE(a.label, '') AS address_label, a.address AS managed_address,
                        COALESCE(r.category, '') AS category, r.session_id AS session_id
                    FROM payout_history ph
                    LEFT JOIN mining_addresses a ON a.id = ph.address_id
                    LEFT JOIN mining_rewards r ON r.txid = ph.txid
                    {clause}
                    """,
                    params,
                ).fetchall()
                all_rows.sort(
                    key=lambda row: (_money_decimal(row["amount"]), row["id"]),
                    reverse=(sort == "amount_desc"),
                )
                rows = all_rows[offset: offset + limit]
            else:
                rows = conn.execute(
                    f"""
                    SELECT ph.*, COALESCE(a.label, '') AS address_label, a.address AS managed_address,
                        COALESCE(r.category, '') AS category, r.session_id AS session_id
                    FROM payout_history ph
                    LEFT JOIN mining_addresses a ON a.id = ph.address_id
                    LEFT JOIN mining_rewards r ON r.txid = ph.txid
                    {clause}
                    ORDER BY {order} LIMIT ? OFFSET ?
                    """,
                    params + [limit, offset],
                ).fetchall()
        items = [self._payout_item(dict(row)) for row in rows]
        return {
            "total": int(totals.get("count") or 0),
            "totals": {
                "total": _money_float(totals.get("total") or 0),
                "confirmed": _money_float(totals.get("confirmed") or 0),
                "pending": _money_float(totals.get("pending") or 0),
                "orphaned": _money_float(totals.get("orphaned") or 0),
                "last_block": totals.get("last_block"),
            },
            "limit": limit,
            "offset": offset,
            "sort": sort,
            "items": items,
        }

    def query_payouts(self, **kwargs: Any) -> dict[str, Any]:
        return self._query_payouts(**kwargs)

    def get_statistics(self, hours: int = 24, address_id: int | None = None) -> dict[str, Any]:
        hours = _int(hours, "hours", 1, 720, 24)
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        cutoff_iso = cutoff.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with self._lock, self._db() as conn:
            params: list[Any] = [cutoff_iso]
            clause = "recorded_at >= ?"
            if address_id is not None:
                clause += " AND address_id = ?"
                params.append(int(address_id))
            rows = conn.execute(
                f"SELECT * FROM mining_statistics WHERE {clause} ORDER BY id ASC",
                params,
            ).fetchall()
            reward_clause = (
                "date(CASE WHEN block_time IS NOT NULL THEN datetime(block_time, 'unixepoch') "
                "ELSE recorded_at END) >= ?"
            )
            reward_params: list[Any] = [cutoff.date().isoformat()]
            if address_id is not None:
                reward_clause += " AND address_id = ?"
                reward_params.append(int(address_id))
            bucket_rows = conn.execute(
                f"""
                SELECT date(CASE WHEN block_time IS NOT NULL THEN datetime(block_time, 'unixepoch')
                    ELSE recorded_at END) AS day, status, amount
                FROM payout_history WHERE {reward_clause}
                ORDER BY day ASC
                """,
                reward_params,
            ).fetchall()
            buckets = []
            _bucket_by_day: dict[Any, dict[str, Any]] = {}
            for _day, _status, _amount in bucket_rows:
                _bucket = _bucket_by_day.get(_day)
                if _bucket is None:
                    _bucket = {"day": _day, "count": 0, "amount": Decimal("0"),
                               "confirmed": Decimal("0")}
                    _bucket_by_day[_day] = _bucket
                    buckets.append(_bucket)
                _bucket["count"] += 1
                _dec = _money_decimal(_amount)
                _bucket["amount"] += _dec
                if _status == "confirmed":
                    _bucket["confirmed"] += _dec
        points = [dict(row) for row in rows]
        if len(points) > 300:
            step = max(1, len(points) // 300)
            points = points[::step]
            if points and rows and points[-1]["id"] != rows[-1]["id"]:
                points.append(dict(rows[-1]))
        return {
            "hours": hours,
            "address_id": address_id,
            "points": points,
            "reward_buckets": [
                {
                    "day": str(row["day"]),
                    "count": int(row["count"]),
                    "amount": _money_float(row["amount"]),
                    "confirmed": _money_float(row["confirmed"]),
                }
                for row in buckets
            ],
        }

    def report(
        self,
        date_from: str = "",
        date_to: str = "",
        address_id: int | None = None,
    ) -> dict[str, Any]:
        if not date_from:
            date_from = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
        if not date_to:
            date_to = datetime.now(timezone.utc).date().isoformat()
        clause, params = self._payout_where(
            address_id=address_id, date_from=date_from, date_to=date_to
        )
        with self._lock, self._db() as conn:
            grouped_rows = conn.execute(
                f"""
                SELECT COALESCE(a.label, ph.address) AS label, ph.address, ph.address_id,
                    ph.status, ph.amount, ph.block_height
                FROM payout_history ph
                LEFT JOIN mining_addresses a ON a.id = ph.address_id
                {clause}
                """,
                params,
            ).fetchall()
            daily_clause = (
                "date(CASE WHEN block_time IS NOT NULL THEN datetime(block_time, 'unixepoch') "
                "ELSE recorded_at END) BETWEEN ? AND ?"
            )
            daily_params: list[Any] = [date_from, date_to]
            if address_id is not None:
                daily_clause += " AND address_id = ?"
                daily_params.append(int(address_id))
            daily_rows = conn.execute(
                f"""
                SELECT date(CASE WHEN block_time IS NOT NULL THEN datetime(block_time, 'unixepoch')
                    ELSE recorded_at END) AS day, status, amount
                FROM payout_history WHERE {daily_clause}
                ORDER BY day ASC
                """,
                daily_params,
            ).fetchall()
        # Group by (address, address_id) in Python with Decimal sums;
        # ordering by total desc then label asc is applied exactly.
        grouped: dict[tuple[Any, Any], dict[str, Any]] = {}
        ordered_groups: list[dict[str, Any]] = []
        for label, address, addr_id, status, amount, block_height in grouped_rows:
            key = (address, addr_id)
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "label": label, "address": address, "address_id": addr_id,
                    "count": 0, "total": Decimal("0"), "confirmed": Decimal("0"),
                    "pending": Decimal("0"), "orphaned": Decimal("0"),
                    "last_block": None,
                }
                grouped[key] = entry
                ordered_groups.append(entry)
            entry["count"] += 1
            dec = _money_decimal(amount)
            entry["total"] += dec
            if status == "confirmed":
                entry["confirmed"] += dec
            elif status == "pending":
                entry["pending"] += dec
            elif status == "orphan":
                entry["orphaned"] += dec
            if block_height is not None:
                entry["last_block"] = max(
                    entry["last_block"] or block_height, block_height)
        ordered_groups.sort(key=lambda e: (-e["total"], str(e["label"])))
        items = []
        for entry in ordered_groups:
            item = dict(entry)
            for key in ("total", "confirmed", "pending", "orphaned"):
                item[key] = _money_float(entry[key])
            items.append(item)
        totals = {
            key: _money_float(sum((e[key] for e in ordered_groups), Decimal("0")))
            for key in ("total", "confirmed", "pending", "orphaned")
        }
        totals["count"] = sum(int(item.get("count") or 0) for item in items)
        daily = []
        _daily_by_day: dict[Any, dict[str, Any]] = {}
        for _day, _status, _amount in daily_rows:
            _bucket = _daily_by_day.get(_day)
            if _bucket is None:
                _bucket = {"day": _day, "count": 0, "amount": Decimal("0"),
                           "confirmed": Decimal("0")}
                _daily_by_day[_day] = _bucket
                daily.append(_bucket)
            _bucket["count"] += 1
            _dec = _money_decimal(_amount)
            _bucket["amount"] += _dec
            if _status == "confirmed":
                _bucket["confirmed"] += _dec
        return {
            "date_from": date_from,
            "date_to": date_to,
            "address_id": address_id,
            "totals": totals,
            "rows": items,
            "daily": [
                {
                    "day": str(row["day"]),
                    "count": int(row["count"]),
                    "amount": _money_float(row["amount"]),
                    "confirmed": _money_float(row["confirmed"]),
                }
                for row in daily
            ],
        }

    def export_csv(self, kind: str, **params: Any) -> tuple[str, str]:
        """Return (filename, csv_text). Only public/audit data is exported."""
        kind = str(kind or "").lower()
        if kind == "addresses":
            rows = self.list_addresses(
                search=str(params.get("search") or ""),
                include_archived=_bool(params.get("include_archived")),
            )
            fields = [
                ("address_id", "id"),
                ("label", "label"),
                ("address", "address"),
                ("wallet_owned", "is_wallet_owned"),
                ("watch_only", "is_watch_only"),
                ("archived", "is_archived"),
                ("profiles", "profile_count"),
                ("payout_count", "payout_count"),
                ("rewards_total", "rewards_total"),
                ("rewards_confirmed", "rewards_confirmed"),
                ("rewards_pending", "rewards_pending"),
                ("last_block", "last_block"),
                ("last_reward_at", "last_reward_at"),
                ("created_at", "created_at"),
            ]
        elif kind == "profiles":
            rows = self.list_profiles()
            fields = [
                ("profile_id", "id"),
                ("name", "name"),
                ("address", "address"),
                ("address_label", "address_label"),
                ("threads", "threads"),
                ("selected", "is_selected"),
                ("default", "is_default"),
                ("sessions", "session_count"),
                ("created_at", "created_at"),
            ]
        elif kind == "sessions":
            data = self.list_sessions(
                address_id=int(params["address_id"]) if params.get("address_id") else None,
                status=str(params.get("status") or ""),
                limit=100000,
                offset=0,
                max_limit=100000,
            )
            rows = data["items"]
            fields = [
                ("session_id", "id"),
                ("address", "address"),
                ("address_label", "address_label"),
                ("profile", "profile_name"),
                ("status", "status"),
                ("threads", "threads"),
                ("started_at", "started_at"),
                ("ended_at", "ended_at"),
                ("duration_seconds", "duration_seconds"),
                ("start_height", "start_height"),
                ("end_height", "end_height"),
                ("blocks_found", "blocks_found"),
                ("rewards_observed", "rewards_observed"),
                ("stop_reason", "stop_reason"),
            ]
        elif kind in {"payouts", "rewards"}:
            data = self._query_payouts(
                address_id=int(params["address_id"]) if params.get("address_id") else None,
                search=str(params.get("search") or ""),
                status=str(params.get("status") or ""),
                date_from=str(params.get("date_from") or ""),
                date_to=str(params.get("date_to") or ""),
                category=str(params.get("category") or ""),
                limit=100000,
                offset=0,
                sort=str(params.get("sort") or "time_desc"),
                max_limit=100000,
            )
            rows = data["items"]
            fields = [
                ("txid", "txid"),
                ("address", "address"),
                ("address_label", "address_label"),
                ("block_height", "block_height"),
                ("confirmations", "confirmations"),
                ("date", "date"),
                ("amount", "amount"),
                ("status", "status"),
                ("category", "category"),
                ("recorded_at", "recorded_at"),
            ]
        elif kind == "events":
            data = self.list_events(
                severity=str(params.get("severity") or ""),
                kind=str(params.get("type") or ""),
                search=str(params.get("search") or ""),
                limit=100000,
                offset=0,
                max_limit=100000,
            )
            rows = data["items"]
            fields = [
                ("event_id", "id"),
                ("created_at", "created_at"),
                ("severity", "severity"),
                ("type", "type"),
                ("message", "message"),
                ("address", "address_text"),
                ("address_label", "address_label"),
                ("acknowledged", "acknowledged"),
            ]
        elif kind == "statistics":
            data = self.get_statistics(
                hours=int(params.get("hours") or 24),
                address_id=int(params["address_id"]) if params.get("address_id") else None,
            )
            rows = data["points"]
            fields = [
                ("recorded_at", "recorded_at"),
                ("address", "address"),
                ("height", "height"),
                ("difficulty", "difficulty"),
                ("hashrate", "hashrate"),
                ("threads", "threads"),
                ("mining", "mining"),
                ("blocks_found_global", "blocks_found_global"),
                ("mempool_size", "mempool_size"),
                ("network_hashrate", "network_hashrate"),
                ("peers", "peers"),
                ("address_balance", "address_balance"),
                ("index_enabled", "index_enabled"),
            ]
        else:
            raise ManagementError("Unknown CSV export type")
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow([title for title, _key in fields])
        for row in rows:
            writer.writerow([row.get(key, "") for _title, key in fields])
        return (f"bound-mining-{kind}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.csv", output.getvalue())

    # ------------------------------------------------------------------ sync internals

    def _address_id_locked(self, conn: sqlite3.Connection, address: str) -> int | None:
        row = self._address_by_text_locked(conn, address)
        return int(row["id"]) if row else None

    def _session_for_reward_locked(
        self, conn: sqlite3.Connection, address: str, block_height: int | None
    ) -> int | None:
        row = conn.execute(
            "SELECT id, start_height FROM mining_sessions WHERE address = ? AND status = 'running' "
            "ORDER BY id DESC LIMIT 1",
            (address,),
        ).fetchone()
        if row is None:
            return None
        if block_height is not None and row["start_height"] is not None:
            if int(block_height) < int(row["start_height"]):
                return None
        return int(row["id"])

    def _ingest_payouts_locked(
        self, conn: sqlite3.Connection, txs: list[dict[str, Any]]
    ) -> dict[str, Any]:
        now = utc_now()
        new_count = 0
        new_amount = Decimal("0")
        new_confirmed = 0
        confirmed_transitions = 0
        touched_addresses: set[str] = set()
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            category = str(tx.get("category") or "")
            if category not in {"generate", "immature", "orphan"}:
                continue
            amount = _money_decimal(tx.get("amount") or 0)
            if not amount.is_finite() or amount <= 0:
                continue
            txid = str(tx.get("txid") or "").strip()
            address = str(tx.get("address") or "").strip()
            if not txid or not address:
                continue
            try:
                confirmations = int(tx.get("confirmations") or 0)
            except (TypeError, ValueError):
                confirmations = 0
            status = (
                "confirmed"
                if category == "generate" and confirmations >= COINBASE_MATURITY
                else ("orphan" if category == "orphan" else "pending")
            )
            block_height = tx.get("blockheight")
            try:
                block_height = int(block_height) if block_height is not None else None
            except (TypeError, ValueError):
                block_height = None
            try:
                block_time = int(tx.get("time")) if tx.get("time") is not None else None
            except (TypeError, ValueError):
                block_time = None
            address_id = self._address_id_locked(conn, address)
            session_id = self._session_for_reward_locked(conn, address, block_height)
            amount_text = f"{amount:.8f}"
            old = conn.execute(
                "SELECT id, status, block_time, first_seen_at FROM mining_rewards WHERE txid = ?",
                (txid,),
            ).fetchone()
            if old is None:
                cursor = conn.execute(
                    "INSERT INTO mining_rewards(txid, address_id, address, session_id, block_height, "
                    "confirmations, amount, category, status, block_time, first_seen_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        txid,
                        address_id,
                        address,
                        session_id,
                        block_height,
                        confirmations,
                        amount_text,
                        category,
                        status,
                        block_time,
                        now,
                        now,
                    ),
                )
                reward_id = int(cursor.lastrowid)
                new_count += 1
                new_amount += amount
                if status == "confirmed":
                    new_confirmed += 1
            else:
                reward_id = int(old["id"])
                conn.execute(
                    "UPDATE mining_rewards SET address_id = COALESCE(?, address_id), session_id = COALESCE(?, session_id), "
                    "block_height = COALESCE(?, block_height), confirmations = ?, amount = ?, category = ?, "
                    "status = ?, block_time = COALESCE(?, block_time), updated_at = ? WHERE id = ?",
                    (
                        address_id,
                        session_id,
                        block_height,
                        confirmations,
                        amount_text,
                        category,
                        status,
                        block_time,
                        now,
                        reward_id,
                    ),
                )
            old_payout = conn.execute(
                "SELECT id, status, block_time FROM payout_history WHERE txid = ?", (txid,)
            ).fetchone()
            if old_payout is None:
                conn.execute(
                    "INSERT INTO payout_history(reward_id, address_id, address, txid, block_height, "
                    "confirmations, amount, status, block_time, recorded_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        reward_id,
                        address_id,
                        address,
                        txid,
                        block_height,
                        confirmations,
                        amount_text,
                        status,
                        block_time,
                        now,
                        now,
                    ),
                )
            else:
                if str(old_payout["status"]) != "confirmed" and status == "confirmed":
                    confirmed_transitions += 1
                conn.execute(
                    "UPDATE payout_history SET reward_id = ?, address_id = COALESCE(?, address_id), "
                    "block_height = COALESCE(?, block_height), confirmations = ?, amount = ?, status = ?, "
                    "block_time = COALESCE(?, block_time), updated_at = ? WHERE id = ?",
                    (
                        reward_id,
                        address_id,
                        block_height,
                        confirmations,
                        amount_text,
                        status,
                        block_time,
                        now,
                        int(old_payout["id"]),
                    ),
                )
            if address_id is not None:
                touched_addresses.add(str(address_id))
        if new_count:
            self._write_event_locked(
                conn,
                "rewards_observed",
                f"Observed {new_count} new mining reward{'s' if new_count != 1 else ''} "
                f"totalling {new_amount:.8f} BOUND.",
                "success",
                metadata={
                    "count": new_count,
                    "amount": _money_float(new_amount),
                    "newly_confirmed": new_confirmed,
                },
            )
        if confirmed_transitions:
            self._write_event_locked(
                conn,
                "rewards_confirmed",
                f"{confirmed_transitions} mining reward{'s' if confirmed_transitions != 1 else ''} became confirmed.",
                "success",
                metadata={"count": confirmed_transitions},
            )
        return {
            "new_count": new_count,
            "new_amount": _money_float(new_amount),
            "new_confirmed": new_confirmed,
            "confirmed_transitions": confirmed_transitions,
            "touched_addresses": sorted(touched_addresses),
        }

    def _ingest_utxos_locked(
        self, conn: sqlite3.Connection, utxos: list[dict[str, Any]], address: str = ""
    ) -> dict[str, Any]:
        """Ingest coinbase UTXOs (used by deep scan / address index).

        UTXOs do not carry a block time. Existing rows keep the date they already have;
        new old rows are shown with "date unavailable" rather than inventing one.
        """
        now = utc_now()
        address_ids: dict[str, int | None] = {}
        session_ids: dict[str, int | None] = {}
        known = {
            str(row[0])
            for row in conn.execute("SELECT txid FROM mining_rewards").fetchall()
        }
        new_count = 0
        new_amount = Decimal("0")
        new_confirmed = 0
        for utxo in utxos:
            if not isinstance(utxo, dict) or not utxo.get("coinbase"):
                continue
            txid = str(utxo.get("txid") or "").strip()
            if not txid or txid in known:
                continue
            row_address = str(utxo.get("address") or address or "").strip()
            if not row_address:
                continue
            if row_address not in address_ids:
                address_ids[row_address] = self._address_id_locked(conn, row_address)
                session_ids[row_address] = self._session_for_reward_locked(conn, row_address, None)
            address_id = address_ids[row_address]
            session_id = session_ids[row_address]
            try:
                amount = Decimal(str(utxo.get("amount") or 0))
                confirmations = int(utxo.get("confirmations") or 0)
                height = int(utxo.get("height")) if utxo.get("height") is not None else None
            except (TypeError, ValueError, InvalidOperation):
                continue
            if not amount.is_finite() or amount <= 0:
                continue
            status = "confirmed" if confirmations >= COINBASE_MATURITY else "pending"
            cursor = conn.execute(
                "INSERT INTO mining_rewards(txid, address_id, address, session_id, block_height, "
                "confirmations, amount, category, status, block_time, first_seen_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                (
                    txid,
                    address_id,
                    row_address,
                    session_id,
                    height,
                    confirmations,
                    f"{amount:.8f}",
                    "generate" if status == "confirmed" else "immature",
                    status,
                    now,
                    now,
                ),
            )
            reward_id = int(cursor.lastrowid)
            conn.execute(
                "INSERT OR IGNORE INTO payout_history(reward_id, address_id, address, txid, block_height, "
                "confirmations, amount, status, block_time, recorded_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                (
                    reward_id,
                    address_id,
                    row_address,
                    txid,
                    height,
                    confirmations,
                    f"{amount:.8f}",
                    status,
                    now,
                    now,
                ),
            )
            known.add(txid)
            new_count += 1
            new_amount += amount
            if status == "confirmed":
                new_confirmed += 1
        return {"new_count": new_count, "new_amount": _money_float(new_amount), "new_confirmed": new_confirmed}

    def _update_session_metrics_locked(self, conn: sqlite3.Connection, session_id: int) -> None:
        session = conn.execute(
            "SELECT * FROM mining_sessions WHERE id = ?", (int(session_id),)
        ).fetchone()
        if session is None:
            return
        # Attribute rewards by block height when possible. Regtest clocks and
        # restored chains can disagree with wall-clock session times, so height is
        # more reliable. Fall back to block time only when there is no start height.
        params: list[Any] = [session["address"]]
        if session["start_height"] is not None:
            clause = "address = ? AND block_height IS NOT NULL AND block_height >= ?"
            params.append(int(session["start_height"]))
            if session["end_height"] is not None:
                clause += " AND block_height <= ?"
                params.append(int(session["end_height"]))
        else:
            clause = (
                "address = ? AND block_time IS NOT NULL "
                "AND block_time >= CAST(strftime('%s', ?) AS INTEGER)"
            )
            params.append(str(session["started_at"]))
            if session["ended_at"]:
                clause += " AND block_time <= CAST(strftime('%s', ?) AS INTEGER)"
                params.append(str(session["ended_at"]))
        session_rows = conn.execute(
            "SELECT amount, block_height FROM payout_history "
            "WHERE " + clause + " AND status != 'orphan'",
            params,
        ).fetchall()
        conn.execute(
            "UPDATE mining_sessions SET blocks_found = ?, rewards_observed = ?, "
            "last_height = COALESCE(?, last_height) WHERE id = ?",
            (
                len(session_rows),
                _money_text(_sum_money(r[0] for r in session_rows)),
                max((r[1] for r in session_rows if r[1] is not None), default=None),
                int(session_id),
            ),
        )

    def _close_sessions_locked(
        self,
        conn: sqlite3.Connection,
        status: str,
        reason: str,
        end_height: int | None,
    ) -> list[int]:
        running = [
            int(row["id"])
            for row in conn.execute(
                "SELECT id FROM mining_sessions WHERE status = 'running' ORDER BY id ASC"
            ).fetchall()
        ]
        now = utc_now()
        for session_id in running:
            conn.execute(
                "UPDATE mining_sessions SET status = ?, ended_at = ?, end_height = COALESCE(?, end_height), "
                "stop_reason = ? WHERE id = ?",
                (status, now, end_height, reason, session_id),
            )
            self._update_session_metrics_locked(conn, session_id)
        return running

    def _open_session_locked(
        self,
        conn: sqlite3.Connection,
        address: str,
        address_id: int | None,
        profile_id: int | None,
        threads: int,
        start_height: int | None,
    ) -> int:
        now = utc_now()
        cursor = conn.execute(
            "INSERT INTO mining_sessions(profile_id, address_id, address, status, threads, started_at, "
            "start_height, last_height, notes) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, '')",
            (
                profile_id,
                address_id,
                address,
                int(threads),
                now,
                start_height,
                start_height,
            ),
        )
        session_id = int(cursor.lastrowid)
        self._write_event_locked(
            conn,
            "session_started",
            f"Mining session started for {_short(address)} with {threads} thread{'s' if threads != 1 else ''}.",
            "info",
            address_id=address_id,
            session_id=session_id,
            metadata={"address": address, "threads": threads, "start_height": start_height},
        )
        return session_id

    def _sync_mining_state_locked(
        self, conn: sqlite3.Connection, info: dict[str, Any], height: int | None
    ) -> dict[str, Any]:
        on = bool(info.get("mining"))
        active_address = str(info.get("address") or "") if on else ""
        active_id = self._address_id_locked(conn, active_address) if active_address else None
        running = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM mining_sessions WHERE status = 'running' ORDER BY id ASC"
            ).fetchall()
        ]
        current_session_id = None
        if on and active_address:
            current = running[0] if running else None
            if current is None:
                profile = self._profile_for_address_locked(conn, active_id) if active_id else None
                current_session_id = self._open_session_locked(
                    conn,
                    active_address,
                    active_id,
                    int(profile["id"]) if profile else None,
                    int(info.get("threads") or 1),
                    height,
                )
                if active_id is None:
                    exists = conn.execute(
                        "SELECT 1 FROM mining_events WHERE type = 'unmanaged_mining_address' "
                        "AND instr(metadata_json, ?) > 0 LIMIT 1",
                        (active_address,),
                    ).fetchone()
                    if not exists:
                        self._write_event_locked(
                            conn,
                            "unmanaged_mining_address",
                            "The node is mining to an address that is not managed here. Import it to "
                            "track its dashboard; no new wallet address was created.",
                            "warning",
                            metadata={"address": active_address},
                        )
            elif current["address"] != active_address:
                self._close_sessions_locked(
                    conn, "switched", "Payout address changed outside the management UI", height
                )
                profile = self._profile_for_address_locked(conn, active_id) if active_id else None
                conn.execute(
                    "INSERT INTO address_switch_history(from_address_id, to_address_id, from_address, "
                    "to_address, profile_id, switched_at, reason, confirmed) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        current.get("address_id"),
                        active_id,
                        current["address"],
                        active_address,
                        int(profile["id"]) if profile else None,
                        utc_now(),
                        "Detected a node-side payout address change",
                    ),
                )
                current_session_id = self._open_session_locked(
                    conn,
                    active_address,
                    active_id,
                    int(profile["id"]) if profile else None,
                    int(info.get("threads") or 1),
                    height,
                )
                self._write_event_locked(
                    conn,
                    "address_switch_detected",
                    f"The node's payout address changed from {_short(current['address'])} to "
                    f"{_short(active_address)}.",
                    "warning",
                    address_id=active_id,
                    session_id=current_session_id,
                    metadata={
                        "from_address": current["address"],
                        "to_address": active_address,
                    },
                )
            else:
                current_session_id = int(current["id"])
                hash_rate = float(info.get("hashespersec") or 0)
                samples = int(current.get("hashrate_samples") or 0)
                average = float(current.get("avg_hashrate") or 0)
                if samples <= 0:
                    average = hash_rate
                else:
                    average = (average * samples + hash_rate) / (samples + 1)
                conn.execute(
                    "UPDATE mining_sessions SET threads = ?, last_hashrate = ?, avg_hashrate = ?, "
                    "hashrate_samples = ?, last_height = COALESCE(?, last_height) WHERE id = ?",
                    (
                        int(info.get("threads") or current.get("threads") or 1),
                        hash_rate,
                        average,
                        samples + 1,
                        height,
                        int(current["id"]),
                    ),
                )
            self._set_state_locked(conn, "active_address", active_address)
            if active_id:
                profile = self._profile_for_address_locked(conn, active_id)
                if profile:
                    self._set_state_locked(conn, "active_profile_id", str(profile["id"]))
            self._set_state_locked(conn, "mining_status", str(info.get("status") or "mining"))
        else:
            closed = self._close_sessions_locked(conn, "stopped", "Mining stopped", height)
            if closed:
                self._write_event_locked(
                    conn,
                    "session_stopped",
                    "Mining stopped; open session(s) were closed.",
                    "info",
                    metadata={"sessions": closed},
                )
            self._set_state_locked(conn, "active_address", "")
            self._set_state_locked(conn, "active_profile_id", "")
            self._set_state_locked(conn, "mining_status", "off")
        return {
            "active_address": active_address,
            "active_address_id": active_id,
            "session_id": current_session_id,
            "mining": on,
        }

    def _node_offline_locked(self, conn: sqlite3.Connection, error: str) -> None:
        previous = self._state_value_locked(conn, "node_state", "")
        self._set_state_locked(conn, "node_state", "offline")
        self._set_state_locked(conn, "last_sync_at", utc_now())
        self._set_state_locked(conn, "last_sync_ok", "0")
        self._set_state_locked(conn, "last_error", error[:300])
        if previous != "offline":
            self._write_event_locked(
                conn,
                "node_offline",
                "The BOUND node RPC is unreachable. Management data is still available; live "
                "statistics will resume when the node answers.",
                "error",
                metadata={"error": error[:200]},
            )
        conn.commit()

    def _node_online_locked(self, conn: sqlite3.Connection) -> None:
        previous = self._state_value_locked(conn, "node_state", "")
        self._set_state_locked(conn, "node_state", "online")
        self._set_state_locked(conn, "last_sync_ok", "1")
        self._set_state_locked(conn, "last_error", "")
        if previous == "offline":
            self._write_event_locked(
                conn,
                "node_online",
                "The BOUND node RPC is reachable again.",
                "success",
            )

    # ------------------------------------------------------------------ sync / dashboard / network

    def sync_once(self) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            info = self._call("getmininginfo")
            if not isinstance(info, dict):
                self._node_offline_locked(conn, "getmininginfo failed")
                return {
                    "ok": False,
                    "node_online": False,
                    "error": self._state_value_locked(conn, "last_error"),
                }
            height = self._call("getblockcount")
            try:
                height = int(height) if height is not None else int(info.get("blocks") or 0)
            except (TypeError, ValueError):
                height = None
            index = self._call("getindexinfo") or {}
            network = self._call("getnetworkinfo") or {}
            mempool = self._call("getmempoolinfo") or {}
            wallet = self._call("getwalletinfo") or {}
            network_hashrate = self._call("getnetworkhashps", [120])
            index_enabled = bool(index.get("enabled")) if isinstance(index, dict) else False
            scan_limit = _int(
                self.preferences().get("reward_scan_limit", DEFAULT_SCAN_LIMIT),
                "reward_scan_limit",
                100,
                MAX_SCAN_LIMIT,
                DEFAULT_SCAN_LIMIT,
            )
            txs = self._call("listtransactions", [scan_limit])
            self._node_online_locked(conn)
            session = self._sync_mining_state_locked(conn, info, height)
            ingest = self._ingest_payouts_locked(conn, txs if isinstance(txs, list) else [])
            utxo_result = {"new_count": 0, "new_amount": 0.0, "new_confirmed": 0}
            address_balance = None
            if index_enabled and session.get("active_address"):
                balance = self._call("getaddressbalance", [session["active_address"]])
                if isinstance(balance, dict):
                    address_balance = str(balance.get("balance") or "")
                utxos = self._call("getaddressutxos", [session["active_address"], 500, 0])
                if isinstance(utxos, list):
                    utxo_result = self._ingest_utxos_locked(
                        conn, utxos, session["active_address"]
                    )
            for row in conn.execute(
                "SELECT id FROM mining_sessions WHERE status = 'running'"
            ).fetchall():
                self._update_session_metrics_locked(conn, int(row["id"]))
            peers = network.get("connections") if isinstance(network, dict) else None
            mempool_size = mempool.get("size") if isinstance(mempool, dict) else None
            now = utc_now()
            conn.execute(
                "INSERT INTO mining_statistics(recorded_at, address_id, address, height, difficulty, "
                "hashrate, threads, mining, blocks_found_global, mempool_size, network_hashrate, peers, "
                "address_balance, index_enabled, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now,
                    session.get("active_address_id"),
                    session.get("active_address") or None,
                    height,
                    float(info.get("difficulty") or 0),
                    float(info.get("hashespersec") or 0) if info.get("mining") else 0.0,
                    int(info.get("threads") or 0),
                    1 if info.get("mining") else 0,
                    int(info.get("blocksfound") or 0),
                    int(mempool_size) if mempool_size is not None else None,
                    float(network_hashrate) if isinstance(network_hashrate, (int, float)) else None,
                    int(peers) if peers is not None else None,
                    address_balance,
                    1 if index_enabled else 0,
                    "rpc+wallet+index" if index_enabled else "rpc+wallet",
                ),
            )
            self._set_state_locked(conn, "last_sync_at", now)
            self._set_state_locked(conn, "last_success_at", now)
            self._set_state_locked(conn, "last_height", str(height if height is not None else ""))
            self._set_state_locked(conn, "last_difficulty", str(info.get("difficulty") or ""))
            self._set_state_locked(conn, "last_hashrate", str(info.get("hashespersec") or 0))
            self._set_state_locked(conn, "last_threads", str(info.get("threads") or ""))
            self._set_state_locked(conn, "last_blocks_found", str(info.get("blocksfound") or 0))
            self._set_state_locked(conn, "index_enabled", "1" if index_enabled else "0")
            self._set_state_locked(
                conn,
                "snapshot",
                json.dumps(
                    {
                        "mining": info,
                        "height": height,
                        "wallet": wallet,
                        "index": index,
                        "network": network,
                        "mempool": mempool,
                        "network_hashrate": network_hashrate,
                    },
                    ensure_ascii=False,
                    cls=_DecimalEncoder,
                )[:20000],
            )
            conn.commit()
            return {
                "ok": True,
                "node_online": True,
                "height": height,
                "index_enabled": index_enabled,
                "mining": info,
                "session": session,
                "new_rewards": ingest["new_count"] + utxo_result["new_count"],
                "new_amount": _money_float(_money_decimal(ingest["new_amount"]) + _money_decimal(utxo_result["new_amount"])),
                "confirmed_transitions": ingest["confirmed_transitions"],
                "synced_at": now,
            }

    def deep_scan(self, limit: int = 5000) -> dict[str, Any]:
        limit = _int(limit, "limit", 1, 100000, 5000)
        coins = self._call("listunspent", [], required=True)
        if not isinstance(coins, list):
            raise ManagementError("The wallet did not return unspent outputs")
        coinbase = [coin for coin in coins if isinstance(coin, dict) and coin.get("coinbase")]
        coinbase = coinbase[:limit]
        with self._lock, self._db() as conn:
            result = self._ingest_utxos_locked(conn, coinbase, "")
            for row in conn.execute(
                "SELECT id FROM mining_sessions WHERE status = 'running'"
            ).fetchall():
                self._update_session_metrics_locked(conn, int(row["id"]))
            self._write_event_locked(
                conn,
                "deep_scan",
                f"Deep wallet scan examined {len(coinbase)} coinbase UTXO(s) and added "
                f"{result['new_count']} reward record(s).",
                "info",
                metadata={
                    "scanned": len(coinbase),
                    "new_count": result["new_count"],
                    "new_amount": result["new_amount"],
                },
            )
            conn.commit()
        return {
            "scanned": len(coinbase),
            **result,
            "note": "Unspent coinbase outputs only; spent historical coinbase outputs are not exposed "
            "by the current RPC. Dates for older deep-scanned outputs may be unavailable.",
        }

    def sync_address(self, address_id: int) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            row = self._address_row_locked(conn, address_id)
            if row is None:
                raise ManagementError("Address not found", 404)
            address = str(row["address"])
        result = self.sync_once()
        caps = self.capabilities()
        if caps.get("address_index"):
            utxos = self._call("getaddressutxos", [address, 1000, 0])
            balance = self._call("getaddressbalance", [address])
            with self._lock, self._db() as conn:
                if isinstance(utxos, list):
                    self._ingest_utxos_locked(conn, utxos, address)
                discovered = self._call("getaddressdeltas", [address, 500, 0])
                if isinstance(discovered, list):
                    self._set_state_locked(
                        conn,
                        "last_address_delta_count",
                        str(len(discovered)),
                    )
                info = self._call("getmininginfo") or {}
                if isinstance(balance, dict):
                    height = self._call("getblockcount")
                    conn.execute(
                        "INSERT INTO mining_statistics(recorded_at, address_id, address, height, difficulty, "
                        "hashrate, threads, mining, blocks_found_global, mempool_size, network_hashrate, peers, "
                        "address_balance, index_enabled, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, "
                        "NULL, ?, 1, 'address-index')",
                        (
                            utc_now(),
                            int(address_id),
                            address,
                            int(height) if isinstance(height, int) else None,
                            float(info.get("difficulty") or 0),
                            0.0,
                            int(info.get("threads") or 0),
                            1 if info.get("mining") else 0,
                            int(info.get("blocksfound") or 0),
                            str(balance.get("balance") or ""),
                        ),
                    )
                self._write_event_locked(
                    conn,
                    "address_synced",
                    f"Refreshed address history from the node index for {_short(address)}.",
                    "info",
                    address_id=int(address_id),
                )
                conn.commit()
        return {"sync": result, "address": self.get_address(address_id)}

    def dashboard(self, address_id: int | None = None) -> dict[str, Any]:
        today = datetime.now(timezone.utc).date().isoformat()
        with self._lock, self._db() as conn:
            prefs = {
                str(row["key"]): str(row["value"])
                for row in conn.execute("SELECT key, value FROM user_preferences").fetchall()
            }
            selected = self._selected_profile_locked(conn)
            selected_profile = dict(selected) if selected else None
            counts = {
                "addresses": int(
                    conn.execute("SELECT COUNT(*) FROM mining_addresses").fetchone()[0]
                ),
                "archived_addresses": int(
                    conn.execute(
                        "SELECT COUNT(*) FROM mining_addresses WHERE is_archived = 1"
                    ).fetchone()[0]
                ),
                "profiles": int(
                    conn.execute("SELECT COUNT(*) FROM mining_profiles").fetchone()[0]
                ),
                "sessions": int(
                    conn.execute("SELECT COUNT(*) FROM mining_sessions").fetchone()[0]
                ),
                "running_sessions": int(
                    conn.execute(
                        "SELECT COUNT(*) FROM mining_sessions WHERE status = 'running'"
                    ).fetchone()[0]
                ),
                "payouts": int(
                    conn.execute("SELECT COUNT(*) FROM payout_history").fetchone()[0]
                ),
                "events": int(
                    conn.execute("SELECT COUNT(*) FROM mining_events").fetchone()[0]
                ),
                "unread_events": int(
                    conn.execute(
                        "SELECT COUNT(*) FROM mining_events WHERE acknowledged = 0"
                    ).fetchone()[0]
                ),
            }
            def _totals_from(where_sql: str) -> dict[str, Any]:
                rows = conn.execute(
                    "SELECT status, amount FROM payout_history " + where_sql
                ).fetchall()
                sums = _status_sums((r[0], r[1]) for r in rows)
                return {
                    "count": len(rows), "total": sums["total"],
                    "confirmed": sums["confirmed"], "pending": sums["pending"],
                    "orphaned": sums["orphaned"],
                }

            totals = _totals_from("")
            managed_totals = _totals_from("WHERE address_id IS NOT NULL")
            recent_payouts = [
                self._payout_item(dict(row))
                for row in conn.execute(
                    "SELECT * FROM payout_history ORDER BY COALESCE(block_time, 0) DESC, id DESC LIMIT 6"
                ).fetchall()
            ]
            recent_events = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM mining_events ORDER BY id DESC LIMIT 8"
                ).fetchall()
            ]
            backups = self.list_backups()[:3]
            snapshot: dict[str, Any] = {}
            raw_snapshot = self._state_value_locked(conn, "snapshot", "")
            if raw_snapshot:
                try:
                    snapshot = json.loads(raw_snapshot)
                except json.JSONDecodeError:
                    snapshot = {}
            state = {
                "node_state": self._state_value_locked(conn, "node_state", "unknown"),
                "last_sync_at": self._state_value_locked(conn, "last_sync_at", ""),
                "last_success_at": self._state_value_locked(conn, "last_success_at", ""),
                "last_error": self._state_value_locked(conn, "last_error", ""),
                "active_address": self._state_value_locked(conn, "active_address", ""),
                "index_enabled": self._state_value_locked(conn, "index_enabled", "0") == "1",
            }
        live_info = self._call("getmininginfo")
        live_height = self._call("getblockcount")
        live_wallet = self._call("getwalletinfo")
        live_index = self._call("getindexinfo")
        live_network = self._call("getnetworkinfo")
        live_mempool = self._call("getmempoolinfo")
        live_nhash = self._call("getnetworkhashps", [120])
        live = {
            "online": isinstance(live_info, dict),
            "mining": live_info if isinstance(live_info, dict) else snapshot.get("mining", {}),
            "height": live_height if live_height is not None else snapshot.get("height"),
            "wallet": live_wallet if isinstance(live_wallet, dict) else snapshot.get("wallet", {}),
            "index": live_index if isinstance(live_index, dict) else snapshot.get("index", {}),
            "network": live_network if isinstance(live_network, dict) else snapshot.get("network", {}),
            "mempool": live_mempool if isinstance(live_mempool, dict) else snapshot.get("mempool", {}),
            "network_hashrate": (
                live_nhash if isinstance(live_nhash, (int, float)) else snapshot.get("network_hashrate")
            ),
        }
        caps = self.capabilities()
        detail = self.get_address(address_id) if address_id is not None else None
        return {
            "generated_at": utc_now(),
            "today": today,
            "preferences": prefs,
            "selected_profile": selected_profile,
            "address": detail,
            "counts": counts,
            "rewards": {
                "all": {
                    "count": int(totals.get("count") or 0),
                    "total": _money_float(totals.get("total") or 0),
                    "confirmed": _money_float(totals.get("confirmed") or 0),
                    "pending": _money_float(totals.get("pending") or 0),
                    "orphaned": _money_float(totals.get("orphaned") or 0),
                },
                "managed": {
                    "count": int(managed_totals.get("count") or 0),
                    "total": _money_float(managed_totals.get("total") or 0),
                    "confirmed": _money_float(managed_totals.get("confirmed") or 0),
                    "pending": _money_float(managed_totals.get("pending") or 0),
                },
            },
            "recent_payouts": recent_payouts,
            "recent_events": recent_events,
            "backups": backups,
            "live": live,
            "state": state,
            "capabilities": caps,
            "limitations": self.limitations(),
        }

    def network_status(self) -> dict[str, Any]:
        chain = self._call("getblockchaininfo")
        network = self._call("getnetworkinfo")
        peers = self._call("getpeerinfo")
        mempool = self._call("getmempoolinfo")
        index = self._call("getindexinfo")
        mining = self._call("getmininginfo")
        nhash = self._call("getnetworkhashps", [120])
        online = any(
            isinstance(item, (dict, list))
            for item in (chain, network, peers, mempool, index, mining)
        )
        peer_items = []
        if isinstance(peers, list):
            for peer in peers[:50]:
                if not isinstance(peer, dict):
                    continue
                peer_items.append(
                    {
                        "id": peer.get("id"),
                        "addr": peer.get("addr"),
                        "inbound": bool(peer.get("inbound")),
                        "handshake_done": bool(peer.get("handshake_done")),
                        "start_height": peer.get("start_height"),
                        "subver": peer.get("subver"),
                        "blocks_in_flight": peer.get("blocks_in_flight"),
                    }
                )
        with self._lock, self._db() as conn:
            state = {
                "node_state": self._state_value_locked(conn, "node_state", "unknown"),
                "last_sync_at": self._state_value_locked(conn, "last_sync_at", ""),
                "last_success_at": self._state_value_locked(conn, "last_success_at", ""),
                "last_error": self._state_value_locked(conn, "last_error", ""),
            }
        return {
            "generated_at": utc_now(),
            "online": online,
            "chain": chain if isinstance(chain, dict) else {},
            "network": network if isinstance(network, dict) else {},
            "mempool": mempool if isinstance(mempool, dict) else {},
            "index": index if isinstance(index, dict) else {"enabled": False},
            "mining": mining if isinstance(mining, dict) else {},
            "network_hashrate": nhash if isinstance(nhash, (int, float)) else None,
            "peers": peer_items,
            "peer_count": len(peers) if isinstance(peers, list) else 0,
            "sync": state,
            "capabilities": self.capabilities(),
            "limitations": self.limitations(),
        }

    # ------------------------------------------------------------------ mining actions

    def _mining_choice_locked(
        self,
        conn: sqlite3.Connection,
        profile_id: int | None = None,
        address_id: int | None = None,
        threads: int | None = None,
    ) -> tuple[sqlite3.Row | None, sqlite3.Row, int]:
        profile: sqlite3.Row | None = None
        if profile_id is not None:
            profile = self._profile_or_error(conn, profile_id)
            address = self._address_row_locked(conn, int(profile["address_id"]))
        elif address_id is not None:
            address = self._address_row_locked(conn, address_id)
            if address is None:
                raise ManagementError("Address not found", 404)
            profile = self._profile_for_address_locked(conn, int(address_id))
        else:
            selected = self._selected_profile_locked(conn)
            if selected is None:
                raise ManagementError(
                    "Import an address and create a mining profile first. "
                    "No new wallet address is created automatically."
                )
            profile = selected
            address = self._address_row_locked(conn, int(selected["address_id"]))
        if address is None:
            raise ManagementError("Address not found", 404)
        if address["is_archived"]:
            raise ManagementError("This address is archived. Restore it before mining.")
        default_threads = int(
            self._pref_locked(conn, "default_threads", str(profile["threads"] if profile else 1))
        )
        chosen_threads = (
            _int(threads, "threads", 1, 1024)
            if threads is not None
            else int(profile["threads"]) if profile is not None else default_threads
        )
        return profile, address, chosen_threads

    def start_mining(
        self,
        profile_id: int | None = None,
        address_id: int | None = None,
        threads: int | None = None,
        confirm_switch: bool = False,
    ) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            profile, address, chosen_threads = self._mining_choice_locked(
                conn, profile_id, address_id, threads
            )
            target = str(address["address"])
            info = self._call("getmininginfo", required=True)
            if not isinstance(info, dict):
                raise ManagementError("The node did not return mining information", 502)
            was_on = bool(info.get("mining"))
            current = str(info.get("address") or "") if was_on else ""
            switching = was_on and bool(current) and current != target
            if switching and not confirm_switch:
                raise ManagementError(
                    "Switching the payout address from "
                    f"{_short(current)} to {_short(target)} needs explicit confirmation.",
                    409,
                )
            height = self._call("getblockcount")
            try:
                height = int(height) if height is not None else int(info.get("blocks") or 0)
            except (TypeError, ValueError):
                height = None
            updated_info = self._call(
                "setmining", [True, target, int(chosen_threads)], required=True
            )
            if not isinstance(updated_info, dict):
                updated_info = info
            now = utc_now()
            if profile is not None:
                conn.execute(
                    "UPDATE mining_profiles SET threads = ?, updated_at = ? WHERE id = ?",
                    (int(chosen_threads), now, int(profile["id"])),
                )
                conn.execute("UPDATE mining_profiles SET is_selected = 0")
                conn.execute(
                    "UPDATE mining_profiles SET is_selected = 1 WHERE id = ?",
                    (int(profile["id"]),),
                )
                self._set_pref_locked(conn, "selected_profile_id", str(profile["id"]))
            if switching:
                closed = self._close_sessions_locked(
                    conn, "switched", "Payout address switched with explicit confirmation", height
                )
                conn.execute(
                    "INSERT INTO address_switch_history(from_address_id, to_address_id, from_address, "
                    "to_address, profile_id, switched_at, reason, confirmed) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        self._address_id_locked(conn, current),
                        int(address["id"]),
                        current,
                        target,
                        int(profile["id"]) if profile else None,
                        now,
                        "Explicit payout address switch from the management UI",
                    ),
                )
                self._write_event_locked(
                    conn,
                    "payout_address_switched",
                    f"Payout address switched from {_short(current)} to {_short(target)}. "
                    "Future blocks pay the new address.",
                    "warning",
                    address_id=int(address["id"]),
                    metadata={
                        "from_address": current,
                        "to_address": target,
                        "threads": int(chosen_threads),
                        "closed_sessions": closed,
                    },
                )
            running = conn.execute(
                "SELECT * FROM mining_sessions WHERE status = 'running' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if running is None or str(running["address"]) != target:
                session_id = self._open_session_locked(
                    conn,
                    target,
                    int(address["id"]),
                    int(profile["id"]) if profile else None,
                    int(chosen_threads),
                    height,
                )
            else:
                session_id = int(running["id"])
                conn.execute(
                    "UPDATE mining_sessions SET threads = ?, last_height = COALESCE(?, last_height) "
                    "WHERE id = ?",
                    (int(chosen_threads), height, session_id),
                )
            self._update_session_metrics_locked(conn, session_id)
            event_type = (
                "mining_switched"
                if switching
                else ("mining_configuration_updated" if was_on else "mining_started")
            )
            self._write_event_locked(
                conn,
                event_type,
                (
                    f"Mining switched to {address['label']} ({_short(target)}) with "
                    f"{chosen_threads} thread{'s' if chosen_threads != 1 else ''}."
                    if switching
                    else f"Mining started for {address['label']} ({_short(target)}) with "
                    f"{chosen_threads} thread{'s' if chosen_threads != 1 else ''}."
                    if not was_on
                    else f"Mining configuration updated for {address['label']}: {chosen_threads} threads."
                ),
                "success",
                address_id=int(address["id"]),
                session_id=session_id,
                metadata={
                    "address": target,
                    "threads": int(chosen_threads),
                    "switched_from": current if switching else None,
                },
            )
            self._set_state_locked(conn, "active_address", target)
            self._set_state_locked(conn, "mining_status", str(updated_info.get("status") or "mining"))
            self._set_state_locked(conn, "last_threads", str(chosen_threads))
            if profile is not None:
                self._set_state_locked(conn, "active_profile_id", str(profile["id"]))
            conn.commit()
            return {
                "ok": True,
                "mining": updated_info,
                "session_id": session_id,
                "switched_from": current if switching else None,
                "address": target,
                "threads": int(chosen_threads),
                "profile_id": int(profile["id"]) if profile else None,
            }

    def switch_payout(self, profile_id: int, confirm: bool) -> dict[str, Any]:
        if confirm is not True:
            raise ManagementError("Payout address switching requires explicit confirmation")
        with self._lock, self._db() as conn:
            profile = self._profile_or_error(conn, profile_id)
            if profile["is_archived"]:
                raise ManagementError("Restore this address before switching to it")
            target = str(profile["address"])
        info = self._call("getmininginfo", required=True)
        if not isinstance(info, dict) or not info.get("mining"):
            raise ManagementError("Mining is stopped. Start mining with this profile instead.")
        current = str(info.get("address") or "")
        if current == target:
            raise ManagementError("That profile is already the active payout address")
        result = self.start_mining(profile_id=profile_id, confirm_switch=True)
        result["switched_from"] = current
        return result

    def stop_mining(self) -> dict[str, Any]:
        with self._lock, self._db() as conn:
            info = self._call("setmining", [False], required=True)
            height = self._call("getblockcount")
            try:
                height = int(height) if height is not None else None
            except (TypeError, ValueError):
                height = None
            closed = self._close_sessions_locked(conn, "stopped", "Stopped by user", height)
            self._set_state_locked(conn, "active_address", "")
            self._set_state_locked(conn, "mining_status", "off")
            self._write_event_locked(
                conn,
                "mining_stopped",
                "Mining stopped. The wallet, chain and past rewards were not modified.",
                "info",
                metadata={"closed_sessions": closed},
            )
            conn.commit()
            return {"ok": True, "mining": info, "closed_sessions": closed}

    # ------------------------------------------------------------------ bootstrap / meta

    def bootstrap(self) -> dict[str, Any]:
        return {
            "generated_at": utc_now(),
            "addresses": self.list_addresses(include_archived=True),
            "profiles": self.list_profiles(),
            "preferences": self.preferences(),
            "selected_profile": self._selected_profile(),
            "capabilities": self.capabilities(),
            "limitations": self.limitations(),
            "backups": self.list_backups()[:5],
            "state": {
                "node_state": self._state("node_state", "unknown"),
                "last_sync_at": self._state("last_sync_at", ""),
                "last_success_at": self._state("last_success_at", ""),
                "last_error": self._state("last_error", ""),
                "active_address": self._state("active_address", ""),
                "index_enabled": self._state("index_enabled", "0") == "1",
            },
            "schema_version": MIGRATIONS[-1][0],
        }

    def _selected_profile(self) -> dict[str, Any] | None:
        with self._lock, self._db() as conn:
            row = self._selected_profile_locked(conn)
            return dict(row) if row else None

    def status(self) -> dict[str, Any]:
        return {
            "db_path": str(self.db_path),
            "backup_dir": str(self.backup_dir),
            "backups": len(self.list_backups()),
            "schema_version": MIGRATIONS[-1][0],
            "initialized": self._initialized,
            "state": {
                "node_state": self._state("node_state", "unknown"),
                "last_sync_at": self._state("last_sync_at", ""),
                "last_success_at": self._state("last_success_at", ""),
                "last_error": self._state("last_error", ""),
                "active_address": self._state("active_address", ""),
                "index_enabled": self._state("index_enabled", "0") == "1",
            },
            "integrity": self.integrity_check(),
            "capabilities": self.capabilities(),
        }
