"""Contracts for causal point-in-time dyeing telemetry and assay leakage isolation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class StreamGuardError(ValueError):
    """Raised when telemetry timestamps or temporal cutoff parameters are invalid."""


@dataclass(frozen=True)
class DyeTelemetryTick:
    lot_id: str
    vat_id: str
    fabric_sku: str
    fabric_gsm: float
    event_ts: str | float
    ingest_ts: str | float
    bath_temp_c: float | None
    bath_ph: float | None
    delta_e: float | None
    nozzle_pressure_kpa: float | None
    liquor_ratio: float | None
    salt_g_per_l: float | None
    probe_status: str = "LIVE"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DyeTelemetryTick":
        return cls(
            lot_id=str(raw["lot_id"]),
            vat_id=str(raw["vat_id"]),
            fabric_sku=str(raw.get("fabric_sku", "UNKNOWN_SKU")),
            fabric_gsm=float(raw.get("fabric_gsm", 200.0)),
            event_ts=raw["event_ts"],
            ingest_ts=raw.get("ingest_ts", raw["event_ts"]),
            bath_temp_c=_opt_float(raw.get("bath_temp_c")),
            bath_ph=_opt_float(raw.get("bath_ph")),
            delta_e=_opt_float(raw.get("delta_e")),
            nozzle_pressure_kpa=_opt_float(raw.get("nozzle_pressure_kpa")),
            liquor_ratio=_opt_float(raw.get("liquor_ratio")),
            salt_g_per_l=_opt_float(raw.get("salt_g_per_l")),
            probe_status=str(raw.get("probe_status", "LIVE")).upper(),
        )


@dataclass(frozen=True)
class ColorfastnessAssay:
    lot_id: str
    assay_ts: str | float
    wash_fastness_grade: float
    rub_fastness_grade: float
    finished_delta_e: float
    pass_flag: bool

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ColorfastnessAssay":
        return cls(
            lot_id=str(raw["lot_id"]),
            assay_ts=raw["assay_ts"],
            wash_fastness_grade=float(raw["wash_fastness_grade"]),
            rub_fastness_grade=float(raw["rub_fastness_grade"]),
            finished_delta_e=float(raw["finished_delta_e"]),
            pass_flag=bool(raw["pass_flag"]),
        )


@dataclass(frozen=True)
class TemporalWindowConfig:
    lookback_sec: float = 3600.0
    min_lag_sec: float = 0.0
    strict_assay_lt: bool = True
    max_assay_age_sec: float = 86400.0 * 30.0


@dataclass(frozen=True)
class PointInTimeFrame:
    lot_id: str
    vat_id: str
    as_of_epoch: float
    as_of_iso: str
    included_tick_count: int
    excluded_future_ticks: int
    excluded_stale_ticks: int
    excluded_future_assays: int
    excluded_same_lot_assays: int
    prior_assay_count: int
    prior_mean_wash_fastness: float | None
    prior_mean_finished_delta_e: float | None
    prior_pass_rate: float | None
    temp_ramp_c_per_min: float
    ph_drift_per_min: float
    delta_e_slope_per_min: float
    latest_tick_age_sec: float | None
    ordered_tick_steps: list[dict[str, Any]] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    return float(val)
