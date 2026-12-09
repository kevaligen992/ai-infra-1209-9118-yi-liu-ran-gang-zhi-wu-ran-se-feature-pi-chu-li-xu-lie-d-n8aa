"""Unit tests for vat_resume_guard: reconnect jump suppression, bounded memory, and isolation."""

import json
import unittest

from dye_vat_feats.vat_resume_guard import (
    BudgetStatus,
    JumpGuardConfig,
    ReconnectDecision,
    ResumeBudgetConfig,
    ResumeGuardError,
    SafetyEnvelope,
    ShadeReading,
    VatResumeGuard,
)


class TestVatResumeGuard(unittest.TestCase):
    def _guard(self, **kw) -> VatResumeGuard:
        jump = JumpGuardConfig(**{k: v for k, v in kw.items() if k in JumpGuardConfig.__dataclass_fields__})
        budget = ResumeBudgetConfig()
        envelope = SafetyEnvelope()
        return VatResumeGuard(jump, budget, envelope)

    def test_reconnect_first_frame_hard_jump_is_held_not_tripping_stop(self) -> None:
        guard = self._guard(warmup_samples=3)
        for i in range(4):
            guard.ingest("VAT-1", ShadeReading(100 + i, 0.60, 5.10, 128.0))
        # Outage frame is recorded but never admitted into stable history.
        off = guard.ingest("VAT-1", ShadeReading(104, -3.0, 5.10, 128.0, "OFFLINE"))
        self.assertEqual(off.decision, ReconnectDecision.HOLD_LAST_STABLE)
        # Reconnect first frame with a large shade jump.
        ev = guard.ingest("VAT-1", ShadeReading(105, 4.50, 5.20, 129.0))
        self.assertEqual(ev.decision, ReconnectDecision.HOLD_LAST_STABLE)
        self.assertEqual(ev.accepted_reading.delta_e, 0.60)
        self.assertIn("PROBE_RECONNECT_FIRST_FRAME", ev.reason_codes)
        self.assertIn("RECONNECT_JUMP_HELD", ev.reason_codes)

    def test_moderate_reconnect_jump_is_blended_toward_live(self) -> None:
        guard = VatResumeGuard(
            JumpGuardConfig(warmup_samples=2, soft_jump_sigma=2.0, hard_jump_sigma=5.0)
        )
        for i, v in enumerate([0.60, 0.62, 0.59, 0.61]):
            guard.ingest("V1", ShadeReading(10 + i, v, 5.10, 128.0))
        guard.ingest("V1", ShadeReading(20, 0.60, 5.10, 128.0, "OFFLINE"))
        ev = guard.ingest("V1", ShadeReading(21, 0.72, 5.30, 131.0))
        self.assertEqual(ev.decision, ReconnectDecision.BLEND_RECONNECT)
        self.assertTrue(0.60 < ev.accepted_reading.delta_e < 0.72)
        self.assertIn("RECONNECT_JUMP_BLENDED", ev.reason_codes)

    def test_stable_reconnect_frame_is_accepted(self) -> None:
        guard = VatResumeGuard(JumpGuardConfig(warmup_samples=2))
        for i in range(4):
            guard.ingest("V1", ShadeReading(10 + i, 0.60, 5.10, 128.0))
        guard.ingest("V1", ShadeReading(20, 0.60, 5.10, 128.0, "OFFLINE"))
        ev = guard.ingest("V1", ShadeReading(21, 0.61, 5.11, 128.2))
        self.assertEqual(ev.decision, ReconnectDecision.ACCEPT_LIVE)
        self.assertAlmostEqual(ev.accepted_reading.delta_e, 0.61, places=6)

    def test_safety_envelope_breach_forces_hold_on_reconnect(self) -> None:
        guard = VatResumeGuard(JumpGuardConfig(warmup_samples=2))
        for i in range(4):
            guard.ingest("V1", ShadeReading(10 + i, 0.60, 5.10, 128.0))
        guard.ingest("V1", ShadeReading(20, 0.60, 5.10, 128.0, "OFFLINE"))
        ev = guard.ingest("V1", ShadeReading(21, 0.62, 5.11, 128.2))
        self.assertEqual(ev.safety_breach_codes, [])
        # A physically dangerous reading even if statistically close to history.
        danger = guard.ingest("V1", ShadeReading(22, 30.0, 5.11, 128.2))
        self.assertIn("SAFETY_DELTA_E_BREACH", danger.safety_breach_codes)
        self.assertEqual(danger.decision, ReconnectDecision.HOLD_LAST_STABLE)

    def test_faulted_vat_never_mutates_neighbor_state(self) -> None:
        guard = VatResumeGuard(JumpGuardConfig(warmup_samples=2))
        for i in range(4):
            guard.ingest("VAT-A", ShadeReading(10 + i, 0.60, 5.10, 128.0))
            guard.ingest("VAT-B", ShadeReading(10 + i, 0.90, 6.00, 90.0))
        before_b = guard.get_checkpoint("VAT-B").to_dict()
        # Fault and wild reconnect on VAT-A only.
        guard.ingest("VAT-A", ShadeReading(20, -1.0, 5.10, 128.0, "OFFLINE"))
        guard.ingest("VAT-A", ShadeReading(21, 9.0, 13.0, 200.0))
        after_b = guard.get_checkpoint("VAT-B").to_dict()
        self.assertEqual(before_b, after_b)
        self.assertEqual(guard.neighbor_vat_ids("VAT-A"), ("VAT-B",))

    def test_ring_buffer_and_vat_cap_keep_memory_bounded(self) -> None:
        guard = VatResumeGuard(
            JumpGuardConfig(),
            ResumeBudgetConfig(max_checkpoint_per_vat=3, max_tracked_vats=2),
        )
        for i in range(10):
            guard.ingest("VA", ShadeReading(float(i), 0.6, 5.1, 128.0))
        self.assertEqual(len(guard.get_checkpoint("VA").stable_history), 3)
        guard.ingest("VB", ShadeReading(0.0, 0.6, 5.1, 128.0))
        guard.ingest("VC", ShadeReading(0.0, 0.6, 5.1, 128.0))
        self.assertEqual(guard.tracked_vat_count, 2)
        self.assertEqual(guard.eviction_count, 1)

    def test_checkpoint_roundtrip_is_byte_stable_and_rejects_cross_vat_state(self) -> None:
        cfg = ResumeBudgetConfig(max_checkpoint_per_vat=4)
        guard = VatResumeGuard(JumpGuardConfig(warmup_samples=2), cfg)
        for i in range(5):
            guard.ingest("VA", ShadeReading(float(i), 0.6, 5.1, 128.0))
        snap = json.loads(json.dumps(guard.export_checkpoints()))
        restored = VatResumeGuard(JumpGuardConfig(warmup_samples=2), cfg)
        self.assertEqual(restored.load_checkpoints(snap), 1)
        self.assertEqual(restored.checkpoint_digest(), guard.checkpoint_digest())

        tampered = json.loads(json.dumps(snap))
        tampered["VA"]["vat_id"] = "VAT-IMPOSTOR"
        with self.assertRaises(ResumeGuardError):
            VatResumeGuard().load_checkpoints(tampered)

    def test_resume_budget_flags_overrun_but_stays_within_on_track(self) -> None:
        guard = VatResumeGuard(
            JumpGuardConfig(),
            ResumeBudgetConfig(baseline_runtime_sec=100.0, runtime_warn_ratio=0.8),
        )
        guard.mark_resume_start(0.0)
        self.assertEqual(guard.evaluate_budget(50.0).status, BudgetStatus.WITHIN_BUDGET)
        self.assertEqual(guard.evaluate_budget(90.0).status, BudgetStatus.BUDGET_WARNING)
        overrun = guard.evaluate_budget(130.0)
        self.assertEqual(overrun.status, BudgetStatus.BUDGET_EXCEEDED)
        self.assertIn("RESUME_RUNTIME_BUDGET_EXCEEDED", overrun.reason_codes)


if __name__ == "__main__":
    unittest.main()
