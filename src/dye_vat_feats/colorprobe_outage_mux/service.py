"""3-tier spectrophotometer outage multiplexer with config-hash baseline caching."""

from __future__ import annotations

import math
from typing import Sequence

from dye_vat_feats.colorprobe_outage_mux.contracts import (
    FabricGsmBaseline,
    ProbeMuxConfig,
    ProbeMuxResult,
    ProbeTier,
    VesselWindowSample,
)


class ColorProbeOutageMux:
    """Resolves shade readings across live probe -> vessel rolling window -> fabric GSM baseline."""

    def __init__(
        self,
        config: ProbeMuxConfig | None = None,
        baselines: Sequence[FabricGsmBaseline] = (),
        active_config_hash: str = "",
    ) -> None:
        self.config = config or ProbeMuxConfig()
        self._active_config_hash = str(active_config_hash)
        self._baselines: list[FabricGsmBaseline] = list(baselines)
        self._vessel_buffers: dict[str, list[VesselWindowSample]] = {}
        self._resolution_cache: dict[tuple[str, str, str, float], FabricGsmBaseline] = {}
        self.invalidation_count = 0
        self.invalidation_history: list[dict[str, str]] = []

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cached_baseline_count(self) -> int:
        return len(self._resolution_cache)

    def load_baselines(self, baselines: Sequence[FabricGsmBaseline], config_hash: str) -> None:
        self._baselines = list(baselines)
        self.invalidate_for_config(config_hash, reason="BASELINES_RELOADED")

    def invalidate_for_config(
        self,
        new_config_hash: str,
        reason: str = "CONTRACT_UPDATE",
        updated_baselines: Sequence[FabricGsmBaseline] | None = None,
    ) -> int:
        """Clear cached GSM baseline lookups when upstream contract config_hash changes."""
        removed = len(self._resolution_cache)
        self._resolution_cache.clear()
        self._active_config_hash = str(new_config_hash)
        if updated_baselines is not None:
            self._baselines = list(updated_baselines)
        self.invalidation_count += 1
        self.invalidation_history.append(
            {"new_config_hash": self._active_config_hash, "reason": reason, "purged": str(removed)}
        )
        return removed

    def _is_valid_reading(
        self,
        delta_e: float | None,
        bath_ph: float | None,
        bath_temp_c: float | None,
        probe_status: str,
        age_sec: float,
    ) -> tuple[bool, list[str]]:
        reasons: list[str] = []
        status = probe_status.upper().strip()
        if status in {"OFFLINE", "FAULT", "DISCONNECTED"}:
            reasons.append(f"PROBE_STATUS_{status}")
        if age_sec > self.config.max_probe_age_sec:
            reasons.append("PROBE_STALE_EXCEEDED")
        if delta_e is None or not math.isfinite(delta_e):
            reasons.append("DELTA_E_MISSING_OR_NAN")
        elif not (self.config.delta_e_bounds[0] <= delta_e <= self.config.delta_e_bounds[1]):
            reasons.append("DELTA_E_OUT_OF_RANGE")
        if bath_ph is None or not math.isfinite(bath_ph):
            reasons.append("PH_MISSING_OR_NAN")
        elif not (self.config.ph_bounds[0] <= bath_ph <= self.config.ph_bounds[1]):
            reasons.append("PH_OUT_OF_RANGE")
        if bath_temp_c is None or not math.isfinite(bath_temp_c):
            reasons.append("TEMP_MISSING_OR_NAN")
        elif not (self.config.temp_c_bounds[0] <= bath_temp_c <= self.config.temp_c_bounds[1]):
            reasons.append("TEMP_OUT_OF_RANGE")
        return len(reasons) == 0, reasons

    def record_vessel_sample(
        self,
        vat_id: str,
        observed_epoch: float,
        delta_e: float,
        bath_ph: float,
        bath_temp_c: float,
    ) -> None:
        buf = self._vessel_buffers.setdefault(vat_id, [])
        buf.append(
            VesselWindowSample(
                vat_id=vat_id,
                observed_epoch=float(observed_epoch),
                delta_e=float(delta_e),
                bath_ph=float(bath_ph),
                bath_temp_c=float(bath_temp_c),
            )
        )
        # Keep chronologically ordered and prune expired entries relative to newest sample
        buf.sort(key=lambda item: item.observed_epoch)
        cutoff = buf[-1].observed_epoch - self.config.vessel_window_ttl_sec
        self._vessel_buffers[vat_id] = [item for item in buf if item.observed_epoch >= cutoff]

    def _resolve_tier2_vessel_window(
        self,
        vat_id: str,
        as_of_epoch: float,
    ) -> tuple[float, float, float, float, float] | None:
        buf = self._vessel_buffers.get(vat_id, [])
        valid = [
            s
            for s in buf
            if 0.0 <= (as_of_epoch - s.observed_epoch) <= self.config.vessel_window_ttl_sec
        ]
        if not valid:
            return None
        half_life = max(1.0, self.config.decay_half_life_sec)
        w_sum = 0.0
        de_sum = 0.0
        ph_sum = 0.0
        temp_sum = 0.0
        newest_age = as_of_epoch - valid[-1].observed_epoch
        for sample in valid:
            age = as_of_epoch - sample.observed_epoch
            weight = math.pow(0.5, age / half_life)
            w_sum += weight
            de_sum += weight * sample.delta_e
            ph_sum += weight * sample.bath_ph
            temp_sum += weight * sample.bath_temp_c
        if w_sum <= 1e-12:
            return None
        confidence = max(0.55, min(0.85, 0.85 * math.pow(0.5, newest_age / (2.0 * half_life))))
        return (
            round(de_sum / w_sum, 6),
            round(ph_sum / w_sum, 6),
            round(temp_sum / w_sum, 6),
            round(confidence, 6),
            round(newest_age, 6),
        )

    def _resolve_tier3_gsm_baseline(
        self,
        fabric_grade: str,
        fabric_gsm: float,
        config_hash: str,
    ) -> tuple[FabricGsmBaseline | None, bool, str]:
        grade_key = fabric_grade.upper().strip()
        rounded_gsm = round(float(fabric_gsm), 2)
        cache_key = (config_hash, grade_key, "GSM", rounded_gsm)
        cached = self._resolution_cache.get(cache_key)
        if cached is not None:
            return cached, True, "GSM_BASELINE_CACHE_HIT"

        if not self._baselines:
            return None, False, "NO_GSM_BASELINES_CONFIGURED"

        # 1) Exact fabric grade and GSM bucket match
        exact_matches = [
            b
            for b in self._baselines
            if b.fabric_grade == grade_key and b.gsm_min <= fabric_gsm <= b.gsm_max
        ]
        if exact_matches:
            chosen = max(exact_matches, key=lambda b: b.sample_count)
            self._resolution_cache[cache_key] = chosen
            return chosen, False, "GSM_EXACT_BUCKET_MATCH"

        # 2) Same fabric grade, nearest GSM midpoint
        same_grade = [b for b in self._baselines if b.fabric_grade == grade_key]
        if same_grade:
            chosen = min(same_grade, key=lambda b: (abs(b.gsm_midpoint - fabric_gsm), -b.sample_count))
            self._resolution_cache[cache_key] = chosen
            return chosen, False, "GSM_NEAREST_GRADE_BUCKET"

        # 3) Cross-grade nearest GSM midpoint fallback
        chosen = min(self._baselines, key=lambda b: (abs(b.gsm_midpoint - fabric_gsm), -b.sample_count))
        self._resolution_cache[cache_key] = chosen
        return chosen, False, "GSM_CROSS_GRADE_INTERPOLATION"

    def resolve(
        self,
        lot_id: str,
        vat_id: str,
        fabric_grade: str,
        fabric_gsm: float,
        as_of_epoch: float,
        probe_epoch: float | None,
        delta_e: float | None,
        bath_ph: float | None,
        bath_temp_c: float | None,
        probe_status: str = "LIVE",
        config_hash: str | None = None,
    ) -> ProbeMuxResult:
        eff_hash = str(config_hash if config_hash is not None else self._active_config_hash)
        if self._active_config_hash and eff_hash and self._active_config_hash != eff_hash:
            self.invalidate_for_config(eff_hash, reason="RUNTIME_HASH_MISMATCH")

        age_sec = max(0.0, as_of_epoch - probe_epoch) if probe_epoch is not None else 1e9
        is_ok, fail_reasons = self._is_valid_reading(
            delta_e=delta_e,
            bath_ph=bath_ph,
            bath_temp_c=bath_temp_c,
            probe_status=probe_status,
            age_sec=age_sec,
        )
        if is_ok and delta_e is not None and bath_ph is not None and bath_temp_c is not None:
            # Record clean Tier 1 observation into vessel rolling window for future outage resilience
            self.record_vessel_sample(
                vat_id=vat_id,
                observed_epoch=probe_epoch if probe_epoch is not None else as_of_epoch,
                delta_e=float(delta_e),
                bath_ph=float(bath_ph),
                bath_temp_c=float(bath_temp_c),
            )
            return ProbeMuxResult(
                lot_id=lot_id,
                vat_id=vat_id,
                fabric_grade=fabric_grade,
                fabric_gsm=float(fabric_gsm),
                selected_tier=ProbeTier.TIER1_LIVE_PROBE,
                delta_e=round(float(delta_e), 6),
                bath_ph=round(float(bath_ph), 6),
                bath_temp_c=round(float(bath_temp_c), 6),
                is_imputed=False,
                confidence_weight=1.0,
                staleness_sec=round(age_sec, 6),
                config_hash=eff_hash,
                cache_hit=False,
                reason_codes=["LIVE_SPECTROPHOTOMETER_OK"],
            )

        tier2 = self._resolve_tier2_vessel_window(vat_id=vat_id, as_of_epoch=as_of_epoch)
        if tier2 is not None:
            de2, ph2, temp2, conf2, age2 = tier2
            return ProbeMuxResult(
                lot_id=lot_id,
                vat_id=vat_id,
                fabric_grade=fabric_grade,
                fabric_gsm=float(fabric_gsm),
                selected_tier=ProbeTier.TIER2_VESSEL_WINDOW,
                delta_e=de2,
                bath_ph=ph2,
                bath_temp_c=temp2,
                is_imputed=True,
                confidence_weight=conf2,
                staleness_sec=age2,
                config_hash=eff_hash,
                cache_hit=False,
                reason_codes=fail_reasons + ["FALLBACK_TIER2_VESSEL_WINDOW"],
            )

        baseline, cache_hit, match_reason = self._resolve_tier3_gsm_baseline(
            fabric_grade=fabric_grade,
            fabric_gsm=fabric_gsm,
            config_hash=eff_hash,
        )
        if baseline is not None:
            return ProbeMuxResult(
                lot_id=lot_id,
                vat_id=vat_id,
                fabric_grade=fabric_grade,
                fabric_gsm=float(fabric_gsm),
                selected_tier=ProbeTier.TIER3_GSM_BASELINE,
                delta_e=round(baseline.base_delta_e, 6),
                bath_ph=round(baseline.base_ph, 6),
                bath_temp_c=round(baseline.base_temp_c, 6),
                is_imputed=True,
                confidence_weight=0.40,
                staleness_sec=round(age_sec, 6),
                config_hash=eff_hash,
                cache_hit=cache_hit,
                reason_codes=fail_reasons + ["FALLBACK_TIER3_GSM_BASELINE", match_reason],
            )

        return ProbeMuxResult(
            lot_id=lot_id,
            vat_id=vat_id,
            fabric_grade=fabric_grade,
            fabric_gsm=float(fabric_gsm),
            selected_tier=ProbeTier.TIER4_GLOBAL_SAFE,
            delta_e=0.70,
            bath_ph=7.0,
            bath_temp_c=85.0,
            is_imputed=True,
            confidence_weight=0.20,
            staleness_sec=round(age_sec, 6),
            config_hash=eff_hash,
            cache_hit=False,
            reason_codes=fail_reasons + ["FALLBACK_TIER4_GLOBAL_SAFE", match_reason],
        )
