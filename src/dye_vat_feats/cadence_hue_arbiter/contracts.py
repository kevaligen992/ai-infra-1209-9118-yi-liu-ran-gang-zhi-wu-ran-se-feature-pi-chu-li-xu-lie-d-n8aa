"""Contracts for system-arbitrated cadence fallback vs. hue fidelity decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ArbiterError(ValueError):
    """Raised on invalid arbiter configuration or arbitration inputs."""


class ArbiterMode(str, Enum):
    """Who decides the trade-off when a vat is degraded. Only SYSTEM is auto-applied."""

    SYSTEM_AUTO = "SYSTEM_AUTO"
    HUMAN_REVIEW = "HUMAN_REVIEW"


class ArbiterVerdict(str, Enum):
    """Action the system arbitrates for a degraded vat."""

    HOLD_CADENCE_SUBSTITUTE = "HOLD_CADENCE_SUBSTITUTE"
    PRESERVE_HUE_WAIT_STABILIZE = "PRESERVE_HUE_WAIT_STABILIZE"
    ISOLATE_AND_HALT_VAT = "ISOLATE_AND_HALT_VAT"
    PROCEED_NOMINAL = "PROCEED_NOMINAL"


class HueFidelityClass(str, Enum):
    """How expensive a hue error is for a fabric grade."""

    CRITICAL = "CRITICAL"
    SENSITIVE = "SENSITIVE"
    STANDARD = "STANDARD"


@dataclass(frozen=True)
class FabricHuePolicy:
    """Per-grade policy weighting hue fidelity against cadence pressure."""

    fabric_grade: str
    hue_class: HueFidelityClass
    hue_weight: float
    # Substitution (workshop-mean cadence fallback) permanently shifts hue; forbid when critical.
    allow_workshop_substitution: bool
    max_acceptable_delta_e: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FabricHuePolicy":
        return cls(
            fabric_grade=str(raw["fabric_grade"]).upper(),
            hue_class=HueFidelityClass(str(raw["hue_class"]).upper()),
            hue_weight=float(raw["hue_weight"]),
            allow_workshop_substitution=bool(raw.get("allow_workshop_substitution", True)),
            max_acceptable_delta_e=float(raw["max_acceptable_delta_e"]),
        )


@dataclass(frozen=True)
class ArbiterConfig:
    """Global arbitration thresholds."""

    # A missing/imputed fraction at/above this means the vat cannot keep its own hue reliably.
    heavy_imputation_ratio: float = 0.5
    # Confidence below this is treated as too weak to trust an imputed shade.
    min_confidence_weight: float = 0.45
    # Safety breach or OOD forces isolation regardless of cadence pressure.
    hard_halt_delta_e: float = 8.0
    default_policy: FabricHuePolicy | None = None

    def __post_init__(self) -> None:
        if not (0.0 < self.heavy_imputation_ratio <= 1.0):
            raise ArbiterError("heavy_imputation_ratio must be inside (0, 1]")
        if not (0.0 <= self.min_confidence_weight <= 1.0):
            raise ArbiterError("min_confidence_weight must be inside [0, 1]")
        if self.hard_halt_delta_e <= 0.0:
            raise ArbiterError("hard_halt_delta_e must be positive")

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        policies: dict[str, FabricHuePolicy] | None = None,
    ) -> "ArbiterConfig":
        default_grade = str(raw.get("default_grade", "GENERIC")).upper()
        default_policy = (
            (policies or {}).get(default_grade)
            if policies
            else None
        )
        return cls(
            heavy_imputation_ratio=float(raw.get("heavy_imputation_ratio", 0.5)),
            min_confidence_weight=float(raw.get("min_confidence_weight", 0.45)),
            hard_halt_delta_e=float(raw.get("hard_halt_delta_e", 8.0)),
            default_policy=default_policy,
        )


@dataclass(frozen=True)
class VatArbitrationInput:
    """Everything the arbiter needs for one vat decision (no cross-vat state)."""

    vat_id: str
    lot_id: str
    fabric_grade: str
    observed_delta_e: float
    confidence_weight: float
    imputed_step_ratio: float
    probe_tier: str
    cadence_pressure: float
    ood_flagged: bool = False
    safety_breach: bool = False
    target_hue_drift_e: float | None = None

    def __post_init__(self) -> None:
        if not (0.0 <= self.cadence_pressure <= 1.0):
            raise ArbiterError("cadence_pressure must be inside [0, 1]")
        if not (0.0 <= self.imputed_step_ratio <= 1.0):
            raise ArbiterError("imputed_step_ratio must be inside [0, 1]")
        if not (0.0 <= self.confidence_weight <= 1.0):
            raise ArbiterError("confidence_weight must be inside [0, 1]")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "VatArbitrationInput":
        return cls(
            vat_id=str(raw["vat_id"]),
            lot_id=str(raw["lot_id"]),
            fabric_grade=str(raw["fabric_grade"]).upper(),
            observed_delta_e=float(raw["observed_delta_e"]),
            confidence_weight=float(raw["confidence_weight"]),
            imputed_step_ratio=float(raw["imputed_step_ratio"]),
            probe_tier=str(raw.get("probe_tier", "TIER1_LIVE_PROBE")),
            cadence_pressure=float(raw.get("cadence_pressure", 0.5)),
            ood_flagged=bool(raw.get("ood_flagged", False)),
            safety_breach=bool(raw.get("safety_breach", False)),
            target_hue_drift_e=(
                float(raw["target_hue_drift_e"])
                if raw.get("target_hue_drift_e") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class ArbiterDecision:
    vat_id: str
    lot_id: str
    fabric_grade: str
    hue_class: HueFidelityClass
    verdict: ArbiterVerdict
    mode: ArbiterMode
    cadence_score: float
    hue_risk_score: float
    workshop_mean_applied: bool
    reason_codes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vat_id": self.vat_id,
            "lot_id": self.lot_id,
            "fabric_grade": self.fabric_grade,
            "hue_class": self.hue_class.value,
            "verdict": self.verdict.value,
            "mode": self.mode.value,
            "cadence_score": self.cadence_score,
            "hue_risk_score": self.hue_risk_score,
            "workshop_mean_applied": self.workshop_mean_applied,
            "reason_codes": list(self.reason_codes),
        }


def default_fabric_policies() -> dict[str, FabricHuePolicy]:
    """Seed policies; silk haute-couture is hue-critical and forbids workshop-mean substitution."""
    return {
        "SILK_HAUTE_COUTURE": FabricHuePolicy(
            fabric_grade="SILK_HAUTE_COUTURE",
            hue_class=HueFidelityClass.CRITICAL,
            hue_weight=0.95,
            allow_workshop_substitution=False,
            max_acceptable_delta_e=0.6,
        ),
        "POLY_SPANDEX_JERSEY": FabricHuePolicy(
            fabric_grade="POLY_SPANDEX_JERSEY",
            hue_class=HueFidelityClass.SENSITIVE,
            hue_weight=0.6,
            allow_workshop_substitution=True,
            max_acceptable_delta_e=1.2,
        ),
        "NYLON_TASLAN": FabricHuePolicy(
            fabric_grade="NYLON_TASLAN",
            hue_class=HueFidelityClass.SENSITIVE,
            hue_weight=0.55,
            allow_workshop_substitution=True,
            max_acceptable_delta_e=1.4,
        ),
        "COMBED_COTTON_TWILL": FabricHuePolicy(
            fabric_grade="COMBED_COTTON_TWILL",
            hue_class=HueFidelityClass.STANDARD,
            hue_weight=0.35,
            allow_workshop_substitution=True,
            max_acceptable_delta_e=2.0,
        ),
        "HEAVY_CANVAS": FabricHuePolicy(
            fabric_grade="HEAVY_CANVAS",
            hue_class=HueFidelityClass.STANDARD,
            hue_weight=0.3,
            allow_workshop_substitution=True,
            max_acceptable_delta_e=2.5,
        ),
    }
