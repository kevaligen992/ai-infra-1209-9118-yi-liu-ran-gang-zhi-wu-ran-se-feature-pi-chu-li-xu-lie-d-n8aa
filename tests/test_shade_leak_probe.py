"""Unit tests for shade_leak_probe empty-bucket isolation, PSI drift, and leakage checks."""

import unittest

from dye_vat_feats.shade_leak_probe import (
    EvalSampleRecord,
    ProbeEvalConfig,
    ShadeLeakProbe,
    SliceStatusCode,
)


def _rec(
    lot_id: str,
    vat_id: str,
    label_pass: int,
    pred_prob: float,
    delta_e: float | None = 0.6,
    as_of_ts: str = "2026-12-07T10:00:00Z",
    lab_assay_ts: str | None = "2026-12-07T14:00:00Z",
    used_lab: bool = False,
) -> EvalSampleRecord:
    return EvalSampleRecord(
        lot_id=lot_id,
        vat_id=vat_id,
        fabric_gsm=200.0,
        as_of_ts=as_of_ts,
        lab_assay_ts=lab_assay_ts,
        label_pass=label_pass,
        pred_prob=pred_prob,
        probe_tier="TIER1_LIVE_PROBE",
        feature_vector={"delta_e": delta_e, "finished_delta_e": 0.5} if used_lab else {"delta_e": delta_e},
        used_lab_assay_in_features=used_lab,
    )


class TestShadeLeakProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = ShadeLeakProbe(ProbeEvalConfig(psi_bins=5, ece_bins=5, psi_alert_threshold=0.25))

    def test_empty_bucket_isolated_without_zero_division(self) -> None:
        records = [_rec("L1", "VAT-01", 1, 0.9), _rec("L2", "VAT-01", 0, 0.2)]
        report = self.probe.evaluate(records, expected_slices=["VAT-01", "VAT-EMPTY"])
        self.assertEqual(report.empty_bucket_count, 1)
        by_key = {s.slice_key: s for s in report.slice_reports}
        empty_slice = by_key["VAT-EMPTY"]
        self.assertEqual(empty_slice.status_code, SliceStatusCode.EMPTY_BUCKET)
        self.assertIsNone(empty_slice.pr_auc)
        self.assertIsNone(empty_slice.roc_auc)
        self.assertIn("EMPTY_BUCKET_ISOLATED", report.reason_codes)

    def test_all_negative_bucket_isolated_with_explicit_semantics(self) -> None:
        records = [
            _rec("L1", "VAT-NEG", 0, 0.15),
            _rec("L2", "VAT-NEG", 0, 0.25),
            _rec("L3", "VAT-MIX", 1, 0.85),
            _rec("L4", "VAT-MIX", 0, 0.20),
        ]
        report = self.probe.evaluate(records)
        by_key = {s.slice_key: s for s in report.slice_reports}
        neg_slice = by_key["VAT-NEG"]
        self.assertEqual(neg_slice.status_code, SliceStatusCode.ALL_NEGATIVE_BUCKET)
        self.assertEqual(neg_slice.pr_auc, 0.0)
        self.assertIsNone(neg_slice.roc_auc)
        self.assertIsNotNone(neg_slice.brier_score)
        self.assertIn("ALL_NEGATIVE_BUCKET_ISOLATED", report.reason_codes)

    def test_all_positive_bucket_handled_cleanly(self) -> None:
        records = [_rec("L1", "VAT-POS", 1, 0.9), _rec("L2", "VAT-POS", 1, 0.8)]
        report = self.probe.evaluate(records)
        s = report.slice_reports[0]
        self.assertEqual(s.status_code, SliceStatusCode.ALL_POSITIVE_BUCKET)
        self.assertEqual(s.pr_auc, 1.0)
        self.assertIsNone(s.roc_auc)

    def test_ranking_and_calibration_metrics_exact_on_known_fixture(self) -> None:
        records = [
            _rec("L1", "VAT-01", 1, 0.90),
            _rec("L2", "VAT-01", 1, 0.80),
            _rec("L3", "VAT-01", 0, 0.30),
            _rec("L4", "VAT-01", 0, 0.10),
        ]
        report = self.probe.evaluate(records)
        self.assertEqual(report.overall_pr_auc, 1.0)
        self.assertEqual(report.overall_roc_auc, 1.0)
        self.assertIsNotNone(report.overall_ece)
        self.assertLess(report.overall_ece, 0.2)

    def test_psi_drift_detects_shifted_delta_e_distribution(self) -> None:
        baseline = {"delta_e": [0.45, 0.50, 0.52, 0.55, 0.58, 0.60, 0.62, 0.65]}
        drifted_records = [
            _rec("L1", "VAT-DRIFT", 0, 0.2, delta_e=2.2),
            _rec("L2", "VAT-DRIFT", 0, 0.1, delta_e=2.5),
            _rec("L3", "VAT-DRIFT", 1, 0.7, delta_e=2.8),
        ]
        report = self.probe.evaluate(drifted_records, baseline_distribution=baseline)
        self.assertTrue(report.drift_alert)
        self.assertGreater(report.max_psi_drift, 0.25)
        self.assertIn("PSI_DRIFT_ALERT", report.reason_codes)

    def test_temporal_assay_leakage_and_missingness_detection(self) -> None:
        leaked = _rec(
            "LOT-LEAK",
            "VAT-01",
            1,
            0.99,
            delta_e=None,
            as_of_ts="2026-12-07T10:00:00Z",
            lab_assay_ts="2026-12-07T09:50:00Z",
            used_lab=True,
        )
        clean = _rec("LOT-OK", "VAT-01", 0, 0.20, delta_e=0.7)
        report = self.probe.evaluate([leaked, clean])
        self.assertEqual(report.leakage_violations, 1)
        self.assertEqual(report.leaked_lot_ids, ("LOT-LEAK",))
        self.assertIn("TEMPORAL_ASSAY_LEAKAGE_DETECTED", report.reason_codes)
        self.assertGreater(report.slice_reports[0].missingness_rate, 0.0)


if __name__ == "__main__":
    unittest.main()
