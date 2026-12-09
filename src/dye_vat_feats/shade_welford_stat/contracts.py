"""Contracts for Welford online statistics and zero-variance safe shade normalization."""

from __future__ import annotations

from dataclasses import dataclass, field, field
from typing import Any


class WelfordStatError(ValueError):
    """Raised on invalid Welford configuration or non-finite numeric input."""


@dataclass(frozen=True)
class WelfordConfig:
    eps: float = 1e-8
    clip_z: float = 10.0
    ddof: int = 0
    # Workshop-level robust reference scales used ONLY when a vat has zero/insufficient
    # in-vat variance, so an isolated vat never borrows another vat's running statistics.
    reference_scale: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.eps <= 0.0:
            raise WelfordStatError("Welford eps must be strictly positive")
        if self.clip_z <= 0.0:
            raise WelfordStatError("clip_z must be strictly positive")
        if self.ddof not in (0, 1):
            raise WelfordStatError("ddof must be 0 or 1")
        for key, val in self.reference_scale.items():
            if not isinstance(key, str) or float(val) <= 0.0:
                raise WelfordStatError(f"reference_scale[{key!r}] must be a positive number")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WelfordConfig":
        ref_raw = raw.get("reference_scale", {}) or {}
        return cls(
            eps=float(raw.get("eps", 1e-8)),
            clip_z=float(raw.get("clip_z", 10.0)),
            ddof=int(raw.get("ddof", 0)),
            reference_scale={str(k): float(v) for k, v in dict(ref_raw).items()},
        )


@dataclass
class WelfordAccumulatorState:
    feature_name: str
    count: int = 0
    mean: float = 0.0
    m2: float = 0.0
    min_val: float | None = None
    max_val: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_name": self.feature_name,
            "count": self.count,
            "mean": self.mean,
            "m2": self.m2,
            "min_val": self.min_val,
            "max_val": self.max_val,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WelfordAccumulatorState":
        return cls(
            feature_name=str(raw["feature_name"]),
            count=int(raw["count"]),
            mean=float(raw["mean"]),
            m2=float(raw["m2"]),
            min_val=float(raw["min_val"]) if raw.get("min_val") is not None else None,
            max_val=float(raw["max_val"]) if raw.get("max_val") is not None else None,
        )


@dataclass(frozen=True)
class NormalizedShadeVector:
    lot_id: str
    z_delta_e: float
    z_bath_ph: float
    z_bath_temp_c: float
    raw_values: dict[str, float]
    means: dict[str, float]
    variances: dict[str, float]
    zero_var_flags: dict[str, bool]
    clipped_flags: dict[str, bool]
    reason_codes: list[str] = field(default_factory=list)
