"""Contracts for batch-invariant sequence packing, temperature scaling, and OOD detection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class BatchPackerError(ValueError):
    """Raised on malformed sequence dimensions or invalid calibration parameters."""


@dataclass(frozen=True)
class FeatureSequenceSample:
    lot_id: str
    vat_id: str
    steps: tuple[tuple[float, ...], ...]
    raw_delta_e: float = 0.0
    raw_ph: float = 7.0
    raw_temp_c: float = 80.0

    @classmethod
    def from_lists(
        cls,
        lot_id: str,
        vat_id: str,
        steps: list[list[float]],
        raw_delta_e: float = 0.0,
        raw_ph: float = 7.0,
        raw_temp_c: float = 80.0,
    ) -> "FeatureSequenceSample":
        return cls(
            lot_id=lot_id,
            vat_id=vat_id,
            steps=tuple(tuple(float(x) for x in row) for row in steps),
            raw_delta_e=float(raw_delta_e),
            raw_ph=float(raw_ph),
            raw_temp_c=float(raw_temp_c),
        )


@dataclass(frozen=True)
class BatchPackerConfig:
    temperature: float = 1.25
    weights: tuple[float, ...] = (0.55, -0.35, 0.42, 0.28, -0.18, 0.22)
    bias: float = -0.40
    ood_energy_threshold: float = -0.95
    ood_distance_threshold: float = 4.2
    calibration_ece_bins: int = 10

    def __post_init__(self) -> None:
        if self.temperature <= 0.0:
            raise BatchPackerError("temperature must be strictly positive")
        if not self.weights:
            raise BatchPackerError("weights cannot be empty")
        if self.calibration_ece_bins <= 0:
            raise BatchPackerError("calibration_ece_bins must be positive")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BatchPackerConfig":
        return cls(
            temperature=float(raw.get("temperature", 1.25)),
            weights=tuple(float(w) for w in raw.get("weights", [0.55, -0.35, 0.42, 0.28, -0.18, 0.22])),
            bias=float(raw.get("bias", -0.40)),
            ood_energy_threshold=float(raw.get("ood_energy_threshold", -0.95)),
            ood_distance_threshold=float(raw.get("ood_distance_threshold", 4.2)),
            calibration_ece_bins=int(raw.get("calibration_ece_bins", 10)),
        )


@dataclass(frozen=True)
class PackedBatchOutput:
    batch_size: int
    max_seq_len: int
    feature_dim: int
    lot_ids: tuple[str, ...]
    attention_mask: tuple[tuple[int, ...], ...]
    sample_scores: tuple[float, ...]
    sample_probabilities: tuple[float, ...]
    free_energies: tuple[float, ...]
    feature_distances: tuple[float, ...]
    ood_flags: tuple[bool, ...]
    reason_codes: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    safety_gate_flags: tuple[bool, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CalibrationReport:
    fitted_temperature: float
    before_ece: float
    after_ece: float
    before_nll: float
    after_nll: float
