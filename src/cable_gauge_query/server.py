"""Pure Python 3.11 stdlib ThreadingHTTPServer API for cable_gauge_query."""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .core.cable_store import CableGaugeError
from .pipeline import CableQueryPipeline
from .sheath_block_gate.contracts import CandidateSafetyProfile

ROUTE_DIRECTORY: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "module": "core", "summary": "Liveness and active edition status"},
    {"method": "GET", "path": "/routes", "module": "core", "summary": "List all HTTP API endpoints"},
    {"method": "POST", "path": "/api/v1/cable/lex", "module": "awg_gauge_lexer", "summary": "Lex mixed AWG/mm2 query with NFKC spans"},
    {"method": "POST", "path": "/api/v1/cable/flame/normalize", "module": "flame_grade_norm", "summary": "Normalize flame/fire/LSZH specs via Viterbi BIO"},
    {"method": "POST", "path": "/api/v1/cable/syngraph/rewrite", "module": "cable_syngraph", "summary": "Build cycle-checked canonical rewrite tree"},
    {"method": "POST", "path": "/api/v1/cable/gate/evaluate", "module": "sheath_block_gate", "summary": "Evaluate low-flame downgrade blocks and OOD gate"},
    {"method": "POST", "path": "/api/v1/cable/ampacity/score", "module": "ampacity_match_scorer", "summary": "Score candidates with ampacity fit and online softmax"},
    {"method": "GET", "path": "/api/v1/cable/dict/editions", "module": "cable_dict_deploy", "summary": "List dictionary editions and active ledger version"},
    {"method": "POST", "path": "/api/v1/cable/dict/deploy", "module": "cable_dict_deploy", "summary": "Deploy dictionary edition with WAL optimistic lock"},
    {"method": "POST", "path": "/api/v1/cable/dict/rollback", "module": "cable_dict_deploy", "summary": "Rollback to prior dictionary edition"},
    {"method": "GET", "path": "/api/v1/cable/journal/traces", "module": "cable_trace_journal", "summary": "List hash-chained WAL trace records"},
    {"method": "POST", "path": "/api/v1/cable/journal/verify", "module": "cable_trace_journal", "summary": "Verify hash chain and cache lineage"},
    {"method": "POST", "path": "/api/v1/cable/query/rewrite", "module": "pipeline", "summary": "Execute full M1..M7 query rewrite and ranking"},
    {"method": "POST", "path": "/api/v1/procurement/inquiries", "module": "procurement_receipt", "summary": "Submit procurement inquiry: triage candidates, route HV Cu FR via rewrite entry, issue idempotent receipt"},
    {"method": "GET", "path": "/api/v1/procurement/receipts", "module": "procurement_receipt", "summary": "List procurement receipts (optional inquiry_id query)"},
    {"method": "GET", "path": "/api/v1/procurement/receipts/{receipt_id}", "module": "procurement_receipt", "summary": "Fetch a persisted procurement receipt by id"},
    {"method": "GET", "path": "/api/v1/procurement/inquiries/{inquiry_id}/receipt", "module": "procurement_receipt", "summary": "Fetch the latest receipt for an inquiry"},
    {"method": "POST", "path": "/api/v1/procurement/cert-withdrawals", "module": "procurement_receipt", "summary": "Register LSZH/armor certificate withdrawal records"},
    {"method": "GET", "path": "/api/v1/procurement/cert-withdrawals", "module": "procurement_receipt", "summary": "List certificate withdrawal records"},
)


class CableApiServer(ThreadingHTTPServer):
    """HTTP server holding shared thread-synchronized CableQueryPipeline state."""

    def __init__(self, server_address: tuple[str, int], pipeline: CableQueryPipeline) -> None:
        self.pipeline = pipeline
        self.lock = threading.RLock()
        super().__init__(server_address, CableRequestHandler)


