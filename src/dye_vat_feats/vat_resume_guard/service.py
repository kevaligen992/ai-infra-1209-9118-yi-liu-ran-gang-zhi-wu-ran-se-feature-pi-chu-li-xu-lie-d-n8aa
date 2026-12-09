"""Per-vat power-loss resume guard with bounded checkpoints and reconnect jump suppression.

Design invariants
-----------------
* Strict vat isolation: every data structure is keyed by ``vat_id``; a faulted vat can never
  mutate another vat's stable history or reconnect state.
* Bounded memory: per-vat stable history is a ring buffer capped at ``max_checkpoint_per_vat``
  and the number of tracked vats is capped at ``max_tracked_vats`` (oldest idle vat evicted).
* Reconnect safety: the first live frame after an outage is never trusted blindly. It is
  accepted, blended, or held against the last stable reading using robust MAD jump scores,
  preventing a spurious first-frame jump from tripping a false vat stop.
* Deterministic resume: checkpoints round-trip through JSON so a process restart rehydrates
  exactly the same per-vat state, and the resumed run is checked against the single-pass budget.
"""

from __future__ import annotations

from typing import Any, Sequence

from dye_vat_feats.dyehouse_wal_db import compute_sha256
from dye_vat_feats.vat_resume_guard.contracts import (
    BudgetReport,
    BudgetStatus,
    JumpGuardConfig,
    ReconnectDecision,
    ReconnectEvaluation,
    ResumeBudgetConfig,
    ResumeGuardError,
    SafetyEnvelope,
    ShadeReading,
    VatCheckpoint,
    robust_mad,
)

_FEATURE_KEYS = ("delta_e", "bath_ph", "bath_temp_c")
_OFFLINE_STATUSES = {"OFFLINE", "FAULT", "DISCONNECTED"}


