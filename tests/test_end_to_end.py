"""End-to-end integration tests covering pipeline, CLI, HTTP API, invalidation, and fallbacks."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from dye_vat_feats.pipeline import DyeVatPipeline
from dye_vat_feats.server import DyeVatHttpApp

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestEndToEndDyeVatFeats(unittest.TestCase):
    def test_demo_pipeline_processes_multi_gen_schemas_and_verifies_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "demo.sqlite"
            pipe = DyeVatPipeline(
                db_path=db_path,
                config_dir=PROJECT_ROOT / "configs",
                sample_dir=PROJECT_ROOT / "sample_data",
            )
            try:
                out = pipe.run_demo()
                batch = out["batch"]
                self.assertEqual(len(batch["frames"]), 3)
                self.assertLess(batch["max_batch_invariance_delta"], 1e-6)
                self.assertTrue(out["audit_chain"]["valid"])
                self.assertEqual(out["audit_chain"]["checked_entries"], 3)
                # Ensure future telemetry and future assays in dyevat_batch_stream.json were blocked
                lot1_guard = batch["frames"][0]["temporal_guard"]
                self.assertEqual(lot1_guard["excluded_future_ticks"], 1)
                self.assertEqual(lot1_guard["excluded_same_lot_assays"], 1)
            finally:
                pipe.close()

    def test_degraded_demo_exercises_outages_ood_and_empty_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DyeVatPipeline(
                db_path=Path(tmp) / "degraded.sqlite",
                config_dir=PROJECT_ROOT / "configs",
                sample_dir=PROJECT_ROOT / "sample_data",
            )
            try:
                out = pipe.run_degraded_demo()
                frames = {f["lot_id"]: f for f in out["dirty_batch"]["frames"]}
                self.assertEqual(frames["LOT-202612-D01"]["probe_mux"]["selected_tier"], "TIER2_VESSEL_WINDOW")
                self.assertEqual(frames["LOT-202612-D02"]["probe_mux"]["selected_tier"], "TIER3_GSM_BASELINE")
                self.assertTrue(frames["LOT-202612-D03-OOD"]["batch_scoring"]["ood_flagged"])

                probe = out["offline_probe"]
                self.assertEqual(probe["empty_bucket_count"], 1)
                self.assertEqual(probe["all_negative_bucket_count"], 1)
                self.assertTrue(out["audit_chain"]["valid"])
            finally:
                pipe.close()

    def test_contract_upgrade_broadcasts_invalidation_to_three_downstream_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DyeVatPipeline(
                db_path=Path(tmp) / "broadcast.sqlite",
                config_dir=PROJECT_ROOT / "configs",
                sample_dir=PROJECT_ROOT / "sample_data",
            )
            try:
                # Warm up caches in schema_bridge, probe_mux, and feat_audit
                pipe.run_demo()
                pipe.resolve_single_probe(
                    {
                        "lot_id": "LOT-COLD",
                        "vat_id": "VAT-99",
                        "fabric_grade": "POLY_SPANDEX_JERSEY",
                        "fabric_gsm": 185.0,
                        "as_of_ts": "2026-12-07T11:00:00Z",
                        "probe_status": "OFFLINE",
                    }
                )
                v1_hash = pipe.get_active_contract()["config_hash"]
                pipe.audit.get_config_summary(v1_hash)
                self.assertGreater(pipe.schema_bridge.cached_entry_count, 0)
                self.assertGreater(pipe.probe_mux.cached_baseline_count, 0)
                self.assertGreater(pipe.audit.cached_summary_count, 0)

                new_policy = dict(pipe.get_active_contract()["policy_payload"])
                new_policy["liquor_bins"] = {
                    "edges": [5.0, 7.5, 10.0],
                    "labels": ["TIGHT", "BALANCED", "LOOSE", "EXCESS"],
                }
                up = pipe.upgrade_contract(
                    expected_version=1,
                    schema_generation="v3",
                    policy_payload=new_policy,
                    actor="shift-supervisor",
                )
                new_hash = up["contract"]["config_hash"]
                self.assertNotEqual(v1_hash, new_hash)
                self.assertEqual(pipe.schema_bridge.cached_entry_count, 0)
                self.assertEqual(pipe.probe_mux.cached_baseline_count, 0)
                self.assertEqual(pipe.audit.cached_summary_count, 0)
                self.assertEqual(pipe.schema_bridge.active_config_hash, new_hash)
                self.assertEqual(pipe.probe_mux.active_config_hash, new_hash)
                self.assertEqual(pipe.audit.active_config_hash, new_hash)
            finally:
                pipe.close()

    def test_http_app_dispatch_routes_and_optimistic_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = DyeVatHttpApp(
                db_path=Path(tmp) / "http.sqlite",
                config_dir=PROJECT_ROOT / "configs",
                sample_dir=PROJECT_ROOT / "sample_data",
            )
            try:
                st, health = app.dispatch("GET", "/healthz")
                self.assertEqual(st, 200)
                self.assertEqual(health["status"], "ok")

                st, routes = app.dispatch("GET", "/routes")
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(routes["routes"]), 8)
                route_paths = {r["path"] for r in routes["routes"]}
                for new_route in (
                    "/api/resume/checkpoint",
                    "/api/resume/restore",
                    "/api/cadence-hue/arbitrate",
                ):
                    self.assertIn(new_route, route_paths)

                batch_payload = json.loads((PROJECT_ROOT / "sample_data/dyevat_batch_stream.json").read_text(encoding="utf-8"))
                st, assembled = app.dispatch("POST", "/api/dyeframe/assemble", batch_payload)
                self.assertEqual(st, 200)
                self.assertEqual(len(assembled["frames"]), 3)

                st, active = app.dispatch("GET", "/api/vat-contracts/active")
                self.assertEqual(st, 200)
                new_policy = dict(active["policy_payload"])
                new_policy["salt_curve_knots"] = [0.0, 20.0, 40.0, 60.0]

                st, up = app.dispatch(
                    "POST",
                    "/api/vat-contracts/upgrade",
                    {"expected_version": 1, "schema_generation": "v3", "policy_payload": new_policy},
                )
                self.assertEqual(st, 200)
                self.assertEqual(up["contract"]["version"], 2)

                st, conflict = app.dispatch(
                    "POST",
                    "/api/vat-contracts/upgrade",
                    {"expected_version": 1, "schema_generation": "v3", "policy_payload": new_policy},
                )
                self.assertEqual(st, 409)
                self.assertEqual(conflict["error"], "STALE_CONTRACT_VERSION")

                st, rb = app.dispatch(
                    "POST",
                    "/api/vat-contracts/rollback",
                    {"target_version": 1, "expected_version": 2},
                )
                self.assertEqual(st, 200)
                self.assertEqual(rb["contract"]["version"], 3)

                st, ver = app.dispatch("GET", "/api/provenance/verify")
                self.assertEqual(st, 200)
                self.assertTrue(ver["valid"])

                st, arb = app.dispatch(
                    "POST",
                    "/api/cadence-hue/arbitrate",
                    {
                        "vat_id": "VAT-S",
                        "lot_id": "LOT-S",
                        "fabric_grade": "SILK_HAUTE_COUTURE",
                        "observed_delta_e": 1.4,
                        "confidence_weight": 0.4,
                        "imputed_step_ratio": 0.6,
                        "probe_tier": "TIER2_VESSEL_WINDOW",
                        "cadence_pressure": 0.95,
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(arb["verdict"], "PRESERVE_HUE_WAIT_STABILIZE")
                self.assertFalse(arb["workshop_mean_applied"])

                st, ckpt = app.dispatch("GET", "/api/resume/checkpoint")
                self.assertEqual(st, 200)
                self.assertEqual(len(ckpt["checkpoint_digest"]), 64)
            finally:
                app.close()

    def test_cli_demo_and_degraded_subprocesses_succeed(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        for subcmd in ("demo", "degraded"):
            proc = subprocess.run(
                [sys.executable, "-m", "dye_vat_feats.cli", subcmd],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["mode"], subcmd)

    def test_unwritable_db_path_blocker_file_falls_back_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker_file = Path(tmp) / "blocker_file"
            blocker_file.write_text("not-a-directory", encoding="utf-8")
            unwritable_db = blocker_file / "nested.sqlite"

            pipe = DyeVatPipeline(
                db_path=unwritable_db,
                config_dir=PROJECT_ROOT / "configs",
                sample_dir=PROJECT_ROOT / "sample_data",
            )
            try:
                self.assertTrue(pipe.store.degraded_memory_fallback)
                self.assertEqual(pipe.store.effective_path, ":memory:")
                demo_out = pipe.run_demo()
                self.assertEqual(len(demo_out["batch"]["frames"]), 3)
                self.assertTrue(demo_out["audit_chain"]["valid"])
                self.assertTrue(demo_out["batch"]["degraded_memory_fallback"])
            finally:
                pipe.close()


if __name__ == "__main__":
    unittest.main()
