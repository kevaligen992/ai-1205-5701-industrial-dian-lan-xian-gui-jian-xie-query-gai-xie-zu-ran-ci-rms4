"""Candidate recognition triage for procurement receipts (M8).

The triage is the system's judgment over the *full* candidate list before the
M1..M7 rewrite entry runs.  It answers two questions explicitly:

* Which candidates are allowed to **participate in recognition** (enter the
  M4 safety gate and M5 softmax ranking)?
* Which candidates are kept **only as interception evidence** (their blocking
  reason is recorded on the receipt but they never touch recognition scores)?

The allocation protects against the two failure modes called out in the
procurement rule set:

* A flood of approximate wrong substitutes at similar cross-sections can fill
  a fixed candidate quota and hide the compliant large-section product.
  Compliant candidates are judged over the whole catalog and admitted first
  by geometric fit, so the best compliant match (including large sections)
  always gets a recognition slot.
* Letting too many wrong substitutes participate in recognition distorts the
  OOD energy / softmax statistics and can mask an abnormal inquiry.  The
  number of near-wrong traps admitted to recognition is hard-capped; the
  surplus is retained as interception evidence only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ..sheath_block_gate.contracts import CandidateSafetyProfile
from ..sheath_block_gate.jacket_guard import check_safety_downgrade
from ..ampacity_match_scorer.contracts import SkuCandidate
from .contracts import (
    ATTRIBUTE_ARMORED,
    ATTRIBUTE_HALOGEN_FREE,
    DECISION_INTERCEPT_ALUMINUM,
    DECISION_INTERCEPT_CERT_WITHDRAWN,
    DECISION_INTERCEPT_LOW_VOLTAGE,
    DECISION_INTERCEPT_NEAR_WRONG_OVER_QUOTA,
    DECISION_INTERCEPT_SPEC_MISMATCH,
    DECISION_RECOGNITION_COMPLIANT,
    DECISION_RECOGNITION_NEAR_WRONG_TRAP,
    REASON_ALUMINUM_CANDIDATE,
    REASON_CERT_WITHDRAWN_ARMOR,
    REASON_CERT_WITHDRAWN_HALOGEN_FREE,
    REASON_LOW_VOLTAGE_CANDIDATE,
    REASON_NEAR_WRONG_DEFERRED,
    REASON_SPEC_MISMATCH,
    ROLE_INTERCEPTION_ONLY,
    ROLE_RECOGNITION,
    CertWithdrawal,
    InterceptionRecord,
    TriageDecision,
)

DEFAULT_TRIAGE_CONFIG: dict[str, Any] = {
    # Rated voltage U_max (kV) strictly greater than this is "high voltage".
    # IEC 60502 0.6/1 kV and 450/750 V building wires stay low voltage.
    "high_voltage_min_kv": 1.0,
    # Total recognition budget handed to the original rewrite entry.
    "recognition_quota": 8,
    # Max compliant candidates admitted to recognition.
    "compliant_recognition_max": 5,
    # Hard cap on approximate wrong substitutes allowed into recognition.
    "max_near_wrong_recognition": 3,
    # Relative cross-section distance at which a geometrically close but
    # safety-mismatched candidate counts as an "approximate wrong generation".
    "near_miss_relative_tol": 0.35,
    # Phase section (mm2) at/above which a match is treated as a large section.
    "large_section_min_mm2": 95.0,
    # When true, low-voltage / aluminum candidates are hard interception evidence
    # for the high-voltage copper entry (the policy stated by the procurement
    # rule set).  Set false to make triage advisory only.
    "enforce_hv_copper_rules": True,
}

_SLASH_VOLTAGE_RE = re.compile(
    r"(?P<a>\d+(?:\.\d+)?)\s*/\s*(?P<b>\d+(?:\.\d+)?)\s*(?P<unit>kv|k v|v)?",
    re.IGNORECASE,
)
_BARE_KV_RE = re.compile(r"(?P<v>\d+(?:\.\d+)?)\s*kv", re.IGNORECASE)
_BARE_V_RE = re.compile(r"(?<![\d./])(?P<v>\d+(?:\.\d+)?)\s*v\b", re.IGNORECASE)

_HV_KEYWORDS = ("高压",)
_LV_KEYWORDS = ("低压",)
_HV_OVERRIDES = {"hv", "high", "high_voltage", "高压", "h"}
_LV_OVERRIDES = {"lv", "low", "low_voltage", "低压", "l"}
_CU_OVERRIDES = {"cu", "copper", "铜", "铜芯", "紫铜", "tinnedcu", "镀锡铜"}
_AL_OVERRIDES = {"al", "aluminum", "aluminium", "铝", "铝芯", "铝合金"}


def parse_iso_ts(ts: str) -> datetime:
    """Parse ISO-8601 (trailing Z accepted) into timezone-aware UTC."""
    cleaned = str(ts).strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def withdrawal_is_effective(record: CertWithdrawal, as_of: str) -> bool:
    """Half-open effectiveness check ``[effective_from, effective_to)``."""
    moment = parse_iso_ts(as_of)
    start = parse_iso_ts(record.effective_from)
    if moment < start:
        return False
    if record.effective_to:
        end = parse_iso_ts(record.effective_to)
        return moment < end
    return True


def parse_voltage_rating_kv(text: str | None) -> tuple[float, float] | None:
    """Parse a cable rating string (``8.7/15kV``, ``0.6/1``, ``450/750V``, ``10kV``).

    Returns ``(U0, Umax)`` in kV or ``None`` when no rating is present.
    """
    if not text:
        return None
    text = str(text)
    slash = _SLASH_VOLTAGE_RE.search(text)
    if slash:
        unit = (slash.group("unit") or "").lower().replace(" ", "")
        a = float(slash.group("a"))
        b = float(slash.group("b"))
        if unit == "v":
            return (a / 1000.0, b / 1000.0)
        # No unit on a U0/U string is the IEC cable convention: values are kV.
        return (a, b)
    bare_kv = _BARE_KV_RE.search(text)
    if bare_kv:
        value = float(bare_kv.group("v"))
        return (value, value)
    bare_v = _BARE_V_RE.search(text)
    if bare_v:
        value = float(bare_v.group("v")) / 1000.0
        return (value, value)
    return None


def classify_rating_level(rating_kv: tuple[float, float] | None, hv_min_kv: float) -> str:
    if rating_kv is None:
        return "UNKNOWN"
    return "HV" if rating_kv[1] > hv_min_kv else "LV"


def extract_query_voltage(
    normalized_query: str,
    lexed_voltage_kv: str | None,
    override: str | None = None,
    *,
    hv_min_kv: float = DEFAULT_TRIAGE_CONFIG["high_voltage_min_kv"],
) -> dict[str, Any]:
    """Classify the inquiry voltage class from explicit override / ratings / keywords."""
    if override:
        token = str(override).strip().lower()
        if token in _HV_OVERRIDES or str(override).strip() in _HV_KEYWORDS:
            return {"level": "HV", "source": "explicit_override", "ratings_kv": []}
        if token in _LV_OVERRIDES or str(override).strip() in _LV_KEYWORDS:
            return {"level": "LV", "source": "explicit_override", "ratings_kv": []}

    ratings: list[list[float]] = []
    occupied: list[tuple[int, int]] = []
    for match in _SLASH_VOLTAGE_RE.finditer(normalized_query):
        rating = parse_voltage_rating_kv(match.group(0))
        if rating:
            ratings.append([rating[0], rating[1]])
            occupied.append(match.span())
    for regex in (_BARE_KV_RE, _BARE_V_RE):
        for match in regex.finditer(normalized_query):
            if any(not (match.end() <= s or match.start() >= e) for s, e in occupied):
                continue
            rating = parse_voltage_rating_kv(match.group(0))
            if rating:
                ratings.append([rating[0], rating[1]])
                occupied.append(match.span())

    lexed_rating = parse_voltage_rating_kv(lexed_voltage_kv)
    if lexed_rating and [lexed_rating[0], lexed_rating[1]] not in ratings:
        ratings.append([lexed_rating[0], lexed_rating[1]])

    if ratings:
        # The last rating mention is the cable's declared system voltage.
        level = classify_rating_level(
            (ratings[-1][0], ratings[-1][1]), hv_min_kv
        )
        return {"level": level, "source": "voltage_rating", "ratings_kv": ratings}

    if any(k in normalized_query for k in _HV_KEYWORDS):
        return {"level": "HV", "source": "keyword", "ratings_kv": []}
    if any(k in normalized_query for k in _LV_KEYWORDS):
        return {"level": "LV", "source": "keyword", "ratings_kv": []}
    return {"level": "UNKNOWN", "source": "none", "ratings_kv": []}


def classify_conductor(lexed_material: str, override: str | None = None) -> str:
    """Return the procurement conductor class: ``Cu`` (incl. tinned copper) or ``Al``."""
    if override:
        token = str(override).strip().lower()
        if token in _AL_OVERRIDES or str(override).strip() in {"铝", "铝芯"}:
            return "Al"
        if token in _CU_OVERRIDES or str(override).strip() in {"铜", "铜芯"}:
            return "Cu"
    return "Al" if str(lexed_material) == "Al" else "Cu"


def candidate_model_code(sku: SkuCandidate) -> str:
    return f"{sku.flame_code}-{sku.family}" if sku.flame_code != "NONE" else sku.family


def _candidate_total_area(sku: SkuCandidate) -> float:
    return round(sum(int(cnt) * float(area) for cnt, area in sku.cores), 6)


@dataclass
class TriageReport:
    """Result of judging every candidate."""

    decisions: list[TriageDecision] = field(default_factory=list)
    recognition_skus: list[SkuCandidate] = field(default_factory=list)
    triage_interceptions: list[InterceptionRecord] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)

    @property
    def recognition_ids(self) -> list[str]:
        return [sku.sku_id for sku in self.recognition_skus]

    @property
    def interception_only_ids(self) -> list[str]:
        return [d.sku_id for d in self.decisions if d.role == ROLE_INTERCEPTION_ONLY]

    def to_dict(self) -> dict[str, Any]:
        recognition_wrong = sum(
            1
            for d in self.decisions
            if d.role == ROLE_RECOGNITION and d.near_wrong_substitute
        )
        recognition_compliant = sum(
            1 for d in self.decisions if d.decision == DECISION_RECOGNITION_COMPLIANT
        )
        return {
            "policy": "system_triage_v1",
            "quota": int(self.config.get("recognition_quota", DEFAULT_TRIAGE_CONFIG["recognition_quota"])),
            "max_near_wrong_recognition": int(
                self.config.get("max_near_wrong_recognition", 3)
            ),
            "near_miss_relative_tol": float(
                self.config.get("near_miss_relative_tol", 0.35)
            ),
            "evaluated_count": len(self.decisions),
            "recognition_count": len(self.recognition_skus),
            "recognition_compliant_count": recognition_compliant,
            "recognition_near_wrong_count": recognition_wrong,
            "interception_only_count": len(self.interception_only_ids),
            "recognition_candidate_ids": self.recognition_ids,
            "interception_only_candidate_ids": self.interception_only_ids,
            "decisions": [d.to_dict() for d in self.decisions],
            "diagnostics": [
                "NEAR_WRONG_FLOOD_CAP_APPLIED"
                if recognition_wrong
                <= int(self.config.get("max_near_wrong_recognition", 3))
                else "TRIAGE_CAP_VIOLATION"
            ],
        }


def triage_candidates(
    *,
    lexed: Any,
    flame: Any,
    query_voltage_level: str,
    candidates: Sequence[SkuCandidate],
    withdrawals: Sequence[CertWithdrawal] | Mapping[str, Sequence[CertWithdrawal]] | None = None,
    as_of: str,
    config: dict[str, Any] | None = None,
) -> TriageReport:
    """Judge each candidate and partition into recognition vs evidence-only.

    ``withdrawals`` may be either a flat sequence of :class:`CertWithdrawal` or a
    pre-grouped ``dict[sku_id, list[CertWithdrawal]]``.
    """
    cfg = dict(DEFAULT_TRIAGE_CONFIG)
    if config:
        cfg.update({k: v for k, v in config.items() if v is not None})

    hv_min = float(cfg["high_voltage_min_kv"])
    quota = int(cfg["recognition_quota"])
    compliant_max = int(cfg["compliant_recognition_max"])
    wrong_cap = int(cfg["max_near_wrong_recognition"])
    near_tol = float(cfg["near_miss_relative_tol"])
    enforce = bool(cfg["enforce_hv_copper_rules"])
    hv_entry = query_voltage_level in {"HV", "UNKNOWN"}

    if isinstance(withdrawals, dict):
        withdrawals_by_sku: dict[str, list[CertWithdrawal]] = {
            str(k): list(v) for k, v in withdrawals.items()
        }
    else:
        withdrawals_by_sku = {}
        for record in withdrawals or ():
            withdrawals_by_sku.setdefault(record.sku_id, []).append(record)

    q_total = float(getattr(lexed, "total_copper_area_mm2", 0.0) or 0.0)
    q_cores = tuple(getattr(lexed, "cores", ()) or ())
    q_main = max((float(c.area_mm2) for c in q_cores), default=0.0)

    scored: list[dict[str, Any]] = []
    for sku in candidates:
        c_total = _candidate_total_area(sku)
        c_main = max((float(area) for _, area in sku.cores), default=0.0)
        rel_total = abs(c_total - q_total) / max(q_total, 1e-9) if q_total > 0 else 1.0
        rel_main = abs(c_main - q_main) / max(q_main, 1e-9) if q_main > 0 else rel_total
        fit = 1.0 / (1.0 + rel_total + 0.5 * rel_main)
        geometry_distance = abs(c_total - q_total) + 50.0 * abs(c_main - q_main)
        near_wrong_geometry = rel_total <= near_tol or rel_main <= near_tol

        rating = parse_voltage_rating_kv(sku.voltage_kv)
        c_voltage_level = classify_rating_level(rating, hv_min)
        c_conductor = "Al" if str(sku.conductor) == "Al" else "Cu"

        # Effective certificate state at the evaluation instant.
        active_withdrawals = [
            w for w in withdrawals_by_sku.get(sku.sku_id, ()) if withdrawal_is_effective(w, as_of)
        ]
        cert_blocks: list[tuple[str, str, str]] = []
        withdrawn_ids: list[str] = []
        for w in active_withdrawals:
            withdrawn_ids.append(w.withdrawal_id)
            if w.attribute == ATTRIBUTE_HALOGEN_FREE and sku.halogen_free and flame.halogen_free:
                cert_blocks.append(
                    (
                        DECISION_INTERCEPT_CERT_WITHDRAWN,
                        REASON_CERT_WITHDRAWN_HALOGEN_FREE,
                        f"候选 {sku.sku_id} 的低烟无卤证明撤回记录 {w.withdrawal_id} 已于 "
                        f"{w.effective_from} 生效（{w.reason or '证明撤回'}）；原型号不能凭旧无卤证明入选。",
                    )
                )
            elif w.attribute == ATTRIBUTE_ARMORED and sku.armored and flame.armored:
                cert_blocks.append(
                    (
                        DECISION_INTERCEPT_CERT_WITHDRAWN,
                        REASON_CERT_WITHDRAWN_ARMOR,
                        f"候选 {sku.sku_id} 的铠装证明撤回记录 {w.withdrawal_id} 已于 "
                        f"{w.effective_from} 生效（{w.reason or '证明撤回'}）；原型号不能凭旧铠装证明入选。",
                    )
                )

        profile = CandidateSafetyProfile(
            candidate_id=sku.sku_id,
            model_code=candidate_model_code(sku),
            flame_tier=int(sku.flame_tier),
            fire_survival_min=int(sku.fire_survival_min),
            halogen_free=bool(sku.halogen_free),
            armored=bool(sku.armored),
            raw_logit=float(sku.base_logit),
            total_area_mm2=c_total,
            known_insulation=True,
        )
        violations = tuple(check_safety_downgrade(flame, profile))

        hard: list[tuple[str, str, str, str]] = []
        if enforce and hv_entry and c_conductor == "Al":
            hard.append(
                (
                    DECISION_INTERCEPT_ALUMINUM,
                    REASON_ALUMINUM_CANDIDATE,
                    "conductor",
                    f"候选 {sku.sku_id}（{candidate_model_code(sku)}）导体材质为铝（Al）；"
                    "高压铜芯阻燃询单的选型结果不得包含铝芯线。",
                )
            )
        if enforce and hv_entry and c_voltage_level == "LV":
            rating_text = "/".join(f"{v:g}" for v in rating) if rating else str(sku.voltage_kv)
            hard.append(
                (
                    DECISION_INTERCEPT_LOW_VOLTAGE,
                    REASON_LOW_VOLTAGE_CANDIDATE,
                    "voltage",
                    f"候选 {sku.sku_id} 额定电压 {rating_text}kV（Umax={rating[1]:g}kV）"
                    f"≤ 高压门槛 {hv_min:g}kV，属于低压线；低压线不得进入高压询单选型结果。",
                )
            )
        for decision, code, text in cert_blocks:
            hard.append((decision, code, "certificate", text))

        is_near_wrong = bool(violations) and near_wrong_geometry and not hard
        compliant = not hard and not violations

        scored.append(
            {
                "sku": sku,
                "c_total": c_total,
                "c_main": c_main,
                "rel_total": rel_total,
                "rel_main": rel_main,
                "fit": fit,
                "geometry_distance": geometry_distance,
                "near_geometry": near_wrong_geometry,
                "near_wrong": is_near_wrong,
                "compliant": compliant,
                "hard": hard,
                "violations": violations,
                "c_voltage_level": c_voltage_level,
                "c_conductor": c_conductor,
                "withdrawn_ids": tuple(withdrawn_ids),
                "cert_texts": [text for _, _, text in cert_blocks],
            }
        )

    # ---- Admission allocation -------------------------------------------------
    compliant_rows = [r for r in scored if r["compliant"]]
    compliant_rows.sort(
        key=lambda r: (-r["fit"], -float(r["sku"].base_logit), r["sku"].sku_id)
    )
    near_rows = [r for r in scored if r["near_wrong"]]
    near_rows.sort(
        key=lambda r: (
            -r["fit"],
            -len(r["violations"]),
            -float(r["sku"].base_logit),
            r["sku"].sku_id,
        )
    )

    admitted: dict[str, str] = {}  # sku_id -> decision
    admission_order: list[str] = []

    for row in compliant_rows[: min(compliant_max, quota)]:
        if len(admitted) >= quota:
            break
        admitted[row["sku"].sku_id] = DECISION_RECOGNITION_COMPLIANT
        admission_order.append(row["sku"].sku_id)

    trap_slots = min(wrong_cap, max(0, quota - len(admitted)))
    for row in near_rows[:trap_slots]:
        admitted[row["sku"].sku_id] = DECISION_RECOGNITION_NEAR_WRONG_TRAP
        admission_order.append(row["sku"].sku_id)

    # Explicit large-section coverage guarantee: if the inquiry targets a large
    # phase section and no admitted compliant candidate covers that band, promote
    # the best compliant large-section match into recognition (replacing the
    # lowest-priority admitted trap if the quota is full).
    q_large = q_main >= float(cfg["large_section_min_mm2"])
    if q_large:
        admitted_compliant_large = [
            sid
            for sid, dec in admitted.items()
            if dec == DECISION_RECOGNITION_COMPLIANT
            and next(r for r in scored if r["sku"].sku_id == sid)["c_main"]
            >= float(cfg["large_section_min_mm2"])
        ]
        if not admitted_compliant_large:
            large_candidates = [
                r
                for r in compliant_rows
                if r["c_main"] >= float(cfg["large_section_min_mm2"])
            ]
            if large_candidates:
                hero = large_candidates[0]
                if hero["sku"].sku_id not in admitted:
                    trap_ids = [
                        sid
                        for sid, dec in admitted.items()
                        if dec == DECISION_RECOGNITION_NEAR_WRONG_TRAP
                    ]
                    if len(admitted) >= quota and trap_ids:
                        dropped = trap_ids[-1]
                        del admitted[dropped]
                        admission_order.remove(dropped)
                    admitted[hero["sku"].sku_id] = DECISION_RECOGNITION_COMPLIANT
                    admission_order.append(hero["sku"].sku_id)

    report = TriageReport(config=cfg)
    by_id = {row["sku"].sku_id: row for row in scored}

    # Deterministic decision order: recognition candidates in admission order,
    # then interception-only candidates by ascending geometry distance.
    ordered_ids: list[str] = list(admission_order)
    ordered_ids.extend(
        row["sku"].sku_id
        for row in sorted(
            (r for r in scored if r["sku"].sku_id not in admitted),
            key=lambda r: (r["geometry_distance"], r["sku"].sku_id),
        )
    )

    recognition_skus: list[SkuCandidate] = []
    for sid in ordered_ids:
        row = by_id[sid]
        sku: SkuCandidate = row["sku"]
        hard = row["hard"]
        if sid in admitted:
            role = ROLE_RECOGNITION
            decision = admitted[sid]
            rec_order = admission_order.index(sid) + 1
            recognition_skus.append(sku)
        else:
            role = ROLE_INTERCEPTION_ONLY
            rec_order = None
            if hard:
                decision = hard[0][0]
            elif row["near_wrong"]:
                decision = DECISION_INTERCEPT_NEAR_WRONG_OVER_QUOTA
            elif row["violations"]:
                decision = DECISION_INTERCEPT_SPEC_MISMATCH
            else:
                # Compliant but lost the quota allocation.
                decision = DECISION_INTERCEPT_NEAR_WRONG_OVER_QUOTA

        reason_codes: list[str] = []
        reason_texts: list[str] = []
        category = ""
        for _dec, code, cat, text in hard:
            reason_codes.append(code)
            reason_texts.append(text)
            category = cat
        if role == ROLE_INTERCEPTION_ONLY and not hard:
            if row["near_wrong"]:
                reason_codes.append(REASON_NEAR_WRONG_DEFERRED)
                reason_texts.append(
                    f"近似错代 {sid}（{candidate_model_code(sku)}）截面接近但存在安全降级 "
                    f"{list(row['violations'])}；识别名额中错代上限为 {wrong_cap}，"
                    "该候选不参与识别，仅作为近似错代拦截依据留存。"
                )
                category = "near_wrong_flood"
            elif row["violations"]:
                reason_codes.append(REASON_SPEC_MISMATCH)
                reason_texts.append(
                    f"候选 {sid}（{candidate_model_code(sku)}）与询单规格不匹配："
                    f"{list(row['violations'])}；不进入识别池，留作拦截依据。"
                )
                category = "spec_mismatch"
            else:
                reason_codes.append(REASON_NEAR_WRONG_DEFERRED)
                reason_texts.append(
                    f"合规候选 {sid} 超出本次识别名额 {quota}，按几何匹配排序未获识别席位；"
                    "仍登记为候选依据。"
                )
                category = "quota"
        if role == ROLE_RECOGNITION and row["violations"] and not hard:
            # The bounded trap set still goes through M4; record the anticipated
            # mismatch on the decision for audit (the authoritative slip comes
            # from the M4 gate and is merged into receipt interceptions).
            reason_codes.extend(f"EXPECTED_{v}" for v in row["violations"])

        report.decisions.append(
            TriageDecision(
                sku_id=sid,
                role=role,
                participate_in_recognition=(role == ROLE_RECOGNITION),
                decision=decision,
                eligible=not hard,
                conductor_class=row["c_conductor"],
                voltage_class=row["c_voltage_level"],
                geometry_distance=round(row["geometry_distance"], 6),
                geometry_fit=round(row["fit"], 6),
                main_section_mm2=row["c_main"],
                near_wrong_substitute=bool(row["near_wrong"]),
                reasons=tuple(reason_codes),
                reason_texts=tuple(reason_texts),
                violations=tuple(row["violations"]),
                withdrawal_ids=tuple(row["withdrawn_ids"]),
                recognition_order=rec_order,
            )
        )

        if role == ROLE_INTERCEPTION_ONLY:
            # One interception record per concrete reason so a candidate carrying
            # several hard violations (e.g. aluminum + low voltage + revoked
            # cert) explains every blocking cause on the receipt.
            interception_reasons: list[tuple[str, str, str]] = []
            for _dec, code, cat, text in hard:
                interception_reasons.append((code, text, cat))
            if not interception_reasons and reason_codes:
                interception_reasons.append(
                    (reason_codes[0], reason_texts[0], category or "triage")
                )
            shared_details = {
                "decision": decision,
                "role": role,
                "violations": list(row["violations"]),
                "geometry_fit": round(row["fit"], 6),
                "rel_total_distance": round(row["rel_total"], 6),
                "rel_main_distance": round(row["rel_main"], 6),
                "voltage_kv": sku.voltage_kv,
                "conductor": sku.conductor,
                "withdrawal_ids": list(row["withdrawn_ids"]),
                "all_reason_codes": reason_codes,
            }
            for code, text, cat in interception_reasons:
                report.triage_interceptions.append(
                    InterceptionRecord(
                        candidate_id=sid,
                        candidate_model=candidate_model_code(sku),
                        reason_code=code,
                        reason=text,
                        category=cat or "triage",
                        source="triage",
                        details=dict(shared_details),
                    )
                )

    report.recognition_skus = recognition_skus
    return report
