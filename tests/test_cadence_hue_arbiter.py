"""Unit tests for cadence_hue_arbiter system arbitration between cadence fallback and hue fidelity."""

import unittest

from dye_vat_feats.cadence_hue_arbiter import (
    ArbiterVerdict,
    CadenceHueArbiter,
    VatArbitrationInput,
)


def _vat(grade: str, **kw) -> VatArbitrationInput:
    defaults = dict(
        vat_id="V1",
        lot_id="L1",
        fabric_grade=grade,
        observed_delta_e=1.0,
        confidence_weight=0.5,
        imputed_step_ratio=0.6,
        probe_tier="TIER2_VESSEL_WINDOW",
        cadence_pressure=0.9,
    )
    defaults.update(kw)
    return VatArbitrationInput(**defaults)


class TestCadenceHueArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self.arbiter = CadenceHueArbiter()

    def test_silk_haute_couture_never_uses_workshop_mean_even_under_cadence_pressure(self) -> None:
        silk = _vat("SILK_HAUTE_COUTURE")
        decision = self.arbiter.arbitrate(silk)
        self.assertEqual(decision.verdict, ArbiterVerdict.PRESERVE_HUE_WAIT_STABILIZE)
        self.assertFalse(decision.workshop_mean_applied)
        self.assertIn("HUE_CRITICAL_SUBSTITUTION_FORBIDDEN", decision.reason_codes)

    def test_standard_cotton_accepts_workshop_mean_when_cadence_dominates(self) -> None:
        cotton = _vat("COMBED_COTTON_TWILL", observed_delta_e=0.8)
        decision = self.arbiter.arbitrate(cotton)
        self.assertEqual(decision.verdict, ArbiterVerdict.HOLD_CADENCE_SUBSTITUTE)
        self.assertTrue(decision.workshop_mean_applied)

    def test_hue_over_tolerance_forces_wait_even_for_substitutable_grade(self) -> None:
        cotton = _vat("COMBED_COTTON_TWILL", observed_delta_e=2.4)
        decision = self.arbiter.arbitrate(cotton)
        self.assertEqual(decision.verdict, ArbiterVerdict.PRESERVE_HUE_WAIT_STABILIZE)
        self.assertFalse(decision.workshop_mean_applied)

    def test_safety_breach_and_ood_always_isolate_regardless_of_grade(self) -> None:
        for grade in ("SILK_HAUTE_COUTURE", "COMBED_COTTON_TWILL"):
            safety = _vat(grade, safety_breach=True, observed_delta_e=1.0)
            self.assertEqual(
                self.arbiter.arbitrate(safety).verdict,
                ArbiterVerdict.ISOLATE_AND_HALT_VAT,
            )
            ood = _vat(grade, ood_flagged=True, observed_delta_e=1.0)
            self.assertEqual(
                self.arbiter.arbitrate(ood).verdict,
                ArbiterVerdict.ISOLATE_AND_HALT_VAT,
            )

    def test_recovered_live_vat_proceeds_nominal_despite_prior_imputation(self) -> None:
        recovered = _vat(
            "COMBED_COTTON_TWILL",
            probe_tier="TIER1_LIVE_PROBE",
            confidence_weight=1.0,
            imputed_step_ratio=0.5,
            observed_delta_e=0.5,
        )
        decision = self.arbiter.arbitrate(recovered)
        self.assertEqual(decision.verdict, ArbiterVerdict.PROCEED_NOMINAL)
        self.assertFalse(decision.workshop_mean_applied)

    def test_healthy_nominal_vat_short_circuits(self) -> None:
        healthy = _vat(
            "POLY_SPANDEX_JERSEY",
            probe_tier="TIER1_LIVE_PROBE",
            confidence_weight=1.0,
            imputed_step_ratio=0.0,
            observed_delta_e=0.4,
            cadence_pressure=0.2,
        )
        self.assertEqual(
            self.arbiter.arbitrate(healthy).verdict, ArbiterVerdict.PROCEED_NOMINAL
        )

    def test_batch_decisions_are_independent_across_vats(self) -> None:
        decisions = self.arbiter.arbitrate_batch(
            [
                _vat("SILK_HAUTE_COUTURE", vat_id="V1"),
                _vat("COMBED_COTTON_TWILL", vat_id="V2"),
                _vat("COMBED_COTTON_TWILL", vat_id="V3", ood_flagged=True),
            ]
        )
        self.assertEqual(decisions[0].verdict, ArbiterVerdict.PRESERVE_HUE_WAIT_STABILIZE)
        self.assertEqual(decisions[1].verdict, ArbiterVerdict.HOLD_CADENCE_SUBSTITUTE)
        self.assertEqual(decisions[2].verdict, ArbiterVerdict.ISOLATE_AND_HALT_VAT)

    def test_invalid_inputs_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            VatArbitrationInput(
                vat_id="V",
                lot_id="L",
                fabric_grade="X",
                observed_delta_e=1.0,
                confidence_weight=0.5,
                imputed_step_ratio=0.5,
                probe_tier="TIER2",
                cadence_pressure=1.5,
            )


if __name__ == "__main__":
    unittest.main()
