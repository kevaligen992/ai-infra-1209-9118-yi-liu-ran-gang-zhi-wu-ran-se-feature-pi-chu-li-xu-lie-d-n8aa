"""Multi-generation schema bridging (v1/v2/v3), DAG cycle detection, and config-hash caching."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from dye_vat_feats.liquor_schema_bridge.contracts import (
    CanonicalDyeFeatures,
    SchemaBridgeSpec,
    SchemaContractError,
    SchemaCycleError,
)


def _payload_digest(lot_id: str, source_version: str, payload: dict[str, Any]) -> str:
    raw = json.dumps(
        {"lot_id": lot_id, "source_version": source_version, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _trapezoidal_auc(points: list[tuple[float, float]]) -> float:
    if not points:
        return 0.0
    if len(points) == 1:
        return round(points[0][1] * 1.0, 6)
    area = 0.0
    for idx in range(1, len(points)):
        t0, y0 = points[idx - 1]
        t1, y1 = points[idx]
        dt = max(0.0, t1 - t0)
        area += 0.5 * (y0 + y1) * dt
    return round(area, 6)


class LiquorSchemaBridge:
    """Bridges v1/v2/v3 dye-vat schemas to canonical v3 with cycle checks and hash-keyed cache."""

    def __init__(self, active_spec: SchemaBridgeSpec | None = None) -> None:
        self._active_spec = active_spec
        self._active_config_hash = active_spec.config_hash if active_spec else ""
        self._cache: dict[tuple[str, str], CanonicalDyeFeatures] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.invalidation_count = 0
        self.invalidation_history: list[dict[str, str]] = []

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cached_entry_count(self) -> int:
        return len(self._cache)

    def invalidate_for_config(self, new_config_hash: str, reason: str = "CONTRACT_UPDATE") -> int:
        """Purge cached bridged features whenever the upstream contract config_hash changes."""
        removed = len(self._cache)
        self._cache.clear()
        self._active_config_hash = str(new_config_hash)
        self.invalidation_count += 1
        self.invalidation_history.append(
            {"new_config_hash": self._active_config_hash, "reason": reason, "purged": str(removed)}
        )
        return removed

    def detect_dag_cycles(self, transform_dag: dict[str, tuple[str, ...] | list[str]]) -> tuple[str, ...]:
        """Run deterministic 3-color DFS to reject cycles and return topological execution order."""
        normalized: dict[str, list[str]] = {}
        for node, deps in transform_dag.items():
            normalized[str(node)] = [str(d) for d in deps]
            for dep in deps:
                if str(dep) not in normalized:
                    normalized[str(dep)] = []

        state: dict[str, int] = {node: 0 for node in normalized}
        stack: list[str] = []
        topo_order: list[str] = []

        def visit(node: str) -> None:
            state[node] = 1
            stack.append(node)
            for dep in sorted(normalized[node]):
                dep_state = state.get(dep, 0)
                if dep_state == 1:
                    start = stack.index(dep)
                    raise SchemaCycleError(stack[start:] + [dep])
                if dep_state == 0:
                    visit(dep)
            stack.pop()
            state[node] = 2
            topo_order.append(node)

        for node in sorted(normalized):
            if state[node] == 0:
                visit(node)
        return tuple(topo_order)

    def _bridge_v1(
        self,
        payload: dict[str, Any],
        knots: tuple[float, ...],
    ) -> tuple[float, float, list[tuple[float, float]], list[str]]:
        reasons = ["BRIDGED_FROM_V1"]
        bath_l = float(payload["bath_volume_l"])
        dry_kg = float(payload["fabric_dry_kg"])
        pump_bar = float(payload["pump_head_bar"])
        salt_kg = float(payload["salt_dosage_kg"])
        if bath_l <= 0.0 or dry_kg <= 0.0:
            raise SchemaContractError("v1 bath_volume_l and fabric_dry_kg must be > 0")
        if pump_bar < 0.0 or salt_kg < 0.0:
            raise SchemaContractError("v1 pump_head_bar and salt_dosage_kg cannot be negative")

        liquor_ratio = bath_l / dry_kg
        pressure_kpa = pump_bar * 100.0
        final_conc_g_l = (salt_kg * 1000.0) / bath_l
        t_start = knots[0] if knots else 0.0
        t_end = knots[-1] if len(knots) >= 2 else 60.0
        t_mid = 0.5 * (t_start + t_end)
        curve = [
            (t_start, round(final_conc_g_l * 0.25, 6)),
            (t_mid, round(final_conc_g_l * 0.65, 6)),
            (t_end, round(final_conc_g_l, 6)),
        ]
        return liquor_ratio, pressure_kpa, curve, reasons

    def _bridge_v2(self, payload: dict[str, Any]) -> tuple[float, float, list[tuple[float, float]], list[str]]:
        reasons = ["BRIDGED_FROM_V2"]
        lr_pct = float(payload["lr_ratio_pct"])
        jet_dp = float(payload["jet_dp_kpa"])
        raw_stages = payload.get("salt_stages", [])
        if lr_pct <= 0.0 or jet_dp < 0.0:
            raise SchemaContractError("v2 lr_ratio_pct must be > 0 and jet_dp_kpa >= 0")
        if not raw_stages:
            raise SchemaContractError("v2 salt_stages cannot be empty")
        curve: list[tuple[float, float]] = []
        for entry in raw_stages:
            if isinstance(entry, dict):
                t_val = float(entry["t_min"])
                g_val = float(entry["g_per_l"])
            else:
                t_val = float(entry[0])
                g_val = float(entry[1])
            if g_val < 0.0 or not (math.isfinite(t_val) and math.isfinite(g_val)):
                raise SchemaContractError("v2 salt_stages contains invalid concentration")
            curve.append((t_val, g_val))
        curve.sort(key=lambda pt: pt[0])
        return lr_pct / 100.0, jet_dp, curve, reasons

    def _bridge_v3(self, payload: dict[str, Any]) -> tuple[float, float, list[tuple[float, float]], list[str]]:
        reasons = ["CANONICAL_V3"]
        lr = float(payload["liquor_ratio"])
        pressure_kpa = float(payload["nozzle_pressure_kpa"])
        pts = payload.get("salt_curve_pts", [])
        if lr <= 0.0 or pressure_kpa < 0.0:
            raise SchemaContractError("v3 liquor_ratio must be > 0 and nozzle_pressure_kpa >= 0")
        if not pts:
            raise SchemaContractError("v3 salt_curve_pts cannot be empty")
        curve = sorted(
            ((float(p["t_min"]), float(p["g_per_l"])) for p in pts),
            key=lambda pt: pt[0],
        )
        for _, g_val in curve:
            if g_val < 0.0 or not math.isfinite(g_val):
                raise SchemaContractError("v3 salt_curve_pts contains invalid g_per_l")
        return lr, pressure_kpa, curve, reasons

    def transform(
        self,
        lot_id: str,
        source_version: str,
        payload: dict[str, Any],
        spec: SchemaBridgeSpec | None = None,
    ) -> CanonicalDyeFeatures:
        active_spec = spec or self._active_spec
        if active_spec is None:
            raise SchemaContractError("SchemaBridgeSpec is required for bridging")

        # Auto-invalidate if upstream config_hash drifted since last transform
        if self._active_config_hash and self._active_config_hash != active_spec.config_hash:
            self.invalidate_for_config(active_spec.config_hash, reason="SPEC_HASH_CHANGED")
        elif not self._active_config_hash:
            self._active_config_hash = active_spec.config_hash

        topo_order = self.detect_dag_cycles(active_spec.transform_dag)
        digest = _payload_digest(lot_id, source_version, payload)
        cache_key = (active_spec.config_hash, digest)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return CanonicalDyeFeatures(
                lot_id=cached.lot_id,
                source_version=cached.source_version,
                target_version=cached.target_version,
                config_hash=cached.config_hash,
                contract_version=cached.contract_version,
                liquor_ratio=cached.liquor_ratio,
                liquor_bin=cached.liquor_bin,
                nozzle_pressure_kpa=cached.nozzle_pressure_kpa,
                pressure_bin=cached.pressure_bin,
                salt_curve_auc=cached.salt_curve_auc,
                salt_peak_g_per_l=cached.salt_peak_g_per_l,
                salt_dosing_stage_ratio=cached.salt_dosing_stage_ratio,
                dye_intensity_idx=cached.dye_intensity_idx,
                topo_order=cached.topo_order,
                cache_hit=True,
                reason_codes=list(cached.reason_codes) + ["CONFIG_HASH_CACHE_HIT"],
            )

        self.cache_misses += 1
        ver = source_version.lower().strip()
        if ver == "v1":
            lr, pressure_kpa, curve, reasons = self._bridge_v1(payload, active_spec.salt_curve_knots)
        elif ver == "v2":
            lr, pressure_kpa, curve, reasons = self._bridge_v2(payload)
        elif ver == "v3":
            lr, pressure_kpa, curve, reasons = self._bridge_v3(payload)
        else:
            raise SchemaContractError(f"Unsupported schema generation: {source_version!r}")

        salt_auc = _trapezoidal_auc(curve)
        salt_peak = max(g for _, g in curve)
        first_conc = curve[0][1]
        stage_ratio = round(first_conc / max(salt_peak, 1e-9), 6)

        liquor_bin = active_spec.liquor_bins.assign(lr)
        pressure_bin = active_spec.pressure_bins.assign(pressure_kpa)

        # Deterministic DAG-ordered derived feature computation
        node_values: dict[str, float] = {}
        for node in topo_order:
            if node == "liquor_norm":
                node_values[node] = round(min(max((lr - 4.0) / 10.0, 0.0), 2.0), 6)
            elif node == "pressure_norm":
                node_values[node] = round(min(max(pressure_kpa / 220.0, 0.0), 2.0), 6)
            elif node == "salt_auc":
                lr_factor = node_values.get("liquor_norm", 1.0)
                node_values[node] = round((salt_auc / 1000.0) * (1.0 + 0.1 * lr_factor), 6)
            elif node == "dye_intensity_idx":
                l_v = node_values.get("liquor_norm", 0.0)
                p_v = node_values.get("pressure_norm", 0.0)
                s_v = node_values.get("salt_auc", 0.0)
                node_values[node] = round(0.45 * p_v + 0.35 * s_v + 0.20 * (1.0 / (1.0 + l_v)), 6)
            else:
                deps = active_spec.transform_dag.get(node, ())
                node_values[node] = round(sum(node_values.get(d, 0.0) for d in deps), 6)

        result = CanonicalDyeFeatures(
            lot_id=lot_id,
            source_version=ver,
            target_version="v3",
            config_hash=active_spec.config_hash,
            contract_version=active_spec.contract_version,
            liquor_ratio=round(lr, 6),
            liquor_bin=liquor_bin,
            nozzle_pressure_kpa=round(pressure_kpa, 6),
            pressure_bin=pressure_bin,
            salt_curve_auc=salt_auc,
            salt_peak_g_per_l=round(salt_peak, 6),
            salt_dosing_stage_ratio=stage_ratio,
            dye_intensity_idx=node_values.get("dye_intensity_idx", 0.0),
            topo_order=topo_order,
            cache_hit=False,
            reason_codes=reasons,
        )
        self._cache[cache_key] = result
        return result
