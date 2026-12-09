"""Contracts for power-loss resume, bounded checkpoints, and probe-reconnect jump suppression."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ResumeGuardError(ValueError):
    """Raised on invalid resume-guard configuration or checkpoint payloads."""


class ReconnectDecision(str, Enum):
    """Outcome of evaluating the first live frame after a probe reconnect."""

    ACCEPT_LIVE = "ACCEPT_LIVE"
    BLEND_RECONNECT = "BLEND_RECONNECT"
    HOLD_LAST_STABLE = "HOLD_LAST_STABLE"


class BudgetStatus(str, Enum):
    """Whether the resumed run still fits inside the single-pass time/memory baseline."""

    WITHIN_BUDGET = "WITHIN_BUDGET"
    BUDGET_WARNING = "BUDGET_WARNING"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"


@dataclass(frozen=True)
class ShadeReading:
    """One normalized spectrophotometer / bath reading on a single vat."""

    epoch: float
    delta_e: float
    bath_ph: float
    bath_temp_c: float
    probe_status: str = "LIVE"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ShadeReading":
        return cls(
            epoch=float(raw["epoch"]),
            delta_e=float(raw["delta_e"]),
            bath_ph=float(raw["bath_ph"]),
            bath_temp_c=float(raw["bath_temp_c"]),
            probe_status=str(raw.get("probe_status", "LIVE")).upper(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch": float(self.epoch),
            "delta_e": float(self.delta_e),
            "bath_ph": float(self.bath_ph),
            "bath_temp_c": float(self.bath_temp_c),
            "probe_status": self.probe_status,
        }


@dataclass(frozen=True)
class JumpGuardConfig:
    """Tunable thresholds for first-frame reconnect jump suppression.

    The guard compares the reconnected live frame against the last *stable* pre-outage reading.
    A jump beyond ``hard_jump_sigma`` (in robust MAD units) is held, a jump beyond
    ``soft_jump_sigma`` is blended, and smaller jumps are accepted.
    """

    warmup_samples: int = 3
    hard_jump_sigma: float = 6.0
    soft_jump_sigma: float = 2.5
    blend_alpha: float = 0.35
    mad_floor: dict[str, float] = field(
        default_factory=lambda: {
            "delta_e": 0.05,
            "bath_ph": 0.10,
            "bath_temp_c": 1.5,
        }
    )

    def __post_init__(self) -> None:
        if self.warmup_samples < 1:
            raise ResumeGuardError("warmup_samples must be >= 1")
        if self.hard_jump_sigma <= self.soft_jump_sigma:
            raise ResumeGuardError("hard_jump_sigma must exceed soft_jump_sigma")
        if not (0.0 < self.blend_alpha < 1.0):
            raise ResumeGuardError("blend_alpha must be inside (0, 1)")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "JumpGuardConfig":
        floor_raw = raw.get("mad_floor", {}) or {}
        default_floor = {"delta_e": 0.05, "bath_ph": 0.10, "bath_temp_c": 1.5}
        default_floor.update({str(k): float(v) for k, v in floor_raw.items()})
        return cls(
            warmup_samples=int(raw.get("warmup_samples", 3)),
            hard_jump_sigma=float(raw.get("hard_jump_sigma", 6.0)),
            soft_jump_sigma=float(raw.get("soft_jump_sigma", 2.5)),
            blend_alpha=float(raw.get("blend_alpha", 0.35)),
            mad_floor=default_floor,
        )


@dataclass(frozen=True)
class ResumeBudgetConfig:
    """Single-pass baseline budget the resumed run must not exceed."""

    baseline_runtime_sec: float = 120.0
    runtime_warn_ratio: float = 0.85
    max_checkpoint_per_vat: int = 256
    max_tracked_vats: int = 512

    def __post_init__(self) -> None:
        if self.baseline_runtime_sec <= 0.0:
            raise ResumeGuardError("baseline_runtime_sec must be positive")
        if not (0.0 < self.runtime_warn_ratio <= 1.0):
            raise ResumeGuardError("runtime_warn_ratio must be inside (0, 1]")
        if self.max_checkpoint_per_vat < 1 or self.max_tracked_vats < 1:
            raise ResumeGuardError("checkpoint/vat caps must be positive")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ResumeBudgetConfig":
        return cls(
            baseline_runtime_sec=float(raw.get("baseline_runtime_sec", 120.0)),
            runtime_warn_ratio=float(raw.get("runtime_warn_ratio", 0.85)),
            max_checkpoint_per_vat=int(raw.get("max_checkpoint_per_vat", 256)),
            max_tracked_vats=int(raw.get("max_tracked_vats", 512)),
        )


@dataclass(frozen=True)
class SafetyEnvelope:
    """Absolute physical safe ranges; a single-sample vat is OOD if it breaches any bound."""

    delta_e_bounds: tuple[float, float] = (0.0, 8.0)
    ph_bounds: tuple[float, float] = (3.0, 12.0)
    temp_c_bounds: tuple[float, float] = (20.0, 145.0)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SafetyEnvelope":
        de = raw.get("delta_e_bounds", (0.0, 8.0))
        ph = raw.get("ph_bounds", (3.0, 12.0))
        tp = raw.get("temp_c_bounds", (20.0, 145.0))
        return cls(
            delta_e_bounds=(float(de[0]), float(de[1])),
            ph_bounds=(float(ph[0]), float(ph[1])),
            temp_c_bounds=(float(tp[0]), float(tp[1])),
        )

    def breaches(self, reading: ShadeReading) -> list[str]:
        reasons: list[str] = []
        if not (self.delta_e_bounds[0] <= reading.delta_e <= self.delta_e_bounds[1]):
            reasons.append("SAFETY_DELTA_E_BREACH")
        if not (self.ph_bounds[0] <= reading.bath_ph <= self.ph_bounds[1]):
            reasons.append("SAFETY_PH_BREACH")
        if not (self.temp_c_bounds[0] <= reading.bath_temp_c <= self.temp_c_bounds[1]):
            reasons.append("SAFETY_TEMP_BREACH")
        return reasons


@dataclass(frozen=True)
class ReconnectEvaluation:
    vat_id: str
    decision: ReconnectDecision
    accepted_reading: ShadeReading
    raw_reading: ShadeReading
    reference_reading: ShadeReading | None
    max_jump_sigma: float
    safety_breach_codes: list[str] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class VatCheckpoint:
    """Bounded, hash-able per-vat resume state (ring-buffer truncated on persist)."""

    vat_id: str
    last_stable_reading: ShadeReading | None
    stable_history: list[ShadeReading]
    outage_count: int
    reconnect_count: int
    last_event_epoch: float
    isolated: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "vat_id": self.vat_id,
            "last_stable_reading": (
                self.last_stable_reading.to_dict() if self.last_stable_reading is not None else None
            ),
            "stable_history": [r.to_dict() for r in self.stable_history],
            "outage_count": self.outage_count,
            "reconnect_count": self.reconnect_count,
            "last_event_epoch": float(self.last_event_epoch),
            "isolated": self.isolated,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "VatCheckpoint":
        history = [ShadeReading.from_dict(r) for r in raw.get("stable_history", [])]
        last_raw = raw.get("last_stable_reading")
        return cls(
            vat_id=str(raw["vat_id"]),
            last_stable_reading=ShadeReading.from_dict(last_raw) if last_raw else None,
            stable_history=history,
            outage_count=int(raw.get("outage_count", 0)),
            reconnect_count=int(raw.get("reconnect_count", 0)),
            last_event_epoch=float(raw.get("last_event_epoch", 0.0)),
            isolated=bool(raw.get("isolated", True)),
        )


@dataclass(frozen=True)
class BudgetReport:
    status: BudgetStatus
    elapsed_sec: float
    baseline_runtime_sec: float
    elapsed_ratio: float
    tracked_vat_count: int
    max_tracked_vats: int
    total_checkpoint_samples: int
    eviction_count: int
    reason_codes: list[str] = field(default_factory=list)


def robust_mad(values: list[float], floor: float) -> float:
    """Median absolute deviation scaled to a robust sigma, clamped to a positive floor."""
    if not values:
        return float(floor)
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
    deviations = sorted(abs(v - median) for v in values)
    dmid = len(deviations) // 2
    mad = (
        deviations[dmid]
        if len(deviations) % 2
        else 0.5 * (deviations[dmid - 1] + deviations[dmid])
    )
    sigma = 1.4826 * mad
    if not math.isfinite(sigma) or sigma <= 0.0:
        return float(floor)
    return max(float(floor), sigma)
