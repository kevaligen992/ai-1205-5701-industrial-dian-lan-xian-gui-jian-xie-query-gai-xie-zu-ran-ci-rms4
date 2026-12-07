"""Command-line interface for cable_gauge_query (works on read-only mounts)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Sequence

from .core.cable_store import CableGaugeError
from .pipeline import CableQueryPipeline, load_catalog_skus
from .server import run_http_server


def _load_json(path: str) -> dict | list:
    with Path(path).open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _procure_payload(args: argparse.Namespace) -> dict:
    payload: dict = {
        "raw_query": args.query,
        "inquiry_id": args.inquiry_id,
        "required_ampacity_a": args.ampacity,
        "as_of": args.as_of,
        "voltage_class": args.voltage_class,
        "conductor": args.conductor,
    }
    if args.candidates_file:
        payload["candidates"] = load_catalog_skus(args.candidates_file)
    elif args.candidates_json:
        payload["candidates"] = json.loads(args.candidates_json)
    if args.withdrawals_file:
        doc = _load_json(args.withdrawals_file)
        payload["withdrawals"] = doc.get("withdrawals", doc) if isinstance(doc, dict) else doc
    elif args.withdrawals_json:
        payload["withdrawals"] = json.loads(args.withdrawals_json)
    return payload


def _run_with_pipeline(
    state_dir: str | None,
    config_path: str | None,
    fn,
):
    if state_dir:
        pipe = CableQueryPipeline(state_dir=Path(state_dir), config_path=config_path)
        return fn(pipe)
    with tempfile.TemporaryDirectory(prefix="cable_gauge_cli_") as tmpdir:
        pipe = CableQueryPipeline(state_dir=Path(tmpdir), config_path=config_path)
        return fn(pipe)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cable-gauge-query",
        description="Industrial cable AWG/mm2 query rewriting, downgrade gating, and dictionary governance CLI",
    )
    parser.add_argument("--state-dir", default=None, help="Writable directory for WAL SQLite & snapshots")
    parser.add_argument("--config", default=None, help="Path to defaults JSON config")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run sample procurement batch demo")
    sub.add_parser("degraded", help="Run dirty/degraded edge-case diagnostics")

    rw = sub.add_parser("rewrite", help="Rewrite and rank a single procurement query")
    rw.add_argument("--query", required=True, help="Raw industrial cable query string")
    rw.add_argument("--ampacity", type=float, default=0.0, help="Required ampacity in Amperes")

    pdemo = sub.add_parser("procurement-demo", help="Run M8 HV procurement receipt scenario suite")
    pdemo.set_defaults(proc_command="procurement-demo")

    procure = sub.add_parser(
        "procure",
        aliases=["procurement", "submit-inquiry"],
        help="Submit a procurement inquiry: triage candidates, route HV Cu FR via the rewrite entry, issue receipt",
    )
    procure.add_argument("--query", required=True, help="Raw procurement inquiry text")
    procure.add_argument("--inquiry-id", default=None, help="Stable inquiry id for idempotent retry")
    procure.add_argument("--ampacity", type=float, default=0.0, help="Required ampacity in Amperes")
    procure.add_argument("--as-of", default=None, help="Evaluation instant ISO-8601 for cert windows")
    procure.add_argument("--voltage-class", default=None, help="Explicit voltage class: HV/LV/高压/低压")
    procure.add_argument("--conductor", default=None, help="Explicit conductor class: Cu/Al/铜/铝")
    procure.add_argument("--candidates-file", default=None, help="JSON catalog file (SkuCandidate rows)")
    procure.add_argument("--candidates-json", default=None, help="Inline JSON candidate list")
    procure.add_argument("--withdrawals-file", default=None, help="JSON cert withdrawal registry file")
    procure.add_argument("--withdrawals-json", default=None, help="Inline JSON withdrawal list")

    rcpt = sub.add_parser(
        "receipt", aliases=["receipts", "get-receipt"], help="Fetch a persisted procurement receipt"
    )
    rcpt.add_argument("--receipt-id", default=None, help="Receipt id (RCP-...)")
    rcpt.add_argument("--inquiry-id", default=None, help="Inquiry id (returns latest receipt)")

    cw = sub.add_parser("cert-withdrawal", help="Register an LSZH/armor certificate withdrawal record")
    cw.add_argument("--withdrawal-id", required=True)
    cw.add_argument("--sku", required=True, help="Target SKU id")
    cw.add_argument("--attribute", required=True, choices=["halogen_free", "armored"])
    cw.add_argument("--effective-from", required=True, help="ISO-8601 effective start")
    cw.add_argument("--effective-to", default=None, help="ISO-8601 effective end (optional)")
    cw.add_argument("--reason", default="", help="Withdrawal reason")

    srv = sub.add_parser("serve", help="Start standard-library HTTP API server")
    srv.add_argument("--host", default="0.0.0.0", help="Bind host")
    srv.add_argument("--port", type=int, default=8000, help="Bind port")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            payload = _run_with_pipeline(args.state_dir, args.config, lambda p: p.run_demo())
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command == "degraded":
            payload = _run_with_pipeline(args.state_dir, args.config, lambda p: p.run_degraded_demo())
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command == "rewrite":
            payload = _run_with_pipeline(
                args.state_dir,
                args.config,
                lambda p: p.rewrite_and_rank(args.query, required_ampacity_a=args.ampacity),
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command == "procurement-demo":
            payload = _run_with_pipeline(
                args.state_dir, args.config, lambda p: p.run_procurement_demo()
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command in ("procure", "procurement", "submit-inquiry"):
            body = _procure_payload(args)

            def _submit(p: CableQueryPipeline) -> dict:
                receipt = p.procurement.submit(body)
                return receipt.to_dict()

            payload = _run_with_pipeline(args.state_dir, args.config, _submit)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command in ("receipt", "receipts", "get-receipt"):
            def _fetch(p: CableQueryPipeline) -> dict:
                if args.receipt_id:
                    receipt = p.procurement.get_receipt(args.receipt_id)
                elif args.inquiry_id:
                    receipt = p.procurement.get_inquiry_receipt(args.inquiry_id)
                else:
                    raise CableGaugeError("receipt requires --receipt-id or --inquiry-id")
                return receipt.to_dict()

            payload = _run_with_pipeline(args.state_dir, args.config, _fetch)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command == "cert-withdrawal":
            from .procurement_receipt.contracts import CertWithdrawal

            record = CertWithdrawal(
                withdrawal_id=args.withdrawal_id,
                sku_id=args.sku,
                attribute=args.attribute,
                effective_from=args.effective_from,
                effective_to=args.effective_to,
                reason=args.reason,
            )

            def _register(p: CableQueryPipeline) -> dict:
                all_records = p.procurement.register_withdrawals([record])
                return {
                    "registered": record.to_dict(),
                    "withdrawals": [w.to_dict() for w in all_records],
                }

            payload = _run_with_pipeline(args.state_dir, args.config, _register)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command == "serve":
            run_http_server(
                host=args.host,
                port=args.port,
                state_dir=args.state_dir,
                config_path=args.config,
            )
            return 0
    except CableGaugeError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
