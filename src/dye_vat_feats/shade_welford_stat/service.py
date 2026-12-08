"""Welford online mean/variance engine immune to 1e5 constant offsets and zero-variance inputs."""

from __future__ import annotations

import math
from decimal import Decimal, getcontext
from typing import Iterable, Sequence

from dye_vat_feats.shade_welford_stat.contracts import (
    NormalizedShadeVector,
    WelfordAccumulatorState,
    WelfordConfig,
    WelfordStatError,
)

TRACKED_SHADE_FEATURES = ("delta_e", "bath_ph", "bath_temp_c")


class ShadeWelfordEngine:
    """Maintains per-feature Welford accumulators with Chan parallel merge and safe z-scoring."""

    def __init__(self, config: WelfordConfig | None = None) -> None:
        self.config = config or WelfordConfig()
        self._states: dict[str, WelfordAccumulatorState] = {
            name: WelfordAccumulatorState(feature_name=name)
            for name in TRACKED_SHADE_FEATURES
        }

    def reset(self) -> None:
        self._states = {
            name: WelfordAccumulatorState(feature_name=name)
            for name in TRACKED_SHADE_FEATURES
        }

    def get_state(self, feature_name: str) -> WelfordAccumulatorState:
        if feature_name not in self._states:
            self._states[feature_name] = WelfordAccumulatorState(feature_name=feature_name)
        return self._states[feature_name]

    def update_scalar(self, feature_name: str, value: float) -> WelfordAccumulatorState:
        val = float(value)
        if not math.isfinite(val):
            raise WelfordStatError(f"Non-finite value for {feature_name}: {value!r}")
        st = self.get_state(feature_name)
        st.count += 1
        delta = val - st.mean
        st.mean += delta / st.count
        delta2 = val - st.mean
        # Guard against negative floating rounding near zero
        st.m2 = max(0.0, st.m2 + delta * delta2)
        st.min_val = val if st.min_val is None else min(st.min_val, val)
        st.max_val = val if st.max_val is None else max(st.max_val, val)
        return st

    def update_batch(self, feature_name: str, values: Iterable[float]) -> WelfordAccumulatorState:
        st = self.get_state(feature_name)
        for v in values:
            st = self.update_scalar(feature_name, v)
        return st

    def variance_of(self, feature_name: str) -> float:
        st = self.get_state(feature_name)
        if st.count == 0:
            return 0.0
        denom = st.count - self.config.ddof
        if denom <= 0:
            return 0.0
        return max(0.0, st.m2 / denom)

    def std_of(self, feature_name: str) -> float:
        var = self.variance_of(feature_name)
        # eps strictly inside sqrt(var + eps) prevents zero-division and derivative blowup
        return math.sqrt(var + self.config.eps)

    def normalize_scalar(self, feature_name: str, value: float) -> tuple[float, bool, bool]:
        val = float(value)
        if not math.isfinite(val):
            raise WelfordStatError(f"Cannot normalize non-finite value for {feature_name}: {value!r}")
        st = self.get_state(feature_name)
        if st.count == 0:
            return 0.0, True, False
        var = self.variance_of(feature_name)
        zero_var = var <= 1e-15
        denom = math.sqrt(var + self.config.eps)
        raw_z = (val - st.mean) / denom
        clipped = False
        if raw_z > self.config.clip_z:
            raw_z = self.config.clip_z
            clipped = True
        elif raw_z < -self.config.clip_z:
            raw_z = -self.config.clip_z
            clipped = True
        if zero_var and abs(val - st.mean) <= 1e-12:
            raw_z = 0.0
        return round(raw_z, 8), zero_var, clipped

    def update_and_normalize_shade(
        self,
        lot_id: str,
        delta_e: float,
        bath_ph: float,
        bath_temp_c: float,
        fit_before_transform: bool = True,
    ) -> NormalizedShadeVector:
        inputs = {
            "delta_e": float(delta_e),
            "bath_ph": float(bath_ph),
            "bath_temp_c": float(bath_temp_c),
        }
        if fit_before_transform:
            for name, val in inputs.items():
                self.update_scalar(name, val)

        z_scores: dict[str, float] = {}
        means: dict[str, float] = {}
        variances: dict[str, float] = {}
        zero_flags: dict[str, bool] = {}
        clip_flags: dict[str, bool] = {}
        reasons: list[str] = []

        for name, val in inputs.items():
            z_val, is_zv, is_clip = self.normalize_scalar(name, val)
            z_scores[name] = z_val
            means[name] = round(self.get_state(name).mean, 8)
            variances[name] = round(self.variance_of(name), 10)
            zero_flags[name] = is_zv
            clip_flags[name] = is_clip
            if is_zv:
                reasons.append(f"ZERO_VARIANCE_CLAMPED:{name}")
            if is_clip:
                reasons.append(f"Z_SCORE_CLIPPED:{name}")

        return NormalizedShadeVector(
            lot_id=lot_id,
            z_delta_e=z_scores["delta_e"],
            z_bath_ph=z_scores["bath_ph"],
            z_bath_temp_c=z_scores["bath_temp_c"],
            raw_values=inputs,
            means=means,
            variances=variances,
            zero_var_flags=zero_flags,
            clipped_flags=clip_flags,
            reason_codes=reasons,
        )

    @staticmethod
    def merge_states(
        left: WelfordAccumulatorState,
        right: WelfordAccumulatorState,
    ) -> WelfordAccumulatorState:
        """Chan's parallel Welford merge combining two shard states without precision loss."""
        if left.feature_name != right.feature_name:
            raise WelfordStatError("Cannot merge accumulators of different features")
        if left.count == 0:
            return WelfordAccumulatorState(**right.to_dict())
        if right.count == 0:
            return WelfordAccumulatorState(**left.to_dict())

        total_n = left.count + right.count
        delta = right.mean - left.mean
        merged_mean = left.mean + delta * (right.count / total_n)
        merged_m2 = left.m2 + right.m2 + (delta * delta) * (left.count * right.count / total_n)
        merged_min = min(
            left.min_val if left.min_val is not None else right.min_val,
            right.min_val if right.min_val is not None else left.min_val,
        )
        merged_max = max(
            left.max_val if left.max_val is not None else right.max_val,
            right.max_val if right.max_val is not None else left.max_val,
        )
        return WelfordAccumulatorState(
            feature_name=left.feature_name,
            count=total_n,
            mean=merged_mean,
            m2=max(0.0, merged_m2),
            min_val=merged_min,
            max_val=merged_max,
        )

    @staticmethod
    def compute_decimal_reference_variance(values: Sequence[float], ddof: int = 0) -> float:
        """High-precision Decimal reference variance for numerical stability verification."""
        if not values:
            return 0.0
        denom = len(values) - ddof
        if denom <= 0:
            return 0.0
        getcontext().prec = 50
        dec_vals = [Decimal(str(float(v))) for v in values]
        mean = sum(dec_vals) / Decimal(len(dec_vals))
        ss = sum((x - mean) * (x - mean) for x in dec_vals)
        return float(ss / Decimal(denom))

    def snapshot_state(self) -> dict[str, dict[str, object]]:
        return {name: st.to_dict() for name, st in sorted(self._states.items())}

    def restore_state(self, snapshot: dict[str, dict[str, object]]) -> None:
        restored: dict[str, WelfordAccumulatorState] = {}
        for name, raw in snapshot.items():
            restored[name] = WelfordAccumulatorState.from_dict(raw)
        self._states = restored
