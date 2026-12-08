"""SQLite WAL storage and atomic JSON snapshot helper for overflow dye vat features."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_sha256(obj: Any) -> str:
    raw = obj if isinstance(obj, str) else canonical_json(obj)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class DyehouseWalStore:
    """Thread-safe SQLite WAL persistence with automatic in-memory fallback on unwritable paths."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self.requested_path = str(db_path) if db_path is not None else ":memory:"
        self.effective_path = self.requested_path
        self.degraded_memory_fallback = False
        self.fallback_reason = ""
        self._conn = self._open_connection(self.requested_path)
        self._init_schema()

    def _open_connection(self, path_str: str) -> sqlite3.Connection:
        if path_str == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        target = Path(path_str)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.degraded_memory_fallback = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            self.effective_path = ":memory:"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS dyevat_contract_versions (
                    contract_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    schema_generation TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (contract_id, version)
                );

                CREATE TABLE IF NOT EXISTS dyevat_contract_invalidations (
                    event_id TEXT PRIMARY KEY,
                    contract_id TEXT NOT NULL,
                    old_version INTEGER NOT NULL,
                    new_version INTEGER NOT NULL,
                    old_config_hash TEXT NOT NULL,
                    new_config_hash TEXT NOT NULL,
                    action TEXT NOT NULL,
                    targets_json TEXT NOT NULL,
                    emitted_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dyevat_provenance_chain (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    lot_id TEXT NOT NULL,
                    vat_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    contract_version INTEGER NOT NULL,
                    probe_tier TEXT NOT NULL,
                    batch_invariance_delta REAL NOT NULL,
                    ood_flagged INTEGER NOT NULL,
                    payload_digest TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dyevat_gsm_baseline_store (
                    config_hash TEXT NOT NULL,
                    fabric_grade TEXT NOT NULL,
                    gsm_min REAL NOT NULL,
                    gsm_max REAL NOT NULL,
                    base_delta_e REAL NOT NULL,
                    base_ph REAL NOT NULL,
                    base_temp_c REAL NOT NULL,
                    sample_count INTEGER NOT NULL,
                    PRIMARY KEY (config_hash, fabric_grade, gsm_min)
                );
                """
            )

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute a serialized BEGIN IMMEDIATE transaction for optimistic lock enforcement."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
                self._conn.execute("COMMIT;")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.fetchall()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.fetchone()

    def execute_write(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def atomic_write_json(target_path: str | Path, payload: Any) -> tuple[str, bool, list[str]]:
    """Atomically write JSON via temp file + os.replace, with graceful fallback if unwritable."""
    dest = Path(target_path)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".dyevat_snap_", suffix=".tmp", dir=str(dest.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, dest)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return str(dest), False, []
    except OSError as exc:
        fallback_dir = Path(tempfile.gettempdir()) / "dye_vat_feats_snapshots"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        fallback_file = fallback_dir / (dest.name or "snapshot_fallback.json")
        fd, tmp_name = tempfile.mkstemp(prefix=".dyevat_fb_", suffix=".tmp", dir=str(fallback_dir))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, fallback_file)
        return str(fallback_file), True, [f"SNAPSHOT_PATH_UNWRITABLE_FALLBACK:{type(exc).__name__}"]
