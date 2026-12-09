"""System arbiter balancing production cadence fallback against hue fidelity.

The arbiter makes a deterministic, auditable per-vat choice without ever reading another vat's
runtime state. It combines:

* a *cadence score* (pressure to keep the discharge beat, e.g. via a workshop-mean substitute),
* a *hue risk score* (how much the current degradation threatens the grade-specific hue),
* hard safety / OOD gates that always isolate the faulted vat.

Silk haute-couture (hue-critical) forbids workshop-mean substitution because the substitute
flattens its signature hue; the system then waits for stabilization rather than forcing cadence.
"""

from __future__ import annotations

from typing import Sequence

from dye_vat_feats.cadence_hue_arbiter.contracts import (
    ArbiterConfig,
    ArbiterDecision,
    ArbiterError,
    ArbiterMode,
    ArbiterVerdict,
    FabricHuePolicy,
    HueFidelityClass,
    VatArbitrationInput,
    default_fabric_policies,
)

_GENERIC_POLICY = FabricHuePolicy(
    fabric_grade="GENERIC",
    hue_class=HueFidelityClass.STANDARD,
    hue_weight=0.4,
    allow_workshop_substitution=True,
    max_acceptable_delta_e=1.8,
)


class CadenceHueArbiter:
    """Stateless per-vat arbitrator driven by explicit grade policies and hard gates."""

    def __init__(
        self,
        config: ArbiterConfig | None = None,
        policies: dict[str, FabricHuePolicy] | None = None,
    ) -> None:
        self.config = config or ArbiterConfig()
        self.policies = policies if policies is not None else default_fabric_policies()

    def _policy_for(self, fabric_grade: str) -> FabricHuePolicy:
        grade = str(fabric_grade).upper().strip()
        if grade in self.policies:
            return self.policies[grade]
        if self.config.default_policy is not None:
            return self.config.default_policy
        return _GENERIC_POLICY

    def _scores(self, vat: VatArbitrationInput, policy: FabricHuePolicy) -> tuple[float, float]:
        # Cadence score: high pressure + heavy imputation pushes toward a substitute to keep beat.
        cadence = (
            0.6 * vat.cadence_pressure
            + 0.4 * vat.imputed_step_ratio
        )
        # Hue risk: shade deviation vs grade tolerance, weak confidence, and grade hue weight.
        tolerance = max(1e-6, policy.max_acceptable_delta_e)
        deviation_term = min(2.0, vat.observed_delta_e / tolerance)
        confidence_term = 1.0 - vat.confidence_weight
        drift_term = 0.0
        if vat.target_hue_drift_e is not None:
            drift_term = min(2.0, float(vat.target_hue_drift_e) / tolerance)
        hue_risk = policy.hue_weight * (
            0.5 * deviation_term + 0.3 * confidence_term + 0.2 * drift_term
        )
        return round(min(1.0, cadence), 8), round(min(1.0, hue_risk), 8)

    def arbitrate(self, vat: VatArbitrationInput) -> ArbiterDecision:
        policy = self._policy_for(vat.fabric_grade)
        cadence_score, hue_risk = self._scores(vat, policy)
        reasons: list[str] = []

        # ---- Hard gates: unsafe or OOD vats are always isolated, never substituted away.
        if vat.safety_breach or vat.ood_flagged or vat.observed_delta_e >= self.config.hard_halt_delta_e:
            reasons.append("HARD_SAFETY_OR_OOD_ISOLATION")
            if vat.safety_breach:
                reasons.append("SAFETY_ENVELOPE_BREACH")
            if vat.ood_flagged:
                reasons.append("HELMHOLTZ_OOD_REJECTED")
            return ArbiterDecision(
                vat_id=vat.vat_id,
                lot_id=vat.lot_id,
                fabric_grade=policy.fabric_grade,
                hue_class=policy.hue_class,
                verdict=ArbiterVerdict.ISOLATE_AND_HALT_VAT,
                mode=ArbiterMode.SYSTEM_AUTO,
                cadence_score=cadence_score,
                hue_risk_score=hue_risk,
                workshop_mean_applied=False,
                reason_codes=reasons,
            )

        # ---- Healthy vat: nothing to arbitrate.
        if (
            vat.imputed_step_ratio <= 0.0
            and vat.confidence_weight >= self.config.min_confidence_weight
            and vat.observed_delta_e <= policy.max_acceptable_delta_e
        ):
            reasons.append("NOMINAL_LIVE_SHADE")
            return ArbiterDecision(
                vat_id=vat.vat_id,
                lot_id=vat.lot_id,
                fabric_grade=policy.fabric_grade,
                hue_class=policy.hue_class,
                verdict=ArbiterVerdict.PROCEED_NOMINAL,
                mode=ArbiterMode.SYSTEM_AUTO,
                cadence_score=cadence_score,
                hue_risk_score=hue_risk,
                workshop_mean_applied=False,
                reason_codes=reasons,
            )

        hue_critical = policy.hue_class == HueFidelityClass.CRITICAL
        weak_confidence = vat.confidence_weight < self.config.min_confidence_weight
        heavy_imputation = vat.imputed_step_ratio >= self.config.heavy_imputation_ratio
        hue_over_tolerance = vat.observed_delta_e > policy.max_acceptable_delta_e
        # The vat is only *currently* degraded when its latest shade is imputed or weak.
        # A historically imputed step that has since recovered to live must not trigger fallback.
        currently_degraded = weak_confidence or (
            heavy_imputation and not str(vat.probe_tier).endswith("TIER1_LIVE_PROBE")
        )

        # ---- Hue-critical grades (e.g. silk haute couture): never flatten hue with workshop mean.
        if hue_critical or not policy.allow_workshop_substitution:
            reasons.append("HUE_CRITICAL_SUBSTITUTION_FORBIDDEN")
            if currently_degraded or hue_over_tolerance:
                reasons.append("WAIT_FOR_PROBE_STABILIZATION")
                verdict = ArbiterVerdict.PRESERVE_HUE_WAIT_STABILIZE
            else:
                verdict = ArbiterVerdict.PROCEED_NOMINAL
                reasons.append("GRADE_TOLERANCE_HOLDING")
            return ArbiterDecision(
                vat_id=vat.vat_id,
                lot_id=vat.lot_id,
                fabric_grade=policy.fabric_grade,
                hue_class=policy.hue_class,
                verdict=verdict,
                mode=ArbiterMode.SYSTEM_AUTO,
                cadence_score=cadence_score,
                hue_risk_score=hue_risk,
                workshop_mean_applied=False,
                reason_codes=reasons,
            )

        # ---- Substitutable grades: only substitute while the vat is currently degraded.
        if not currently_degraded and not hue_over_tolerance:
            reasons.append("RECOVERED_LIVE_NOMINAL")
            return ArbiterDecision(
                vat_id=vat.vat_id,
                lot_id=vat.lot_id,
                fabric_grade=policy.fabric_grade,
                hue_class=policy.hue_class,
                verdict=ArbiterVerdict.PROCEED_NOMINAL,
                mode=ArbiterMode.SYSTEM_AUTO,
                cadence_score=cadence_score,
                hue_risk_score=hue_risk,
                workshop_mean_applied=False,
                reason_codes=reasons,
            )

        if hue_risk >= cadence_score or hue_over_tolerance:
            reasons.append("HUE_RISK_DOMINATES_CADENCE")
            verdict = ArbiterVerdict.PRESERVE_HUE_WAIT_STABILIZE
            workshop_mean = False
        else:
            reasons.append("CADENCE_DOMINATES_APPLY_WORKSHOP_MEAN")
            verdict = ArbiterVerdict.HOLD_CADENCE_SUBSTITUTE
            workshop_mean = True

        if heavy_imputation:
            reasons.append("HEAVY_IMPUTATION_DETECTED")
        if weak_confidence:
            reasons.append("LOW_CONFIDENCE_FALLBACK")
        return ArbiterDecision(
            vat_id=vat.vat_id,
            lot_id=vat.lot_id,
            fabric_grade=policy.fabric_grade,
            hue_class=policy.hue_class,
            verdict=verdict,
            mode=ArbiterMode.SYSTEM_AUTO,
            cadence_score=cadence_score,
            hue_risk_score=hue_risk,
            workshop_mean_applied=workshop_mean,
            reason_codes=reasons,
        )

    def arbitrate_batch(
        self, vats: Sequence[VatArbitrationInput]
    ) -> list[ArbiterDecision]:
        """Arbitrate many vats independently; one vat's verdict never changes another's."""
        return [self.arbitrate(vat) for vat in vats]

    @staticmethod
    def policies_from_dict(raw: dict[str, Any]) -> dict[str, FabricHuePolicy]:
        policies: dict[str, FabricHuePolicy] = {}
        for entry in raw.values():
            policy = FabricHuePolicy.from_dict(entry)
            policies[policy.fabric_grade] = policy
        if not policies:
            raise ArbiterError("At least one fabric hue policy is required")
        return policies
