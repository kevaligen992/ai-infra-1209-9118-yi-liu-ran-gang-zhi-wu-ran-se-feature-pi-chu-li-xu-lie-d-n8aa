"""SQLite WAL BEGIN IMMEDIATE optimistic-lock contract store and invalidation broadcaster."""

from __future__ import annotations

import json
import uuid
from typing import Any

from dye_vat_feats.dyehouse_wal_db import DyehouseWalStore, compute_sha256, utc_now_iso
from dye_vat_feats.textile_contract_vault.contracts import (
    ContractNotFoundError,
    ContractRollbackRequest,
    ContractUpgradeRequest,
    DyeContractRecord,
    InvalidationEvent,
    InvalidationSubscriber,
    StaleContractVersionError,
)


class TextileContractVault:
    """Manages versioned dyeing contracts under BEGIN IMMEDIATE optimistic locking."""

    def __init__(self, store: DyehouseWalStore) -> None:
        self._store = store
        self._subscribers: dict[str, InvalidationSubscriber] = {}

    def register_subscriber(self, target_name: str, callback: InvalidationSubscriber) -> None:
        self._subscribers[str(target_name)] = callback

    def unregister_subscriber(self, target_name: str) -> None:
        self._subscribers.pop(str(target_name), None)

    @staticmethod
    def compute_contract_hash(
        contract_id: str,
        schema_generation: str,
        policy_payload: dict[str, Any],
    ) -> str:
        return compute_sha256(
            {
                "contract_id": contract_id,
                "schema_generation": schema_generation,
                "policy_payload": policy_payload,
            }
        )

    @staticmethod
    def _row_to_record(row: Any) -> DyeContractRecord:
        return DyeContractRecord(
            contract_id=str(row["contract_id"]),
            version=int(row["version"]),
            config_hash=str(row["config_hash"]),
            schema_generation=str(row["schema_generation"]),
            policy_payload=json.loads(row["policy_json"]),
            status=str(row["status"]),
            actor=str(row["actor"]),
            notes=str(row["notes"]),
            created_at=str(row["created_at"]),
        )

    def seed_contract(
        self,
        contract_id: str,
        schema_generation: str,
        policy_payload: dict[str, Any],
        actor: str = "dyehouse-seed",
        notes: str = "Initial seeded contract",
    ) -> DyeContractRecord:
        """Idempotently seed version 1 if the contract does not yet exist."""
        with self._store.immediate_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND status = 'ACTIVE' "
                "ORDER BY version DESC LIMIT 1;",
                (contract_id,),
            ).fetchone()
            if existing is not None:
                return self._row_to_record(existing)

            any_ver = conn.execute(
                "SELECT MAX(version) AS max_v FROM dyevat_contract_versions WHERE contract_id = ?;",
                (contract_id,),
            ).fetchone()
            next_ver = 1 if (any_ver is None or any_ver["max_v"] is None) else int(any_ver["max_v"]) + 1
            cfg_hash = self.compute_contract_hash(contract_id, schema_generation, policy_payload)
            now_iso = utc_now_iso()
            conn.execute(
                """
                INSERT INTO dyevat_contract_versions (
                    contract_id, version, config_hash, schema_generation, policy_json,
                    status, actor, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?);
                """,
                (
                    contract_id,
                    next_ver,
                    cfg_hash,
                    schema_generation,
                    json.dumps(policy_payload, sort_keys=True, ensure_ascii=False),
                    actor,
                    notes,
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND version = ?;",
                (contract_id, next_ver),
            ).fetchone()
            return self._row_to_record(row)

    def get_active_contract(self, contract_id: str) -> DyeContractRecord:
        row = self._store.query_one(
            "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND status = 'ACTIVE' "
            "ORDER BY version DESC LIMIT 1;",
            (contract_id,),
        )
        if row is None:
            raise ContractNotFoundError(f"No active contract found for {contract_id}")
        return self._row_to_record(row)

    def get_contract_version(self, contract_id: str, version: int) -> DyeContractRecord:
        row = self._store.query_one(
            "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND version = ?;",
            (contract_id, version),
        )
        if row is None:
            raise ContractNotFoundError(f"Contract {contract_id} v{version} does not exist")
        return self._row_to_record(row)

    def list_versions(self, contract_id: str) -> list[DyeContractRecord]:
        rows = self._store.query_all(
            "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? ORDER BY version ASC;",
            (contract_id,),
        )
        return [self._row_to_record(r) for r in rows]

    def list_invalidation_events(self, contract_id: str | None = None) -> list[InvalidationEvent]:
        if contract_id:
            rows = self._store.query_all(
                "SELECT * FROM dyevat_contract_invalidations WHERE contract_id = ? ORDER BY rowid ASC;",
                (contract_id,),
            )
        else:
            rows = self._store.query_all(
                "SELECT * FROM dyevat_contract_invalidations ORDER BY rowid ASC;"
            )
        return [
            InvalidationEvent(
                event_id=str(r["event_id"]),
                contract_id=str(r["contract_id"]),
                old_version=int(r["old_version"]),
                new_version=int(r["new_version"]),
                old_config_hash=str(r["old_config_hash"]),
                new_config_hash=str(r["new_config_hash"]),
                action=str(r["action"]),
                notified_targets=tuple(json.loads(r["targets_json"])),
                emitted_at=str(r["emitted_at"]),
            )
            for r in rows
        ]

    def _emit_invalidation(self, event: InvalidationEvent) -> None:
        for name in sorted(self._subscribers):
            self._subscribers[name](event)

    def upgrade_contract(
        self,
        req: ContractUpgradeRequest,
    ) -> tuple[DyeContractRecord, InvalidationEvent]:
        """Atomically upgrade contract if expected_version matches, then broadcast config_hash."""
        targets = tuple(sorted(self._subscribers.keys()))
        with self._store.immediate_transaction() as conn:
            active_row = conn.execute(
                "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND status = 'ACTIVE' "
                "ORDER BY version DESC LIMIT 1;",
                (req.contract_id,),
            ).fetchone()
            if active_row is None:
                raise ContractNotFoundError(f"Contract {req.contract_id} is not initialized")

            current = self._row_to_record(active_row)
            if current.version != req.expected_version:
                raise StaleContractVersionError(
                    contract_id=req.contract_id,
                    expected_version=req.expected_version,
                    actual_version=current.version,
                )

            max_row = conn.execute(
                "SELECT MAX(version) AS max_v FROM dyevat_contract_versions WHERE contract_id = ?;",
                (req.contract_id,),
            ).fetchone()
            new_version = int(max_row["max_v"]) + 1
            new_hash = self.compute_contract_hash(
                req.contract_id,
                req.schema_generation,
                req.policy_payload,
            )
            now_iso = utc_now_iso()

            conn.execute(
                "UPDATE dyevat_contract_versions SET status = 'SUPERSEDED' "
                "WHERE contract_id = ? AND version = ?;",
                (req.contract_id, current.version),
            )
            conn.execute(
                """
                INSERT INTO dyevat_contract_versions (
                    contract_id, version, config_hash, schema_generation, policy_json,
                    status, actor, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?);
                """,
                (
                    req.contract_id,
                    new_version,
                    new_hash,
                    req.schema_generation,
                    json.dumps(req.policy_payload, sort_keys=True, ensure_ascii=False),
                    req.actor,
                    req.notes,
                    now_iso,
                ),
            )

            event_id = f"INV-{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO dyevat_contract_invalidations (
                    event_id, contract_id, old_version, new_version, old_config_hash,
                    new_config_hash, action, targets_json, emitted_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'UPGRADE', ?, ?);
                """,
                (
                    event_id,
                    req.contract_id,
                    current.version,
                    new_version,
                    current.config_hash,
                    new_hash,
                    json.dumps(list(targets)),
                    now_iso,
                ),
            )
            new_row = conn.execute(
                "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND version = ?;",
                (req.contract_id, new_version),
            ).fetchone()
            new_record = self._row_to_record(new_row)

        event = InvalidationEvent(
            event_id=event_id,
            contract_id=req.contract_id,
            old_version=current.version,
            new_version=new_version,
            old_config_hash=current.config_hash,
            new_config_hash=new_hash,
            action="UPGRADE",
            notified_targets=targets,
            emitted_at=now_iso,
            details={"schema_generation": req.schema_generation},
        )
        self._emit_invalidation(event)
        return new_record, event

    def rollback_contract(
        self,
        req: ContractRollbackRequest,
    ) -> tuple[DyeContractRecord, InvalidationEvent]:
        """Roll back active contract payload to a prior version under optimistic lock."""
        targets = tuple(sorted(self._subscribers.keys()))
        with self._store.immediate_transaction() as conn:
            active_row = conn.execute(
                "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND status = 'ACTIVE' "
                "ORDER BY version DESC LIMIT 1;",
                (req.contract_id,),
            ).fetchone()
            if active_row is None:
                raise ContractNotFoundError(f"Contract {req.contract_id} is not initialized")

            current = self._row_to_record(active_row)
            if current.version != req.expected_version:
                raise StaleContractVersionError(
                    contract_id=req.contract_id,
                    expected_version=req.expected_version,
                    actual_version=current.version,
                )

            target_row = conn.execute(
                "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND version = ?;",
                (req.contract_id, req.target_version),
            ).fetchone()
            if target_row is None:
                raise ContractNotFoundError(
                    f"Rollback target {req.contract_id} v{req.target_version} not found"
                )
            target_rec = self._row_to_record(target_row)

            max_row = conn.execute(
                "SELECT MAX(version) AS max_v FROM dyevat_contract_versions WHERE contract_id = ?;",
                (req.contract_id,),
            ).fetchone()
            new_version = int(max_row["max_v"]) + 1
            now_iso = utc_now_iso()

            conn.execute(
                "UPDATE dyevat_contract_versions SET status = 'ROLLED_BACK' "
                "WHERE contract_id = ? AND version = ?;",
                (req.contract_id, current.version),
            )
            notes = req.notes or f"Rollback from v{current.version} to v{target_rec.version}"
            conn.execute(
                """
                INSERT INTO dyevat_contract_versions (
                    contract_id, version, config_hash, schema_generation, policy_json,
                    status, actor, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?);
                """,
                (
                    req.contract_id,
                    new_version,
                    target_rec.config_hash,
                    target_rec.schema_generation,
                    json.dumps(target_rec.policy_payload, sort_keys=True, ensure_ascii=False),
                    req.actor,
                    notes,
                    now_iso,
                ),
            )

            event_id = f"INV-{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO dyevat_contract_invalidations (
                    event_id, contract_id, old_version, new_version, old_config_hash,
                    new_config_hash, action, targets_json, emitted_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'ROLLBACK', ?, ?);
                """,
                (
                    event_id,
                    req.contract_id,
                    current.version,
                    new_version,
                    current.config_hash,
                    target_rec.config_hash,
                    json.dumps(list(targets)),
                    now_iso,
                ),
            )
            new_row = conn.execute(
                "SELECT * FROM dyevat_contract_versions WHERE contract_id = ? AND version = ?;",
                (req.contract_id, new_version),
            ).fetchone()
            new_record = self._row_to_record(new_row)

        event = InvalidationEvent(
            event_id=event_id,
            contract_id=req.contract_id,
            old_version=current.version,
            new_version=new_version,
            old_config_hash=current.config_hash,
            new_config_hash=target_rec.config_hash,
            action="ROLLBACK",
            notified_targets=targets,
            emitted_at=now_iso,
            details={"restored_from_version": target_rec.version},
        )
        self._emit_invalidation(event)
        return new_record, event
