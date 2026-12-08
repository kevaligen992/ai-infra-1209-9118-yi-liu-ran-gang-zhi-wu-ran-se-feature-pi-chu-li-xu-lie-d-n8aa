"""Unit tests for dyevat_stream_guard point-in-time isolation."""

import random
import unittest

from dye_vat_feats.dyevat_stream_guard import (
    ColorfastnessAssay,
    DyeTelemetryTick,
    DyeVatStreamGuard,
    StreamGuardError,
    TemporalWindowConfig,
)


def _tick(
    lot_id: str = "LOT-101",
    vat_id: str = "VAT-01",
    event_ts: str = "2026-12-07T10:00:00Z",
    ingest_ts: str | None = None,
    temp_c: float = 128.0,
    ph: float = 5.1,
    delta_e: float = 0.55,
) -> DyeTelemetryTick:
    return DyeTelemetryTick(
        lot_id=lot_id,
        vat_id=vat_id,
        fabric_sku="PSJ-185",
        fabric_gsm=185.0,
        event_ts=event_ts,
        ingest_ts=ingest_ts or event_ts,
        bath_temp_c=temp_c,
        bath_ph=ph,
        delta_e=delta_e,
        nozzle_pressure_kpa=160.0,
        liquor_ratio=6.5,
        salt_g_per_l=30.0,
        probe_status="LIVE",
    )


class TestDyeVatStreamGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = DyeVatStreamGuard(TemporalWindowConfig(lookback_sec=3600.0))

    def test_future_telemetry_ticks_excluded_strictly(self) -> None:
        ticks = [
            _tick(event_ts="2026-12-07T09:50:00Z", delta_e=0.60),
            _tick(event_ts="2026-12-07T10:00:00Z", delta_e=0.52),
            _tick(event_ts="2026-12-07T10:05:00Z", delta_e=0.10),
            _tick(event_ts="2026-12-07T09:58:00Z", ingest_ts="2026-12-07T10:02:00Z", delta_e=0.25),
        ]
        frame = self.guard.assemble_point_in_time_frame(
            ticks=ticks,
            assays=[],
            lot_id="LOT-101",
            vat_id="VAT-01",
            as_of_ts="2026-12-07T10:00:00Z",
        )
        self.assertEqual(frame.included_tick_count, 2)
        self.assertEqual(frame.excluded_future_ticks, 2)
        self.assertIn("FUTURE_TELEMETRY_DROPPED", frame.reason_codes)

    def test_modifying_future_lab_assays_never_changes_historical_frame(self) -> None:
        ticks = [
            _tick(event_ts="2026-12-07T09:40:00Z", temp_c=125.0, delta_e=0.62),
            _tick(event_ts="2026-12-07T09:55:00Z", temp_c=128.0, delta_e=0.54),
        ]
        prior_assay = ColorfastnessAssay(
            lot_id="LOT-090",
            assay_ts="2026-12-07T08:00:00Z",
            wash_fastness_grade=4.5,
            rub_fastness_grade=4.0,
            finished_delta_e=0.45,
            pass_flag=True,
        )
        future_a = ColorfastnessAssay(
            lot_id="LOT-102",
            assay_ts="2026-12-07T12:00:00Z",
            wash_fastness_grade=1.0,
            rub_fastness_grade=1.0,
            finished_delta_e=9.9,
            pass_flag=False,
        )
        future_b = ColorfastnessAssay(
            lot_id="LOT-102",
            assay_ts="2026-12-07T12:00:00Z",
            wash_fastness_grade=5.0,
            rub_fastness_grade=5.0,
            finished_delta_e=0.05,
            pass_flag=True,
        )

        f1 = self.guard.assemble_point_in_time_frame(
            ticks=ticks,
            assays=[prior_assay, future_a],
            lot_id="LOT-101",
            vat_id="VAT-01",
            as_of_ts="2026-12-07T10:00:00Z",
        )
        f2 = self.guard.assemble_point_in_time_frame(
            ticks=ticks,
            assays=[prior_assay, future_b],
            lot_id="LOT-101",
            vat_id="VAT-01",
            as_of_ts="2026-12-07T10:00:00Z",
        )
        self.assertEqual(f1.prior_assay_count, 1)
        self.assertEqual(f1, f2)
        self.assertIn("FUTURE_ASSAY_LEAKAGE_BLOCKED", f1.reason_codes)

    def test_same_lot_finished_assay_blocked_even_before_cutoff(self) -> None:
        ticks = [_tick(event_ts="2026-12-07T09:50:00Z")]
        same_lot_assay = ColorfastnessAssay(
            lot_id="LOT-101",
            assay_ts="2026-12-07T09:55:00Z",
            wash_fastness_grade=2.0,
            rub_fastness_grade=2.0,
            finished_delta_e=3.5,
            pass_flag=False,
        )
        frame = self.guard.assemble_point_in_time_frame(
            ticks=ticks,
            assays=[same_lot_assay],
            lot_id="LOT-101",
            vat_id="VAT-01",
            as_of_ts="2026-12-07T10:00:00Z",
        )
        self.assertEqual(frame.prior_assay_count, 0)
        self.assertEqual(frame.excluded_same_lot_assays, 1)
        self.assertIsNone(frame.prior_mean_wash_fastness)
        self.assertIn("TARGET_LOT_ASSAY_BLOCKED", frame.reason_codes)

    def test_timezone_offset_and_utc_z_align_identically(self) -> None:
        tick_z = _tick(event_ts="2026-12-07T10:00:00Z", delta_e=0.55)
        tick_plus8 = _tick(event_ts="2026-12-07T18:00:00+08:00", delta_e=0.55)
        f_z = self.guard.assemble_point_in_time_frame(
            [tick_z], [], "LOT-101", "VAT-01", "2026-12-07T10:05:00Z"
        )
        f_p8 = self.guard.assemble_point_in_time_frame(
            [tick_plus8], [], "LOT-101", "VAT-01", "2026-12-07T18:05:00+08:00"
        )
        self.assertEqual(f_z.as_of_epoch, f_p8.as_of_epoch)
        self.assertEqual(f_z.latest_tick_age_sec, f_p8.latest_tick_age_sec)

    def test_input_permutation_invariance_and_slope_accuracy(self) -> None:
        ordered = [
            _tick(event_ts="2026-12-07T09:50:00Z", temp_c=120.0, ph=5.0, delta_e=0.80),
            _tick(event_ts="2026-12-07T09:55:00Z", temp_c=125.0, ph=5.1, delta_e=0.60),
            _tick(event_ts="2026-12-07T10:00:00Z", temp_c=130.0, ph=5.2, delta_e=0.40),
        ]
        shuffled = list(ordered)
        random.Random(42).shuffle(shuffled)
        f_ord = self.guard.assemble_point_in_time_frame(
            ordered, [], "LOT-101", "VAT-01", "2026-12-07T10:00:00Z"
        )
        f_shuf = self.guard.assemble_point_in_time_frame(
            shuffled, [], "LOT-101", "VAT-01", "2026-12-07T10:00:00Z"
        )
        self.assertEqual(f_ord, f_shuf)
        self.assertAlmostEqual(f_ord.temp_ramp_c_per_min, 1.0, places=5)
        self.assertAlmostEqual(f_ord.delta_e_slope_per_min, -0.04, places=5)

    def test_empty_lot_ticks_and_invalid_timestamp_handling(self) -> None:
        empty_frame = self.guard.assemble_point_in_time_frame(
            ticks=[_tick(lot_id="OTHER-LOT")],
            assays=[],
            lot_id="LOT-MISSING",
            vat_id="VAT-09",
            as_of_ts="2026-12-07T10:00:00Z",
        )
        self.assertEqual(empty_frame.included_tick_count, 0)
        self.assertIsNone(empty_frame.latest_tick_age_sec)
        self.assertIn("NO_ELIGIBLE_CAUSAL_TICKS", empty_frame.reason_codes)

        with self.assertRaises(StreamGuardError):
            self.guard.assemble_point_in_time_frame(
                ticks=[],
                assays=[],
                lot_id="LOT-101",
                vat_id="VAT-01",
                as_of_ts="not-a-timestamp",
            )


if __name__ == "__main__":
    unittest.main()
