"""Unit tests for liquor_schema_bridge cross-generation conversion, DAG cycle checks, and caching."""

import unittest

from dye_vat_feats.liquor_schema_bridge import (
    LiquorSchemaBridge,
    SchemaBridgeSpec,
    SchemaContractError,
    SchemaCycleError,
)


def _make_spec(config_hash: str = "hash_v1", dag: dict | None = None) -> SchemaBridgeSpec:
    return SchemaBridgeSpec.from_policy(
        contract_version=1,
        config_hash=config_hash,
        policy_payload={
            "liquor_bins": {
                "edges": [4.5, 6.0, 8.5, 12.0],
                "labels": ["ULTRA_LOW_LR", "LOW_LR", "STANDARD_LR", "HIGH_LR", "EXCESS_LR"],
            },
            "pressure_bins": {
                "edges": [80.0, 140.0, 210.0],
                "labels": ["GENTLE_JET", "MEDIUM_JET", "HIGH_SHEAR_JET", "OVER_PRESSURE"],
            },
            "salt_curve_knots": [0.0, 20.0, 40.0],
            "transform_dag": dag
            or {
                "liquor_norm": [],
                "pressure_norm": [],
                "salt_auc": ["liquor_norm"],
                "dye_intensity_idx": ["liquor_norm", "pressure_norm", "salt_auc"],
            },
        },
    )


class TestLiquorSchemaBridge(unittest.TestCase):
    def test_v1_payload_bridges_accurately_to_canonical_v3(self) -> None:
        bridge = LiquorSchemaBridge(_make_spec())
        res = bridge.transform(
            lot_id="LOT-V1",
            source_version="v1",
            payload={
                "bath_volume_l": 2400.0,
                "fabric_dry_kg": 300.0,
                "pump_head_bar": 1.6,
                "salt_dosage_kg": 48.0,
            },
        )
        self.assertEqual(res.target_version, "v3")
        self.assertAlmostEqual(res.liquor_ratio, 8.0, places=6)
        self.assertEqual(res.liquor_bin, "STANDARD_LR")
        self.assertAlmostEqual(res.nozzle_pressure_kpa, 160.0, places=6)
        self.assertEqual(res.pressure_bin, "HIGH_SHEAR_JET")
        self.assertAlmostEqual(res.salt_peak_g_per_l, 20.0, places=6)
        self.assertIn("BRIDGED_FROM_V1", res.reason_codes)

    def test_v2_payload_bridges_lr_pct_and_salt_stages(self) -> None:
        bridge = LiquorSchemaBridge(_make_spec())
        res = bridge.transform(
            lot_id="LOT-V2",
            source_version="v2",
            payload={
                "lr_ratio_pct": 550.0,
                "jet_dp_kpa": 120.0,
                "salt_stages": [[0.0, 10.0], [10.0, 30.0], [20.0, 30.0]],
            },
        )
        self.assertAlmostEqual(res.liquor_ratio, 5.5, places=6)
        self.assertEqual(res.liquor_bin, "LOW_LR")
        self.assertEqual(res.pressure_bin, "MEDIUM_JET")
        self.assertAlmostEqual(res.salt_curve_auc, 500.0, places=6)
        self.assertIn("BRIDGED_FROM_V2", res.reason_codes)

    def test_v3_canonical_and_physical_validation(self) -> None:
        bridge = LiquorSchemaBridge(_make_spec())
        res = bridge.transform(
            lot_id="LOT-V3",
            source_version="v3",
            payload={
                "liquor_ratio": 4.2,
                "nozzle_pressure_kpa": 225.0,
                "salt_curve_pts": [{"t_min": 0.0, "g_per_l": 15.0}, {"t_min": 20.0, "g_per_l": 45.0}],
            },
        )
        self.assertEqual(res.liquor_bin, "ULTRA_LOW_LR")
        self.assertEqual(res.pressure_bin, "OVER_PRESSURE")
        with self.assertRaises(SchemaContractError):
            bridge.transform(
                lot_id="LOT-BAD",
                source_version="v1",
                payload={"bath_volume_l": 100.0, "fabric_dry_kg": 0.0, "pump_head_bar": 1.0, "salt_dosage_kg": 5.0},
            )

    def test_dag_cycle_detection_rejects_self_and_multi_node_loops(self) -> None:
        cyclic_spec = _make_spec(
            dag={
                "liquor_norm": ["dye_intensity_idx"],
                "pressure_norm": [],
                "salt_auc": ["liquor_norm"],
                "dye_intensity_idx": ["salt_auc"],
            }
        )
        bridge = LiquorSchemaBridge(cyclic_spec)
        with self.assertRaises(SchemaCycleError) as ctx:
            bridge.transform(
                lot_id="LOT-CYC",
                source_version="v3",
                payload={"liquor_ratio": 6.5, "nozzle_pressure_kpa": 150.0, "salt_curve_pts": [{"t_min": 0.0, "g_per_l": 20.0}]},
            )
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 2)
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_cache_hit_and_config_hash_invalidation(self) -> None:
        spec1 = _make_spec(config_hash="hash_v1")
        bridge = LiquorSchemaBridge(spec1)
        payload = {
            "liquor_ratio": 7.0,
            "nozzle_pressure_kpa": 150.0,
            "salt_curve_pts": [{"t_min": 0.0, "g_per_l": 20.0}],
        }
        first = bridge.transform("LOT-C", "v3", payload, spec=spec1)
        second = bridge.transform("LOT-C", "v3", payload, spec=spec1)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(bridge.cached_entry_count, 1)

        spec2 = SchemaBridgeSpec.from_policy(
            contract_version=2,
            config_hash="hash_v2",
            policy_payload={
                "liquor_bins": {"edges": [7.5], "labels": ["TIGHT_LR", "WIDE_LR"]},
                "pressure_bins": {"edges": [140.0], "labels": ["LOW_P", "HIGH_P"]},
                "salt_curve_knots": [0.0, 30.0],
                "transform_dag": spec1.transform_dag,
            },
        )
        third = bridge.transform("LOT-C", "v3", payload, spec=spec2)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.liquor_bin, "TIGHT_LR")
        self.assertEqual(bridge.invalidation_count, 1)

    def test_explicit_invalidate_for_config_purges_cache(self) -> None:
        spec1 = _make_spec(config_hash="hash_a")
        bridge = LiquorSchemaBridge(spec1)
        bridge.transform(
            "LOT-X",
            "v3",
            {"liquor_ratio": 6.5, "nozzle_pressure_kpa": 140.0, "salt_curve_pts": [{"t_min": 0.0, "g_per_l": 10.0}]},
            spec=spec1,
        )
        self.assertEqual(bridge.cached_entry_count, 1)
        removed = bridge.invalidate_for_config("hash_b", reason="MANUAL_ROLLOUT")
        self.assertEqual(removed, 1)
        self.assertEqual(bridge.cached_entry_count, 0)
        self.assertEqual(bridge.active_config_hash, "hash_b")


if __name__ == "__main__":
    unittest.main()
