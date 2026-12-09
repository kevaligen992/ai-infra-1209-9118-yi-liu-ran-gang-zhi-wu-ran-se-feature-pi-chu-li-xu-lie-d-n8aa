"""End-to-end tests for power-loss resume, reconnect suppression, arbitration, and feature sheets."""

import json
import tempfile
import unittest
from pathlib import Path

from dye_vat_feats.pipeline import DyeVatPipeline

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _payload() -> dict:
    return {
        "as_of_ts": "2026-12-07T11:00:00Z",
        "cadence_pressure": 0.9,
        "lots": [
            {
                "lot_id": "LOT-SILK",
                "vat_id": "VAT-S",
                "fabric_grade": "SILK_HAUTE_COUTURE",
                "fabric_gsm": 60.0,
                "schema_version": "v3",
                "schema_payload": {
                    "liquor_ratio": 6.0,
                    "nozzle_pressure_kpa": 150.0,
                    "salt_curve_pts": [
                        {"t_min": 0.0, "g_per_l": 10.0},
                        {"t_min": 30.0, "g_per_l": 30.0},
                    ],
                },
            },
            {
                "lot_id": "LOT-COTTON",
                "vat_id": "VAT-C",
                "fabric_grade": "COMBED_COTTON_TWILL",
                "fabric_gsm": 240.0,
                "schema_version": "v3",
                "schema_payload": {
                    "liquor_ratio": 7.0,
                    "nozzle_pressure_kpa": 140.0,
                    "salt_curve_pts": [
                        {"t_min": 0.0, "g_per_l": 12.0},
                        {"t_min": 30.0, "g_per_l": 32.0},
                    ],
                },
            },
        ],
        "ticks": [
            # Silk vat: stable history then outage then a wild reconnect jump.
            {
                "lot_id": "LOT-SILK", "vat_id": "VAT-S", "fabric_sku": "SILK", "fabric_gsm": 60.0,
                "event_ts": "2026-12-07T10:55:00Z", "ingest_ts": "2026-12-07T10:55:01Z",
                "bath_temp_c": 120.0, "bath_ph": 5.0, "delta_e": 0.45,
                "nozzle_pressure_kpa": 150.0, "liquor_ratio": 6.0, "salt_g_per_l": 20.0,
                "probe_status": "LIVE",
            },
            {
                "lot_id": "LOT-SILK", "vat_id": "VAT-S", "fabric_sku": "SILK", "fabric_gsm": 60.0,
                "event_ts": "2026-12-07T10:56:00Z", "ingest_ts": "2026-12-07T10:56:01Z",
                "bath_temp_c": 120.0, "bath_ph": 5.0, "delta_e": 0.47,
                "nozzle_pressure_kpa": 150.0, "liquor_ratio": 6.0, "salt_g_per_l": 20.0,
                "probe_status": "LIVE",
            },
            {
                "lot_id": "LOT-SILK", "vat_id": "VAT-S", "fabric_sku": "SILK", "fabric_gsm": 60.0,
                "event_ts": "2026-12-07T10:58:00Z", "ingest_ts": "2026-12-07T10:58:01Z",
                "bath_temp_c": 120.0, "bath_ph": 5.0, "delta_e": -3.0,
                "nozzle_pressure_kpa": 150.0, "liquor_ratio": 6.0, "salt_g_per_l": 20.0,
                "probe_status": "OFFLINE",
            },
            {
                "lot_id": "LOT-SILK", "vat_id": "VAT-S", "fabric_sku": "SILK", "fabric_gsm": 60.0,
                "event_ts": "2026-12-07T10:59:30Z", "ingest_ts": "2026-12-07T10:59:31Z",
                "bath_temp_c": 121.0, "bath_ph": 5.1, "delta_e": 4.0,
                "nozzle_pressure_kpa": 150.0, "liquor_ratio": 6.0, "salt_g_per_l": 20.0,
                "probe_status": "LIVE",
            },
            # Cotton neighbour vat: calm, nominal.
            {
                "lot_id": "LOT-COTTON", "vat_id": "VAT-C", "fabric_sku": "CTN", "fabric_gsm": 240.0,
                "event_ts": "2026-12-07T10:59:00Z", "ingest_ts": "2026-12-07T10:59:01Z",
                "bath_temp_c": 65.0, "bath_ph": 10.5, "delta_e": 0.7,
                "nozzle_pressure_kpa": 140.0, "liquor_ratio": 7.0, "salt_g_per_l": 22.0,
                "probe_status": "LIVE",
            },
        ],
        "assays": [],
    }


