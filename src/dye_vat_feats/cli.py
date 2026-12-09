"""Structured CLI entrypoint for dye_vat_feats."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from dye_vat_feats.pipeline import DyeVatPipeline
from dye_vat_feats.textile_contract_vault import StaleContractVersionError


def _load_json(path: str | Path) -> dict:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dye-vat-feats",
        description="Overflow jet dyeing feature version bridge, outage fallback, and audit CLI",
    )
    parser.add_argument("--db", default=None, help="SQLite WAL database path (default in-memory)")
    parser.add_argument("--config-dir", default=None, help="Configuration directory path")
    parser.add_argument("--sample-dir", default=None, help="Sample data directory path")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run standard multi-generation dye vat batch stream demo")
    sub.add_parser("degraded", help="Run dirty probe outage, OOD drift, and empty-bucket evaluation")

    proc_p = sub.add_parser("process", help="Assemble features for a JSON batch file")
    proc_p.add_argument("--input", required=True, help="Path to batch JSON file")

    up_p = sub.add_parser("contract-upgrade", help="Upgrade active liquor schema contract")
    up_p.add_argument("--expected-version", type=int, required=True)
    up_p.add_argument("--generation", default="v3")
    up_p.add_argument("--policy-file", required=True, help="Path to JSON policy payload")
    up_p.add_argument("--actor", default="cli-operator")
    up_p.add_argument("--notes", default="")

    rb_p = sub.add_parser("contract-rollback", help="Rollback active liquor schema contract")
    rb_p.add_argument("--target-version", type=int, required=True)
    rb_p.add_argument("--expected-version", type=int, required=True)
    rb_p.add_argument("--actor", default="cli-operator")
    rb_p.add_argument("--notes", default="")

    probe_p = sub.add_parser("probe", help="Run offline leakage, PSI drift, and bucket evaluation")
    probe_p.add_argument("--input", required=True, help="Path to evaluation JSON file")

    aud_p = sub.add_parser("audit-verify", help="Verify SHA-256 hash chain and optional snapshot export")
    aud_p.add_argument("--export", default=None, help="Optional snapshot JSON output path")

    ckpt_p = sub.add_parser("resume-checkpoint", help="Export bounded per-vat power-loss resume checkpoint")
    ckpt_p.add_argument("--after-input", default=None, help="Optional batch JSON to process first")

    arb_p = sub.add_parser("arbitrate", help="Arbitrate cadence fallback vs hue fidelity for one vat")
    arb_p.add_argument("--input", required=True, help="Path to a single-vat arbitration JSON file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pipeline = DyeVatPipeline(
        db_path=args.db,
        config_dir=args.config_dir,
        sample_dir=args.sample_dir,
    )
    try:
        if args.command == "demo":
            result = pipeline.run_demo()
        elif args.command == "degraded":
            result = pipeline.run_degraded_demo()
        elif args.command == "process":
            result = pipeline.process_dye_batch(_load_json(args.input))
        elif args.command == "contract-upgrade":
            policy_payload = _load_json(args.policy_file)
            result = pipeline.upgrade_contract(
                expected_version=args.expected_version,
                schema_generation=args.generation,
                policy_payload=policy_payload,
                actor=args.actor,
                notes=args.notes,
            )
        elif args.command == "contract-rollback":
            result = pipeline.rollback_contract(
                target_version=args.target_version,
                expected_version=args.expected_version,
                actor=args.actor,
                notes=args.notes,
            )
        elif args.command == "probe":
            result = pipeline.run_offline_probe(_load_json(args.input))
        elif args.command == "audit-verify":
            result = {"audit_chain": pipeline.verify_audit_chain()}
            if args.export:
                result["snapshot"] = pipeline.export_audit_snapshot(args.export)
        elif args.command == "resume-checkpoint":
            if args.after_input:
                pipeline.process_dye_batch(_load_json(args.after_input))
            result = pipeline.export_resume_checkpoint()
        elif args.command == "arbitrate":
            result = pipeline.arbitrate_vat(_load_json(args.input))
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2

        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except StaleContractVersionError as exc:
        print(
            json.dumps({"error": "STALE_CONTRACT_VERSION", "detail": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(
            json.dumps({"error": type(exc).__name__, "detail": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    finally:
        pipeline.close()


if __name__ == "__main__":
    raise SystemExit(main())
