"""Contracts for offline colorfastness leakage audit, PSI drift, and bucket isolation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class SliceStatusCode(str, Enum):
    OK = "OK"
    EMPTY_BUCKET = "EMPTY_BUCKET"
    ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"
    ALL_POSITIVE_BUCKET = "ALL_POSITIVE_BUCKET"


@dataclass(frozen=True)
class ProbeEvalConfig:
    psi_bins: int = 5
    ece_bins: int = 10
    psi_alert_threshold: float = 0.25

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProbeEvalConfig":
        return cls(
            psi_bins=int(raw.get("psi_bins", 5)),
            ece_bins=int(raw.get("ece_bins", 10)),
            psi_alert_threshold=float(raw.get("psi_alert_threshold", 0.25)),
        )


@dataclass(frozen=True)
class EvalSampleRecord:
    lot_id: str
    vat_id: str
    fabric_gsm: float
    as_of_ts: str
    lab_assay_ts: str | None
    label_pass: int
    pred_prob: float
    probe_tier: str
    feature_vector: dict[str, float | None]
    used_lab_assay_in_features: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EvalSampleRecord":
        vec = {
            str(k): (float(v) if v is not None else None)
            for k, v in (raw.get("feature_vector") or {}).items()
        }
        return cls(
            lot_id=str(raw["lot_id"]),
            vat_id=str(raw["vat_id"]),
            fabric_gsm=float(raw.get("fabric_gsm", 200.0)),
            as_of_ts=str(raw["as_of_ts"]),
            lab_assay_ts=str(raw["lab_assay_ts"]) if raw.get("lab_assay_ts") else None,
            label_pass=1 if int(raw["label_pass"]) > 0 else 0,
            pred_prob=min(1.0, max(0.0, float(raw["pred_prob"]))),
            probe_tier=str(raw.get("probe_tier", "TIER1_LIVE_PROBE")),
            feature_vector=vec,
            used_lab_assay_in_features=bool(raw.get("used_lab_assay_in_features", False)),
        )


@dataclass(frozen=True)
class SliceMetricReport:
    slice_key: str
    sample_count: int
    positive_count: int
    negative_count: int
    status_code: SliceStatusCode
    pr_auc: float | None
    roc_auc: float | None
    brier_score: float | None
    ece: float | None
    missingness_rate: float
    psi_drift: float


@dataclass(frozen=True)
class LeakProbeReport:
    total_samples: int
    leakage_violations: int
    leaked_lot_ids: tuple[str, ...]
    empty_bucket_count: int
    all_negative_bucket_count: int
    all_positive_bucket_count: int
    overall_pr_auc: float | None
    overall_roc_auc: float | None
    overall_ece: float | None
    max_psi_drift: float
    drift_alert: bool
    slice_reports: tuple[SliceMetricReport, ...]
    reason_codes: list[str] = field(default_factory=list)
