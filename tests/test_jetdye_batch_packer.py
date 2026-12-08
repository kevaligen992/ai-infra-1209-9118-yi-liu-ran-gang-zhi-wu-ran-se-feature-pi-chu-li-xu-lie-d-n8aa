"""Unit tests for jetdye_batch_packer batch invariance, calibration, and Helmholtz OOD."""

import math
import unittest

from dye_vat_feats.jetdye_batch_packer import (
    BatchPackerConfig,
    FeatureSequenceSample,
    JetDyeBatchPacker,
)
from dye_vat_feats.jetdye_batch_packer.service import stable_logsumexp, stable_softmax


class TestJetDyeBatchPacker(unittest.TestCase):
    def setUp(self) -> None:
        self.packer = JetDyeBatchPacker(BatchPackerConfig())

    def test_batch_invariance_single_vs_mixed_padded_batch(self) -> None:
        short_sample = FeatureSequenceSample.from_lists(
            "LOT-S", "VAT-01", [[0.1, -0.2, 0.3, 0.1, 0.0, -0.1]]
        )
        mid_sample = FeatureSequenceSample.from_lists(
            "LOT-M",
            "VAT-02",
            [
                [0.2, 0.1, -0.1, 0.2, 0.3, 0.0],
                [0.4, 0.2, 0.1, 0.2, 0.3, 0.1],
                [0.3, 0.0, 0.2, 0.1, 0.2, 0.2],
            ],
        )
        long_sample = FeatureSequenceSample.from_lists(
            "LOT-L",
            "VAT-03",
            [[0.05 * t, -0.02 * t, 0.03 * t, 0.1, -0.1, 0.05] for t in range(1, 9)],
        )

        batched = self.packer.pack_and_score([short_sample, mid_sample, long_sample])
        single_s = self.packer.pack_and_score([short_sample])
        single_m = self.packer.pack_and_score([mid_sample])
        single_l = self.packer.pack_and_score([long_sample])

        self.assertEqual(batched.max_seq_len, 8)
        self.assertLess(abs(batched.sample_probabilities[0] - single_s.sample_probabilities[0]), 1e-9)
        self.assertLess(abs(batched.sample_probabilities[1] - single_m.sample_probabilities[0]), 1e-9)
        self.assertLess(abs(batched.sample_probabilities[2] - single_l.sample_probabilities[0]), 1e-9)
        self.assertLess(abs(batched.free_energies[0] - single_s.free_energies[0]), 1e-9)

    def test_empty_step_sequence_isolated_safely(self) -> None:
        empty_seq = FeatureSequenceSample.from_lists("LOT-EMPTY", "VAT-01", [])
        normal_seq = FeatureSequenceSample.from_lists("LOT-OK", "VAT-02", [[0.2, 0.1, 0.1, 0.0, 0.0, 0.0]])
        out = self.packer.pack_and_score([empty_seq, normal_seq])
        self.assertTrue(math.isfinite(out.sample_probabilities[0]))
        self.assertTrue(out.ood_flags[0])
        self.assertIn("ALL_MASKED_EMPTY_SEQUENCE", out.reason_codes[0])

    def test_extreme_logits_softmax_and_logsumexp_stability(self) -> None:
        lse = stable_logsumexp([500.0, -500.0, 498.0])
        self.assertTrue(math.isfinite(lse))
        self.assertGreater(lse, 500.0)
        probs = stable_softmax([500.0, -500.0], temperature=1.0)
        self.assertAlmostEqual(probs[0], 1.0, places=9)
        self.assertAlmostEqual(probs[1], 0.0, places=9)

    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        # Overconfident synthetic logits where temperature > 1 improves calibration ECE
        logit_pairs = [
            (4.5, 0.0),
            (4.2, 0.0),
            (3.8, 0.0),
            (0.0, 4.1),
            (0.0, 3.9),
            (3.5, 0.0),
            (2.8, 0.0),
            (0.0, 3.4),
        ]
        labels = [1, 1, 0, 0, 0, 1, 0, 1]
        report = self.packer.fit_temperature_scaling(logit_pairs, labels)
        self.assertGreater(report.fitted_temperature, 1.0)
        self.assertLess(report.after_ece, report.before_ece)
        self.assertLessEqual(report.after_nll, report.before_nll)

    def test_helmholtz_free_energy_rejects_ood_and_accepts_in_dist(self) -> None:
        in_dist = FeatureSequenceSample.from_lists(
            "LOT-IN", "VAT-01", [[0.3, -0.2, 0.2, 0.1, 0.1, 0.1]]
        )
        ood_sample = FeatureSequenceSample.from_lists(
            "LOT-OOD", "VAT-02", [[9.5, 7.2, 8.1, 3.0, 4.0, 5.0]]
        )
        out = self.packer.pack_and_score([in_dist, ood_sample])
        self.assertFalse(out.ood_flags[0])
        self.assertTrue(out.ood_flags[1])
        self.assertGreater(out.free_energies[1], out.free_energies[0])
        self.assertIn("HELMHOLTZ_OOD_REJECTED", out.reason_codes[1])

    def test_sample_order_shuffling_preserves_per_lot_outputs(self) -> None:
        a = FeatureSequenceSample.from_lists("LOT-A", "VAT-01", [[0.1, 0.2, 0.0, 0.3, -0.1, 0.2]])
        b = FeatureSequenceSample.from_lists("LOT-B", "VAT-02", [[0.4, -0.1, 0.2, 0.0, 0.1, 0.1], [0.2, 0.1, 0.3, 0.1, 0.0, 0.2]])
        out_ab = self.packer.pack_and_score([a, b])
        out_ba = self.packer.pack_and_score([b, a])
        self.assertAlmostEqual(out_ab.sample_probabilities[0], out_ba.sample_probabilities[1], places=12)
        self.assertAlmostEqual(out_ab.sample_probabilities[1], out_ba.sample_probabilities[0], places=12)


if __name__ == "__main__":
    unittest.main()
