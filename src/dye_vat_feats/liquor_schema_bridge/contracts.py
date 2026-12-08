"""Contracts for multi-generation dye-bath schema bridging and DAG transform verification."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class SchemaContractError(ValueError):
    """Raised when a v1/v2/v3 dye-bath payload violates physical or schema constraints."""


class SchemaCycleError(ValueError):
    """Raised when the feature transformation DAG contains a dependency cycle."""

    def __init__(self, cycle_path: list[str]) -> None:
        self.cycle_path = list(cycle_path)
        super().__init__("Feature transform DAG cycle detected: " + " -> ".join(self.cycle_path))


@dataclass(frozen=True)
class BinningRule:
    edges: tuple[float, ...]
    labels: tuple[str, ...]

    def __post_init__(self) -> None:
        if len(self.labels) != len(self.edges) + 1:
            raise SchemaContractError("BinningRule requires len(labels) == len(edges) + 1")
        for idx in range(1, len(self.edges)):
            if self.edges[idx] <= self.edges[idx - 1]:
                raise SchemaContractError("BinningRule edges must be strictly increasing")

    def assign(self, value: float) -> str:
        for idx, edge in enumerate(self.edges):
            if value < edge:
                return self.labels[idx]
        return self.labels[-1]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BinningRule":
        return cls(
            edges=tuple(float(x) for x in raw["edges"]),
            labels=tuple(str(x) for x in raw["labels"]),
        )


@dataclass(frozen=True)
class SchemaBridgeSpec:
    contract_version: int
    config_hash: str
    liquor_bins: BinningRule
    pressure_bins: BinningRule
    salt_curve_knots: tuple[float, ...]
    transform_dag: dict[str, tuple[str, ...]]

    @classmethod
    def from_policy(
        cls,
        contract_version: int,
        config_hash: str,
        policy_payload: dict[str, Any],
    ) -> "SchemaBridgeSpec":
        dag_raw = policy_payload.get("transform_dag", {})
        dag = {
            str(node): tuple(str(dep) for dep in deps)
            for node, deps in dag_raw.items()
        }
        return cls(
            contract_version=int(contract_version),
            config_hash=str(config_hash),
            liquor_bins=BinningRule.from_dict(policy_payload["liquor_bins"]),
            pressure_bins=BinningRule.from_dict(policy_payload["pressure_bins"]),
            salt_curve_knots=tuple(float(k) for k in policy_payload.get("salt_curve_knots", [0.0, 30.0, 60.0])),
            transform_dag=dag,
        )


@dataclass(frozen=True)
class CanonicalDyeFeatures:
    lot_id: str
    source_version: str
    target_version: str
    config_hash: str
    contract_version: int
    liquor_ratio: float
    liquor_bin: str
    nozzle_pressure_kpa: float
    pressure_bin: str
    salt_curve_auc: float
    salt_peak_g_per_l: float
    salt_dosing_stage_ratio: float
    dye_intensity_idx: float
    topo_order: tuple[str, ...]
    cache_hit: bool
    reason_codes: list[str] = field(default_factory=list)
