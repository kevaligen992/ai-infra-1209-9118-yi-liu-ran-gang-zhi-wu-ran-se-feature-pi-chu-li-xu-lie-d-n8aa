"""Unit tests for colorprobe_outage_mux 3-tier spectrophotometer fallback."""

import unittest

from dye_vat_feats.colorprobe_outage_mux import (
    ColorProbeOutageMux,
    FabricGsmBaseline,
    ProbeMuxConfig,
    ProbeTier,
)


def _sample_baselines(cfg_hash: str = "h1") -> list[FabricGsmBaseline]:
    return [
        FabricGsmBaseline("POLY_SPANDEX_JERSEY", 150.0, 210.0, 0.54, 5.1, 128.0, 500, cfg_hash),
        FabricGsmBaseline("COMBED_COTTON_TWILL", 200.0, 280.0, 0.68, 10.8, 62.0, 400, cfg_hash),
    ]


class TestColorProbeOutageMux(unittest.TestCase):
    def test_tier1_live_probe_selected_when_healthy_and_fresh(self) -> None:
        mux = ColorProbeOutageMux(ProbeMuxConfig(max_probe_age_sec=120.0), _sample_baselines(), "h1")
        res = mux.resolve(
            lot_id="LOT-1",
            vat_id="VAT-01",
            fabric_grade="POLY_SPANDEX_JERSEY",
            fabric_gsm=185.0,
            as_of_epoch=1000.0,
            probe_epoch=960.0,
            delta_e=0.52,
            bath_ph=5.12,
            bath_temp_c=128.4,
            probe_status="LIVE",
        )
        self.assertEqual(res.selected_tier, ProbeTier.TIER1_LIVE_PROBE)
        self.assertFalse(res.is_imputed)
        self.assertEqual(res.confidence_weight, 1.0)

    def test_tier2_vessel_window_used_during_probe_offline_or_staleness(self) -> None:
        mux = ColorProbeOutageMux(
            ProbeMuxConfig(max_probe_age_sec=60.0, vessel_window_ttl_sec=600.0),
            _sample_baselines(),
            "h1",
        )
        # Seed healthy observations in VAT-01
        mux.resolve("LOT-0", "VAT-01", "POLY_SPANDEX_JERSEY", 185.0, 900.0, 890.0, 0.50, 5.0, 127.0, "LIVE")
        mux.resolve("LOT-0", "VAT-01", "POLY_SPANDEX_JERSEY", 185.0, 950.0, 945.0, 0.60, 5.2, 129.0, "LIVE")

        # Now probe goes OFFLINE at t=1000
        out = mux.resolve("LOT-1", "VAT-01", "POLY_SPANDEX_JERSEY", 185.0, 1000.0, 995.0, -2.0, 5.2, 129.0, "OFFLINE")
        self.assertEqual(out.selected_tier, ProbeTier.TIER2_VESSEL_WINDOW)
        self.assertTrue(out.is_imputed)
        self.assertGreater(out.delta_e, 0.50)
        self.assertLess(out.delta_e, 0.60)
        self.assertIn("FALLBACK_TIER2_VESSEL_WINDOW", out.reason_codes)

    def test_tier3_gsm_baseline_fallback_when_no_vessel_history(self) -> None:
        mux = ColorProbeOutageMux(ProbeMuxConfig(), _sample_baselines("h1"), "h1")
        out = mux.resolve(
            lot_id="LOT-COLD",
            vat_id="VAT-99",
            fabric_grade="COMBED_COTTON_TWILL",
            fabric_gsm=240.0,
            as_of_epoch=2000.0,
            probe_epoch=None,
            delta_e=None,
            bath_ph=None,
            bath_temp_c=None,
            probe_status="OFFLINE",
            config_hash="h1",
        )
        self.assertEqual(out.selected_tier, ProbeTier.TIER3_GSM_BASELINE)
        self.assertTrue(out.is_imputed)
        self.assertAlmostEqual(out.delta_e, 0.68, places=6)
        self.assertAlmostEqual(out.bath_ph, 10.8, places=6)
        self.assertIn("GSM_EXACT_BUCKET_MATCH", out.reason_codes)

    def test_tier3_nearest_gsm_interpolation_for_unseen_grade_or_weight(self) -> None:
        mux = ColorProbeOutageMux(ProbeMuxConfig(), _sample_baselines("h1"), "h1")
        out = mux.resolve(
            lot_id="LOT-NEW",
            vat_id="VAT-07",
            fabric_grade="BAMBOO_MODAL_KNIT",
            fabric_gsm=175.0,
            as_of_epoch=2000.0,
            probe_epoch=100.0,
            delta_e=0.5,
            bath_ph=7.0,
            bath_temp_c=90.0,
            probe_status="LIVE",
            config_hash="h1",
        )
        self.assertEqual(out.selected_tier, ProbeTier.TIER3_GSM_BASELINE)
        self.assertIn("GSM_CROSS_GRADE_INTERPOLATION", out.reason_codes)
        self.assertAlmostEqual(out.bath_temp_c, 128.0, places=6)

    def test_nan_and_out_of_bounds_readings_trigger_fallback(self) -> None:
        mux = ColorProbeOutageMux(ProbeMuxConfig(), _sample_baselines("h1"), "h1")
        out = mux.resolve(
            lot_id="LOT-DIRTY",
            vat_id="VAT-08",
            fabric_grade="POLY_SPANDEX_JERSEY",
            fabric_gsm=180.0,
            as_of_epoch=2000.0,
            probe_epoch=1990.0,
            delta_e=float("nan"),
            bath_ph=99.0,
            bath_temp_c=128.0,
            probe_status="LIVE",
            config_hash="h1",
        )
        self.assertEqual(out.selected_tier, ProbeTier.TIER3_GSM_BASELINE)
        self.assertIn("DELTA_E_MISSING_OR_NAN", out.reason_codes)
        self.assertIn("PH_OUT_OF_RANGE", out.reason_codes)

    def test_config_hash_invalidation_clears_cached_gsm_baselines(self) -> None:
        mux = ColorProbeOutageMux(ProbeMuxConfig(), _sample_baselines("h1"), "h1")
        first = mux.resolve("LOT-A", "VAT-11", "POLY_SPANDEX_JERSEY", 180.0, 2000.0, None, None, None, None, "OFFLINE", "h1")
        second = mux.resolve("LOT-B", "VAT-12", "POLY_SPANDEX_JERSEY", 180.0, 2000.0, None, None, None, None, "OFFLINE", "h1")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(mux.cached_baseline_count, 1)

        updated = [FabricGsmBaseline("POLY_SPANDEX_JERSEY", 150.0, 210.0, 0.42, 4.9, 131.0, 700, "h2")]
        mux.invalidate_for_config("h2", reason="UPGRADE", updated_baselines=updated)
        self.assertEqual(mux.cached_baseline_count, 0)
        third = mux.resolve("LOT-C", "VAT-13", "POLY_SPANDEX_JERSEY", 180.0, 2000.0, None, None, None, None, "OFFLINE", "h2")
        self.assertFalse(third.cache_hit)
        self.assertAlmostEqual(third.delta_e, 0.42, places=6)


if __name__ == "__main__":
    unittest.main()
