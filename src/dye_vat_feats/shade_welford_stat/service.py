"""Welford online mean/variance engine immune to 1e5 constant offsets and zero-variance inputs.

The engine keeps one independent triple of accumulators (delta_e / bath_ph / bath_temp_c)
per vat key so that a faulted vat can never leak its running statistics into a neighbouring
vat. A legacy global scope (key ``"__global__"``) preserves the original single-scope API used
by callers that update scalar features directly or that omit a vat dimension.
"""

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

GLOBAL_SCOPE = "__global__"


class ShadeWelfordEngine:
    """Maintains per-vat, per-feature Welford accumulators with Chan parallel merge and safe z-scoring."""

    def __init__(self, config: WelfordConfig | None = None) -> None:
        self.config = config or WelfordConfig()
        # scope_key -> feature_name -> accumulator state
        self._scopes: dict[str, dict[str, WelfordAccumulatorState]] = {
            GLOBAL_SCOPE: {
                name: WelfordAccumulatorState(feature_name=name)
                for name in TRACKED_SHADE_FEATURES
            }
        }

    def reset(self) -> None:
        self._scopes = {
            GLOBAL_SCOPE: {
                name: WelfordAccumulatorState(feature_name=name)
                for name in TRACKED_SHADE_FEATURES
            }
        }

    @staticmethod
    def _scope_key(vat_id: str | None) -> str:
        if vat_id is None or str(vat_id).strip() == "":
            return GLOBAL_SCOPE
        return str(vat_id)

    def _ensure_scope(self, scope_key: str) -> dict[str, WelfordAccumulatorState]:
        scope = self._scopes.get(scope_key)
        if scope is None:
            scope = {
                name: WelfordAccumulatorState(feature_name=name)
                for name in TRACKED_SHADE_FEATURES
            }
            self._scopes[scope_key] = scope
        return scope

    @property
    def tracked_scopes(self) -> tuple[str, ...]:
        """Return all isolated vat scope keys (excluding the legacy global scope)."""
        return tuple(sorted(k for k in self._scopes if k != GLOBAL_SCOPE))

    def get_state(self, feature_name: str, vat_id: str | None = None) -> WelfordAccumulatorState:
        scope = self._ensure_scope(self._scope_key(vat_id))
        if feature_name not in scope:
            scope[feature_name] = WelfordAccumulatorState(feature_name=feature_name)
        return scope[feature_name]

    def update_scalar(
        self,
        feature_name: str,
        value: float,
        vat_id: str | None = None,
    ) -> WelfordAccumulatorState:
        val = float(value)
        if not math.isfinite(val):
            raise WelfordStatError(f"Non-finite value for {feature_name}: {value!r}")
        st = self.get_state(feature_name, vat_id=vat_id)
        st.count += 1
        delta = val - st.mean
        st.mean += delta / st.count
        delta2 = val - st.mean
        # Guard against negative floating rounding near zero
        st.m2 = max(0.0, st.m2 + delta * delta2)
        st.min_val = val if st.min_val is None else min(st.min_val, val)
        st.max_val = val if st.max_val is None else max(st.max_val, val)
        return st

    def update_batch(
        self,
        feature_name: str,
        values: Iterable[float],
        vat_id: str | None = None,
    ) -> WelfordAccumulatorState:
        st = self.get_state(feature_name, vat_id=vat_id)
        for v in values:
            st = self.update_scalar(feature_name, v, vat_id=vat_id)
        return st

    def variance_of(self, feature_name: str, vat_id: str | None = None) -> float:
        st = self.get_state(feature_name, vat_id=vat_id)
        if st.count == 0:
            return 0.0
        denom = st.count - self.config.ddof
        if denom <= 0:
            return 0.0
        return max(0.0, st.m2 / denom)

    def std_of(self, feature_name: str, vat_id: str | None = None) -> float:
        var = self.variance_of(feature_name, vat_id=vat_id)
        # eps strictly inside sqrt(var + eps) prevents zero-division and derivative blowup
        return math.sqrt(var + self.config.eps)

    def normalize_scalar(
        self,
        feature_name: str,
        value: float,
        vat_id: str | None = None,
    ) -> tuple[float, bool, bool]:
        val = float(value)
        if not math.isfinite(val):
            raise WelfordStatError(f"Cannot normalize non-finite value for {feature_name}: {value!r}")
        st = self.get_state(feature_name, vat_id=vat_id)
        if st.count == 0:
            return 0.0, True, False
        var = self.variance_of(feature_name, vat_id=vat_id)
        zero_var = var <= 1e-15
        ref_scale = self.config.reference_scale.get(feature_name)
        if zero_var and ref_scale is not None and float(ref_scale) > 0.0:
            # Isolated cold-start / constant vat: scale against a workshop robust reference
            # instead of borrowing another vat's accumulator. Still flagged as zero-variance.
            raw_z = (val - st.mean) / float(ref_scale)
        else:
            denom = math.sqrt(var + self.config.eps)
            raw_z = (val - st.mean) / denom
        clipped = False
        if raw_z > self.config.clip_z:
            raw_z = self.config.clip_z
            clipped = True
        elif raw_z < -self.config.clip_z:
            raw_z = -self.config.clip_z
            clipped = True
        if zero_var and ref_scale is None and abs(val - st.mean) <= 1e-12:
            raw_z = 0.0
        return round(raw_z, 8), zero_var, clipped

    def update_and_normalize_shade(
        self,
        lot_id: str,
        delta_e: float,
        bath_ph: float,
        bath_temp_c: float,
        fit_before_transform: bool = True,
        vat_id: str | None = None,
    ) -> NormalizedShadeVector:
        # Isolate statistics per vat; fall back to lot_id-derived scope only when no vat is given.
        scope_vat = vat_id if vat_id is not None else lot_id
        inputs = {
            "delta_e": float(delta_e),
            "bath_ph": float(bath_ph),
            "bath_temp_c": float(bath_temp_c),
        }
        if fit_before_transform:
            for name, val in inputs.items():
                self.update_scalar(name, val, vat_id=scope_vat)

        z_scores: dict[str, float] = {}
        means: dict[str, float] = {}
        variances: dict[str, float] = {}
        zero_flags: dict[str, bool] = {}
        clip_flags: dict[str, bool] = {}
        reasons: list[str] = []

        for name, val in inputs.items():
            z_val, is_zv, is_clip = self.normalize_scalar(name, val, vat_id=scope_vat)
            z_scores[name] = z_val
            means[name] = round(self.get_state(name, vat_id=scope_vat).mean, 8)
            variances[name] = round(self.variance_of(name, vat_id=scope_vat), 10)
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
        """Legacy flat snapshot of the global scope (kept for backward compatibility)."""
        return {
            name: st.to_dict() for name, st in sorted(self._scopes[GLOBAL_SCOPE].items())
        }

    def restore_state(self, snapshot: dict[str, dict[str, object]]) -> None:
        """Restore the legacy global scope from a flat snapshot."""
        self._scopes[GLOBAL_SCOPE] = {
            name: WelfordAccumulatorState.from_dict(raw) for name, raw in snapshot.items()
        }

    def snapshot_vat_scopes(self) -> dict[str, dict[str, dict[str, object]]]:
        """JSON-serialisable checkpoint of every isolated vat scope (bounded by prune/eviction)."""
        return {
            scope_key: {name: st.to_dict() for name, st in sorted(scope.items())}
            for scope_key, scope in sorted(self._scopes.items())
            if scope_key != GLOBAL_SCOPE
        }

    def restore_vat_scopes(self, snapshot: dict[str, dict[str, dict[str, object]]]) -> None:
        """Restore isolated per-vat accumulators after a power-loss resume."""
        for scope_key, scope_raw in snapshot.items():
            self._scopes[str(scope_key)] = {
                name: WelfordAccumulatorState.from_dict(raw) for name, raw in scope_raw.items()
            }

    def prune_empty_scopes(self) -> int:
        """Drop scopes that never accumulated a sample, keeping in-memory state bounded."""
        empty_keys = [
            key
            for key, scope in self._scopes.items()
            if key != GLOBAL_SCOPE and all(st.count == 0 for st in scope.values())
        ]
        for key in empty_keys:
            del self._scopes[key]
        return len(empty_keys)
