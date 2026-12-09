"""Pure stdlib ThreadingHTTPServer JSON API and pure-function router for dye_vat_feats."""

from __future__ import annotations

import argparse
import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dye_vat_feats.cadence_hue_arbiter import ArbiterError
from dye_vat_feats.liquor_schema_bridge import SchemaContractError, SchemaCycleError
from dye_vat_feats.pipeline import DyeVatPipeline
from dye_vat_feats.textile_contract_vault import ContractNotFoundError, StaleContractVersionError
from dye_vat_feats.vat_resume_guard import ResumeGuardError

ROUTE_TABLE = [
    {"method": "GET", "path": "/healthz", "description": "Service liveness and SQLite WAL status"},
    {"method": "GET", "path": "/routes", "description": "List available JSON API routes"},
    {"method": "GET", "path": "/api/vat-contracts/active", "description": "Get active liquor contract"},
    {"method": "POST", "path": "/api/vat-contracts/upgrade", "description": "Optimistic-lock contract upgrade"},
    {"method": "POST", "path": "/api/vat-contracts/rollback", "description": "Optimistic-lock contract rollback"},
    {"method": "POST", "path": "/api/dyeframe/assemble", "description": "Assemble point-in-time dyeing frames"},
    {"method": "POST", "path": "/api/colorprobe/outage-resolve", "description": "3-tier spectrophotometer fallback"},
    {"method": "POST", "path": "/api/shade-probe/evaluate", "description": "Offline leakage and drift probe"},
    {"method": "GET", "path": "/api/provenance/verify", "description": "Verify SHA-256 provenance chain"},
    {"method": "POST", "path": "/api/provenance/snapshot", "description": "Export atomic provenance snapshot"},
    {"method": "GET", "path": "/api/resume/checkpoint", "description": "Export bounded per-vat power-loss resume checkpoint"},
    {"method": "POST", "path": "/api/resume/restore", "description": "Rehydrate per-vat resume state from a checkpoint"},
    {"method": "POST", "path": "/api/cadence-hue/arbitrate", "description": "System arbitration of cadence fallback vs hue fidelity"},
]


class DyeVatHttpApp:
    """Testable, port-free JSON API dispatcher backed by DyeVatPipeline."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.pipeline = DyeVatPipeline(db_path=db_path, config_dir=config_dir, sample_dir=sample_dir)

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        verb = method.upper().strip()
        path = urlparse(raw_path).path.rstrip("/") or "/"
        body = payload or {}

        try:
            with self._lock:
                if verb == "GET" and path == "/healthz":
                    return HTTPStatus.OK, {
                        "status": "ok",
                        "service": "dye-vat-feats",
                        "db_mode": "memory_fallback"
                        if self.pipeline.store.degraded_memory_fallback
                        else "sqlite_wal",
                        "effective_db_path": self.pipeline.store.effective_path,
                    }
                if verb == "GET" and path == "/routes":
                    return HTTPStatus.OK, {"routes": ROUTE_TABLE}
                if verb == "GET" and path == "/api/vat-contracts/active":
                    return HTTPStatus.OK, self.pipeline.get_active_contract()
                if verb == "POST" and path == "/api/vat-contracts/upgrade":
                    out = self.pipeline.upgrade_contract(
                        expected_version=int(body["expected_version"]),
                        schema_generation=str(body.get("schema_generation", "v3")),
                        policy_payload=dict(body["policy_payload"]),
                        actor=str(body.get("actor", "http-operator")),
                        notes=str(body.get("notes", "")),
                    )
                    return HTTPStatus.OK, out
                if verb == "POST" and path == "/api/vat-contracts/rollback":
                    out = self.pipeline.rollback_contract(
                        target_version=int(body["target_version"]),
                        expected_version=int(body["expected_version"]),
                        actor=str(body.get("actor", "http-operator")),
                        notes=str(body.get("notes", "")),
                    )
                    return HTTPStatus.OK, out
                if verb == "POST" and path == "/api/dyeframe/assemble":
                    return HTTPStatus.OK, self.pipeline.process_dye_batch(body)
                if verb == "POST" and path == "/api/colorprobe/outage-resolve":
                    return HTTPStatus.OK, self.pipeline.resolve_single_probe(body)
                if verb == "POST" and path == "/api/shade-probe/evaluate":
                    return HTTPStatus.OK, self.pipeline.run_offline_probe(body)
                if verb == "GET" and path == "/api/provenance/verify":
                    return HTTPStatus.OK, self.pipeline.verify_audit_chain()
                if verb == "POST" and path == "/api/provenance/snapshot":
                    target = body.get("target_path", "./data/provenance_snapshot.json")
                    return HTTPStatus.OK, self.pipeline.export_audit_snapshot(target)
                if verb == "GET" and path == "/api/resume/checkpoint":
                    return HTTPStatus.OK, self.pipeline.export_resume_checkpoint()
                if verb == "POST" and path == "/api/resume/restore":
                    return HTTPStatus.OK, self.pipeline.restore_resume_checkpoint(body)
                if verb == "POST" and path == "/api/cadence-hue/arbitrate":
                    return HTTPStatus.OK, self.pipeline.arbitrate_vat(body)
                return HTTPStatus.NOT_FOUND, {"error": "ROUTE_NOT_FOUND", "path": path, "method": verb}
        except StaleContractVersionError as exc:
            return HTTPStatus.CONFLICT, {
                "error": "STALE_CONTRACT_VERSION",
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
                "detail": str(exc),
            }
        except ContractNotFoundError as exc:
            return HTTPStatus.NOT_FOUND, {"error": "CONTRACT_NOT_FOUND", "detail": str(exc)}
        except SchemaCycleError as exc:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {
                "error": "SCHEMA_DAG_CYCLE",
                "cycle_path": exc.cycle_path,
                "detail": str(exc),
            }
        except (
            SchemaContractError,
            ArbiterError,
            ResumeGuardError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)}

    def close(self) -> None:
        self.pipeline.close()


def make_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    app: DyeVatHttpApp | None = None,
) -> tuple[ThreadingHTTPServer, DyeVatHttpApp]:
    active_app = app or DyeVatHttpApp(db_path=os.environ.get("DYE_VAT_DB_PATH"))

    class DyeVatHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status, resp = active_app.dispatch("GET", self.path, None)
            self._send_json(status, resp)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "INVALID_JSON_BODY", "detail": str(exc)},
                )
                return
            if not isinstance(payload, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "JSON_OBJECT_REQUIRED"},
                )
                return
            status, resp = active_app.dispatch("POST", self.path, payload)
            self._send_json(status, resp)

    server = ThreadingHTTPServer((host, port), DyeVatHandler)
    return server, active_app


def main() -> int:
    parser = argparse.ArgumentParser(description="Run dye_vat_feats HTTP JSON API server")
    parser.add_argument("--host", default=os.environ.get("DYE_VAT_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("DYE_VAT_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("DYE_VAT_DB_PATH"))
    args = parser.parse_args()

    app = DyeVatHttpApp(db_path=args.db)
    server, _ = make_http_server(host=args.host, port=args.port, app=app)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
