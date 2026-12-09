"""Batch-invariant sequence packer with shifted LogSumExp and Helmholtz OOD rejection."""

from __future__ import annotations

import math
from typing import Sequence

from dye_vat_feats.jetdye_batch_packer.contracts import (
    BatchPackerConfig,
    BatchPackerError,
    CalibrationReport,
    FeatureSequenceSample,
    PackedBatchOutput,
)


def stable_logsumexp(values: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) safely via max-shift to prevent overflow/underflow."""
    if not values:
        raise BatchPackerError("Cannot compute logsumexp of empty sequence")
    max_v = max(values)
    if not math.isfinite(max_v):
        raise BatchPackerError(f"Non-finite logit encountered: {max_v}")
    acc = sum(math.exp(v - max_v) for v in values)
    return max_v + math.log(acc)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute temperature-scaled softmax immune to +/-500 extreme logits."""
    if temperature <= 0.0:
        raise BatchPackerError("Temperature must be strictly positive")
    scaled = [float(z) / temperature for z in logits]
    lse = stable_logsumexp(scaled)
    return tuple(math.exp(s - lse) for s in scaled)


class JetDyeBatchPacker:
    """Packs variable-length dyeing sequences with strict mask isolation and Helmholtz OOD scoring."""

    def __init__(self, config: BatchPackerConfig | None = None) -> None:
        self.config = config or BatchPackerConfig()

    def _pad_batch(
        self,
        samples: Sequence[FeatureSequenceSample],
    ) -> tuple[list[list[list[float]]], list[list[int]], int, int]:
        if not samples:
            raise BatchPackerError("Cannot pack empty sample batch")
        feat_dim = len(self.config.weights)
        for sample in samples:
            for row in sample.steps:
                if len(row) != feat_dim:
                    raise BatchPackerError(
                        f"Lot {sample.lot_id} step dim {len(row)} != expected {feat_dim}"
                    )
        max_len = max((len(s.steps) for s in samples), default=0)
        max_len = max(1, max_len)
        padded: list[list[list[float]]] = []
        masks: list[list[int]] = []
        for sample in samples:
            seq_rows: list[list[float]] = []
            mask_row: list[int] = []
            for t in range(max_len):
                if t < len(sample.steps):
                    seq_rows.append([float(x) for x in sample.steps[t]])
                    mask_row.append(1)
                else:
                    seq_rows.append([0.0] * feat_dim)
                    mask_row.append(0)
            padded.append(seq_rows)
            masks.append(mask_row)
        return padded, masks, max_len, feat_dim

    def _score_masked_row(
        self,
        padded_seq: list[list[float]],
        mask_row: list[int],
        feat_dim: int,
    ) -> tuple[float, float, float, float, bool, tuple[str, ...]]:
        """Score one padded sample row strictly within its active attention_mask positions."""
        valid_indices = [idx for idx, m in enumerate(mask_row) if m == 1]
        reasons: list[str] = []
        if not valid_indices:
            reasons.append("ALL_MASKED_EMPTY_SEQUENCE")
            zero_logits = (0.0, 0.0)
            probs = stable_softmax(zero_logits, self.config.temperature)
            free_energy = -self.config.temperature * stable_logsumexp(
                [z / self.config.temperature for z in zero_logits]
            )
            return 0.0, round(probs[0], 8), round(free_energy, 8), 0.0, True, tuple(reasons)

        # Masked attention pooling over valid steps only (zero leakage from padded tail)
        raw_attn = [
            sum(padded_seq[t][d] * self.config.weights[d] for d in range(feat_dim))
            for t in valid_indices
        ]
        attn_weights = stable_softmax(raw_attn, temperature=1.0)
        pooled = [0.0] * feat_dim
        for pos, w_pos in zip(valid_indices, attn_weights):
            for d in range(feat_dim):
                pooled[d] += w_pos * padded_seq[pos][d]

        # Standardized feature distance relative to calibrated in-distribution origin
        dist_sq = sum(val * val for val in pooled)
        feat_dist = math.sqrt(dist_sq)

        # RBF distance attenuation prevents linear logit overconfidence on OOD inputs
        attenuation = math.exp(-0.08 * max(0.0, dist_sq - 4.0)) if dist_sq > 4.0 else 1.0
        raw_margin = sum(pooled[d] * self.config.weights[d] for d in range(feat_dim)) + self.config.bias
        # Positive class: pass; negative class: rework risk, scaled by confidence & attenuation
        logit_pass = (1.6 + raw_margin) * attenuation
        logit_rework = (-0.6 - 0.5 * raw_margin) * attenuation
        logits = (logit_pass, logit_rework)

        probs = stable_softmax(logits, temperature=self.config.temperature)
        free_energy = -self.config.temperature * stable_logsumexp(
            [z / self.config.temperature for z in logits]
        )

        is_ood = (
            free_energy > self.config.ood_energy_threshold
            or feat_dist > self.config.ood_distance_threshold
        )
        if is_ood:
            reasons.append("HELMHOLTZ_OOD_REJECTED")
        else:
            reasons.append("IN_DISTRIBUTION_CONFIDENT")
        if len(valid_indices) < len(mask_row):
            reasons.append("MASKED_TAIL_PADDING_ISOLATED")

        return (
            round(raw_margin, 8),
            round(probs[0], 8),
            round(free_energy, 8),
            round(feat_dist, 8),
            is_ood,
            tuple(reasons),
        )

    def pack_and_score(
        self,
        samples: Sequence[FeatureSequenceSample],
        safety_breaches: Sequence[bool] | None = None,
    ) -> PackedBatchOutput:
        padded, masks, max_len, feat_dim = self._pad_batch(samples)
        if safety_breaches is not None and len(safety_breaches) != len(samples):
            raise BatchPackerError("safety_breaches length must match the number of samples")
        scores: list[float] = []
        probs: list[float] = []
        energies: list[float] = []
        dists: list[float] = []
        oods: list[bool] = []
        reasons: list[tuple[str, ...]] = []
        safety_flags: list[bool] = []

        for idx in range(len(samples)):
            sc, pr, en, dt, ood, rsn = self._score_masked_row(padded[idx], masks[idx], feat_dim)
            safety_hit = bool(safety_breaches[idx]) if safety_breaches is not None else False
            if safety_hit:
                ood = True
                rsn = tuple(rsn) + ("SAFETY_ENVELOPE_OOD_GATE",)
            scores.append(sc)
            probs.append(pr)
            energies.append(en)
            dists.append(dt)
            oods.append(ood)
            reasons.append(rsn)
            safety_flags.append(safety_hit)

        return PackedBatchOutput(
            batch_size=len(samples),
            max_seq_len=max_len,
            feature_dim=feat_dim,
            lot_ids=tuple(s.lot_id for s in samples),
            attention_mask=tuple(tuple(m) for m in masks),
            sample_scores=tuple(scores),
            sample_probabilities=tuple(probs),
            free_energies=tuple(energies),
            feature_distances=tuple(dists),
            ood_flags=tuple(oods),
            reason_codes=tuple(reasons),
            safety_gate_flags=tuple(safety_flags),
        )

    @staticmethod
    def compute_ece(probs: Sequence[float], labels: Sequence[int], n_bins: int = 10) -> float:
        if not probs or len(probs) != len(labels):
            return 0.0
        total = len(probs)
        ece = 0.0
        for b in range(n_bins):
            lo = b / n_bins
            hi = (b + 1) / n_bins
            members = [
                (p, y)
                for p, y in zip(probs, labels)
                if (lo <= p < hi) or (b == n_bins - 1 and p == 1.0)
            ]
            if not members:
                continue
            avg_conf = sum(p for p, _ in members) / len(members)
            avg_acc = sum(float(y) for _, y in members) / len(members)
            ece += (len(members) / total) * abs(avg_acc - avg_conf)
        return round(ece, 8)

    @staticmethod
    def compute_nll(logit_pairs: Sequence[tuple[float, float]], labels: Sequence[int], temperature: float) -> float:
        if not logit_pairs:
            return 0.0
        total_loss = 0.0
        for (z1, z0), y in zip(logit_pairs, labels):
            probs = stable_softmax((z1, z0), temperature=temperature)
            p_true = max(1e-12, probs[0] if y == 1 else probs[1])
            total_loss -= math.log(p_true)
        return round(total_loss / len(logit_pairs), 8)

    def fit_temperature_scaling(
        self,
        logit_pairs: Sequence[tuple[float, float]],
        labels: Sequence[int],
    ) -> CalibrationReport:
        """Grid-and-golden-ratio search minimizing validation NLL to calibrate confidence."""
        if not logit_pairs or len(logit_pairs) != len(labels):
            raise BatchPackerError("logit_pairs and labels must be non-empty and equal length")
        before_probs = [stable_softmax(pair, temperature=1.0)[0] for pair in logit_pairs]
        before_ece = self.compute_ece(before_probs, labels, self.config.calibration_ece_bins)
        before_nll = self.compute_nll(logit_pairs, labels, temperature=1.0)

        best_t = 1.0
        best_nll = before_nll
        # Coarse grid search followed by local refinement
        for step in range(5, 81):
            t_cand = step * 0.1
            cand_nll = self.compute_nll(logit_pairs, labels, temperature=t_cand)
            if cand_nll < best_nll:
                best_nll = cand_nll
                best_t = t_cand
        lo = max(0.1, best_t - 0.15)
        hi = best_t + 0.15
        for sub in range(31):
            t_cand = lo + (hi - lo) * (sub / 30.0)
            cand_nll = self.compute_nll(logit_pairs, labels, temperature=t_cand)
            if cand_nll < best_nll:
                best_nll = cand_nll
                best_t = t_cand

        after_probs = [stable_softmax(pair, temperature=best_t)[0] for pair in logit_pairs]
        after_ece = self.compute_ece(after_probs, labels, self.config.calibration_ece_bins)
        return CalibrationReport(
            fitted_temperature=round(best_t, 6),
            before_ece=before_ece,
            after_ece=after_ece,
            before_nll=before_nll,
            after_nll=round(best_nll, 8),
        )
