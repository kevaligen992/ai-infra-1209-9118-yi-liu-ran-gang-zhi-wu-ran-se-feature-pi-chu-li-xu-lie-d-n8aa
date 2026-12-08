"""Contracts for Welford online statistics and zero-variance safe shade normalization."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class WelfordStatError(ValueError):
    """Raised on invalid Welford configuration or non-finite numeric input."""


@dataclass(frozen=True)
class WelfordConfig:
    eps: float = 1e-8
    clip_z: float = 10.0
    ddof: int = 0

    def __post_init__(self) -> None:
        if self.eps <= 0.0:
            raise WelfordStatError("Welford eps must be strictly positive")
        if self.clip_z <= 0.0:
            raise WelfordStatError("clip_z must be strictly positive")
        if self.ddof not in (0, 1):
            raise WelfordStatError("ddof must be 0 or 1")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WelfordConfig":
        return cls(
            eps=float(raw.get("eps", 1e-8)),
            clip_z=float(raw.get("clip_z", 10.0)),
            ddof=int(raw.get("ddof", 0)),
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
