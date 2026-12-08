"""Unit tests for dyevat_feat_audit SHA-256 hash chain, tamper detection, and snapshots."""

import json
import tempfile
import unittest
from pathlib import Path

from dye_vat_feats.dyehouse_wal_db import DyehouseWalStore
from dye_vat_feats.dyevat_feat_audit import DyeVatFeatAudit


class TestDyeVatFeatAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "audit.sqlite"
        self.store = DyehouseWalStore(self.db_path)
        self.audit = DyeVatFeatAudit(self.store, active_config_hash="cfg_v1")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def test_append_entries_builds_verifiable_sha256_chain(self) -> None:
        e1 = self.audit.record_feature_frame("LOT-1", "VAT-01", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 1})
        e2 = self.audit.record_feature_frame("LOT-2", "VAT-02", "cfg_v1", 1, "TIER2_VESSEL_WINDOW", 1e-12, False, {"x": 2})
        self.assertEqual(e1.seq_no, 1)
        self.assertEqual(e2.seq_no, 2)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        report = self.audit.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.checked_entries, 2)
        self.assertEqual(report.head_hash, e2.entry_hash)

    def test_sql_tampering_of_payload_digest_detected(self) -> None:
        self.audit.record_feature_frame("LOT-1", "VAT-01", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 1})
        self.audit.record_feature_frame("LOT-2", "VAT-02", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 2})
        self.store.execute_write(
            "UPDATE dyevat_provenance_chain SET payload_digest = 'deadbeef' WHERE seq_no = 1;"
        )
        report = self.audit.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.first_broken_seq, 1)
        self.assertEqual(report.broken_reason, "ENTRY_HASH_TAMPER_DETECTED")

    def test_sql_tampering_of_prev_hash_linkage_detected(self) -> None:
        self.audit.record_feature_frame("LOT-1", "VAT-01", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 1})
        self.audit.record_feature_frame("LOT-2", "VAT-02", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 2})
        self.store.execute_write(
            "UPDATE dyevat_provenance_chain SET prev_hash = 'tampered_link' WHERE seq_no = 2;"
        )
        report = self.audit.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.first_broken_seq, 2)
        self.assertEqual(report.broken_reason, "PREV_HASH_LINK_MISMATCH")

    def test_atomic_snapshot_export_writes_valid_json(self) -> None:
        self.audit.record_feature_frame("LOT-1", "VAT-01", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 1})
        snap_path = Path(self.tmp_dir.name) / "exports" / "provenance.json"
        res = self.audit.export_snapshot(snap_path)
        self.assertFalse(res.fallback_used)
        self.assertTrue(res.chain_valid)
        self.assertEqual(res.entry_count, 1)
        self.assertTrue(snap_path.is_file())
        parsed = json.loads(snap_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["entry_count"], 1)
        self.assertEqual(parsed["head_hash"], res.head_hash)

    def test_unwritable_snapshot_path_triggers_graceful_fallback(self) -> None:
        self.audit.record_feature_frame("LOT-1", "VAT-01", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 1})
        blocker_file = Path(self.tmp_dir.name) / "blocker_file"
        blocker_file.write_text("occupied", encoding="utf-8")
        bad_target = blocker_file / "nested_snap.json"
        res = self.audit.export_snapshot(bad_target)
        self.assertTrue(res.fallback_used)
        self.assertTrue(Path(res.snapshot_path).is_file())
        self.assertTrue(any(code.startswith("SNAPSHOT_PATH_UNWRITABLE_FALLBACK") for code in res.reason_codes))

    def test_config_hash_invalidation_clears_provenance_summary_cache(self) -> None:
        self.audit.record_feature_frame("LOT-1", "VAT-01", "cfg_v1", 1, "TIER1_LIVE_PROBE", 0.0, False, {"x": 1})
        s1 = self.audit.get_config_summary("cfg_v1")
        s2 = self.audit.get_config_summary("cfg_v1")
        self.assertFalse(s1["cache_hit"])
        self.assertTrue(s2["cache_hit"])
        self.assertEqual(self.audit.cached_summary_count, 1)

        purged = self.audit.invalidate_for_config("cfg_v2", reason="UPGRADE")
        self.assertEqual(purged, 1)
        self.assertEqual(self.audit.cached_summary_count, 0)
        self.assertEqual(self.audit.active_config_hash, "cfg_v2")


if __name__ == "__main__":
    unittest.main()