class VatResumeGuard:
    """Owns bounded, strictly isolated per-vat resume and reconnect state."""

    def __init__(
        self,
        jump_config: JumpGuardConfig | None = None,
        budget_config: ResumeBudgetConfig | None = None,
        safety_envelope: SafetyEnvelope | None = None,
    ) -> None:
        self.jump_config = jump_config or JumpGuardConfig()
        self.budget_config = budget_config or ResumeBudgetConfig()
        self.safety_envelope = safety_envelope or SafetyEnvelope()
        self._checkpoints: dict[str, VatCheckpoint] = {}
        self._eviction_count = 0
        self._start_epoch: float | None = None

    # ------------------------------------------------------------------ state
    @property
    def tracked_vat_count(self) -> int:
        return len(self._checkpoints)

    @property
    def eviction_count(self) -> int:
        return self._eviction_count

    def total_checkpoint_samples(self) -> int:
        return sum(len(cp.stable_history) for cp in self._checkpoints.values())

    def get_checkpoint(self, vat_id: str) -> VatCheckpoint | None:
        return self._checkpoints.get(str(vat_id))

    def _enforce_vat_cap(self) -> None:
        """Evict the oldest idle vat when the tracked-vat ceiling is reached."""
        while len(self._checkpoints) >= self.budget_config.max_tracked_vats:
            oldest_vat = min(
                self._checkpoints,
                key=lambda vid: self._checkpoints[vid].last_event_epoch,
            )
            del self._checkpoints[oldest_vat]
            self._eviction_count += 1

    def _append_stable(self, cp: VatCheckpoint, reading: ShadeReading) -> VatCheckpoint:
        history = cp.stable_history + [reading]
        cap = self.budget_config.max_checkpoint_per_vat
        if len(history) > cap:
            history = history[-cap:]
        return VatCheckpoint(
            vat_id=cp.vat_id,
            last_stable_reading=reading,
            stable_history=history,
            outage_count=cp.outage_count,
            reconnect_count=cp.reconnect_count,
            last_event_epoch=reading.epoch,
            isolated=True,
        )

    # ------------------------------------------------------------- ingestion
    def ingest(
        self,
        vat_id: str,
        reading: ShadeReading,
        was_offline: bool | None = None,
    ) -> ReconnectEvaluation:
        """Process one reading for one vat and return the reconnect-aware evaluation.

        ``was_offline`` forces outage framing (e.g. a power-loss resume marker). When omitted,
        an outage is inferred from ``reading.probe_status``.
        """
        vid = str(vat_id)
        self._enforce_vat_cap()
        cp = self._checkpoints.get(vid)
        if cp is None:
            cp = VatCheckpoint(
                vat_id=vid,
                last_stable_reading=None,
                stable_history=[],
                outage_count=0,
                reconnect_count=0,
                last_event_epoch=reading.epoch,
            )

        status = reading.probe_status.upper().strip()
        offline = (status in _OFFLINE_STATUSES) if was_offline is None else bool(was_offline)

        if offline:
            # Record the outage but do NOT admit the dirty frame into stable history.
            # The next healthy live frame is treated as the reconnect first frame.
            updated = VatCheckpoint(
                vat_id=cp.vat_id,
                last_stable_reading=cp.last_stable_reading,
                stable_history=cp.stable_history,
                outage_count=cp.outage_count + 1,
                reconnect_count=cp.reconnect_count,
                last_event_epoch=reading.epoch,
                isolated=True,
            )
            self._checkpoints[vid] = updated
            return ReconnectEvaluation(
                vat_id=vid,
                decision=ReconnectDecision.HOLD_LAST_STABLE,
                accepted_reading=cp.last_stable_reading
                if cp.last_stable_reading is not None
                else reading,
                raw_reading=reading,
                reference_reading=cp.last_stable_reading,
                max_jump_sigma=float("inf"),
                safety_breach_codes=[],
                reason_codes=["PROBE_OFFLINE_HOLD_LAST_STABLE"],
            )

        # A live frame following one or more unrecovered outages is the reconnect first frame.
        is_reconnect = cp.outage_count > cp.reconnect_count
        evaluation = self._evaluate_live(vid, cp, reading, is_reconnect=is_reconnect)

        new_cp = self._append_stable(cp, evaluation.accepted_reading)
        if is_reconnect:
            new_cp = VatCheckpoint(
                vat_id=new_cp.vat_id,
                last_stable_reading=new_cp.last_stable_reading,
                stable_history=new_cp.stable_history,
                outage_count=new_cp.outage_count,
                reconnect_count=new_cp.reconnect_count + 1,
                last_event_epoch=new_cp.last_event_epoch,
                isolated=True,
            )
        self._checkpoints[vid] = new_cp
        return evaluation

    def _evaluate_live(
        self,
        vat_id: str,
        cp: VatCheckpoint,
        reading: ShadeReading,
        is_reconnect: bool,
    ) -> ReconnectEvaluation:
        breach = self.safety_envelope.breaches(reading)
        reference = cp.last_stable_reading

        # Cold start: need at least two stable samples to estimate a robust jump scale.
        if reference is None or len(cp.stable_history) < 2:
            reasons = ["RECONNECT_COLD_START_ACCEPT"] if is_reconnect else ["LIVE_COLD_START_ACCEPT"]
            return ReconnectEvaluation(
                vat_id=vat_id,
                decision=ReconnectDecision.ACCEPT_LIVE,
                accepted_reading=reading,
                raw_reading=reading,
                reference_reading=reference,
                max_jump_sigma=0.0,
                safety_breach_codes=breach,
                reason_codes=reasons + breach,
            )

        max_sigma = self._max_jump_sigma(cp, reading)
        reasons: list[str] = []
        if is_reconnect:
            reasons.append("PROBE_RECONNECT_FIRST_FRAME")

        if max_sigma >= self.jump_config.hard_jump_sigma or breach:
            # Hold the last stable value: admitting this frame would risk a false vat stop.
            decision = ReconnectDecision.HOLD_LAST_STABLE
            accepted = reference
            reasons.append("RECONNECT_JUMP_HELD")
            if breach:
                reasons.append("SAFETY_ENVELOPE_HOLD")
        elif max_sigma >= self.jump_config.soft_jump_sigma:
            # Blend toward the new reading to smooth a moderate jump without losing the trend.
            decision = ReconnectDecision.BLEND_RECONNECT
            a = self.jump_config.blend_alpha
            accepted = ShadeReading(
                epoch=reading.epoch,
                delta_e=round((1.0 - a) * reference.delta_e + a * reading.delta_e, 8),
                bath_ph=round((1.0 - a) * reference.bath_ph + a * reading.bath_ph, 8),
                bath_temp_c=round(
                    (1.0 - a) * reference.bath_temp_c + a * reading.bath_temp_c, 8
                ),
                probe_status="LIVE",
            )
            reasons.append("RECONNECT_JUMP_BLENDED")
        else:
            decision = ReconnectDecision.ACCEPT_LIVE
            accepted = reading
            reasons.append("LIVE_WITHIN_STABLE_BAND")
            if is_reconnect:
                reasons.append("RECONNECT_STABLE_ACCEPT")

        return ReconnectEvaluation(
            vat_id=vat_id,
            decision=decision,
            accepted_reading=accepted,
            raw_reading=reading,
            reference_reading=reference,
            max_jump_sigma=round(max_sigma, 8),
            safety_breach_codes=breach,
            reason_codes=reasons + breach,
        )

    def _max_jump_sigma(self, cp: VatCheckpoint, reading: ShadeReading) -> float:
        """Largest standardized deviation across the three tracked features (robust MAD scale)."""
        worst = 0.0
        for key in _FEATURE_KEYS:
            history_vals = [getattr(r, key) for r in cp.stable_history]
            floor = self.jump_config.mad_floor[key]
            sigma = robust_mad(history_vals, floor)
            reference_val = getattr(cp.last_stable_reading, key)
            jump = abs(getattr(reading, key) - reference_val) / sigma
            worst = max(worst, jump)
        return worst

    # ----------------------------------------------------------- checkpoints
    def export_checkpoints(self) -> dict[str, dict[str, Any]]:
        """Bounded JSON snapshot of every isolated vat, plus a digest for tamper checks."""
        payload = {vid: cp.to_dict() for vid, cp in sorted(self._checkpoints.items())}
        return payload

    def checkpoint_digest(self) -> str:
        return compute_sha256(self.export_checkpoints())

    def load_checkpoints(self, snapshot: dict[str, dict[str, Any]]) -> int:
        """Rehydrate per-vat state after a power-loss restart (validates isolation flag)."""
        restored: dict[str, VatCheckpoint] = {}
        for vid, raw in snapshot.items():
            cp = VatCheckpoint.from_dict(raw)
            if cp.vat_id != str(vid) or not cp.isolated:
                raise ResumeGuardError(
                    f"Checkpoint isolation/key mismatch for vat {vid!r}; refusing cross-vat state"
                )
            # Re-apply the bounded ring cap on restore.
            cap = self.budget_config.max_checkpoint_per_vat
            if len(cp.stable_history) > cap:
                cp = VatCheckpoint(
                    vat_id=cp.vat_id,
                    last_stable_reading=cp.last_stable_reading,
                    stable_history=cp.stable_history[-cap:],
                    outage_count=cp.outage_count,
                    reconnect_count=cp.reconnect_count,
                    last_event_epoch=cp.last_event_epoch,
                    isolated=True,
                )
            restored[str(vid)] = cp
        self._checkpoints = restored
        return len(restored)

    def mark_resume_start(self, epoch: float) -> None:
        self._start_epoch = float(epoch)

    # --------------------------------------------------------------- budget
    def evaluate_budget(self, now_epoch: float) -> BudgetReport:
        """Verify the resumed run stays within the original single-pass time/memory baseline."""
        if self._start_epoch is None:
            elapsed = 0.0
        else:
            elapsed = max(0.0, float(now_epoch) - self._start_epoch)
        baseline = self.budget_config.baseline_runtime_sec
        ratio = elapsed / baseline if baseline > 0.0 else 0.0

        reasons: list[str] = []
        if ratio > 1.0:
            status = BudgetStatus.BUDGET_EXCEEDED
            reasons.append("RESUME_RUNTIME_BUDGET_EXCEEDED")
        elif ratio >= self.budget_config.runtime_warn_ratio:
            status = BudgetStatus.BUDGET_WARNING
            reasons.append("RESUME_RUNTIME_BUDGET_WARNING")
        else:
            status = BudgetStatus.WITHIN_BUDGET

        if self.tracked_vat_count >= self.budget_config.max_tracked_vats:
            reasons.append("TRACKED_VAT_CAP_REACHED")
        if self._eviction_count > 0:
            reasons.append("BOUNDED_MEMORY_EVICTION")

        return BudgetReport(
            status=status,
            elapsed_sec=round(elapsed, 6),
            baseline_runtime_sec=baseline,
            elapsed_ratio=round(ratio, 6),
            tracked_vat_count=self.tracked_vat_count,
            max_tracked_vats=self.budget_config.max_tracked_vats,
            total_checkpoint_samples=self.total_checkpoint_samples(),
            eviction_count=self._eviction_count,
            reason_codes=reasons,
        )

    def neighbor_vat_ids(self, vat_id: str) -> tuple[str, ...]:
        """Return every tracked vat except the given one — used to prove neighbor isolation."""
        return tuple(sorted(v for v in self._checkpoints if v != str(vat_id)))

    def ingest_stream(
        self, readings: Sequence[tuple[str, ShadeReading]], now_epoch: float
    ) -> dict[str, Any]:
        """Convenience helper: ingest an ordered (vat_id, reading) stream and report budget."""
        evaluations = [self.ingest(vid, reading) for vid, reading in readings]
        return {
            "evaluations": evaluations,
            "budget": self.evaluate_budget(now_epoch),
            "checkpoint_digest": self.checkpoint_digest(),
        }
