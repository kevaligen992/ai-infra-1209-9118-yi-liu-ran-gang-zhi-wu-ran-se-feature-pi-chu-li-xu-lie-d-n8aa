"""Tests for per-vat Welford isolation so a faulted vat cannot leak stats into neighbours."""

import unittest

from dye_vat_feats.shade_welford_stat import ShadeWelfordEngine, WelfordConfig


class TestWelfordVatIsolation(unittest.TestCase):
    def test_distinct_vats_maintain_independent_accumulators(self) -> None:
        engine = ShadeWelfordEngine(WelfordConfig())
        # VAT-A runs in a tight band around 0.6; VAT-B runs wildly around 20.
        for v in (0.58, 0.60, 0.62, 0.60):
            engine.update_scalar("delta_e", v, vat_id="VAT-A")
        for v in (18.0, 20.0, 22.0, 20.0):
            engine.update_scalar("delta_e", v, vat_id="VAT-B")

        mean_a = engine.get_state("delta_e", vat_id="VAT-A").mean
        mean_b = engine.get_state("delta_e", vat_id="VAT-B").mean
        self.assertAlmostEqual(mean_a, 0.60, places=8)
        self.assertAlmostEqual(mean_b, 20.0, places=8)
        self.assertEqual(set(engine.tracked_scopes), {"VAT-A", "VAT-B"})

    def test_faulted_vat_outlier_does_not_shift_neighbour_normalization(self) -> None:
        engine = ShadeWelfordEngine(WelfordConfig(reference_scale={"delta_e": 1.0}))
        for v in (0.50, 0.52, 0.48, 0.50):
            engine.update_and_normalize_shade("LOT-A", v, 5.1, 128.0, vat_id="VAT-A")
        # Wild faulted readings on VAT-B.
        for v in (5.0, 25.0, 30.0):
            engine.update_and_normalize_shade("LOT-B", v, 12.0, 150.0, vat_id="VAT-B")

        # A normal reading on VAT-A must normalize against VAT-A's own tight stats.
        z_a, zero_var_a, _ = engine.normalize_scalar("delta_e", 0.51, vat_id="VAT-A")
        z_b, _, _ = engine.normalize_scalar("delta_e", 0.51, vat_id="VAT-B")
        self.assertTrue(abs(z_a) < 1.0)
        self.assertNotEqual(round(z_a, 6), round(z_b, 6))

    def test_vat_scope_checkpoint_roundtrip_preserves_isolation(self) -> None:
        engine = ShadeWelfordEngine()
        engine.update_and_normalize_shade("L1", 0.6, 5.1, 128.0, vat_id="VAT-A")
        engine.update_and_normalize_shade("L2", 20.0, 6.0, 90.0, vat_id="VAT-B")
        snap = engine.snapshot_vat_scopes()
        self.assertEqual(set(snap.keys()), {"VAT-A", "VAT-B"})

        restored = ShadeWelfordEngine()
        restored.restore_vat_scopes(snap)
        self.assertAlmostEqual(
            restored.get_state("delta_e", vat_id="VAT-A").mean,
            engine.get_state("delta_e", vat_id="VAT-A").mean,
            places=12,
        )
        self.assertAlmostEqual(
            restored.get_state("delta_e", vat_id="VAT-B").mean,
            engine.get_state("delta_e", vat_id="VAT-B").mean,
            places=12,
        )

    def test_reference_scale_handles_single_sample_cold_start_without_cross_vat_borrow(self) -> None:
        engine = ShadeWelfordEngine(WelfordConfig(reference_scale={"delta_e": 1.0}))
        # One extreme single observation on an isolated cold vat.
        engine.update_scalar("delta_e", 29.5, vat_id="VAT-COLD")
        z, zero_var, _ = engine.normalize_scalar("delta_e", 29.5, vat_id="VAT-COLD")
        self.assertTrue(zero_var)
        self.assertEqual(z, 0.0)  # mean == value; deviation measured relative to own mean only


if __name__ == "__main__":
    unittest.main()
