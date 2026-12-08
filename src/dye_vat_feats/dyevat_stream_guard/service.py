"""Point-in-time feature frame builder preventing future colorfastness label leakage."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Sequence

from dye_vat_feats.dyevat_stream_guard.contracts import (
    ColorfastnessAssay,
    DyeTelemetryTick,
    PointInTimeFrame,
    StreamGuardError,
    TemporalWindowConfig,
)


def parse_utc_epoch(ts: str | float | int) -> float:
    """Normalize ISO-8601 (Z / offset) or numeric timestamps into UTC epoch seconds."""
    if isinstance(ts, (int, float)):
        val = float(ts)
        if not math.isfinite(val):
            raise StreamGuardError(f"Non-finite numeric timestamp: {ts}")
        return val
    if not isinstance(ts, str) or not ts.strip():
        raise StreamGuardError(f"Empty or invalid timestamp: {ts!r}")
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise StreamGuardError(f"Unparseable ISO timestamp {ts!r}: {exc}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def epoch_to_utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _linear_slope_per_min(points: list[tuple[float, float | None]]) -> float:
    valid = [(t, v) for t, v in points if v is not None and math.isfinite(v)]
    if len(valid) < 2:
        return 0.0
    t0 = valid[0][0]
    xs = [(t - t0) / 60.0 for t, _ in valid]
    ys = [float(v) for _, v in valid]
    x_mean = sum(xs) / len(xs)
    y_mean = sum(ys) / len(ys)
    num = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
    den = sum((x - x_mean) ** 2 for x in xs)
    if den <= 1e-12:
        return 0.0
    return round(num / den, 8)


class DyeVatStreamGuard:
    """Enforces strict causal boundaries on dye vat telemetry and finished-fabric lab assays."""

    def __init__(self, default_config: TemporalWindowConfig | None = None) -> None:
        self.default_config = default_config or TemporalWindowConfig()

    def assemble_point_in_time_frame(
        self,
        ticks: Sequence[DyeTelemetryTick],
        assays: Sequence[ColorfastnessAssay],
        lot_id: str,
        vat_id: str,
        as_of_ts: str | float,
        config: TemporalWindowConfig | None = None,
    ) -> PointInTimeFrame:
        cfg = config or self.default_config
        if cfg.lookback_sec <= 0.0:
            raise StreamGuardError("lookback_sec must be strictly positive")
        if cfg.min_lag_sec < 0.0:
            raise StreamGuardError("min_lag_sec cannot be negative")

        as_of_epoch = parse_utc_epoch(as_of_ts)
        tick_cutoff = as_of_epoch - cfg.min_lag_sec
        tick_floor = tick_cutoff - cfg.lookback_sec

        reason_codes: list[str] = []
        eligible_ticks: list[tuple[float, float, int, DyeTelemetryTick]] = []
        excluded_future_ticks = 0
        excluded_stale_ticks = 0

        for idx, tick in enumerate(ticks):
            if tick.lot_id != lot_id:
                continue
            ev_epoch = parse_utc_epoch(tick.event_ts)
            ing_epoch = parse_utc_epoch(tick.ingest_ts)
            # Both event time and ingest time must precede or equal the causal cutoff
            effective_epoch = max(ev_epoch, ing_epoch)
            if effective_epoch > tick_cutoff:
                excluded_future_ticks += 1
                continue
            if ev_epoch < tick_floor:
                excluded_stale_ticks += 1
                continue
            eligible_ticks.append((ev_epoch, ing_epoch, idx, tick))

        # Deterministic sorting invariant to input permutation
        eligible_ticks.sort(
            key=lambda item: (
                item[0],
                item[1],
                item[3].fabric_sku,
                item[3].probe_status,
                item[3].delta_e if item[3].delta_e is not None else -9999.0,
            )
        )

        if excluded_future_ticks > 0:
            reason_codes.append("FUTURE_TELEMETRY_DROPPED")
        if excluded_stale_ticks > 0:
            reason_codes.append("OUT_OF_WINDOW_TICKS_DROPPED")
        if not eligible_ticks:
            reason_codes.append("NO_ELIGIBLE_CAUSAL_TICKS")

        # Strict anti-leakage on finished-fabric colorfastness lab assays:
        # 1) Never use any assay belonging to the target lot_id (that is the outcome label).
        # 2) Never use any assay recorded after (or at, when strict_assay_lt) tick_cutoff.
        excluded_future_assays = 0
        excluded_same_lot_assays = 0
        prior_assays: list[tuple[float, ColorfastnessAssay]] = []

        for assay in assays:
            if assay.lot_id == lot_id:
                excluded_same_lot_assays += 1
                continue
            assay_epoch = parse_utc_epoch(assay.assay_ts)
            is_future = assay_epoch >= tick_cutoff if cfg.strict_assay_lt else assay_epoch > tick_cutoff
            if is_future:
                excluded_future_assays += 1
                continue
            if as_of_epoch - assay_epoch > cfg.max_assay_age_sec:
                continue
            prior_assays.append((assay_epoch, assay))

        prior_assays.sort(key=lambda item: (item[0], item[1].lot_id))

        if excluded_same_lot_assays > 0:
            reason_codes.append("TARGET_LOT_ASSAY_BLOCKED")
        if excluded_future_assays > 0:
            reason_codes.append("FUTURE_ASSAY_LEAKAGE_BLOCKED")

        if prior_assays:
            n_prior = len(prior_assays)
            prior_mean_wash = round(
                sum(a.wash_fastness_grade for _, a in prior_assays) / n_prior, 6
            )
            prior_mean_de = round(
                sum(a.finished_delta_e for _, a in prior_assays) / n_prior, 6
            )
            prior_pass_rate = round(
                sum(1.0 for _, a in prior_assays if a.pass_flag) / n_prior, 6
            )
        else:
            prior_mean_wash = None
            prior_mean_de = None
            prior_pass_rate = None
            reason_codes.append("NO_PRIOR_ASSAY_HISTORY")

        temp_pts = [(ev, t.bath_temp_c) for ev, _, _, t in eligible_ticks]
        ph_pts = [(ev, t.bath_ph) for ev, _, _, t in eligible_ticks]
        de_pts = [(ev, t.delta_e) for ev, _, _, t in eligible_ticks]

        temp_ramp = _linear_slope_per_min(temp_pts)
        ph_drift = _linear_slope_per_min(ph_pts)
        de_slope = _linear_slope_per_min(de_pts)

        latest_age: float | None = None
        if eligible_ticks:
            latest_age = round(max(0.0, as_of_epoch - eligible_ticks[-1][0]), 6)

        ordered_steps: list[dict[str, object]] = []
        for ev_epoch, _, _, t in eligible_ticks:
            ordered_steps.append(
                {
                    "event_epoch": ev_epoch,
                    "event_iso": epoch_to_utc_iso(ev_epoch),
                    "age_sec": round(max(0.0, as_of_epoch - ev_epoch), 6),
                    "fabric_gsm": t.fabric_gsm,
                    "bath_temp_c": t.bath_temp_c,
                    "bath_ph": t.bath_ph,
                    "delta_e": t.delta_e,
                    "nozzle_pressure_kpa": t.nozzle_pressure_kpa,
                    "liquor_ratio": t.liquor_ratio,
                    "salt_g_per_l": t.salt_g_per_l,
                    "probe_status": t.probe_status,
                }
            )

        return PointInTimeFrame(
            lot_id=lot_id,
            vat_id=vat_id,
            as_of_epoch=as_of_epoch,
            as_of_iso=epoch_to_utc_iso(as_of_epoch),
            included_tick_count=len(eligible_ticks),
            excluded_future_ticks=excluded_future_ticks,
            excluded_stale_ticks=excluded_stale_ticks,
            excluded_future_assays=excluded_future_assays,
            excluded_same_lot_assays=excluded_same_lot_assays,
            prior_assay_count=len(prior_assays),
            prior_mean_wash_fastness=prior_mean_wash,
            prior_mean_finished_delta_e=prior_mean_de,
            prior_pass_rate=prior_pass_rate,
            temp_ramp_c_per_min=temp_ramp,
            ph_drift_per_min=ph_drift,
            delta_e_slope_per_min=de_slope,
            latest_tick_age_sec=latest_age,
            ordered_tick_steps=ordered_steps,
            reason_codes=reason_codes,
        )

    def build_causal_timeline(
        self,
        ticks: Sequence[DyeTelemetryTick],
        assays: Sequence[ColorfastnessAssay],
        lot_id: str,
        vat_id: str,
        cutoff_timestamps: Sequence[str | float],
        config: TemporalWindowConfig | None = None,
    ) -> list[PointInTimeFrame]:
        """Assemble monotonically ordered point-in-time frames across multiple query times."""
        ordered_cutoffs = sorted(cutoff_timestamps, key=parse_utc_epoch)
        return [
            self.assemble_point_in_time_frame(
                ticks=ticks,
                assays=assays,
                lot_id=lot_id,
                vat_id=vat_id,
                as_of_ts=ts,
                config=config,
            )
            for ts in ordered_cutoffs
        ]
