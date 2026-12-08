"""Contracts for optimistic-locked dyeing feature contracts and invalidation events."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class StaleContractVersionError(RuntimeError):
    """Raised when expected_version does not match the active contract version."""

    def __init__(self, contract_id: str, expected_version: int, actual_version: int) -> None:
        self.contract_id = contract_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Stale contract version for {contract_id}: expected v{expected_version}, active is v{actual_version}"
        )


class ContractNotFoundError(LookupError):
    """Raised when a requested contract or target version does not exist."""


@dataclass(frozen=True)
class DyeContractRecord:
    contract_id: str
    version: int
    config_hash: str
    schema_generation: str
    policy_payload: dict[str, Any]
    status: str
    actor: str
    notes: str
    created_at: str


@dataclass(frozen=True)
class ContractUpgradeRequest:
    contract_id: str
    expected_version: int
    schema_generation: str
    policy_payload: dict[str, Any]
    actor: str = "dyehouse-operator"
    notes: str = ""


@dataclass(frozen=True)
class ContractRollbackRequest:
    contract_id: str
    target_version: int
    expected_version: int
    actor: str = "dyehouse-operator"
    notes: str = ""


@dataclass(frozen=True)
class InvalidationEvent:
    event_id: str
    contract_id: str
    old_version: int
    new_version: int
    old_config_hash: str
    new_config_hash: str
    action: str
    notified_targets: tuple[str, ...]
    emitted_at: str
    details: dict[str, Any] = field(default_factory=dict)


InvalidationSubscriber = Callable[[InvalidationEvent], None]