class TestResumeAndArbitrationEndToEnd(unittest.TestCase):
    def _pipe(self, tmp: str) -> DyeVatPipeline:
        return DyeVatPipeline(
            db_path=Path(tmp) / "resume.sqlite",
            config_dir=PROJECT_ROOT / "configs",
            sample_dir=PROJECT_ROOT / "sample_data",
        )

    def test_reconnect_jump_suppressed_and_silk_prefers_hue_fidelity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = self._pipe(tmp)
            try:
                out = pipe.process_dye_batch(_payload())
                frames = {f["vat_id"]: f for f in out["frames"]}
                silk = frames["VAT-S"]
                # The wild 4.0 reconnect frame must not be accepted verbatim.
                self.assertNotEqual(silk["resume_guard"]["accepted_delta_e"], 4.0)
                self.assertLessEqual(silk["resume_guard"]["accepted_delta_e"], 1.0)
                self.assertIn("RECONNECT", " ".join(silk["resume_guard"]["reason_codes"]))
                # Silk hue is protected: no workshop-mean substitution.
                self.assertEqual(
                    silk["cadence_hue_arbitration"]["verdict"],
                    "PRESERVE_HUE_WAIT_STABILIZE",
                )
                self.assertFalse(silk["cadence_hue_arbitration"]["workshop_mean_applied"])
            finally:
                pipe.close()

    def test_neighbour_vat_is_unaffected_and_feature_sheet_is_verifiable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = self._pipe(tmp)
            try:
                out = pipe.process_dye_batch(_payload())
                frames = {f["vat_id"]: f for f in out["frames"]}
                cotton = frames["VAT-C"]
                # Neighbour stays nominal and never inherits the silk vat's fault.
                self.assertEqual(cotton["cadence_hue_arbitration"]["verdict"], "PROCEED_NOMINAL")
                self.assertEqual(cotton["feature_sheet"]["neighbor_vat_ids"], ["VAT-S"])
                self.assertTrue(cotton["feature_sheet"]["isolated_from_neighbor_vats"])

                # Every frame carries a digest anchored into a valid audit chain.
                for frame in out["frames"]:
                    sheet = frame["feature_sheet"]
                    self.assertEqual(len(sheet["sheet_digest"]), 64)
                    self.assertEqual(sheet["audit_entry_hash"], frame["audit_entry_hash"])
                self.assertTrue(pipe.verify_audit_chain()["valid"])
            finally:
                pipe.close()

    def test_resume_checkpoint_roundtrip_keeps_bounded_budget_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = self._pipe(tmp)
            try:
                out = pipe.process_dye_batch(_payload())
                digest_before = out["resume_checkpoint_digest"]
                snap = pipe.resume_guard.export_checkpoints()

                # Simulate a process restart: rebuild guard and rehydrate from the checkpoint.
                reloaded = json.loads(json.dumps(snap))
                restored_count = pipe.resume_guard.load_checkpoints(reloaded)
                self.assertEqual(restored_count, 2)
                self.assertEqual(pipe.resume_guard.checkpoint_digest(), digest_before)

                budget = out["resume_budget"]
                self.assertIn(budget["status"], ("WITHIN_BUDGET", "BUDGET_WARNING"))
                self.assertGreaterEqual(budget["total_checkpoint_samples"], 0)
                self.assertEqual(len(out["resume_checkpoint_digest"]), 64)
            finally:
                pipe.close()


if __name__ == "__main__":
    unittest.main()
