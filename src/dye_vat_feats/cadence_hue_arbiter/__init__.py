"""System arbitration of cadence fallback vs. hue fidelity for degraded dye vats."""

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
from dye_vat_feats.cadence_hue_arbiter.service import CadenceHueArbiter

__all__ = [
    "ArbiterConfig",
    "ArbiterDecision",
    "ArbiterError",
    "ArbiterMode",
    "ArbiterVerdict",
    "CadenceHueArbiter",
    "FabricHuePolicy",
    "HueFidelityClass",
    "VatArbitrationInput",
    "default_fabric_policies",
]
