"""Unit tests for textile_contract_vault optimistic locking and invalidation broadcast."""

import tempfile
import unittest
from pathlib import Path

from dye_vat_feats.dyehouse_wal_db import DyehouseWalStore
from dye_vat_feats.textile_contract_vault import (
    ContractNotFoundError,
    ContractRollbackRequest,
    ContractUpgradeRequest,
    InvalidationEvent,
    StaleContractVersionError,
    TextileContractVault,
)


def _policy(edge_lr: float = 6.5) -> dict:
    return {
        "liquor_bins": {"edges": [edge_lr, 9.0], "labels": ["LOW", "MED", "HIGH"]},
        "pressure_bins": {"edges": [120.0], "labels": ["SOFT", "JET"]},
        "salt_curve_knots": [0.0, 30.0],
        "transform_dag": {"liquor_norm": []},
    }


class TestTextileContractVault(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "contracts.sqlite"
        self.store = DyehouseWalStore(self.db_path)
        self.vault = TextileContractVault(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def test_seed_contract_is_idempotent(self) -> None:
        first = self.vault.seed_contract("dyevat-std", "v3", _policy(6.0))
        second = self.vault.seed_contract("dyevat-std", "v3", _policy(7.5))
        self.assertEqual(first.version, 1)
        self.assertEqual(second.version, 1)
        self.assertEqual(first.config_hash, second.config_hash)

    def test_upgrade_increments_version_and_updates_config_hash(self) -> None:
        v1 = self.vault.seed_contract("dyevat-std", "v3", _policy(6.0))
        v2, ev = self.vault.upgrade_contract(
            ContractUpgradeRequest(
                contract_id="dyevat-std",
                expected_version=1,
                schema_generation="v3",
                policy_payload=_policy(6.8),
                actor="lead-dyer",
            )
        )
        self.assertEqual(v2.version, 2)
        self.assertNotEqual(v1.config_hash, v2.config_hash)
        self.assertEqual(ev.action, "UPGRADE")
        self.assertEqual(self.vault.get_active_contract("dyevat-std").version, 2)

    def test_stale_expected_version_upgrade_is_rejected(self) -> None:
        self.vault.seed_contract("dyevat-std", "v3", _policy(6.0))
        self.vault.upgrade_contract(
            ContractUpgradeRequest("dyevat-std", expected_version=1, schema_generation="v3", policy_payload=_policy(6.8))
        )
        with self.assertRaises(StaleContractVersionError) as ctx:
            self.vault.upgrade_contract(
                ContractUpgradeRequest("dyevat-std", expected_version=1, schema_generation="v3", policy_payload=_policy(7.2))
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        self.assertEqual(self.vault.get_active_contract("dyevat-std").version, 2)

    def test_rollback_restores_target_hash_and_rejects_stale_rollback(self) -> None:
        v1 = self.vault.seed_contract("dyevat-std", "v3", _policy(6.0))
        self.vault.upgrade_contract(
            ContractUpgradeRequest("dyevat-std", expected_version=1, schema_generation="v3", policy_payload=_policy(7.4))
        )
        with self.assertRaises(StaleContractVersionError):
            self.vault.rollback_contract(
                ContractRollbackRequest("dyevat-std", target_version=1, expected_version=1)
            )
        v3, ev = self.vault.rollback_contract(
            ContractRollbackRequest("dyevat-std", target_version=1, expected_version=2)
        )
        self.assertEqual(v3.version, 3)
        self.assertEqual(v3.config_hash, v1.config_hash)
        self.assertEqual(ev.action, "ROLLBACK")

    def test_invalidation_broadcast_reaches_all_registered_subscribers(self) -> None:
        self.vault.seed_contract("dyevat-std", "v3", _policy(6.0))
        received: dict[str, list[InvalidationEvent]] = {"bridge": [], "mux": [], "audit": []}
        self.vault.register_subscriber("liquor_schema_bridge", received["bridge"].append)
        self.vault.register_subscriber("colorprobe_outage_mux", received["mux"].append)
        self.vault.register_subscriber("dyevat_feat_audit", received["audit"].append)

        v2, ev = self.vault.upgrade_contract(
            ContractUpgradeRequest("dyevat-std", expected_version=1, schema_generation="v3", policy_payload=_policy(6.9))
        )
        for key in ("bridge", "mux", "audit"):
            self.assertEqual(len(received[key]), 1)
            self.assertEqual(received[key][0].new_config_hash, v2.config_hash)
        self.assertEqual(set(ev.notified_targets), {"liquor_schema_bridge", "colorprobe_outage_mux", "dyevat_feat_audit"})

    def test_missing_contract_and_history_listing(self) -> None:
        with self.assertRaises(ContractNotFoundError):
            self.vault.get_active_contract("non-existent")
        self.vault.seed_contract("dyevat-std", "v3", _policy(6.0))
        self.vault.upgrade_contract(
            ContractUpgradeRequest("dyevat-std", expected_version=1, schema_generation="v3", policy_payload=_policy(6.4))
        )
        versions = self.vault.list_versions("dyevat-std")
        self.assertEqual([v.version for v in versions], [1, 2])
        self.assertEqual(len(self.vault.list_invalidation_events("dyevat-std")), 1)


if __name__ == "__main__":
    unittest.main()
