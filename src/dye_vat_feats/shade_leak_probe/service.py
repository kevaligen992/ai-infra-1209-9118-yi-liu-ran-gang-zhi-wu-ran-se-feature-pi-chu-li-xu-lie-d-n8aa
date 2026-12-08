"""Offline leakage audit, ranking/calibration metrics, PSI drift, and empty-bucket isolation."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Sequence

from dye_vat_feats.shade_leak_probe.contracts import (
    EvalSampleRecord,
    LeakProbeReport,
    ProbeEvalConfig,
    SliceMetricReport,
    SliceStatusCode,
)


def _iso_to_epoch(ts: str) -> float:
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def compute_pr_auc(labels: Sequence[int], probs: Sequence[float]) -> float | None:
    """Compute step-wise Average Precision safely; returns 0.0 for all-negative non-empty slices."""
    if not labels:
        return None
    pos_total = sum(1 for y in labels if y == 1)
    if pos_total == 0:
        return 0.0
    if pos_total == len(labels):
        return 1.0
    paired = sorted(zip(probs, labels), key=lambda item: (-item[0], -item[1]))
    tp = 0
    ap_sum = 0.0
    for rank, (_, y) in enumerate(paired, start=1):
        if y == 1:
            tp += 1
            ap_sum += tp / rank
    return round(ap_sum / pos_total, 8)


def compute_roc_auc(labels: Sequence[int], probs: Sequence[float]) -> float | None:
    """Compute Mann-Whitney U ROC-AUC; returns None if fewer than two classes exist."""
    pos_scores = [p for y, p in zip(labels, probs) if y == 1]
    neg_scores = [p for y, p in zip(labels, probs) if y == 0]
    if not pos_scores or not neg_scores:
        return None
    wins = 0.0
    for p_pos in pos_scores:
        for p_neg in neg_scores:
            if p_pos > p_neg:
                wins += 1.0
            elif p_pos == p_neg:
                wins += 0.5
    return round(wins / (len(pos_scores) * len(neg_scores)), 8)


def compute_brier_and_ece(
    labels: Sequence[int],
    probs: Sequence[float],
    ece_bins: int = 10,
) -> tuple[float | None, float | None]:
    if not labels:
        return None, None
    n = len(labels)
    brier = sum((p - float(y)) ** 2 for y, p in zip(labels, probs)) / n
    ece = 0.0
    for b in range(ece_bins):
        lo = b / ece_bins
        hi = (b + 1) / ece_bins
        bucket = [
            (p, y)
            for y, p in zip(labels, probs)
            if (lo <= p < hi) or (b == ece_bins - 1 and p == 1.0)
        ]
        if not bucket:
            continue
        conf = sum(p for p, _ in bucket) / len(bucket)
        acc = sum(float(y) for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(acc - conf)
    return round(brier, 8), round(ece, 8)


def compute_psi(
    baseline_values: Sequence[float],
    current_values: Sequence[float],
    n_bins: int = 5,
) -> float:
    """Compute Population Stability Index with quantile-like range bins and eps floor."""
    clean_base = [float(x) for x in baseline_values if math.isfinite(x)]
    clean_curr = [float(x) for x in current_values if math.isfinite(x)]
    if len(clean_base) < 2 or not clean_curr:
        return 0.0
    lo = min(clean_base)
    hi = max(clean_base)
    if hi - lo <= 1e-12:
        # Constant baseline: measure fraction of current values departing from baseline constant
        depart = sum(1 for v in clean_curr if abs(v - lo) > 1e-9) / len(clean_curr)
        return round(depart * 2.5, 8)

    edges = [lo + (hi - lo) * (i / n_bins) for i in range(1, n_bins)]
    base_counts = [0] * n_bins
    curr_counts = [0] * n_bins

    def bucket_idx(val: float) -> int:
        for idx, edge in enumerate(edges):
            if val < edge:
                return idx
        return n_bins - 1

    for v in clean_base:
        base_counts[bucket_idx(v)] += 1
    for v in clean_curr:
        curr_counts[bucket_idx(v)] += 1

    eps = 1e-6
    psi = 0.0
    for bc, cc in zip(base_counts, curr_counts):
        bp = max(eps, bc / len(clean_base))
        cp = max(eps, cc / len(clean_curr))
        psi += (cp - bp) * math.log(cp / bp)
    return round(max(0.0, psi), 8)


class ShadeLeakProbe:
    """Evaluates offline slices with safe empty-bucket isolation, PSI drift, and leakage checks."""

    def __init__(self, config: ProbeEvalConfig | None = None) -> None:
        self.config = config or ProbeEvalConfig()

    def _check_leakage(self, records: Sequence[EvalSampleRecord]) -> list[str]:
        leaked: list[str] = []
        for rec in records:
            if rec.used_lab_assay_in_features:
                leaked.append(rec.lot_id)
                continue
            if rec.lab_assay_ts is not None:
                as_of_ep = _iso_to_epoch(rec.as_of_ts)
                assay_ep = _iso_to_epoch(rec.lab_assay_ts)
                # If a lab assay timestamp predates or equals feature assembly and appears in feature_vector
                if assay_ep <= as_of_ep and "finished_delta_e" in rec.feature_vector:
                    leaked.append(rec.lot_id)
        return leaked

    def _slice_missingness(self, slice_records: Sequence[EvalSampleRecord]) -> float:
        if not slice_records:
            return 0.0
        total_slots = 0
        missing_slots = 0
        for rec in slice_records:
            for val in rec.feature_vector.values():
                total_slots += 1
                if val is None or not math.isfinite(val):
                    missing_slots += 1
        if total_slots == 0:
            return 0.0
        return round(missing_slots / total_slots, 8)

    def _slice_psi(
        self,
        slice_records: Sequence[EvalSampleRecord],
        baseline_distribution: dict[str, Sequence[float]],
    ) -> float:
        if not slice_records or not baseline_distribution:
            return 0.0
        max_psi = 0.0
        for feat_name, base_vals in baseline_distribution.items():
            curr_vals = [
                float(rec.feature_vector[feat_name])
                for rec in slice_records
                if feat_name in rec.feature_vector
                and rec.feature_vector[feat_name] is not None
                and math.isfinite(float(rec.feature_vector[feat_name]))
            ]
            if curr_vals:
                psi_val = compute_psi(base_vals, curr_vals, n_bins=self.config.psi_bins)
                max_psi = max(max_psi, psi_val)
        return round(max_psi, 8)

    def evaluate_slice(
        self,
        slice_key: str,
        slice_records: Sequence[EvalSampleRecord],
        baseline_distribution: dict[str, Sequence[float]] | None = None,
    ) -> SliceMetricReport:
        n = len(slice_records)
        if n == 0:
            return SliceMetricReport(
                slice_key=slice_key,
                sample_count=0,
                positive_count=0,
                negative_count=0,
                status_code=SliceStatusCode.EMPTY_BUCKET,
                pr_auc=None,
                roc_auc=None,
                brier_score=None,
                ece=None,
                missingness_rate=0.0,
                psi_drift=0.0,
            )

        labels = [r.label_pass for r in slice_records]
        probs = [r.pred_prob for r in slice_records]
        pos_cnt = sum(1 for y in labels if y == 1)
        neg_cnt = n - pos_cnt

        if pos_cnt == 0:
            status = SliceStatusCode.ALL_NEGATIVE_BUCKET
        elif neg_cnt == 0:
            status = SliceStatusCode.ALL_POSITIVE_BUCKET
        else:
            status = SliceStatusCode.OK

        pr_auc = compute_pr_auc(labels, probs)
        roc_auc = compute_roc_auc(labels, probs)
        brier, ece = compute_brier_and_ece(labels, probs, ece_bins=self.config.ece_bins)
        miss_rate = self._slice_missingness(slice_records)
        psi_val = self._slice_psi(slice_records, baseline_distribution or {})

        return SliceMetricReport(
            slice_key=slice_key,
            sample_count=n,
            positive_count=pos_cnt,
            negative_count=neg_cnt,
            status_code=status,
            pr_auc=pr_auc,
            roc_auc=roc_auc,
            brier_score=brier,
            ece=ece,
            missingness_rate=miss_rate,
            psi_drift=psi_val,
        )

    def evaluate(
        self,
        records: Sequence[EvalSampleRecord],
        expected_slices: Sequence[str] = (),
        baseline_distribution: dict[str, Sequence[float]] | None = None,
    ) -> LeakProbeReport:
        leaked_ids = self._check_leakage(records)
        grouped: dict[str, list[EvalSampleRecord]] = {str(s): [] for s in expected_slices}
        for rec in records:
            grouped.setdefault(rec.vat_id, []).append(rec)

        slice_reports = [
            self.evaluate_slice(key, grouped[key], baseline_distribution)
            for key in sorted(grouped)
        ]

        empty_cnt = sum(1 for s in slice_reports if s.status_code == SliceStatusCode.EMPTY_BUCKET)
        all_neg_cnt = sum(
            1 for s in slice_reports if s.status_code == SliceStatusCode.ALL_NEGATIVE_BUCKET
        )
        all_pos_cnt = sum(
            1 for s in slice_reports if s.status_code == SliceStatusCode.ALL_POSITIVE_BUCKET
        )

        all_labels = [r.label_pass for r in records]
        all_probs = [r.pred_prob for r in records]
        overall_pr = compute_pr_auc(all_labels, all_probs)
        overall_roc = compute_roc_auc(all_labels, all_probs)
        _, overall_ece = compute_brier_and_ece(all_labels, all_probs, ece_bins=self.config.ece_bins)
        max_psi = max((s.psi_drift for s in slice_reports), default=0.0)
        drift_alert = max_psi > self.config.psi_alert_threshold

        reasons: list[str] = []
        if leaked_ids:
            reasons.append("TEMPORAL_ASSAY_LEAKAGE_DETECTED")
        if empty_cnt > 0:
            reasons.append("EMPTY_BUCKET_ISOLATED")
        if all_neg_cnt > 0:
            reasons.append("ALL_NEGATIVE_BUCKET_ISOLATED")
        if drift_alert:
            reasons.append("PSI_DRIFT_ALERT")
        if not reasons:
            reasons.append("OFFLINE_PROBE_CLEAN")

        return LeakProbeReport(
            total_samples=len(records),
            leakage_violations=len(leaked_ids),
            leaked_lot_ids=tuple(leaked_ids),
            empty_bucket_count=empty_cnt,
            all_negative_bucket_count=all_neg_cnt,
            all_positive_bucket_count=all_pos_cnt,
            overall_pr_auc=overall_pr,
            overall_roc_auc=overall_roc,
            overall_ece=overall_ece,
            max_psi_drift=round(max_psi, 8),
            drift_alert=drift_alert,
            slice_reports=tuple(slice_reports),
            reason_codes=reasons,
        )
