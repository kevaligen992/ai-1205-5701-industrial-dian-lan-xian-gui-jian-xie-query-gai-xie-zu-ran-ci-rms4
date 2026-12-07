"""Tests for M8 procurement receipt: routing, hard exclusions, triage roles,
certificate withdrawal enforcement, and idempotent retry receipts."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from cable_gauge_query import cli
from cable_gauge_query.ampacity_match_scorer.contracts import SkuCandidate
from cable_gauge_query.pipeline import CableQueryPipeline
from cable_gauge_query.procurement_receipt import (
    REASON_ALUMINUM_CANDIDATE,
    REASON_CERT_WITHDRAWN_ARMOR,
    REASON_CERT_WITHDRAWN_HALOGEN_FREE,
    REASON_LOW_VOLTAGE_CANDIDATE,
    REASON_NEAR_WRONG_DEFERRED,
    ROLE_INTERCEPTION_ONLY,
    ROLE_RECOGNITION,
    CertWithdrawal,
    ProcurementReceiptService,
    triage_candidates,
)
from cable_gauge_query.server import CableApiServer

AS_OF = "2026-12-07T08:00:00Z"
HV_QUERY_240 = "高压铜芯阻燃A级 低烟无卤 WDZA-YJV 8.7/15kV 3x240+1x120"
HV_QUERY_ARMORED_240 = "高压铜芯阻燃 A级 WDZA-YJV22 8.7/15kV 3x240+1x120 钢带铠装"
HV_QUERY_CERT_185 = "高压铜芯 低烟无卤耐火铠装 WDZAN-YJY23 8.7/15kV 3x185+1x95 消防"


def make_sku(
    sku_id: str,
    *,
    family: str = "YJV",
    flame: str = "WDZA",
    tier: int = 4,
    fire: int = 0,
    lszh: bool = True,
    armor: bool = False,
    conductor: str = "Cu",
    voltage: str = "8.7/15kV",
    cores=((3, 240.0), (1, 120.0)),
    ampacity: float = 460.0,
    logit: float = 4.8,
    bm25: float = 22.0,
) -> SkuCandidate:
    return SkuCandidate(
        sku_id=sku_id,
        family=family,
        flame_code=flame,
        flame_tier=tier,
        fire_survival_min=fire,
        halogen_free=lszh,
        armored=armor,
        conductor=conductor,
        cores=tuple((int(c), float(a)) for c, a in cores),
        voltage_kv=voltage,
        ampacity_a=ampacity,
        base_logit=logit,
        bm25_raw=bm25,
    )


class ProcurementReceiptTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.pipeline = CableQueryPipeline(state_dir=self.state_dir)
        self.svc: ProcurementReceiptService = self.pipeline.procurement

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def submit(self, **overrides):
        payload = {
            "inquiry_id": "INQ-TEST",
            "raw_query": HV_QUERY_240,
            "required_ampacity_a": 420.0,
            "as_of": AS_OF,
            "candidates": [
                make_sku("SKU-HERO-240", ampacity=472.0, logit=4.9, bm25=23.6),
                make_sku("SKU-OTHER-300", cores=((3, 300.0), (1, 150.0)),
                         ampacity=610.0, logit=4.7, bm25=21.4),
            ],
        }
        payload.update(overrides)
        return self.svc.submit(payload)


class TestRoutingAndSelection(ProcurementReceiptTestBase):
    def test_hv_copper_flame_uses_original_rewrite_entry_and_receipt_has_selection(self):
        receipt = self.submit(inquiry_id="INQ-R1")
        data = receipt.to_dict()

        self.assertEqual(receipt.route, "HV_CU_FLAME_REWRITE")
        self.assertEqual(receipt.status, "SELECTED")
        self.assertEqual(receipt.selected_sku_id, "SKU-HERO-240")
        self.assertEqual(data["selection_result"]["selected_sku_id"], "SKU-HERO-240")
        # The receipt carries the full original-entry output for traceability.
        self.assertIn("rewrite_result", data)
        self.assertEqual(
            data["rewrite_result"]["flame_spec"]["canonical_model"], "WDZA-YJY"
        )
        self.assertEqual(
            data["selection_result"]["recognized_entry"],
            "cable_gauge_query.pipeline.CableQueryPipeline.rewrite_and_rank",
        )
        self.assertTrue(data["routing"]["original_entry_invoked"])
        self.assertTrue(data["selection_result"]["ranked_matches"])
        # The rewrite trace is recorded in the hash-chained journal.
        trace_id = data["selection_result"]["rewrite_trace_id"]
        trace_ids = {t.trace_id for t in self.pipeline.journal.list_traces(limit=200)}
        self.assertIn(trace_id, trace_ids)

    def test_service_passes_triage_pool_to_original_entry(self):
        calls = []
        original = self.pipeline.rewrite_and_rank

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)

        self.pipeline.rewrite_and_rank = spy
        receipt = self.submit(inquiry_id="INQ-SPY")
        self.assertEqual(len(calls), 1)
        pool_ids = [s.sku_id for s in calls[0]["pool"]]
        self.assertEqual(set(pool_ids), set(receipt.triage["recognition_candidate_ids"]))
        self.assertIn("SKU-HERO-240", pool_ids)


class TestHardExclusions(ProcurementReceiptTestBase):
    def test_low_voltage_and_aluminum_never_selected_with_clear_reasons(self):
        lv_twin = make_sku(
            "SKU-LV-TWIN", voltage="0.6/1", family="YJY",
            ampacity=430.0, logit=4.75, bm25=22.8,
        )
        al_twin = make_sku(
            "SKU-AL-TWIN", conductor="Al", family="YJLV",
            ampacity=440.0, logit=4.8, bm25=23.0,
        )
        receipt = self.submit(
            inquiry_id="INQ-R2",
            candidates=[
                make_sku("SKU-HERO-240"),
                lv_twin,
                al_twin,
                make_sku("SKU-LV-BUILD", voltage="450/750V", family="BYJ",
                         flame="WDZC", tier=2, lszh=True,
                         cores=((1, 4.0),), ampacity=38.0, logit=3.4, bm25=16.2),
            ],
        )
        data = receipt.to_dict()
        self.assertEqual(receipt.selected_sku_id, "SKU-HERO-240")
        ranked_ids = {m["sku_id"] for m in data["selection_result"]["ranked_matches"]}
        self.assertNotIn("SKU-LV-TWIN", ranked_ids)
        self.assertNotIn("SKU-AL-TWIN", ranked_ids)
        self.assertNotIn("SKU-LV-BUILD", ranked_ids)

        by_code = {}
        for item in data["interceptions"]:
            by_code.setdefault(item["reason_code"], []).append(item)
        self.assertIn(REASON_LOW_VOLTAGE_CANDIDATE, by_code)
        self.assertIn(REASON_ALUMINUM_CANDIDATE, by_code)

        lv_records = [i for i in data["interceptions"] if i["candidate_id"] == "SKU-LV-TWIN"]
        al_records = [i for i in data["interceptions"] if i["candidate_id"] == "SKU-AL-TWIN"]
        self.assertEqual(len(lv_records), 1)
        self.assertEqual(len(al_records), 1)
        self.assertIn("低压", lv_records[0]["reason"])
        self.assertIn("铝", al_records[0]["reason"])
        self.assertEqual(lv_records[0]["source"], "triage")

        decisions = {d["sku_id"]: d for d in data["triage"]["decisions"]}
        self.assertEqual(decisions["SKU-LV-TWIN"]["role"], ROLE_INTERCEPTION_ONLY)
        self.assertFalse(decisions["SKU-LV-TWIN"]["participate_in_recognition"])
        self.assertEqual(decisions["SKU-LV-TWIN"]["voltage_class"], "LV")
        self.assertEqual(decisions["SKU-AL-TWIN"]["role"], ROLE_INTERCEPTION_ONLY)
        self.assertEqual(decisions["SKU-AL-TWIN"]["conductor_class"], "Al")
        self.assertNotIn("SKU-LV-TWIN", data["triage"]["recognition_candidate_ids"])
        self.assertNotIn("SKU-AL-TWIN", data["triage"]["recognition_candidate_ids"])


class TestFloodTriage(ProcurementReceiptTestBase):
    def _flood_candidates(self):
        candidates = [
            # The compliant large-section hero: exact geometry, full safety.
            make_sku("SKU-BIG-COMPLIANT", cores=((3, 240.0), (1, 120.0)),
                     ampacity=472.0, logit=4.95, bm25=24.1),
        ]
        wrong_specs = [
            ("SKU-FLOOD-ZC-EXACT", "ZC", 2, False, False, "YJV", 4.6, 22.5),
            ("SKU-FLOOD-ZB22-EXACT", "ZB", 3, False, True, "YJV22", 4.55, 22.3),
            ("SKU-FLOOD-NH22-EXACT", "NH", 2, False, True, "YJV22", 4.45, 21.9),
            ("SKU-FLOOD-WDZC-EXACT", "WDZC", 2, True, False, "YJY", 4.65, 22.7),
            ("SKU-FLOOD-ZB-185", "WDZB", 3, True, False, "YJV", 4.5, 21.2),
            ("SKU-FLOOD-ZA22-185", "ZA", 4, False, True, "YJV22", 4.4, 20.7),
            ("SKU-FLOOD-WDZC22-150", "WDZC", 2, True, True, "YJV22", 4.2, 19.6),
            ("SKU-FLOOD-ZC-120", "ZC", 2, False, False, "YJV", 4.0, 18.9),
            ("SKU-FLOOD-ZC-95", "ZC", 2, False, False, "YJV", 3.9, 18.4),
            ("SKU-FLOOD-ZB-70", "ZB", 3, False, False, "YJV", 3.8, 18.1),
            ("SKU-FLOOD-NH-50", "NH", 2, False, True, "YJV22", 4.1, 19.2),
            ("SKU-FLOOD-WDZC-300", "WDZC", 2, True, False, "YJY", 4.3, 20.0),
            ("SKU-FLOOD-ZA-400", "ZA", 4, False, False, "YJV", 4.25, 19.8),
            ("SKU-FLOOD-WDZB-35", "WDZB", 3, True, False, "YJV", 3.7, 17.6),
        ]
        section_map = {
            "SKU-FLOOD-ZB-185": ((3, 185.0), (1, 95.0)),
            "SKU-FLOOD-ZA22-185": ((3, 185.0), (1, 95.0)),
            "SKU-FLOOD-WDZC22-150": ((3, 150.0), (1, 70.0)),
            "SKU-FLOOD-ZC-120": ((3, 120.0), (1, 70.0)),
            "SKU-FLOOD-ZC-95": ((3, 95.0), (1, 50.0)),
            "SKU-FLOOD-ZB-70": ((3, 70.0), (1, 35.0)),
            "SKU-FLOOD-NH-50": ((3, 50.0), (1, 25.0)),
            "SKU-FLOOD-WDZC-300": ((3, 300.0), (1, 150.0)),
            "SKU-FLOOD-ZA-400": ((3, 400.0), (1, 185.0)),
            "SKU-FLOOD-WDZB-35": ((3, 35.0), (1, 16.0)),
        }
        for sid, flame, tier, lszh, armor, family, logit, bm25 in wrong_specs:
            candidates.append(
                make_sku(
                    sid, family=family, flame=flame, tier=tier,
                    fire=90 if flame == "NH" else 0,
                    lszh=lszh, armor=armor,
                    cores=section_map.get(sid, ((3, 240.0), (1, 120.0))),
                    logit=logit, bm25=bm25,
                )
            )
        return candidates

    def test_flood_capped_and_large_compliant_found(self):
        candidates = self._flood_candidates()
        receipt = self.submit(inquiry_id="INQ-FLOOD", candidates=candidates)
        data = receipt.to_dict()
        triage = data["triage"]

        # The compliant large-section exact match wins the selection.
        self.assertEqual(receipt.selected_sku_id, "SKU-BIG-COMPLIANT")
        ranked = {m["sku_id"] for m in data["selection_result"]["ranked_matches"]}
        self.assertIn("SKU-BIG-COMPLIANT", ranked)

        # Recognition budget and near-wrong cap are enforced by the system.
        self.assertLessEqual(triage["recognition_count"], 8)
        self.assertLessEqual(triage["recognition_near_wrong_count"], 3)
        self.assertEqual(
            triage["recognition_candidate_ids"][0], "SKU-BIG-COMPLIANT"
        )

        decisions = {d["sku_id"]: d for d in triage["decisions"]}
        flood_ids = [c.sku_id for c in candidates if c.sku_id.startswith("SKU-FLOOD")]
        recognized_flood = [
            sid for sid in flood_ids
            if decisions[sid]["role"] == ROLE_RECOGNITION
        ]
        self.assertLessEqual(len(recognized_flood), 3)
        # Every surplus wrong substitute is retained as interception evidence.
        evidence_ids = {i["candidate_id"] for i in data["interceptions"]}
        for sid in flood_ids:
            if decisions[sid]["role"] == ROLE_INTERCEPTION_ONLY:
                self.assertIn(sid, evidence_ids)
        deferred = [
            i for i in data["interceptions"]
            if i["reason_code"] == REASON_NEAR_WRONG_DEFERRED
        ]
        self.assertTrue(deferred)
        # The original entry only evaluated the triaged recognition pool.
        gate_meta = data["rewrite_result"]["gate_evaluation"]["metadata"]
        self.assertEqual(gate_meta["evaluated_count"], triage["recognition_count"])

    def test_triage_order_independent_and_pure(self):
        from cable_gauge_query.awg_gauge_lexer.service import AwgGaugeLexerService
        from cable_gauge_query.flame_grade_norm.service import FlameGradeNormService

        lexed = AwgGaugeLexerService(self.pipeline.config).lex(HV_QUERY_240)
        flame = FlameGradeNormService().normalize(lexed)
        candidates = self._flood_candidates()
        report_a = triage_candidates(
            lexed=lexed, flame=flame, query_voltage_level="HV",
            candidates=candidates, withdrawals=[], as_of=AS_OF,
            config=self.svc.triage_config,
        )
        reversed_report = triage_candidates(
            lexed=lexed, flame=flame, query_voltage_level="HV",
            candidates=list(reversed(candidates)), withdrawals=[], as_of=AS_OF,
            config=self.svc.triage_config,
        )
        self.assertEqual(
            sorted(report_a.recognition_ids),
            sorted(reversed_report.recognition_ids),
        )
        self.assertIn("SKU-BIG-COMPLIANT", report_a.recognition_ids)


class TestCertWithdrawal(ProcurementReceiptTestBase):
    def _withdrawal(self, sku_id: str, attribute: str, wid: str,
                     effective_from="2026-11-20T00:00:00Z"):
        return CertWithdrawal(
            withdrawal_id=wid, sku_id=sku_id, attribute=attribute,
            effective_from=effective_from, effective_to=None,
            reason="证明撤回（测试）", received_at="2026-12-01T00:00:00Z",
        )

    def test_effective_lszzh_withdrawal_blocks_original_model(self):
        revoked = make_sku(
            "SKU-REV-LSZH", family="YJY23", flame="WDZAN", tier=4, fire=90,
            lszh=True, armor=True, cores=((3, 185.0), (1, 95.0)),
            voltage="8.7/15kV", ampacity=398.0, logit=4.8, bm25=22.0,
        )
        alternative = make_sku(
            "SKU-GOOD-ALT", family="YJY23", flame="WDZAN", tier=4, fire=90,
            lszh=True, armor=True, cores=((3, 185.0), (1, 95.0)),
            voltage="26/35kV", ampacity=402.0, logit=4.75, bm25=21.6,
        )
        receipt = self.submit(
            inquiry_id="INQ-CERT-LSZH",
            raw_query=HV_QUERY_CERT_185,
            required_ampacity_a=360.0,
            candidates=[revoked, alternative],
            withdrawals=[self._withdrawal("SKU-REV-LSZH", "halogen_free", "CW-LSZH-1")],
        )
        data = receipt.to_dict()
        self.assertEqual(receipt.selected_sku_id, "SKU-GOOD-ALT")
        ranked = {m["sku_id"] for m in data["selection_result"]["ranked_matches"]}
        self.assertNotIn("SKU-REV-LSZH", ranked)
        cert_records = [
            i for i in data["interceptions"]
            if i["reason_code"] == REASON_CERT_WITHDRAWN_HALOGEN_FREE
        ]
        self.assertEqual(len(cert_records), 1)
        self.assertEqual(cert_records[0]["candidate_id"], "SKU-REV-LSZH")
        self.assertIn("CW-LSZH-1", cert_records[0]["details"]["withdrawal_ids"])
        self.assertIn("撤回", cert_records[0]["reason"])
        decision = next(d for d in data["triage"]["decisions"] if d["sku_id"] == "SKU-REV-LSZH")
        self.assertEqual(decision["role"], ROLE_INTERCEPTION_ONLY)
        self.assertIn(REASON_CERT_WITHDRAWN_HALOGEN_FREE, decision["reasons"])

    def test_effective_armor_withdrawal_blocks_armored_model(self):
        revoked = make_sku(
            "SKU-REV-ARMOR", family="YJV22", flame="WDZA", tier=4,
            lszh=True, armor=True, cores=((3, 185.0), (1, 95.0)),
            ampacity=386.0, logit=4.6, bm25=20.9,
        )
        good = make_sku(
            "SKU-GOOD-ARMOR", family="YJV22", flame="WDZA", tier=4,
            lszh=True, armor=True, cores=((3, 240.0), (1, 120.0)),
            ampacity=458.0, logit=4.85, bm25=23.1,
        )
        receipt = self.submit(
            inquiry_id="INQ-CERT-ARMOR",
            raw_query=HV_QUERY_ARMORED_240,
            required_ampacity_a=430.0,
            candidates=[revoked, good],
            withdrawals=[self._withdrawal(
                "SKU-REV-ARMOR", "armored", "CW-ARMOR-1",
                effective_from="2026-11-25T00:00:00Z",
            )],
        )
        codes = {i["reason_code"] for i in receipt.to_dict()["interceptions"]}
        self.assertIn(REASON_CERT_WITHDRAWN_ARMOR, codes)
        self.assertEqual(receipt.selected_sku_id, "SKU-GOOD-ARMOR")

    def test_future_withdrawal_not_yet_effective_does_not_block(self):
        target = make_sku(
            "SKU-FUTURE-CERT", family="YJY23", flame="WDZAN", tier=4, fire=90,
            lszh=True, armor=True, cores=((3, 185.0), (1, 95.0)),
            ampacity=398.0,
        )
        receipt = self.submit(
            inquiry_id="INQ-CERT-FUTURE",
            raw_query=HV_QUERY_CERT_185,
            required_ampacity_a=360.0,
            as_of="2026-10-01T00:00:00Z",
            candidates=[target],
            withdrawals=[self._withdrawal(
                "SKU-FUTURE-CERT", "halogen_free", "CW-FUTURE",
                effective_from="2026-11-20T00:00:00Z",
            )],
        )
        codes = {i["reason_code"] for i in receipt.to_dict()["interceptions"]}
        self.assertNotIn(REASON_CERT_WITHDRAWN_HALOGEN_FREE, codes)
        self.assertEqual(receipt.selected_sku_id, "SKU-FUTURE-CERT")


class TestIdempotentRetry(ProcurementReceiptTestBase):
    def test_retry_unchanged_evidence_reuses_receipt_and_issuance(self):
        payload = {
            "inquiry_id": "INQ-RETRY",
            "raw_query": HV_QUERY_240,
            "required_ampacity_a": 420.0,
            "as_of": AS_OF,
            "candidates": [make_sku("SKU-HERO-240")],
        }
        first = self.svc.submit(payload)
        second = self.svc.submit(dict(payload))

        self.assertEqual(first.receipt_id, second.receipt_id)
        self.assertFalse(first.reused)
        self.assertTrue(second.reused)
        self.assertEqual(self.svc.issuance_count(inquiry_id="INQ-RETRY"), 1)
        issuances = self.svc.list_issuances(inquiry_id="INQ-RETRY")
        self.assertEqual(len(issuances), 1)
        # Only one rewrite trace and one receipt-issuance audit event.
        traces = self.pipeline.journal.list_traces(limit=500)
        self.assertEqual(
            sum(1 for t in traces if t.event_type == "RECEIPT_ISSUED"), 1
        )
        self.assertEqual(
            sum(1 for t in traces if t.event_type == "QUERY_REWRITE"), 1
        )
        # The receipt is retrievable by id and via the inquiry route API.
        fetched = self.svc.get_receipt(first.receipt_id)
        self.assertEqual(fetched.selected_sku_id, "SKU-HERO-240")
        latest = self.svc.get_inquiry_receipt("INQ-RETRY")
        self.assertEqual(latest.receipt_id, first.receipt_id)

    def test_changed_evidence_after_withdrawal_issues_new_receipt(self):
        target = make_sku("SKU-HERO-240")
        payload = {
            "inquiry_id": "INQ-EVIDENCE",
            "raw_query": HV_QUERY_240,
            "required_ampacity_a": 420.0,
            "as_of": AS_OF,
            "candidates": [target],
        }
        first = self.svc.submit(payload)
        self.assertEqual(first.selected_sku_id, "SKU-HERO-240")

        self.svc.register_withdrawals([
            CertWithdrawal(
                withdrawal_id="CW-LATE-1", sku_id="SKU-HERO-240",
                attribute="halogen_free", effective_from="2026-11-20T00:00:00Z",
                reason="晚到撤回",
            )
        ])
        # Same inquiry retried after the evidence (cert registry) changed.
        second = self.svc.submit(dict(payload))
        self.assertNotEqual(first.receipt_id, second.receipt_id)
        self.assertEqual(self.svc.issuance_count(inquiry_id="INQ-EVIDENCE"), 2)
        self.assertIsNone(second.selected_sku_id)
        codes = {i["reason_code"] for i in second.to_dict()["interceptions"]}
        self.assertIn(REASON_CERT_WITHDRAWN_HALOGEN_FREE, codes)
        # The original receipt remains available with its original selection.
        original = self.svc.get_receipt(first.receipt_id)
        self.assertEqual(original.selected_sku_id, "SKU-HERO-240")


class TestProcurementHttpAndCli(ProcurementReceiptTestBase):
    def test_http_submit_replay_and_fetch(self):
        server = CableApiServer(("127.0.0.1", 0), self.pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = {
                "inquiry_id": "HTTP-1",
                "raw_query": HV_QUERY_240,
                "required_ampacity_a": 420.0,
                "as_of": AS_OF,
                "candidates": [
                    make_sku("SKU-HERO-240").__dict__ | {"cores": [[3, 240.0], [1, 120.0]]},
                    make_sku("SKU-AL-TWIN", conductor="Al", family="YJLV").__dict__
                    | {"cores": [[3, 240.0], [1, 120.0]]},
                ],
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/procurement/inquiries",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                r1 = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(r1["selected_sku_id"], "SKU-HERO-240")
            self.assertFalse(r1["reused"])

            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/procurement/inquiries",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=5) as resp:
                r2 = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(r2["receipt_id"], r1["receipt_id"])
            self.assertTrue(r2["reused"])

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/v1/procurement/receipts/{r1['receipt_id']}",
                timeout=5,
            ) as resp:
                fetched = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(fetched["receipt_id"], r1["receipt_id"])

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/v1/procurement/inquiries/HTTP-1/receipt",
                timeout=5,
            ) as resp:
                inquiry_receipt = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(inquiry_receipt["receipt_id"], r1["receipt_id"])

            routes = json.loads(
                urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=5)
                .read().decode("utf-8")
            )
            self.assertTrue(
                any(r["path"] == "/api/v1/procurement/inquiries" for r in routes["routes"])
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_cli_procure_and_receipt_with_sample_catalog(self):
        catalog = str(Path(__file__).resolve().parents[1] / "sample_data" / "procurement_hv_catalog.json")
        withdrawals = str(Path(__file__).resolve().parents[1] / "sample_data" / "cert_withdrawals.json")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "--state-dir", str(self.state_dir),
                "procure",
                "--query", HV_QUERY_240,
                "--inquiry-id", "CLI-1",
                "--ampacity", "420",
                "--as-of", AS_OF,
                "--candidates-file", catalog,
                "--withdrawals-file", withdrawals,
            ])
        self.assertEqual(rc, 0)
        receipt = json.loads(out.getvalue())
        self.assertEqual(receipt["status"], "SELECTED")
        self.assertEqual(
            receipt["selected_sku_id"],
            "SKU-HV-WDZA-YJV-8.7-15-3X240+1X120",
        )

        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = cli.main([
                "--state-dir", str(self.state_dir),
                "receipt",
                "--inquiry-id", "CLI-1",
            ])
        self.assertEqual(rc2, 0)
        fetched = json.loads(out2.getvalue())
        self.assertEqual(fetched["receipt_id"], receipt["receipt_id"])


class TestProcurementDemoSuite(unittest.TestCase):
    def test_run_procurement_demo_scenarios_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = CableQueryPipeline(state_dir=Path(tmp))
            report = pipe.run_procurement_demo()
        self.assertEqual(report["mode"], "procurement_demo")
        by_id = {s["inquiry_id"]: s for s in report["scenarios"]}
        self.assertEqual(
            by_id["PINQ-HV-001"]["selected_sku_id"],
            "SKU-HV-WDZA-YJV-8.7-15-3X240+1X120",
        )
        self.assertEqual(
            by_id["PINQ-HV-002-FLOOD"]["selected_sku_id"],
            "SKU-HV-WDZA-YJV22-8.7-15-3X240+1X120",
        )
        self.assertLessEqual(by_id["PINQ-HV-002-FLOOD"]["recognition_near_wrong_count"], 3)
        self.assertIn("LOW_VOLTAGE_CABLE_EXCLUDED", by_id["PINQ-HV-002-FLOOD"]["interception_codes"])
        self.assertIn("ALUMINUM_CONDUCTOR_EXCLUDED", by_id["PINQ-HV-002-FLOOD"]["interception_codes"])
        self.assertIn("CERT_WITHDRAWN_ARMOR", by_id["PINQ-HV-002-FLOOD"]["interception_codes"])
        self.assertEqual(
            by_id["PINQ-HV-003-CERT"]["selected_sku_id"],
            "SKU-HV-WDZAN-YJY23-26-35-3X185+1X95",
        )
        self.assertEqual(by_id["PINQ-LV-004"]["status"], "INTERCEPTED")
        self.assertTrue(report["replay_check"]["same_receipt"])
        self.assertTrue(report["replay_check"]["no_new_issuance_record"])
        self.assertTrue(report["lineage_verification"]["valid"])
        self.assertEqual(report["lineage_verification"]["broken_links"], [])


if __name__ == "__main__":
    unittest.main()
