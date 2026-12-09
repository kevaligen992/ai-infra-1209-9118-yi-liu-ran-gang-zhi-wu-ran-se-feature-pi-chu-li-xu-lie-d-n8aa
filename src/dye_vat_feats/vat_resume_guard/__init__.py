"""Power-loss resume guard with bounded per-vat checkpoints and reconnect jump suppression."""

from dye_vat_feats.vat_resume_guard.contracts import (
    BudgetReport,
    BudgetStatus,
    JumpGuardConfig,
    ReconnectDecision,
    ReconnectEvaluation,
    ResumeBudgetConfig,
    ResumeGuardError,
    SafetyEnvelope,
    ShadeReading,
    VatCheckpoint,
    robust_mad,
)
from dye_vat_feats.vat_resume_guard.service import VatResumeGuard

__all__ = [
    "BudgetReport",
    "BudgetStatus",
    "JumpGuardConfig",
    "ReconnectDecision",
    "ReconnectEvaluation",
    "ResumeBudgetConfig",
    "ResumeGuardError",
    "SafetyEnvelope",
    "ShadeReading",
    "VatCheckpoint",
    "VatResumeGuard",
    "robust_mad",
]