class CableRequestHandler(BaseHTTPRequestHandler):
    """JSON request handler exposing M1..M7 endpoints."""

    server: CableApiServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status_code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CableGaugeError(f"Malformed JSON request body: {exc}") from exc
        if not isinstance(data, dict):
            raise CableGaugeError("Request JSON payload must be an object")
        return data

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            with self.server.lock:
                pipe = self.server.pipeline
                if path == "/healthz":
                    ver, active = pipe.deploy.current_state()
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "service": "cable_gauge_query",
                            "ledger_version": ver,
                            "active_edition_id": active.edition_id if active else None,
                            "config_hash": active.config_hash if active else None,
                        },
                    )
                    return
                if path == "/routes":
                    self._send_json(200, {"routes": list(ROUTE_DIRECTORY)})
                    return
                if path == "/api/v1/cable/dict/editions":
                    ver, active = pipe.deploy.current_state()
                    self._send_json(
                        200,
                        {
                            "ledger_version": ver,
                            "active_edition_id": active.edition_id if active else None,
                            "editions": [e.to_dict() for e in pipe.deploy.list_editions()],
                        },
                    )
                    return
                if path == "/api/v1/cable/journal/traces":
                    traces = pipe.journal.list_traces()
                    self._send_json(200, {"traces": [t.to_dict() for t in traces]})
                    return
                if path == "/api/v1/procurement/receipts":
                    qs = parse_qs(urlparse(self.path).query)
                    inquiry_id = (qs.get("inquiry_id", [None]) or [None])[0]
                    receipts = pipe.procurement.list_receipts(inquiry_id=inquiry_id)
                    self._send_json(
                        200,
                        {
                            "receipts": [r.to_dict() for r in receipts],
                            "issuance_count": pipe.procurement.issuance_count(inquiry_id),
                        },
                    )
                    return
                if path == "/api/v1/procurement/inquiries":
                    qs = parse_qs(urlparse(self.path).query)
                    inquiry_id = (qs.get("inquiry_id", [None]) or [None])[0]
                    receipts = pipe.procurement.list_receipts(inquiry_id=inquiry_id)
                    self._send_json(
                        200,
                        {"inquiries": [r.to_dict() for r in receipts]},
                    )
                    return
                if path.startswith("/api/v1/procurement/receipts/"):
                    receipt_id = path.rsplit("/", 1)[-1]
                    receipt = pipe.procurement.get_receipt(receipt_id)
                    self._send_json(200, receipt.to_dict())
                    return
                if path.startswith("/api/v1/procurement/inquiries/") and path.endswith("/receipt"):
                    inquiry_id = path[len("/api/v1/procurement/inquiries/") : -len("/receipt")]
                    receipt = pipe.procurement.get_inquiry_receipt(inquiry_id)
                    self._send_json(200, receipt.to_dict())
                    return
                if path == "/api/v1/procurement/cert-withdrawals":
                    records = pipe.procurement.list_withdrawals()
                    self._send_json(200, {"withdrawals": [w.to_dict() for w in records]})
                    return
                self._send_json(404, {"error_code": "NOT_FOUND", "message": f"Unknown route: {path}"})
        except CableGaugeError as exc:
            self._send_json(exc.http_status, exc.to_dict())

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            with self.server.lock:
                pipe = self.server.pipeline
                if path == "/api/v1/cable/lex":
                    lexed = pipe.lexer.lex(str(body.get("query", "")))
                    self._send_json(200, lexed.to_dict())
                    return
                if path == "/api/v1/cable/flame/normalize":
                    lexed = pipe.lexer.lex(str(body.get("query", "")))
                    flame = pipe.flame_norm.normalize(lexed)
                    self._send_json(200, flame.to_dict())
                    return
                if path == "/api/v1/cable/syngraph/rewrite":
                    lexed = pipe.lexer.lex(str(body.get("query", "")))
                    flame = pipe.flame_norm.normalize(lexed)
                    tree = pipe.syngraph.build_rewrite_tree(lexed, flame)
                    self._send_json(200, tree.to_dict())
                    return
                if path == "/api/v1/cable/gate/evaluate":
                    lexed = pipe.lexer.lex(str(body.get("query", "")))
                    flame = pipe.flame_norm.normalize(lexed)
                    raw_cands = body.get("candidates")
                    if raw_cands is None:
                        profiles = [
                            CandidateSafetyProfile(
                                candidate_id=s.sku_id,
                                model_code=f"{s.flame_code}-{s.family}" if s.flame_code != "NONE" else s.family,
                                flame_tier=s.flame_tier,
                                fire_survival_min=s.fire_survival_min,
                                halogen_free=s.halogen_free,
                                armored=s.armored,
                                raw_logit=s.base_logit,
                                total_area_mm2=sum(c * a for c, a in s.cores),
                            )
                            for s in pipe.catalog[:6]
                        ]
                    else:
                        profiles = [CandidateSafetyProfile(**c) for c in raw_cands]
                    gate_res = pipe.gate.evaluate(
                        flame,
                        profiles,
                        total_area_mm2=lexed.total_copper_area_mm2,
                        has_known_gauge=bool(lexed.cores),
                    )
                    self._send_json(200, gate_res.to_dict())
                    return
                if path == "/api/v1/cable/ampacity/score":
                    if "logits" in body:
                        self._send_json(200, pipe.scorer.stable_softmax(body["logits"]))
                        return
                    res = pipe.rewrite_and_rank(
                        str(body.get("query", "")),
                        required_ampacity_a=float(body.get("required_ampacity_a", 0.0)),
                    )
                    self._send_json(200, res["ampacity_ranking"])
                    return
                if path == "/api/v1/cable/dict/deploy":
                    receipt = pipe.deploy_dictionary_edition(
                        edition_id=str(body["edition_id"]),
                        expected_version=int(body["expected_version"]),
                        effective_from=str(body["effective_from"]),
                        effective_to=body.get("effective_to"),
                        rules=list(body.get("rules", [])),
                        gate_overrides=body.get("gate_overrides"),
                        scorer_overrides=body.get("scorer_overrides"),
                        auto_close_previous=bool(body.get("auto_close_previous", False)),
                    )
                    self._send_json(200, receipt)
                    return
                if path == "/api/v1/cable/dict/rollback":
                    receipt = pipe.rollback_dictionary_edition(
                        target_edition_id=str(body["target_edition_id"]),
                        expected_version=int(body["expected_version"]),
                    )
                    self._send_json(200, receipt)
                    return
                if path == "/api/v1/cable/journal/verify":
                    self._send_json(200, pipe.journal.verify_lineage().to_dict())
                    return
                if path == "/api/v1/cable/query/rewrite":
                    res = pipe.rewrite_and_rank(
                        str(body.get("query", "")),
                        required_ampacity_a=float(body.get("required_ampacity_a", 0.0)),
                        query_id=body.get("query_id"),
                    )
                    self._send_json(200, res)
                    return
                if path in {
                    "/api/v1/procurement/inquiries",
                    "/api/v1/procurement/inquiry",
                    "/api/v1/procurement/receipts",
                }:
                    receipt = pipe.procurement.submit(body)
                    self._send_json(200, receipt.to_dict())
                    return
                if path == "/api/v1/procurement/cert-withdrawals":
                    if isinstance(body.get("withdrawals"), list):
                        records = body["withdrawals"]
                    elif isinstance(body.get("records"), list):
                        records = body["records"]
                    elif body.get("withdrawal_id"):
                        records = [body]
                    else:
                        raise CableGaugeError(
                            "cert-withdrawals requires a withdrawal record or 'withdrawals' list"
                        )
                    all_records = pipe.procurement.register_withdrawals(records)
                    self._send_json(
                        200,
                        {
                            "registered": len(records),
                            "withdrawals": [w.to_dict() for w in all_records],
                        },
                    )
                    return
                self._send_json(404, {"error_code": "NOT_FOUND", "message": f"Unknown route: {path}"})
        except CableGaugeError as exc:
            self._send_json(exc.http_status, exc.to_dict())
        except (KeyError, TypeError, ValueError) as exc:
            self._send_json(400, {"error_code": "BAD_REQUEST", "message": str(exc)})


def run_http_server(
    *,
    host: str = "0.0.0.0",
    port: int = 8000,
    state_dir: str | None = None,
    config_path: str | None = None,
) -> None:
    """Start blocking ThreadingHTTPServer for cable_gauge_query."""
    pipe = CableQueryPipeline(state_dir=state_dir, config_path=config_path)
    srv = CableApiServer((host, port), pipe)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run cable_gauge_query HTTP API")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--config", default=None)
    ns = parser.parse_args()
    run_http_server(host=ns.host, port=ns.port, state_dir=ns.state_dir, config_path=ns.config)
