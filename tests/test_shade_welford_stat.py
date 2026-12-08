"""Unit tests for shade_welford_stat online stability and zero-variance protection."""

import math
import unittest

from dye_vat_feats.shade_welford_stat import ShadeWelfordEngine, WelfordConfig, WelfordStatError


class TestShadeWelfordStat(unittest.TestCase):
    def test_large_offset_1e5_matches_decimal_reference_without_cancellation(self) -> None:
        engine = ShadeWelfordEngine(WelfordConfig(eps=1e-8, ddof=0))
        values = [1e5 + (i - 50) * 1e-4 for i in range(101)]
        engine.update_batch("bath_temp_c", values)
        ref_var = engine.compute_decimal_reference_variance(values, ddof=0)
        welford_var = engine.variance_of("bath_temp_c")
        self.assertGreater(welford_var, 0.0)
        self.assertAlmostEqual(welford_var, ref_var, delta=1e-10)
        self.assertTrue(math.isfinite(engine.std_of("bath_temp_c")))

    def test_zero_variance_constant_stream_never_divides_by_zero(self) -> None:
        engine = ShadeWelfordEngine(WelfordConfig(eps=1e-8))
        out = None
        for idx in range(5):
            out = engine.update_and_normalize_shade(
                lot_id=f"LOT-{idx}",
                delta_e=0.65,
                bath_ph=5.2,
                bath_temp_c=130.0,
            )
        assert out is not None
        self.assertEqual(out.z_delta_e, 0.0)
        self.assertEqual(out.z_bath_ph, 0.0)
        self.assertEqual(out.z_bath_temp_c, 0.0)
        self.assertTrue(all(out.zero_var_flags.values()))
        self.assertIn("ZERO_VARIANCE_CLAMPED:delta_e", out.reason_codes)

    def test_single_observation_and_ddof_one_safe(self) -> None:
        engine = ShadeWelfordEngine(WelfordConfig(eps=1e-6, ddof=1))
        out = engine.update_and_normalize_shade("LOT-SINGLE", 0.55, 6.0, 98.0)
        self.assertEqual(out.variances["delta_e"], 0.0)
        self.assertEqual(out.z_delta_e, 0.0)
        self.assertTrue(math.isfinite(out.z_bath_temp_c))

    def test_chan_parallel_merge_matches_single_pass_full_stream(self) -> None:
        values = [100000.0 + ((i * 17) % 13) * 0.005 for i in range(40)]
        full = ShadeWelfordEngine()
        full.update_batch("delta_e", values)

        left = ShadeWelfordEngine()
        left.update_batch("delta_e", values[:17])
        right = ShadeWelfordEngine()
        right.update_batch("delta_e", values[17:])

        merged = ShadeWelfordEngine.merge_states(left.get_state("delta_e"), right.get_state("delta_e"))
        self.assertEqual(merged.count, full.get_state("delta_e").count)
        self.assertAlmostEqual(merged.mean, full.get_state("delta_e").mean, places=10)
        self.assertAlmostEqual(merged.m2, full.get_state("delta_e").m2, places=10)

    def test_snapshot_and_restore_roundtrip(self) -> None:
        engine = ShadeWelfordEngine()
        engine.update_and_normalize_shade("LOT-A", 0.5, 5.0, 120.0)
        engine.update_and_normalize_shade("LOT-B", 0.9, 5.4, 130.0)
        snap = engine.snapshot_state()

        restored = ShadeWelfordEngine()
        restored.restore_state(snap)
        self.assertAlmostEqual(restored.variance_of("delta_e"), engine.variance_of("delta_e"), places=12)
        self.assertAlmostEqual(restored.get_state("bath_ph").mean, engine.get_state("bath_ph").mean, places=12)

    def test_outlier_z_clipping_and_non_finite_rejection(self) -> None:
        engine = ShadeWelfordEngine(WelfordConfig(eps=1e-8, clip_z=5.0))
        for val in [0.50, 0.52, 0.49, 0.51, 0.50]:
            engine.update_scalar("delta_e", val)
        z_out, _, clipped = engine.normalize_scalar("delta_e", 50.0)
        self.assertTrue(clipped)
        self.assertEqual(z_out, 5.0)
        with self.assertRaises(WelfordStatError):
            engine.update_scalar("delta_e", float("nan"))


if __name__ == "__main__":
    unittest.main()
