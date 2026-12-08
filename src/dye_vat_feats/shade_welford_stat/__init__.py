"""Numerically stable Welford online mean/variance normalization for shade features."""

from dye_vat_feats.shade_welford_stat.contracts import (
    NormalizedShadeVector,
    WelfordAccumulatorState,
    WelfordConfig,
    WelfordStatError,
)
from dye_vat_feats.shade_welford_stat.service import ShadeWelfordEngine

__all__ = [
    "NormalizedShadeVector",
    "ShadeWelfordEngine",
    "WelfordAccumulatorState",
    "WelfordConfig",
    "WelfordStatError",
]
