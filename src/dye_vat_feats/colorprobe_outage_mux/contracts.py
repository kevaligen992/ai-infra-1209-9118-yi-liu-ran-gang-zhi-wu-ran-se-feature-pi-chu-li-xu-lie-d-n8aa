"""Contracts for 3-tier spectrophotometer outage fallback and GSM baseline resolution."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ProbeTier(str, Enum):
    TIER1_LIVE_PROBE = "TIER1_LIVE_PROBE"
    TIER2_VESSEL_WINDOW = "TIER2_VESSEL_WINDOW"
    TIER3_GSM_BASELINE = "TIER3_GSM_BASELINE"
    TIER4_GLOBAL_SAFE = "TIER4_GLOBAL_SAFE"


@dataclass(frozen=True)
class FabricGsmBaseline:
    fabric_grade: str
    gsm_min: float
    gsm_max: float
    base_delta_e: float
    base_ph: float
    base_temp_c: float
    sample_count: int
    config_hash: str = ""

    @property
    def gsm_midpoint(self) -> float:
        return 0.5 * (self.gsm_min + self.gsm_max)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], config_hash: str = "") -> "FabricGsmBaseline":
        return cls(
            fabric_grade=str(raw["fabric_grade"]).upper(),
            gsm_min=float(raw["gsm_min"]),
            gsm_max=float(raw["gsm_max"]),
            base_delta_e=float(raw["base_delta_e"]),
            base_ph=float(raw["base_ph"]),
            base_temp_c=float(raw["base_temp_c"]),
            sample_count=int(raw.get("sample_count", 1)),
            config_hash=str(raw.get("config_hash", config_hash)),
        )


@dataclass(frozen=True)
class VesselWindowSample:
    vat_id: str
    observed_epoch: float
    delta_e: float
    bath_ph: float
    bath_temp_c: float


@dataclass(frozen=True)
class ProbeMuxConfig:
    max_probe_age_sec: float = 180.0
    vessel_window_ttl_sec: float = 1800.0
    decay_half_life_sec: float = 300.0
    ph_bounds: tuple[float, float] = (2.0, 13.5)
    temp_c_bounds: tuple[float, float] = (15.0, 155.0)
    delta_e_bounds: tuple[float, float] = (0.0, 35.0)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProbeMuxConfig":
        return cls(
            max_probe_age_sec=float(raw.get("max_probe_age_sec", 180.0)),
            vessel_window_ttl_sec=float(raw.get("vessel_window_ttl_sec", 1800.0)),
            decay_half_life_sec=float(raw.get("decay_half_life_sec", 300.0)),
            ph_bounds=(float(raw["ph_bounds"][0]), float(raw["ph_bounds"][1]))
            if "ph_bounds" in raw
            else (2.0, 13.5),
            temp_c_bounds=(float(raw["temp_c_bounds"][0]), float(raw["temp_c_bounds"][1]))
            if "temp_c_bounds" in raw
            else (15.0, 155.0),
            delta_e_bounds=(float(raw["delta_e_bounds"][0]), float(raw["delta_e_bounds"][1]))
            if "delta_e_bounds" in raw
            else (0.0, 35.0),
        )


@dataclass(frozen=True)
class ProbeMuxResult:
    lot_id: str
    vat_id: str
    fabric_grade: str
    fabric_gsm: float
    selected_tier: ProbeTier
    delta_e: float
    bath_ph: float
    bath_temp_c: float
    is_imputed: bool
    confidence_weight: float
    staleness_sec: float
    config_hash: str
    cache_hit: bool
    reason_codes: list[str] = field(default_factory=list)
