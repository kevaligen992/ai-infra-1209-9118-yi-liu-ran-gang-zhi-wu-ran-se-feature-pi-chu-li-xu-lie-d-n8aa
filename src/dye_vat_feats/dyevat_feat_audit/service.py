"""SHA-256 hash-chained feature provenance audit store with tamper detection and snapshots."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from dye_vat_feats.dyehouse_wal_db import (
    DyehouseWalStore,
    atomic_write_json,
    compute_sha256,
    utc_now_iso,
)
from dye_vat_feats.dyevat_feat_audit.contracts import (
    AuditChainEntry,
    ChainVerificationReport,
    SnapshotExportResult,
)

GENESIS_HASH = "0" * 64


class DyeVatFeatAudit:
    """Appends tamper-evident SHA-256 chained provenance entries and exports atomic snapshots."""

    def __init__(self, store: DyehouseWalStore, active_config_hash: str = "") -> None:
        self._store = store
        self._active_config_hash = str(active_config_hash)
        self._summary_cache: dict[str, dict[str, Any]] = {}
        self.invalidation_count = 0
        self.invalidation_history: list[dict[str, str]] = []

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cached_summary_count(self) -> int:
        return len(self._summary_cache)

    def invalidate_for_config(self, new_config_hash: str, reason: str = "CONTRACT_UPDATE") -> int:
        """Invalidate cached provenance summaries whenever the contract config_hash shifts."""
        removed = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = str(new_config_hash)
        self.invalidation_count += 1
        self.invalidation_history.append(
            {"new_config_hash": self._active_config_hash, "reason": reason, "purged": str(removed)}
        )
        return removed

    @staticmethod
    def _compute_entry_hash(
        seq_no: int,
        entry_id: str,
        lot_id: str,
        vat_id: str,
        config_hash: str,
        contract_version: int,
        probe_tier: str,
        batch_invariance_delta: float,
        ood_flagged: bool,
        payload_digest: str,
        prev_hash: str,
        recorded_at: str,
    ) -> str:
        return compute_sha256(
            {
                "seq_no": int(seq_no),
                "entry_id": entry_id,
                "lot_id": lot_id,
                "vat_id": vat_id,
                "config_hash": config_hash,
                "contract_version": int(contract_version),
                "probe_tier": probe_tier,
                "batch_invariance_delta": round(float(batch_invariance_delta), 10),
                "ood_flagged": bool(ood_flagged),
                "payload_digest": payload_digest,
                "prev_hash": prev_hash,
                "recorded_at": recorded_at,
            }
        )

    @staticmethod
    def _row_to_entry(row: Any) -> AuditChainEntry:
        return AuditChainEntry(
            seq_no=int(row["seq_no"]),
            entry_id=str(row["entry_id"]),
            lot_id=str(row["lot_id"]),
            vat_id=str(row["vat_id"]),
            config_hash=str(row["config_hash"]),
            contract_version=int(row["contract_version"]),
            probe_tier=str(row["probe_tier"]),
            batch_invariance_delta=float(row["batch_invariance_delta"]),
            ood_flagged=bool(row["ood_flagged"]),
            payload_digest=str(row["payload_digest"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            recorded_at=str(row["recorded_at"]),
        )

    def record_feature_frame(
        self,
        lot_id: str,
        vat_id: str,
        config_hash: str,
        contract_version: int,
        probe_tier: str,
        batch_invariance_delta: float,
        ood_flagged: bool,
        frame_payload: dict[str, Any],
    ) -> AuditChainEntry:
        """Append a new hash-chained feature provenance record inside BEGIN IMMEDIATE."""
        if self._active_config_hash and self._active_config_hash != config_hash:
            self.invalidate_for_config(config_hash, reason="AUDIT_CONFIG_HASH_ADVANCE")
        elif not self._active_config_hash:
            self._active_config_hash = config_hash

        payload_digest = compute_sha256(frame_payload)
        entry_id = f"AUD-{uuid.uuid4().hex[:12]}"
        recorded_at = utc_now_iso()
        inv_delta = round(float(batch_invariance_delta), 10)

        with self._store.immediate_transaction() as conn:
            tail = conn.execute(
                "SELECT seq_no, entry_hash FROM dyevat_provenance_chain ORDER BY seq_no DESC LIMIT 1;"
            ).fetchone()
            next_seq = 1 if tail is None else int(tail["seq_no"]) + 1
            prev_hash = GENESIS_HASH if tail is None else str(tail["entry_hash"])

            entry_hash = self._compute_entry_hash(
                seq_no=next_seq,
                entry_id=entry_id,
                lot_id=lot_id,
                vat_id=vat_id,
                config_hash=config_hash,
                contract_version=contract_version,
                probe_tier=probe_tier,
                batch_invariance_delta=inv_delta,
                ood_flagged=ood_flagged,
                payload_digest=payload_digest,
                prev_hash=prev_hash,
                recorded_at=recorded_at,
            )

            conn.execute(
                """
                INSERT INTO dyevat_provenance_chain (
                    seq_no, entry_id, lot_id, vat_id, config_hash, contract_version,
                    probe_tier, batch_invariance_delta, ood_flagged, payload_digest,
                    prev_hash, entry_hash, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    next_seq,
                    entry_id,
                    lot_id,
                    vat_id,
                    config_hash,
                    int(contract_version),
                    probe_tier,
                    inv_delta,
                    1 if ood_flagged else 0,
                    payload_digest,
                    prev_hash,
                    entry_hash,
                    recorded_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM dyevat_provenance_chain WHERE seq_no = ?;",
                (next_seq,),
            ).fetchone()
            entry = self._row_to_entry(row)

        self._summary_cache.pop(config_hash, None)
        return entry

    def list_entries(self, limit: int | None = None) -> list[AuditChainEntry]:
        if limit is not None:
            rows = self._store.query_all(
                "SELECT * FROM dyevat_provenance_chain ORDER BY seq_no DESC LIMIT ?;",
                (int(limit),),
            )
            return [self._row_to_entry(r) for r in reversed(rows)]
        rows = self._store.query_all("SELECT * FROM dyevat_provenance_chain ORDER BY seq_no ASC;")
        return [self._row_to_entry(r) for r in rows]

    def verify_chain(self) -> ChainVerificationReport:
        """Walk the entire hash chain from genesis and pinpoint any tampered record."""
        entries = self.list_entries()
        if not entries:
            return ChainVerificationReport(
                valid=True,
                total_entries=0,
                checked_entries=0,
                first_broken_seq=None,
                broken_reason=None,
                head_hash=GENESIS_HASH,
            )

        expected_prev = GENESIS_HASH
        checked = 0
        for idx, entry in enumerate(entries):
            checked += 1
            expected_seq = idx + 1
            if entry.seq_no != expected_seq:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(entries),
                    checked_entries=checked,
                    first_broken_seq=entry.seq_no,
                    broken_reason=f"SEQUENCE_GAP_EXPECTED_{expected_seq}_GOT_{entry.seq_no}",
                    head_hash=entries[-1].entry_hash,
                )
            if entry.prev_hash != expected_prev:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(entries),
                    checked_entries=checked,
                    first_broken_seq=entry.seq_no,
                    broken_reason="PREV_HASH_LINK_MISMATCH",
                    head_hash=entries[-1].entry_hash,
                )
            recomputed = self._compute_entry_hash(
                seq_no=entry.seq_no,
                entry_id=entry.entry_id,
                lot_id=entry.lot_id,
                vat_id=entry.vat_id,
                config_hash=entry.config_hash,
                contract_version=entry.contract_version,
                probe_tier=entry.probe_tier,
                batch_invariance_delta=entry.batch_invariance_delta,
                ood_flagged=entry.ood_flagged,
                payload_digest=entry.payload_digest,
                prev_hash=entry.prev_hash,
                recorded_at=entry.recorded_at,
            )
            if recomputed != entry.entry_hash:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(entries),
                    checked_entries=checked,
                    first_broken_seq=entry.seq_no,
                    broken_reason="ENTRY_HASH_TAMPER_DETECTED",
                    head_hash=entries[-1].entry_hash,
                )
            expected_prev = entry.entry_hash

        return ChainVerificationReport(
            valid=True,
            total_entries=len(entries),
            checked_entries=checked,
            first_broken_seq=None,
            broken_reason=None,
            head_hash=entries[-1].entry_hash,
        )

    def get_config_summary(self, config_hash: str) -> dict[str, Any]:
        cached = self._summary_cache.get(config_hash)
        if cached is not None:
            return dict(cached, cache_hit=True)
        rows = self._store.query_all(
            "SELECT probe_tier, ood_flagged FROM dyevat_provenance_chain WHERE config_hash = ?;",
            (config_hash,),
        )
        tier_counts: dict[str, int] = {}
        ood_count = 0
        for row in rows:
            tier = str(row["probe_tier"])
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
            if int(row["ood_flagged"]) != 0:
                ood_count += 1
        summary = {
            "config_hash": config_hash,
            "total_frames": len(rows),
            "ood_count": ood_count,
            "tier_counts": tier_counts,
            "cache_hit": False,
        }
        self._summary_cache[config_hash] = dict(summary)
        return summary

    def export_snapshot(self, target_path: str | Path) -> SnapshotExportResult:
        entries = self.list_entries()
        report = self.verify_chain()
        payload = {
            "exported_at": utc_now_iso(),
            "active_config_hash": self._active_config_hash,
            "chain_valid": report.valid,
            "head_hash": report.head_hash,
            "entry_count": len(entries),
            "entries": [entry.to_dict() for entry in entries],
        }
        written_path, fallback_used, reasons = atomic_write_json(target_path, payload)
        if not report.valid:
            reasons.append(f"CHAIN_INVALID:{report.broken_reason}")
        return SnapshotExportResult(
            snapshot_path=written_path,
            entry_count=len(entries),
            head_hash=report.head_hash,
            config_hash=self._active_config_hash,
            chain_valid=report.valid,
            fallback_used=fallback_used,
            reason_codes=reasons,
        )
