"""Contracts for SHA-256 hash-chained provenance records and atomic audit snapshots."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ProvenanceAuditError(RuntimeError):
    """Raised when provenance recording or verification encounters an invariant failure."""


@dataclass(frozen=True)
class AuditChainEntry:
    seq_no: int
    entry_id: str
    lot_id: str
    vat_id: str
    config_hash: str
    contract_version: int
    probe_tier: str
    batch_invariance_delta: float
    ood_flagged: bool
    payload_digest: str
    prev_hash: str
    entry_hash: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "lot_id": self.lot_id,
            "vat_id": self.vat_id,
            "config_hash": self.config_hash,
            "contract_version": self.contract_version,
            "probe_tier": self.probe_tier,
            "batch_invariance_delta": self.batch_invariance_delta,
            "ood_flagged": self.ood_flagged,
            "payload_digest": self.payload_digest,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class ChainVerificationReport:
    valid: bool
    total_entries: int
    checked_entries: int
    first_broken_seq: int | None
    broken_reason: str | None
    head_hash: str


@dataclass(frozen=True)
class SnapshotExportResult:
    snapshot_path: str
    entry_count: int
    head_hash: str
    config_hash: str
    chain_valid: bool
    fallback_used: bool
    reason_codes: list[str] = field(default_factory=list)
