"""End-to-end orchestrator connecting all eight dye-vat feature subpackages."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dye_vat_feats.colorprobe_outage_mux import (
    ColorProbeOutageMux,
    FabricGsmBaseline,
    ProbeMuxConfig,
)
from dye_vat_feats.cadence_hue_arbiter import (
    ArbiterConfig,
    CadenceHueArbiter,
    FabricHuePolicy,
    VatArbitrationInput,
)
from dye_vat_feats.dyehouse_wal_db import DyehouseWalStore, compute_sha256
from dye_vat_feats.dyevat_feat_audit import DyeVatFeatAudit
from dye_vat_feats.dyevat_stream_guard import (
    ColorfastnessAssay,
    DyeTelemetryTick,
    DyeVatStreamGuard,
    TemporalWindowConfig,
    parse_utc_epoch,
)
from dye_vat_feats.jetdye_batch_packer import (
    BatchPackerConfig,
    FeatureSequenceSample,
    JetDyeBatchPacker,
)
from dye_vat_feats.liquor_schema_bridge import LiquorSchemaBridge, SchemaBridgeSpec
from dye_vat_feats.shade_leak_probe import EvalSampleRecord, ProbeEvalConfig, ShadeLeakProbe
from dye_vat_feats.shade_welford_stat import ShadeWelfordEngine, WelfordConfig
from dye_vat_feats.textile_contract_vault import (
    ContractRollbackRequest,
    ContractUpgradeRequest,
    InvalidationEvent,
    TextileContractVault,
)
from dye_vat_feats.vat_resume_guard import (
    JumpGuardConfig,
    ResumeBudgetConfig,
    SafetyEnvelope,
    ShadeReading,
    VatResumeGuard,
)


def _default_root_dir() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


class DyeVatPipeline:
    """Coordinates stream guard, schema bridge, probe mux, Welford norm, packer, vault, audit, and probe."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        root = _default_root_dir()
        self.config_dir = Path(config_dir or os.environ.get("DYE_VAT_CONFIG_DIR") or (root / "configs"))
        self.sample_dir = Path(sample_dir or os.environ.get("DYE_VAT_SAMPLE_DIR") or (root / "sample_data"))

        self.policy_cfg = self._load_policy_config()
        self.seed_cfg = self._load_seed_config()

        self.store = DyehouseWalStore(db_path=db_path)
        self.contract_id = str(self.seed_cfg["contract_id"])
        self.vault = TextileContractVault(self.store)

        seeded = self.vault.seed_contract(
            contract_id=self.contract_id,
            schema_generation=str(self.seed_cfg.get("schema_generation", "v3")),
            policy_payload=dict(self.seed_cfg["policy_payload"]),
            actor=str(self.seed_cfg.get("actor", "dyehouse-seed")),
            notes=str(self.seed_cfg.get("notes", "Initial seed contract")),
        )

        self.stream_guard = DyeVatStreamGuard(TemporalWindowConfig())
        self.schema_bridge = LiquorSchemaBridge(self._build_bridge_spec(seeded))
        self.welford = ShadeWelfordEngine(WelfordConfig.from_dict(self.policy_cfg.get("welford", {})))
        self.probe_mux = ColorProbeOutageMux(
            config=ProbeMuxConfig.from_dict(self.policy_cfg.get("probe_mux", {})),
            baselines=self._merge_gsm_baselines(seeded.policy_payload, seeded.config_hash),
            active_config_hash=seeded.config_hash,
        )
        self.batch_packer = JetDyeBatchPacker(
            BatchPackerConfig.from_dict(self.policy_cfg.get("batch_packer", {}))
        )
        self.resume_guard = self._build_resume_guard()
        self.arbiter = self._build_arbiter()
        self.audit = DyeVatFeatAudit(self.store, active_config_hash=seeded.config_hash)
        self.leak_probe = ShadeLeakProbe(
            ProbeEvalConfig.from_dict(self.policy_cfg.get("leak_probe", {}))
        )

        self._wire_invalidation_subscribers()

    def _load_policy_config(self) -> dict[str, Any]:
        policy_file = self.config_dir / "jetdye_vat_policy.json"
        if policy_file.is_file():
            return _load_json_file(policy_file)
        return {}

    def _load_seed_config(self) -> dict[str, Any]:
        seed_file = self.config_dir / "liquor_contract_seed.json"
        if seed_file.is_file():
            return _load_json_file(seed_file)
        return {
            "contract_id": "dyevat-liquor-std",
            "schema_generation": "v3",
            "policy_payload": {
                "liquor_bins": {"edges": [4.5, 6.0, 8.5, 12.0], "labels": ["U", "L", "S", "H", "E"]},
                "pressure_bins": {"edges": [80.0, 140.0, 210.0], "labels": ["G", "M", "H", "O"]},
                "salt_curve_knots": [0.0, 15.0, 30.0, 45.0, 60.0],
                "transform_dag": {
                    "liquor_norm": [],
                    "pressure_norm": [],
                    "salt_auc": ["liquor_norm"],
                    "dye_intensity_idx": ["liquor_norm", "pressure_norm", "salt_auc"],
                },
            },
        }

    def _build_bridge_spec(self, contract: Any) -> SchemaBridgeSpec:
        return SchemaBridgeSpec.from_policy(
            contract_version=contract.version,
            config_hash=contract.config_hash,
            policy_payload=contract.policy_payload,
        )

    def _merge_gsm_baselines(
        self,
        contract_policy: dict[str, Any],
        config_hash: str,
    ) -> list[FabricGsmBaseline]:
        raw_list = self.policy_cfg.get("probe_mux", {}).get("gsm_baselines", [])
        overrides = contract_policy.get("gsm_baseline_overrides", {})
        baselines: list[FabricGsmBaseline] = []
        for entry in raw_list:
            merged = dict(entry)
            grade = str(merged["fabric_grade"]).upper()
            if grade in overrides:
                merged.update(overrides[grade])
            baselines.append(FabricGsmBaseline.from_dict(merged, config_hash=config_hash))
        return baselines

    def _build_resume_guard(self) -> VatResumeGuard:
        rg_cfg = self.policy_cfg.get("resume_guard", {})
        jump = JumpGuardConfig.from_dict(rg_cfg.get("jump_guard", {}))
        budget = ResumeBudgetConfig.from_dict(rg_cfg.get("budget", {}))
        envelope = SafetyEnvelope.from_dict(rg_cfg.get("safety_envelope", {}))
        return VatResumeGuard(
            jump_config=jump,
            budget_config=budget,
            safety_envelope=envelope,
        )

    def _build_arbiter(self) -> CadenceHueArbiter:
        arb_cfg = self.policy_cfg.get("cadence_hue_arbiter", {})
        policies: dict[str, FabricHuePolicy] = {}
        for entry in arb_cfg.get("fabric_policies", {}).values():
            policy = FabricHuePolicy.from_dict(entry)
            policies[policy.fabric_grade] = policy
        config = ArbiterConfig.from_dict(arb_cfg.get("config", {}), policies=policies)
        if not policies:
            return CadenceHueArbiter(config=config)
        return CadenceHueArbiter(config=config, policies=policies)

    def _wire_invalidation_subscribers(self) -> None:
        def _on_bridge_invalidation(event: InvalidationEvent) -> None:
            self.schema_bridge.invalidate_for_config(event.new_config_hash, reason=event.action)

        def _on_mux_invalidation(event: InvalidationEvent) -> None:
            contract = self.vault.get_active_contract(event.contract_id)
            updated_baselines = self._merge_gsm_baselines(
                contract.policy_payload,
                event.new_config_hash,
            )
            self.probe_mux.invalidate_for_config(
                event.new_config_hash,
                reason=event.action,
                updated_baselines=updated_baselines,
            )

        def _on_audit_invalidation(event: InvalidationEvent) -> None:
            self.audit.invalidate_for_config(event.new_config_hash, reason=event.action)

        self.vault.register_subscriber("liquor_schema_bridge", _on_bridge_invalidation)
        self.vault.register_subscriber("colorprobe_outage_mux", _on_mux_invalidation)
        self.vault.register_subscriber("dyevat_feat_audit", _on_audit_invalidation)

    def get_active_contract(self) -> dict[str, Any]:
        rec = self.vault.get_active_contract(self.contract_id)
        return {
            "contract_id": rec.contract_id,
            "version": rec.version,
            "config_hash": rec.config_hash,
            "schema_generation": rec.schema_generation,
            "status": rec.status,
            "actor": rec.actor,
            "notes": rec.notes,
            "created_at": rec.created_at,
            "policy_payload": rec.policy_payload,
        }

    def upgrade_contract(
        self,
        expected_version: int,
        schema_generation: str,
        policy_payload: dict[str, Any],
        actor: str = "dyehouse-operator",
        notes: str = "",
    ) -> dict[str, Any]:
        req = ContractUpgradeRequest(
            contract_id=self.contract_id,
            expected_version=int(expected_version),
            schema_generation=schema_generation,
            policy_payload=policy_payload,
            actor=actor,
            notes=notes,
        )
        rec, event = self.vault.upgrade_contract(req)
        return {
            "contract": {
                "contract_id": rec.contract_id,
                "version": rec.version,
                "config_hash": rec.config_hash,
                "schema_generation": rec.schema_generation,
                "status": rec.status,
            },
            "invalidation_event": {
                "event_id": event.event_id,
                "action": event.action,
                "old_version": event.old_version,
                "new_version": event.new_version,
                "old_config_hash": event.old_config_hash,
                "new_config_hash": event.new_config_hash,
                "notified_targets": list(event.notified_targets),
            },
        }

    def rollback_contract(
        self,
        target_version: int,
        expected_version: int,
        actor: str = "dyehouse-operator",
        notes: str = "",
    ) -> dict[str, Any]:
        req = ContractRollbackRequest(
            contract_id=self.contract_id,
            target_version=int(target_version),
            expected_version=int(expected_version),
            actor=actor,
            notes=notes,
        )
        rec, event = self.vault.rollback_contract(req)
        return {
            "contract": {
                "contract_id": rec.contract_id,
                "version": rec.version,
                "config_hash": rec.config_hash,
                "schema_generation": rec.schema_generation,
                "status": rec.status,
            },
            "invalidation_event": {
                "event_id": event.event_id,
                "action": event.action,
                "old_version": event.old_version,
                "new_version": event.new_version,
                "old_config_hash": event.old_config_hash,
                "new_config_hash": event.new_config_hash,
                "notified_targets": list(event.notified_targets),
            },
        }

    def process_dye_batch(self, batch_payload: dict[str, Any]) -> dict[str, Any]:
        active = self.vault.get_active_contract(self.contract_id)
        spec = self._build_bridge_spec(active)
        as_of_ts = batch_payload["as_of_ts"]
        as_of_epoch = parse_utc_epoch(as_of_ts)

        ticks = [DyeTelemetryTick.from_dict(t) for t in batch_payload.get("ticks", [])]
        assays = [ColorfastnessAssay.from_dict(a) for a in batch_payload.get("assays", [])]
        lots = batch_payload.get("lots", [])

        lot_intermediates: list[dict[str, Any]] = []
        sequence_samples: list[FeatureSequenceSample] = []

        for lot in lots:
            lot_id = str(lot["lot_id"])
            vat_id = str(lot["vat_id"])
            fabric_grade = str(lot.get("fabric_grade", "COMBED_COTTON_TWILL"))
            fabric_gsm = float(lot.get("fabric_gsm", 200.0))
            schema_ver = str(lot.get("schema_version", "v3"))
            schema_payload = dict(lot.get("schema_payload", {}))

            pit_frame = self.stream_guard.assemble_point_in_time_frame(
                ticks=ticks,
                assays=assays,
                lot_id=lot_id,
                vat_id=vat_id,
                as_of_ts=as_of_ts,
            )
            bridged = self.schema_bridge.transform(
                lot_id=lot_id,
                source_version=schema_ver,
                payload=schema_payload,
                spec=spec,
            )

            # Resolve probe steps chronologically to preserve causal vessel buffer order,
            # then pass every resolved reading through the per-vat resume guard so that a
            # reconnect first-frame jump is suppressed before it can reach normalization.
            step_mux_results = []
            resume_evaluations = []
            for step in pit_frame.ordered_tick_steps:
                res = self.probe_mux.resolve(
                    lot_id=lot_id,
                    vat_id=vat_id,
                    fabric_grade=fabric_grade,
                    fabric_gsm=fabric_gsm,
                    as_of_epoch=as_of_epoch,
                    probe_epoch=float(step["event_epoch"]),
                    delta_e=step["delta_e"],
                    bath_ph=step["bath_ph"],
                    bath_temp_c=step["bath_temp_c"],
                    probe_status=str(step["probe_status"]),
                    config_hash=active.config_hash,
                )
                step_mux_results.append(res)
                reading = ShadeReading(
                    epoch=float(step["event_epoch"]),
                    delta_e=float(res.delta_e),
                    bath_ph=float(res.bath_ph),
                    bath_temp_c=float(res.bath_temp_c),
                    probe_status=str(step["probe_status"]),
                )
                resume_evaluations.append(self.resume_guard.ingest(vat_id, reading))

            if not step_mux_results:
                offline_mux = self.probe_mux.resolve(
                    lot_id=lot_id,
                    vat_id=vat_id,
                    fabric_grade=fabric_grade,
                    fabric_gsm=fabric_gsm,
                    as_of_epoch=as_of_epoch,
                    probe_epoch=None,
                    delta_e=None,
                    bath_ph=None,
                    bath_temp_c=None,
                    probe_status="OFFLINE",
                    config_hash=active.config_hash,
                )
                step_mux_results.append(offline_mux)
                offline_reading = ShadeReading(
                    epoch=as_of_epoch,
                    delta_e=float(offline_mux.delta_e),
                    bath_ph=float(offline_mux.bath_ph),
                    bath_temp_c=float(offline_mux.bath_temp_c),
                    probe_status="OFFLINE",
                )
                resume_evaluations.append(self.resume_guard.ingest(vat_id, offline_reading))

            final_mux = step_mux_results[-1]
            final_resume = resume_evaluations[-1]
            step_vectors: list[list[float]] = []
            last_norm = None
            lr_norm = (bridged.liquor_ratio - 7.0) / 3.0
            pr_norm = (bridged.nozzle_pressure_kpa - 140.0) / 60.0
            salt_norm = (bridged.salt_peak_g_per_l - 40.0) / 30.0

            for mux_res, resume_eval in zip(step_mux_results, resume_evaluations):
                # Use the reconnect-aware accepted reading (held/blended) rather than the raw
                # mux value, keeping a spurious post-outage jump out of the per-vat statistics.
                accepted = resume_eval.accepted_reading
                norm_vec = self.welford.update_and_normalize_shade(
                    lot_id=lot_id,
                    delta_e=accepted.delta_e,
                    bath_ph=accepted.bath_ph,
                    bath_temp_c=accepted.bath_temp_c,
                    vat_id=vat_id,
                )
                last_norm = norm_vec
                step_vectors.append(
                    [
                        norm_vec.z_delta_e,
                        norm_vec.z_bath_ph,
                        norm_vec.z_bath_temp_c,
                        round(lr_norm, 6),
                        round(pr_norm, 6),
                        round(salt_norm, 6),
                    ]
                )

            seq_sample = FeatureSequenceSample.from_lists(
                lot_id=lot_id,
                vat_id=vat_id,
                steps=step_vectors,
                raw_delta_e=final_resume.accepted_reading.delta_e,
                raw_ph=final_resume.accepted_reading.bath_ph,
                raw_temp_c=final_resume.accepted_reading.bath_temp_c,
            )
            sequence_samples.append(seq_sample)
            lot_intermediates.append(
                {
                    "lot_id": lot_id,
                    "vat_id": vat_id,
                    "fabric_grade": fabric_grade,
                    "pit_frame": pit_frame,
                    "bridged": bridged,
                    "probe_mux": final_mux,
                    "resume_eval": final_resume,
                    "welford": last_norm,
                }
            )

        if not sequence_samples:
            return {
                "contract_version": active.version,
                "config_hash": active.config_hash,
                "frames": [],
                "max_batch_invariance_delta": 0.0,
            }

        safety_breaches = [
            bool(meta["resume_eval"].safety_breach_codes) for meta in lot_intermediates
        ]
        batched_out = self.batch_packer.pack_and_score(
            sequence_samples, safety_breaches=safety_breaches
        )
        frames_out: list[dict[str, Any]] = []
        max_inv_delta = 0.0

        for idx, meta in enumerate(lot_intermediates):
            single_out = self.batch_packer.pack_and_score(
                [sequence_samples[idx]], safety_breaches=[safety_breaches[idx]]
            )
            inv_delta = abs(batched_out.sample_probabilities[idx] - single_out.sample_probabilities[0])
            max_inv_delta = max(max_inv_delta, inv_delta)

            pit = meta["pit_frame"]
            bridged = meta["bridged"]
            mux = meta["probe_mux"]
            resume_eval = meta["resume_eval"]
            welford_vec = meta["welford"]

            step_count = max(1, len(step_mux_results))
            imputed_steps = sum(1 for r in step_mux_results if r.is_imputed)
            imputed_ratio = round(imputed_steps / step_count, 6) if step_count else 0.0
            safety_breach = bool(resume_eval.safety_breach_codes)
            arb_input = VatArbitrationInput(
                vat_id=meta["vat_id"],
                lot_id=meta["lot_id"],
                fabric_grade=meta["fabric_grade"],
                observed_delta_e=float(resume_eval.accepted_reading.delta_e),
                confidence_weight=float(mux.confidence_weight),
                imputed_step_ratio=imputed_ratio,
                probe_tier=mux.selected_tier.value,
                cadence_pressure=float(batch_payload.get("cadence_pressure", 0.5)),
                ood_flagged=bool(batched_out.ood_flags[idx]),
                safety_breach=safety_breach,
            )
            arb_decision = self.arbiter.arbitrate(arb_input)

            frame_record = {
                "lot_id": meta["lot_id"],
                "vat_id": meta["vat_id"],
                "as_of_iso": pit.as_of_iso,
                "contract_version": active.version,
                "config_hash": active.config_hash,
                "temporal_guard": {
                    "included_ticks": pit.included_tick_count,
                    "excluded_future_ticks": pit.excluded_future_ticks,
                    "excluded_future_assays": pit.excluded_future_assays,
                    "excluded_same_lot_assays": pit.excluded_same_lot_assays,
                    "prior_assay_count": pit.prior_assay_count,
                    "prior_mean_wash_fastness": pit.prior_mean_wash_fastness,
                },
                "schema_bridge": {
                    "source_version": bridged.source_version,
                    "liquor_ratio": bridged.liquor_ratio,
                    "liquor_bin": bridged.liquor_bin,
                    "nozzle_pressure_kpa": bridged.nozzle_pressure_kpa,
                    "pressure_bin": bridged.pressure_bin,
                    "salt_curve_auc": bridged.salt_curve_auc,
                    "dye_intensity_idx": bridged.dye_intensity_idx,
                    "cache_hit": bridged.cache_hit,
                },
                "probe_mux": {
                    "selected_tier": mux.selected_tier.value,
                    "delta_e": mux.delta_e,
                    "bath_ph": mux.bath_ph,
                    "bath_temp_c": mux.bath_temp_c,
                    "is_imputed": mux.is_imputed,
                    "confidence_weight": mux.confidence_weight,
                    "reason_codes": mux.reason_codes,
                },
                "resume_guard": {
                    "reconnect_decision": resume_eval.decision.value,
                    "accepted_delta_e": resume_eval.accepted_reading.delta_e,
                    "raw_delta_e": resume_eval.raw_reading.delta_e,
                    "max_jump_sigma": resume_eval.max_jump_sigma,
                    "safety_breach_codes": resume_eval.safety_breach_codes,
                    "reason_codes": resume_eval.reason_codes,
                },
                "welford_norm": {
                    "z_delta_e": welford_vec.z_delta_e,
                    "z_bath_ph": welford_vec.z_bath_ph,
                    "z_bath_temp_c": welford_vec.z_bath_temp_c,
                    "zero_var_flags": welford_vec.zero_var_flags,
                },
                "batch_scoring": {
                    "score": batched_out.sample_scores[idx],
                    "pass_probability": batched_out.sample_probabilities[idx],
                    "free_energy": batched_out.free_energies[idx],
                    "feature_distance": batched_out.feature_distances[idx],
                    "ood_flagged": batched_out.ood_flags[idx],
                    "safety_gate_flagged": batched_out.safety_gate_flags[idx],
                    "batch_invariance_delta": round(inv_delta, 12),
                    "reason_codes": list(batched_out.reason_codes[idx]),
                },
                "cadence_hue_arbitration": arb_decision.to_dict(),
            }
            audit_entry = self.audit.record_feature_frame(
                lot_id=meta["lot_id"],
                vat_id=meta["vat_id"],
                config_hash=active.config_hash,
                contract_version=active.version,
                probe_tier=mux.selected_tier.value,
                batch_invariance_delta=inv_delta,
                ood_flagged=batched_out.ood_flags[idx],
                frame_payload=frame_record,
            )
            frame_record["audit_entry_hash"] = audit_entry.entry_hash
            frame_record["audit_seq_no"] = audit_entry.seq_no

            # Verifiable per-vat feature sheet: self-describing digest anchored into the audit chain.
            sheet_body = {
                "vat_id": meta["vat_id"],
                "lot_id": meta["lot_id"],
                "as_of_iso": pit.as_of_iso,
                "config_hash": active.config_hash,
                "contract_version": active.version,
                "canonical_features": frame_record["schema_bridge"],
                "shade_resolution": frame_record["probe_mux"],
                "resume_guard": frame_record["resume_guard"],
                "welford_norm": frame_record["welford_norm"],
                "batch_scoring": frame_record["batch_scoring"],
                "arbitration": frame_record["cadence_hue_arbitration"],
                "audit_seq_no": audit_entry.seq_no,
                "audit_entry_hash": audit_entry.entry_hash,
            }
            frame_record["feature_sheet"] = {
                "vat_id": meta["vat_id"],
                "lot_id": meta["lot_id"],
                "sheet_digest": compute_sha256(sheet_body),
                "audit_entry_hash": audit_entry.entry_hash,
                "audit_seq_no": audit_entry.seq_no,
                "isolated_from_neighbor_vats": True,
                "neighbor_vat_ids": list(self.resume_guard.neighbor_vat_ids(meta["vat_id"])),
            }
            frames_out.append(frame_record)

        budget_report = self.resume_guard.evaluate_budget(as_of_epoch)
        return {
            "contract_version": active.version,
            "config_hash": active.config_hash,
            "degraded_memory_fallback": self.store.degraded_memory_fallback,
            "max_batch_invariance_delta": round(max_inv_delta, 12),
            "resume_budget": {
                "status": budget_report.status.value,
                "elapsed_sec": budget_report.elapsed_sec,
                "baseline_runtime_sec": budget_report.baseline_runtime_sec,
                "elapsed_ratio": budget_report.elapsed_ratio,
                "tracked_vat_count": budget_report.tracked_vat_count,
                "total_checkpoint_samples": budget_report.total_checkpoint_samples,
                "eviction_count": budget_report.eviction_count,
                "reason_codes": budget_report.reason_codes,
            },
            "resume_checkpoint_digest": self.resume_guard.checkpoint_digest(),
            "frames": frames_out,
        }

    def resolve_single_probe(self, payload: dict[str, Any]) -> dict[str, Any]:
        active = self.vault.get_active_contract(self.contract_id)
        as_of_epoch = parse_utc_epoch(payload["as_of_ts"])
        probe_ts = payload.get("probe_ts")
        probe_epoch = parse_utc_epoch(probe_ts) if probe_ts is not None else None
        res = self.probe_mux.resolve(
            lot_id=str(payload["lot_id"]),
            vat_id=str(payload["vat_id"]),
            fabric_grade=str(payload.get("fabric_grade", "COMBED_COTTON_TWILL")),
            fabric_gsm=float(payload.get("fabric_gsm", 200.0)),
            as_of_epoch=as_of_epoch,
            probe_epoch=probe_epoch,
            delta_e=float(payload["delta_e"]) if payload.get("delta_e") is not None else None,
            bath_ph=float(payload["bath_ph"]) if payload.get("bath_ph") is not None else None,
            bath_temp_c=float(payload["bath_temp_c"]) if payload.get("bath_temp_c") is not None else None,
            probe_status=str(payload.get("probe_status", "LIVE")),
            config_hash=active.config_hash,
        )
        return {
            "lot_id": res.lot_id,
            "vat_id": res.vat_id,
            "selected_tier": res.selected_tier.value,
            "delta_e": res.delta_e,
            "bath_ph": res.bath_ph,
            "bath_temp_c": res.bath_temp_c,
            "is_imputed": res.is_imputed,
            "confidence_weight": res.confidence_weight,
            "config_hash": res.config_hash,
            "cache_hit": res.cache_hit,
            "reason_codes": res.reason_codes,
        }

    def run_offline_probe(self, eval_payload: dict[str, Any]) -> dict[str, Any]:
        records = [EvalSampleRecord.from_dict(r) for r in eval_payload.get("records", [])]
        expected_slices = eval_payload.get("expected_slices", [])
        baseline_dist = eval_payload.get("baseline_distribution", {})
        report = self.leak_probe.evaluate(
            records=records,
            expected_slices=expected_slices,
            baseline_distribution=baseline_dist,
        )
        return {
            "total_samples": report.total_samples,
            "leakage_violations": report.leakage_violations,
            "leaked_lot_ids": list(report.leaked_lot_ids),
            "empty_bucket_count": report.empty_bucket_count,
            "all_negative_bucket_count": report.all_negative_bucket_count,
            "all_positive_bucket_count": report.all_positive_bucket_count,
            "overall_pr_auc": report.overall_pr_auc,
            "overall_roc_auc": report.overall_roc_auc,
            "overall_ece": report.overall_ece,
            "max_psi_drift": report.max_psi_drift,
            "drift_alert": report.drift_alert,
            "reason_codes": report.reason_codes,
            "slices": [
                {
                    "slice_key": s.slice_key,
                    "sample_count": s.sample_count,
                    "positive_count": s.positive_count,
                    "negative_count": s.negative_count,
                    "status_code": s.status_code.value,
                    "pr_auc": s.pr_auc,
                    "roc_auc": s.roc_auc,
                    "brier_score": s.brier_score,
                    "ece": s.ece,
                    "missingness_rate": s.missingness_rate,
                    "psi_drift": s.psi_drift,
                }
                for s in report.slice_reports
            ],
        }

    def export_resume_checkpoint(self) -> dict[str, Any]:
        """Export bounded per-vat resume state with a tamper-check digest."""
        return {
            "checkpoint_digest": self.resume_guard.checkpoint_digest(),
            "tracked_vat_count": self.resume_guard.tracked_vat_count,
            "total_checkpoint_samples": self.resume_guard.total_checkpoint_samples(),
            "eviction_count": self.resume_guard.eviction_count,
            "vats": self.resume_guard.export_checkpoints(),
        }

    def restore_resume_checkpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Rehydrate per-vat resume state after a power-loss restart."""
        vats = payload.get("vats", payload)
        restored = self.resume_guard.load_checkpoints(vats)
        return {
            "restored_vat_count": restored,
            "checkpoint_digest": self.resume_guard.checkpoint_digest(),
        }

    def arbitrate_vat(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run the standalone cadence-vs-hue arbitration for one degraded vat."""
        decision = self.arbiter.arbitrate(VatArbitrationInput.from_dict(payload))
        return decision.to_dict()

    def verify_audit_chain(self) -> dict[str, Any]:
        rep = self.audit.verify_chain()
        return {
            "valid": rep.valid,
            "total_entries": rep.total_entries,
            "checked_entries": rep.checked_entries,
            "first_broken_seq": rep.first_broken_seq,
            "broken_reason": rep.broken_reason,
            "head_hash": rep.head_hash,
        }

    def export_audit_snapshot(self, target_path: str | Path) -> dict[str, Any]:
        res = self.audit.export_snapshot(target_path)
        return {
            "snapshot_path": res.snapshot_path,
            "entry_count": res.entry_count,
            "head_hash": res.head_hash,
            "config_hash": res.config_hash,
            "chain_valid": res.chain_valid,
            "fallback_used": res.fallback_used,
            "reason_codes": res.reason_codes,
        }

    def run_demo(self) -> dict[str, Any]:
        batch_data = _load_json_file(self.sample_dir / "dyevat_batch_stream.json")
        batch_out = self.process_dye_batch(batch_data)
        chain_out = self.verify_audit_chain()
        return {"mode": "demo", "batch": batch_out, "audit_chain": chain_out}

    def run_degraded_demo(self) -> dict[str, Any]:
        dirty_data = _load_json_file(self.sample_dir / "colorprobe_dirty_outages.json")
        eval_data = _load_json_file(self.sample_dir / "shade_eval_bench.json")
        dirty_out = self.process_dye_batch(dirty_data)
        eval_out = self.run_offline_probe(eval_data)
        chain_out = self.verify_audit_chain()
        return {
            "mode": "degraded",
            "dirty_batch": dirty_out,
            "offline_probe": eval_out,
            "audit_chain": chain_out,
        }

    def close(self) -> None:
        self.store.close()
