"""
Underwriting integrity pipeline
===============================

Bridges actuarial pricing (system key) with per-customer underwriting
fine-tuning, and keeps durable history / media / contracts aligned.

Capabilities
------------
- Contradiction scan vs prior applications, policies, and claims
- Application history archive on reject (leave pending queue, keep forever)
- Premium adjustment fine-tune on approve (actuarial base × UW loading)
- Branded policy contract generation + email after approval
- Durable media inventory for an underwriting file
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import os
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from services.agent_helpers import safe_float

logger = logging.getLogger("phins.underwriting_integrity")

COMPARE_FIELDS = (
    "tobacco",
    "smoke",
    "smoking_status",
    "occupation",
    "family_history",
    "medications",
    "medical_conditions",
    "conditions_list",
    "surgery",
    "hazardous",
    "hazardous_activities",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def recorded_claim_coverage(policy: Dict) -> Optional[float]:
    """Only a recorded positive amount can be the denominator of a claim ratio."""
    raw = policy.get("coverage_amount")
    if isinstance(raw, bool):
        return None
    amount = safe_float(raw, strip_commas=False, finite_only=True)
    return amount if amount > 0 else None


def claim_assessment_inputs(claim, customers, policies, applications) -> Tuple[Dict, Dict, Dict]:
    """Resolve the policy, customer and underwriting evidence for one claim.

    An explicit ID conflict disqualifies a row, even if its other ID or email
    agrees. Prefer an exact policy over a legacy unbound application; never
    choose among equally strong candidates by dictionary insertion order.
    """
    def normalized_email(value):
        return value.strip().casefold() if isinstance(value, str) else ""

    policy_id = str(claim.get("policy_id") or "").strip()
    customer_id = str(claim.get("customer_id") or "").strip()
    policy = (policies.get(policy_id) or {}) if policy_id else {}
    owner = str(policy.get("customer_id") or "").strip()
    customer_id = customer_id or owner
    customer = (customers.get(customer_id) or {}) if customer_id else {}
    if owner and customer_id != owner:
        return customer, {}, {}
    email = normalized_email(customer.get("email"))
    bound_id = str(policy.get("underwriting_id") or "").strip()
    candidates = (applications.get(bound_id),) if bound_id else applications.values()
    best_rank, selected = 0, {}
    for row in candidates:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("policy_id") or "").strip()
        cid = str(row.get("customer_id") or "").strip()
        if (pid and pid != policy_id) or (cid and cid != customer_id):
            continue
        row_email = normalized_email(row.get("customer_email"))
        if not cid and row_email and email and row_email != email:
            continue
        if bound_id:
            # A policy names one application. A missing/conflicting target
            # must not silently resolve to a different application.
            if not row.get("id") or row["id"] == bound_id:
                selected = row
            break
        if pid:
            rank = 4 if cid else 3
        elif cid:
            rank = 2
        else:
            if not email or row_email != email:
                continue
            rank = 1
        if rank > best_rank:
            best_rank, selected = rank, row
        elif rank == best_rank:
            selected = {}
    if best_rank == 1 and selected:
        # A family/shared mailbox does not identify which customer's file this was.
        if any(other_id != customer_id and normalized_email(other.get("email")) == email
               for other_id, other in customers.items() if isinstance(other, dict)):
            selected = {}
    return customer, policy, selected


def claim_declared_conditions(underwriting: Dict) -> Tuple[List[str], bool]:
    """Read declared names without mistaking missing or opaque evidence for 'none'.

    The historical DB projection returns [] for SQL NULL and malformed JSON as
    well as for an empty list. An empty list alone cannot justify nondisclosure.
    Partially readable lists may support positive matches, never negative ones.
    """
    raw = underwriting.get("medical_conditions")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return [], False
    if not isinstance(raw, list):
        return [], False
    if not raw:
        answers = underwriting.get("questionnaire_responses")
        explicit_no = isinstance(answers, dict) and answers.get("medical_conditions") == "no"
        return [], explicit_no
    names = []
    for item in raw:
        name = item.get("condition") if isinstance(item, dict) else item
        if isinstance(name, str):
            name = name.strip().lower()
            if name not in ("", "-", "unknown", "not recorded", "not provided", "n/a", "none", "no", "yes"):
                names.append(name)
    return names, len(names) == len(raw)


def underwriting_review_summary(applications, *, exclude_customer):
    """Count recorded workflow states and agent handoffs, without running a scorer."""
    queue = dict(open=0, senior=0, no_policy=0, medical_exam=0)
    evidence = dict(chat=0, risk_snapshot=0, bot_report=0, divergence=0)
    for app in applications:
        if exclude_customer(str(app.get("customer_id") or "")):
            continue
        state = str(app.get("status") or "").strip().lower()
        if state in {"pending", "referred", "under_review", "pending_manual_review"}:
            queue["open"] += 1
            queue["senior"] += (state in {"referred", "pending_manual_review"}
                                or app.get("source") == "chat_adl_referral"
                                or app.get("recommendation_type") == "refer_senior_uw")
            queue["no_policy"] += not app.get("policy_id")
            queue["medical_exam"] += app.get("medical_exam_required") is True
        evidence["chat"] += bool(app.get("chat_application_id"))
        evidence["bot_report"] += bool(app.get("bot_report_id"))
        snapshot = app.get("risk_assessment_snapshot")
        if isinstance(snapshot, dict) and snapshot.get("record_id"):
            evidence["risk_snapshot"] += 1
            evidence["divergence"] += snapshot.get("decision_aligned") is False
    return {"queue": queue, "evidence": evidence}


def _norm(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        parts = sorted(_norm(v) for v in value if _norm(v) and _norm(v) != "none")
        return ",".join(parts)
    text = str(value).strip().lower()
    aliases = {
        "yes": "yes", "true": "yes", "smoker": "yes", "current": "yes",
        "no": "no", "false": "no", "never": "no", "nonsmoker": "no",
        "non-smoker": "no", "none": "none", "n/a": "none", "na": "none",
    }
    return aliases.get(text, text)


def _signature_bytes_b64(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("data:image/png;base64,"):
        text = text.split(",", 1)[1].strip()
    return text


def _png_sha256(raw_b64: str) -> str:
    import base64

    try:
        blob = base64.b64decode(raw_b64, validate=False)
    except Exception:
        return ""
    if not blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return ""
    return hashlib.sha256(blob).hexdigest()


def signature_view(app: Dict[str, Any]) -> Dict[str, Any]:
    """Name, digest, and image URL for a contract.

    The image is applied only when the stored PNG decodes to the recorded
    SHA-256. A mismatch or a digest with no bytes leaves the image off the
    document; the digest itself still sits in the integrity seal.
    """
    import base64

    q = _questionnaire_of(app)
    sig = app.get("signature") if isinstance(app.get("signature"), dict) else {}
    name = str(
        app.get("signature_name") or q.get("signature_name") or sig.get("name") or ""
    )
    signed_at = str(
        app.get("signature_at") or q.get("signature_at") or sig.get("signed_at") or ""
    )
    method = str(
        app.get("signature_method") or q.get("signature_method") or sig.get("method") or ""
    )
    expected = str(
        app.get("signature_image_sha256")
        or q.get("signature_image_sha256")
        or sig.get("image_sha256")
        or ""
    ).strip().lower()
    candidates = (
        q.get("signature_image_b64"),
        app.get("signature_image_data"),
        sig.get("image_data"),
    )
    data_url = ""
    for candidate in candidates:
        raw_b64 = _signature_bytes_b64(candidate)
        if not raw_b64 or not expected:
            continue
        digest = _png_sha256(raw_b64)
        if digest and digest == expected:
            blob = base64.b64decode(raw_b64, validate=False)
            data_url = "data:image/png;base64," + base64.b64encode(blob).decode("ascii")
            break
    return {
        "name": name,
        "signed_at": signed_at,
        "method": method,
        "image_sha256": expected,
        "data_url": data_url,
    }


def _questionnaire_of(record: Dict[str, Any]) -> Dict[str, Any]:
    q = record.get("questionnaire_responses") or record.get("questionnaire") or {}
    if isinstance(q, str):
        try:
            q = json.loads(q)
        except (TypeError, ValueError):
            q = {}
    return q if isinstance(q, dict) else {}


def _field_from_record(record: Dict[str, Any], field: str) -> Any:
    q = _questionnaire_of(record)
    if field in q and q.get(field) not in (None, ""):
        return q.get(field)
    if field in record and record.get(field) not in (None, ""):
        return record.get(field)
    # Smoking aliases across chat / classic / denormalized columns
    if field in ("tobacco", "smoke", "smoking_status"):
        for key in ("smoking_status", "tobacco", "smoke"):
            if q.get(key) not in (None, ""):
                return q.get(key)
            if record.get(key) not in (None, ""):
                return record.get(key)
    if field in ("hazardous", "hazardous_activities"):
        return q.get("hazardous") or q.get("hazardous_activities") or record.get("hazardous")
    return None


def find_prior_customer_records(
    *,
    email: Optional[str],
    customer_id: Optional[str],
    underwriting_apps: Dict[str, Dict[str, Any]],
    policies: Dict[str, Dict[str, Any]],
    claims: Dict[str, Dict[str, Any]],
    exclude_app_id: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Collect prior UW apps / policies / claims for the same person."""
    email_l = str(email or "").strip().lower()
    cust = str(customer_id or "").strip()
    prior_apps: List[Dict[str, Any]] = []
    for app_id, app in (underwriting_apps or {}).items():
        if exclude_app_id and app_id == exclude_app_id:
            continue
        app_email = str(app.get("customer_email") or "").strip().lower()
        app_cust = str(app.get("customer_id") or "").strip()
        if (email_l and app_email == email_l) or (cust and app_cust == cust):
            prior_apps.append(app)

    prior_policies: List[Dict[str, Any]] = []
    for pol in (policies or {}).values():
        pol_cust = str(pol.get("customer_id") or "").strip()
        pol_email = str(pol.get("customer_email") or "").strip().lower()
        if (cust and pol_cust == cust) or (email_l and pol_email == email_l):
            prior_policies.append(pol)

    prior_claims: List[Dict[str, Any]] = []
    for claim in (claims or {}).values():
        claim_cust = str(claim.get("customer_id") or "").strip()
        if cust and claim_cust == cust:
            prior_claims.append(claim)
        else:
            # Match claims linked to prior policies for this email
            pol_id = claim.get("policy_id")
            if pol_id and any(p.get("id") == pol_id for p in prior_policies):
                prior_claims.append(claim)

    return {
        "applications": prior_apps,
        "policies": prior_policies,
        "claims": prior_claims,
    }


def detect_statement_contradictions(
    current_answers: Dict[str, Any],
    prior_records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Compare current chat/classic answers against prior underwriting statements."""
    contradictions: List[Dict[str, Any]] = []
    if not prior_records:
        return contradictions

    for field in COMPARE_FIELDS:
        current_raw = current_answers.get(field)
        if field in ("tobacco", "smoke", "smoking_status"):
            current_raw = (
                current_answers.get("tobacco")
                or current_answers.get("smoke")
                or current_answers.get("smoking_status")
            )
        current_n = _norm(current_raw)
        if not current_n or current_n in ("none",):
            # Still compare smoking no/yes — "no" is meaningful
            if field not in ("tobacco", "smoke", "smoking_status") or current_raw in (None, ""):
                continue

        for prior in prior_records:
            prior_raw = _field_from_record(prior, field)
            prior_n = _norm(prior_raw)
            if not prior_n:
                continue
            # Normalize smoking family to one comparison key
            if field in ("tobacco", "smoke", "smoking_status"):
                if current_n == prior_n:
                    continue
                # Treat yes/current vs no/never as contradiction
                contradictions.append({
                    "field": "smoking_status",
                    "label": "Smoking / tobacco use",
                    "current": current_raw,
                    "previous": prior_raw,
                    "previous_application_id": prior.get("id"),
                    "previous_status": prior.get("status"),
                })
                break
            if current_n != prior_n:
                contradictions.append({
                    "field": field,
                    "label": field.replace("_", " ").title(),
                    "current": current_raw,
                    "previous": prior_raw,
                    "previous_application_id": prior.get("id"),
                    "previous_status": prior.get("status"),
                })
                break
    # De-dupe by field
    seen = set()
    unique: List[Dict[str, Any]] = []
    for item in contradictions:
        key = item["field"]
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def detect_claim_statement_contradictions(
    current_answers: Dict[str, Any],
    claims: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Flag claim narratives that conflict with current medical statements."""
    findings: List[Dict[str, Any]] = []
    if not claims:
        return findings
    smoker_now = _norm(
        current_answers.get("tobacco")
        or current_answers.get("smoke")
        or current_answers.get("smoking_status")
    )
    meds_now = _norm(current_answers.get("medications"))
    conditions_now = _norm(
        current_answers.get("conditions_list")
        or current_answers.get("medical_conditions")
    )
    for claim in claims:
        blob = " ".join(str(claim.get(k) or "") for k in (
            "description", "notes", "diagnosis", "cause", "details", "ai_assessment_notes"
        )).lower()
        if not blob:
            continue
        if smoker_now in ("no", "never") and any(
            token in blob for token in ("smoker", "smoking", "tobacco", "cigarette")
        ):
            findings.append({
                "field": "smoking_status",
                "label": "Smoking vs prior claim narrative",
                "current": current_answers.get("tobacco") or "no",
                "previous": f"Claim {claim.get('id')} mentions smoking/tobacco",
                "previous_application_id": claim.get("id"),
                "previous_status": claim.get("status"),
                "source": "claim",
            })
        if meds_now in ("", "none", "no") and any(
            token in blob for token in ("medication", "prescription", "drug therapy")
        ):
            findings.append({
                "field": "medications",
                "label": "Medications vs prior claim narrative",
                "current": current_answers.get("medications") or "none",
                "previous": f"Claim {claim.get('id')} mentions medications",
                "previous_application_id": claim.get("id"),
                "previous_status": claim.get("status"),
                "source": "claim",
            })
        if conditions_now in ("", "none", "no") and any(
            token in blob for token in ("diabetes", "hypertension", "cancer", "heart disease")
        ):
            findings.append({
                "field": "medical_conditions",
                "label": "Medical conditions vs prior claim narrative",
                "current": current_answers.get("conditions_list") or "none",
                "previous": f"Claim {claim.get('id')} mentions a serious condition",
                "previous_application_id": claim.get("id"),
                "previous_status": claim.get("status"),
                "source": "claim",
            })
    seen = set()
    unique = []
    for item in findings:
        if item["field"] in seen:
            continue
        seen.add(item["field"])
        unique.append(item)
    return unique


def build_disclosure_prompt(contradictions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Chat step content for contradiction explain OR open medical disclosure."""
    if contradictions:
        lines = [
            "Before we continue, I compared your answers with your earlier PHINS file "
            "and found differences that need a clear explanation (this protects both of us):"
        ]
        for item in contradictions[:6]:
            lines.append(
                f"- {item.get('label')}: you just said “{item.get('current')}”, "
                f"earlier file had “{item.get('previous')}” "
                f"({item.get('previous_application_id') or 'prior record'})."
            )
        lines.append(
            "Please explain each difference in your own words. Underwriting will review "
            "this alongside your declarations."
        )
        return {
            "mode": "contradiction",
            "prompt": " ".join(lines),
            "contradictions": contradictions,
            "placeholder": "Explain the differences (required)",
            "require_nonempty": True,
        }
    return {
        "mode": "open_disclosure",
        "prompt": (
            "One more health question. By applying you are releasing medical confidentiality "
            "to PHINS underwriting for this application. Please describe any other medical "
            "information we should know now — diagnoses, treatments, tests, or symptoms not "
            "already covered. If there is nothing else, type \"none\"."
        ),
        "contradictions": [],
        "placeholder": 'Any other medical details — or type "none"',
        "require_nonempty": True,
    }


def apply_premium_adjustment(
    *,
    policy: Dict[str, Any],
    app: Dict[str, Any],
    adjustment: Any,
    risk_factor_note: Optional[str] = None,
) -> Dict[str, Any]:
    """Fine-tune actuarial/quoted premiums by underwriter loading percentage.

    ``adjustment`` may be a fraction (0.15) or a percent (15). Values with an
    absolute magnitude of at least 1 are treated as percents so an underwriter
    "1%" loading is billed as 1% (not 100%); only magnitudes strictly below 1
    are treated as already-fractional. Actuarial base premiums stay on the
    policy as ``actuarial_*``; billed premiums update.
    """
    try:
        adj = float(adjustment if adjustment is not None else 0)
    except (TypeError, ValueError, OverflowError):
        adj = 0.0
    # NaN is not below 1 and not above the cap, so the clamp below would turn
    # it into the largest loading. It is no adjustment, as other junk is.
    if not math.isfinite(adj):
        adj = 0.0
    if abs(adj) >= 1.0:
        adj = adj / 100.0
    adj = max(-0.5, min(2.0, adj))

    monthly = float(policy.get("monthly_premium") or 0)
    annual = float(policy.get("annual_premium") or 0)
    if monthly <= 0 and annual > 0:
        monthly = annual / 12.0
    if annual <= 0 and monthly > 0:
        annual = monthly * 12.0

    policy.setdefault("actuarial_monthly_premium", monthly)
    policy.setdefault("actuarial_annual_premium", annual)
    # An earlier risk/savings percentage stays on the policy. The uplift is
    # a company fee. It is not written into that allocation or the savings pin.
    base_annual = float(policy.get("actuarial_annual_premium") or 0)
    base_monthly = float(policy.get("actuarial_monthly_premium") or 0)
    parts = 0.0
    priced_parts = False
    if policy.get("risk_premium_annual") is not None:
        parts = float(policy.get("risk_premium_annual") or 0)
        for key in ("expense_loading_annual", "profit_margin_annual", "savings_premium_annual"):
            if policy.get(key) is not None:
                parts += float(policy.get(key) or 0)
        priced_parts = abs(parts - annual) <= 0.05
    prior = policy.get("underwriting_loading")
    same_chat_loading = (
        priced_parts
        and prior is not None
        and abs(float(prior) - adj) < 1e-6
        and (
            str(policy.get("allocation_version") or "") == "chat"
            or str(policy.get("application_channel") or "") == "chat"
        )
    )
    policy["underwriting_loading"] = adj
    if same_chat_loading:
        # The application chat already folded this loading into the risk pin.
        policy["underwriting_fee_annual"] = 0.0
    else:
        policy["monthly_premium"] = round(base_monthly * (1.0 + adj), 2)
        policy["annual_premium"] = round(base_annual * (1.0 + adj), 2)
        policy["underwriting_fee_annual"] = round(policy["annual_premium"] - base_annual, 2)
    policy["quarterly_premium"] = round(float(policy["monthly_premium"]) * 3 * 0.97, 2)

    app["premium_adjustment"] = int(round(adj * 100))
    factors = list(app.get("underwriting_risk_factors") or [])
    if adj != 0:
        factors.append({
            "name": "Underwriter premium adjustment",
            "category": "underwriting",
            "impact": adj,
            "direction": "increase" if adj > 0 else "decrease",
            "explanation": risk_factor_note or (
                f"Manual premium loading of {adj * 100:.1f}% applied at approval"
            ),
            "recorded_at": _utc_now_iso(),
        })
    app["underwriting_risk_factors"] = factors
    return {
        "loading": adj,
        "monthly_premium": policy["monthly_premium"],
        "annual_premium": policy["annual_premium"],
        "actuarial_monthly_premium": policy["actuarial_monthly_premium"],
        "actuarial_annual_premium": policy["actuarial_annual_premium"],
    }


def archive_rejected_application(
    app: Dict[str, Any],
    *,
    reason: str,
    rejected_by: str,
    customer: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Remove from active UW queue (status=rejected) while preserving history."""
    now = _utc_now_iso()
    history_entry = {
        "id": app.get("id"),
        "status": "rejected",
        "decision": "rejected",
        "reason": reason,
        "rejected_by": rejected_by,
        "decided_at": now,
        "customer_id": app.get("customer_id"),
        "customer_email": app.get("customer_email"),
        "coverage_amount": app.get("coverage_amount"),
        "risk_assessment": app.get("risk_assessment") or app.get("risk_score"),
        "chat_application_id": app.get("chat_application_id"),
        "policy_id": app.get("policy_id"),
        "source": app.get("source") or app.get("application_channel"),
    }
    app["status"] = "rejected"
    app["decision_date"] = now
    app["rejection_reason"] = reason
    app["rejected_by"] = rejected_by
    app["archived_from_queue_at"] = now
    app["active_queue"] = False
    decision_history = list(app.get("decision_history") or [])
    decision_history.append(history_entry)
    app["decision_history"] = decision_history
    # Persist a compact copy under data_sources (DB-safe JSON column)
    sources = dict(app.get("data_sources") or {})
    if isinstance(sources, str):
        try:
            sources = json.loads(sources)
        except (TypeError, ValueError):
            sources = {}
    hist = list(sources.get("application_history") or [])
    hist.append(history_entry)
    sources["application_history"] = hist
    app["data_sources"] = sources

    if customer is not None:
        cust_hist = list(customer.get("application_history") or [])
        cust_hist.append(history_entry)
        customer["application_history"] = cust_hist
        customer["updated_date"] = now
    return history_entry


def collect_application_media(
    *,
    app: Dict[str, Any],
    underwriting_files: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Durable media inventory (vault pointers preferred over inline bytes)."""
    app_id = str(app.get("id") or "")
    chat_id = str(app.get("chat_application_id") or "")
    items: List[Dict[str, Any]] = []
    for file_id, meta in (underwriting_files or {}).items():
        if not isinstance(meta, dict):
            continue
        linked = (
            meta.get("application_id") == app_id
            or (chat_id and meta.get("application_id") == chat_id)
            or (chat_id and meta.get("chat_application_id") == chat_id)
            or meta.get("chat_application_id") == app_id
        )
        if not linked:
            continue
        items.append({
            "id": file_id,
            "name": meta.get("name"),
            "kind": meta.get("kind") or meta.get("type"),
            "mime_type": meta.get("type") or meta.get("mime_type"),
            "size": meta.get("size"),
            "sha256": meta.get("sha256"),
            "persistent_doc_id": meta.get("persistent_doc_id"),
            "storage_path": meta.get("storage_path"),
        })
    # Also include media array stored on the application (chat referral)
    for media in app.get("media") or []:
        if not isinstance(media, dict):
            continue
        items.append({
            "id": media.get("id") or media.get("sha256"),
            "name": media.get("name"),
            "kind": media.get("kind"),
            "mime_type": media.get("mime_type"),
            "size": media.get("size"),
            "sha256": media.get("sha256"),
            "persistent_doc_id": media.get("persistent_doc_id"),
            "storage_path": media.get("storage_path"),
        })
    # De-dupe by sha256 / id
    seen = set()
    unique = []
    for item in items:
        key = item.get("sha256") or item.get("persistent_doc_id") or item.get("id")
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _integrity_hash(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _phins_logo_data_uri() -> str:
    """Embed the PHINS shield emblem so contracts render offline / in email."""
    import base64
    from pathlib import Path

    candidates = (
        Path(__file__).resolve().parent.parent / "web_portal" / "static" / "phins-logo.svg",
        Path("web_portal/static/phins-logo.svg"),
        Path("/workspace/web_portal/static/phins-logo.svg"),
    )
    for path in candidates:
        try:
            raw = path.read_bytes()
            if raw:
                return "data:image/svg+xml;base64," + base64.b64encode(raw).decode("ascii")
        except OSError:
            continue
    # Minimal fallback shield if the static asset is unavailable
    fallback = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
        '<path d="M60 6 L106 22 V57 C106 88 86 108 60 116 C34 108 14 88 14 57 V22 Z" '
        'fill="#0e2f63" stroke="#e3bf6f" stroke-width="4"/></svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(fallback.encode("utf-8")).decode("ascii")


def build_policy_contract(
    *,
    policy: Dict[str, Any],
    customer: Dict[str, Any],
    app: Dict[str, Any],
    bill: Optional[Dict[str, Any]] = None,
    media: Optional[List[Dict[str, Any]]] = None,
    base_url: str = "https://www.phins.ai",
    invite_or_login_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a branded HTML policy contract with integrity seal."""
    q = _questionnaire_of(app)
    payment = app.get("payment_setup") or {}
    if isinstance(payment, str):
        try:
            payment = json.loads(payment)
        except (TypeError, ValueError):
            payment = {}
    quote = app.get("quote_summary") or (app.get("data_sources") or {}).get("quote_summary") or {}
    if isinstance(quote, str):
        try:
            quote = json.loads(quote)
        except (TypeError, ValueError):
            quote = {}

    portal_url = f"{base_url.rstrip('/')}/login.html"
    track_url = f"{base_url.rstrip('/')}/track-application.html"
    if invite_or_login_code:
        track_url = f"{track_url}?code={invite_or_login_code}"
    qr_url = (
        "https://api.qrserver.com/v1/create-qr-code/?size=160x160&data="
        + html.escape(track_url if invite_or_login_code else portal_url, quote=True)
    )

    declarations = {
        "dob": q.get("dob"),
        "gender": q.get("gender") or app.get("gender"),
        "occupation": q.get("occupation") or app.get("occupation"),
        "height_cm": q.get("height") or app.get("height_cm"),
        "weight_kg": q.get("weight") or app.get("weight_kg"),
        "tobacco": q.get("tobacco") or q.get("smoke") or app.get("smoking_status"),
        "medical_conditions": q.get("medical_conditions"),
        "conditions_list": q.get("conditions_list"),
        "surgery": q.get("surgery"),
        "surgery_list": q.get("surgery_list"),
        "hazardous": q.get("hazardous") or q.get("hazardous_activities"),
        "family_history": q.get("family_history"),
        "medications": q.get("medications"),
        "daily_function": q.get("daily_function"),
        "adl_level": app.get("adl_level") or q.get("adl_level"),
        "prior_disclosure": q.get("prior_disclosure") or app.get("prior_disclosure"),
        "disclosure_mode": q.get("disclosure_mode") or app.get("disclosure_mode"),
        "signature_name": app.get("signature_name") or q.get("signature_name"),
        "signature_at": app.get("signature_at") or q.get("signature_at"),
        "consent": q.get("consent") or "agree",
    }
    drawn = signature_view(app)

    savings_annual = float(
        quote.get("savings_premium_annual")
        or policy.get("savings_premium_annual")
        or 0
    )
    risk_annual = float(
        quote.get("risk_premium_annual")
        or policy.get("risk_premium_annual")
        or policy.get("actuarial_annual_premium")
        or policy.get("annual_premium")
        or 0
    )

    body = {
        "policy_id": policy.get("id"),
        "underwriting_id": app.get("id") or policy.get("underwriting_id"),
        "customer_id": customer.get("id") or app.get("customer_id"),
        "issued_at": _utc_now_iso(),
        "product_id": policy.get("type") or app.get("policy_type") or "phins_unified",
        "coverage_amount": policy.get("coverage_amount") or app.get("coverage_amount"),
        "monthly_premium": policy.get("monthly_premium"),
        "annual_premium": policy.get("annual_premium"),
        "actuarial_monthly_premium": policy.get("actuarial_monthly_premium"),
        "actuarial_annual_premium": policy.get("actuarial_annual_premium"),
        "underwriting_loading": policy.get("underwriting_loading") or 0,
        "risk_premium_annual": risk_annual,
        "savings_premium_annual": savings_annual,
        "tables_version": quote.get("tables_version") or policy.get("tables_version"),
        "config_version": quote.get("config_version") or policy.get("config_version"),
        "declarations": declarations,
        "card_last4": (
            payment.get("card_last4")
            or (
                ((bill or {}).get("payment_method") or {}).get("card_last4")
                if isinstance((bill or {}).get("payment_method"), dict)
                else None
            )
        ),
        "billing_frequency": (bill or {}).get("billing_frequency") or payment.get("billing_frequency") or "monthly",
        "media_count": len(media or []),
        "media_sha256": [m.get("sha256") for m in (media or []) if m.get("sha256")],
        "signature_image_sha256": drawn.get("image_sha256") or "",
        "signature_method": drawn.get("method") or "",
    }
    seal = _integrity_hash(body)
    body["integrity_hash"] = seal

    name = html.escape(str(customer.get("name") or app.get("customer_name") or "Policyholder"))
    email = html.escape(str(customer.get("email") or app.get("customer_email") or ""))
    phone = html.escape(str(customer.get("phone") or app.get("customer_phone") or ""))
    policy_id = html.escape(str(policy.get("id") or ""))
    product = html.escape(str(body["product_id"]).replace("_", " ").title())

    decl_rows = "".join(
        f"<tr><td class='k'>{html.escape(str(k).replace('_', ' ').title())}</td>"
        f"<td class='v'>{html.escape(str(v) if v not in (None, '') else '—')}</td></tr>"
        for k, v in declarations.items()
    )
    media_rows = "".join(
        f"<tr><td class='k'>{html.escape(str(m.get('kind') or 'file'))}</td>"
        f"<td class='v'>{html.escape(str(m.get('name') or ''))}</td>"
        f"<td><code>{html.escape(str(m.get('sha256') or m.get('persistent_doc_id') or '')[:16])}</code></td></tr>"
        for m in (media or [])
    ) or "<tr><td colspan='3' class='muted'>No supporting media attached</td></tr>"

    logo_src = _phins_logo_data_uri()
    logo_http = f"{base_url.rstrip('/')}/phins-logo.svg"
    seal_short = html.escape(seal[:16])
    seal_full = html.escape(seal)
    issued = html.escape(str(body["issued_at"]))
    invite_block = ""
    if invite_or_login_code:
        invite_block = (
            "<p class='invite'>Invitation / claim code<br/>"
            f"<strong>{html.escape(str(invite_or_login_code))}</strong></p>"
        )
    portal_href = html.escape(track_url if invite_or_login_code else portal_url)
    cov = float(body["coverage_amount"] or 0)
    monthly = float(body["monthly_premium"] or 0)
    annual = float(body["annual_premium"] or 0)
    actuarial_annual = float(body.get("actuarial_annual_premium") or risk_annual or 0)
    loading_pct = float(body.get("underwriting_loading") or 0) * 100
    tables_v = html.escape(str(body.get("tables_version") or "n/a"))
    config_v = html.escape(str(body.get("config_version") or "n/a"))
    card4 = html.escape(str(body.get("card_last4") or "————"))
    freq = html.escape(str(body.get("billing_frequency") or "monthly").title())
    due = html.escape(str((bill or {}).get("due_date") or "Per schedule"))
    bill_id = html.escape(str((bill or {}).get("id") or "—"))
    sig_name = html.escape(str(drawn.get("name") or declarations.get("signature_name") or "—"))
    sig_at = html.escape(str(drawn.get("signed_at") or declarations.get("signature_at") or ""))
    sig_hash = html.escape(str(drawn.get("image_sha256") or ""))
    sig_img = ""
    if drawn.get("data_url"):
        sig_src = html.escape(str(drawn["data_url"]), quote=True)
        sig_img = (
            f'<img class="sig-image" alt="Drawn electronic signature" src="{sig_src}"/>'
        )
    sig_hash_line = (
        f'<div class="sig-meta">SHA-256 {sig_hash}</div>' if sig_hash else ""
    )
    cust_id = html.escape(str(body["customer_id"] or ""))

    html_doc = f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>PHINS Policy Contract {policy_id}</title>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&amp;family=Space+Grotesk:wght@500;600;700&amp;display=swap" rel="stylesheet"/>
<style>
  :root {{
    --navy: #060d1f;
    --navy-mid: #0e2f63;
    --navy-bright: #123f82;
    --deep: #12284c;
    --ink: #1a2740;
    --muted: #5a6780;
    --gold: #e3bf6f;
    --gold-strong: #f7e2a0;
    --gold-deep: #b8893b;
    --ice: #f3f7fd;
    --line: rgba(18, 63, 130, 0.12);
    --cyan: #4fd8ff;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    color: var(--ink);
    font-family: 'Inter', 'Segoe UI', 'Helvetica Neue', Arial, sans-serif;
    font-size: 14px;
    line-height: 1.55;
    background:
      radial-gradient(900px 420px at 12% -8%, rgba(79, 216, 255, 0.14), transparent 55%),
      radial-gradient(800px 380px at 92% 0%, rgba(227, 191, 111, 0.16), transparent 50%),
      linear-gradient(165deg, #e8eef8 0%, #f7f9fc 42%, #eef3fb 100%);
    -webkit-font-smoothing: antialiased;
  }}
  .sheet {{
    max-width: 820px;
    margin: 28px auto 40px;
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 18px;
    overflow: hidden;
    box-shadow:
      0 1px 0 rgba(255,255,255,0.7) inset,
      0 24px 60px rgba(6, 13, 31, 0.10);
  }}
  .banner {{
    position: relative;
    color: #eaf1ff;
    padding: 30px 36px 28px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 20px;
    background:
      radial-gradient(620px 220px at 88% -40%, rgba(21, 68, 155, 0.55), transparent 70%),
      radial-gradient(420px 180px at 8% 120%, rgba(79, 216, 255, 0.18), transparent 65%),
      linear-gradient(135deg, #060d1f 0%, #0e2f63 48%, #123f82 78%, #0a1f4a 100%);
  }}
  .banner::after {{
    content: '';
    position: absolute;
    left: 0; right: 0; bottom: 0;
    height: 3px;
    background: linear-gradient(90deg, var(--gold-deep), var(--gold-strong), var(--gold), var(--cyan));
  }}
  .brand-lockup {{
    display: flex;
    align-items: center;
    gap: 14px;
    min-width: 0;
  }}
  .logo-mark {{
    width: 56px;
    height: 56px;
    flex: 0 0 auto;
    filter: drop-shadow(0 6px 14px rgba(0,0,0,0.28));
  }}
  .brand-copy {{ min-width: 0; }}
  .brand-word {{
    font-family: 'Space Grotesk', 'Inter', sans-serif;
    font-size: 30px;
    font-weight: 700;
    letter-spacing: 0.14em;
    line-height: 1;
    background: linear-gradient(180deg, #ffffff 10%, var(--gold-strong) 100%);
    -webkit-background-clip: text;
    background-clip: text;
    color: var(--gold-strong);
    -webkit-text-fill-color: transparent;
  }}
  .brand-tag {{
    margin-top: 8px;
    font-family: 'Space Grotesk', 'Inter', sans-serif;
    font-size: 11px;
    font-weight: 500;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: rgba(234, 241, 255, 0.72);
  }}
  .seal {{
    text-align: right;
    font-size: 11px;
    letter-spacing: 0.04em;
    line-height: 1.45;
    padding: 12px 14px;
    border-radius: 12px;
    background: linear-gradient(160deg, rgba(255,255,255,0.12), rgba(255,255,255,0.04));
    border: 1px solid rgba(247, 226, 160, 0.28);
    backdrop-filter: blur(8px);
    max-width: 220px;
  }}
  .seal strong {{
    display: block;
    font-family: 'Space Grotesk', sans-serif;
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--gold-strong);
    margin-bottom: 4px;
  }}
  .seal code {{
    color: #b7d9ff;
    font-size: 10.5px;
    word-break: break-all;
  }}
  .pad {{ padding: 10px 36px 36px; }}
  .lede {{
    margin: 22px 0 18px;
    color: var(--muted);
    font-size: 13.5px;
    max-width: 62ch;
  }}
  .grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
  }}
  .stat {{
    position: relative;
    overflow: hidden;
    border-radius: 14px;
    padding: 16px 16px 14px;
    border: 1px solid var(--line);
    background:
      linear-gradient(180deg, rgba(255,255,255,0.95), rgba(243, 247, 253, 0.92)),
      linear-gradient(135deg, rgba(18, 63, 130, 0.04), rgba(227, 191, 111, 0.08));
  }}
  .stat::before {{
    content: '';
    position: absolute;
    inset: 0 auto 0 0;
    width: 3px;
    background: linear-gradient(180deg, var(--gold-strong), var(--navy-bright));
  }}
  .stat .lbl {{
    font-family: 'Space Grotesk', sans-serif;
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: var(--muted);
  }}
  .stat .val {{
    margin-top: 6px;
    font-family: 'Space Grotesk', sans-serif;
    font-size: 18px;
    font-weight: 700;
    color: var(--deep);
    letter-spacing: -0.01em;
  }}
  h2 {{
    display: flex;
    align-items: baseline;
    gap: 10px;
    margin: 32px 0 12px;
    padding-bottom: 8px;
    border-bottom: 1px solid var(--line);
    font-family: 'Space Grotesk', 'Inter', sans-serif;
    font-size: 15px;
    font-weight: 600;
    letter-spacing: 0.02em;
    color: var(--navy-mid);
  }}
  h2 .num {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-width: 22px;
    height: 22px;
    padding: 0 6px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: var(--navy);
    background: linear-gradient(135deg, var(--gold-strong), var(--gold));
  }}
  table {{
    width: 100%;
    border-collapse: separate;
    border-spacing: 0;
    margin: 0 0 4px;
    overflow: hidden;
    border-radius: 12px;
    border: 1px solid var(--line);
  }}
  th, td {{
    padding: 10px 12px;
    text-align: left;
    font-size: 13px;
    border-bottom: 1px solid var(--line);
    vertical-align: top;
  }}
  tr:last-child th, tr:last-child td {{ border-bottom: none; }}
  th, td.k {{
    width: 38%;
    font-family: 'Space Grotesk', sans-serif;
    font-size: 11.5px;
    font-weight: 600;
    letter-spacing: 0.04em;
    color: var(--navy-mid);
    background: linear-gradient(90deg, #f5f8fd, #eef3fb);
  }}
  thead th {{
    background: linear-gradient(90deg, #0e2f63, #123f82);
    color: #eaf1ff;
    font-size: 11px;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }}
  td.v {{ color: var(--ink); }}
  .muted {{ color: var(--muted); font-style: italic; }}
  code {{
    font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    font-size: 11px;
    color: var(--navy-bright);
    background: rgba(18, 63, 130, 0.06);
    padding: 2px 6px;
    border-radius: 5px;
  }}
  .sig {{
    margin-top: 4px;
    font-family: 'Space Grotesk', cursive, sans-serif;
    font-size: 20px;
    font-weight: 600;
    letter-spacing: 0.02em;
    background: linear-gradient(90deg, var(--navy-mid), var(--gold-deep));
    -webkit-background-clip: text;
    background-clip: text;
    color: var(--navy-mid);
    -webkit-text-fill-color: transparent;
  }}
  .sig-meta {{ font-size: 11px; color: var(--muted); margin-top: 2px; word-break: break-all; }}
  .sig-image {{
    display: block;
    margin-top: 8px;
    max-width: 280px;
    height: auto;
    background: #fff;
    border-bottom: 2px solid var(--gold-deep);
  }}
  .portal {{
    display: grid;
    grid-template-columns: 1.2fr 0.8fr;
    gap: 16px;
    align-items: center;
    padding: 16px;
    border-radius: 14px;
    border: 1px solid var(--line);
    background:
      radial-gradient(280px 120px at 100% 0%, rgba(79, 216, 255, 0.10), transparent 70%),
      linear-gradient(180deg, #f8fafc, #eef3fb);
  }}
  .portal p {{ margin: 0 0 10px; color: var(--muted); font-size: 13px; }}
  .portal a {{
    color: var(--navy-bright);
    font-weight: 500;
    word-break: break-all;
    text-decoration: none;
    border-bottom: 1px solid rgba(18, 63, 130, 0.25);
  }}
  .invite {{
    margin-top: 14px !important;
    font-size: 12px !important;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    color: var(--muted) !important;
  }}
  .invite strong {{
    display: inline-block;
    margin-top: 4px;
    font-family: 'Space Grotesk', sans-serif;
    font-size: 15px;
    letter-spacing: 0.08em;
    color: var(--navy-mid);
    text-transform: none;
  }}
  .qr {{
    text-align: center;
    padding: 10px;
    background: #fff;
    border-radius: 12px;
    border: 1px solid var(--line);
    box-shadow: 0 8px 20px rgba(6, 13, 31, 0.06);
  }}
  .qr img {{ display: block; margin: 0 auto; border-radius: 6px; }}
  .foot {{
    padding: 16px 36px;
    font-size: 11px;
    letter-spacing: 0.03em;
    color: #9fb0d0;
    background:
      radial-gradient(500px 120px at 80% 0%, rgba(21, 68, 155, 0.35), transparent 70%),
      linear-gradient(90deg, #060d1f, #0f1a2e 60%, #12284c);
  }}
  .foot .seal-line {{
    margin-top: 6px;
    font-family: ui-monospace, Menlo, Consolas, monospace;
    font-size: 10px;
    color: #7fe3ff;
    word-break: break-all;
  }}
  @media (max-width: 640px) {{
    .sheet {{ margin: 0; border-radius: 0; }}
    .banner, .pad, .foot {{ padding-left: 20px; padding-right: 20px; }}
    .grid, .portal {{ grid-template-columns: 1fr; }}
    .brand-word {{ font-size: 24px; letter-spacing: 0.1em; }}
    .logo-mark {{ width: 46px; height: 46px; }}
  }}
  @media print {{
    body {{ background: #fff; }}
    .sheet {{ box-shadow: none; margin: 0; border: none; }}
    /* Gradient text (background-clip:text + transparent fill) is invisible in
       most print/PDF and email renderers — the gradient paints as a block
       behind transparent glyphs. Restore an opaque fill so the wordmark and
       electronic signature stay legible. */
    .brand-word, .sig {{
      background: none !important;
      -webkit-background-clip: border-box !important;
      background-clip: border-box !important;
    }}
    /* .sig sits on the light body; navy is legible there. */
    .sig {{
      -webkit-text-fill-color: var(--navy-mid) !important;
      color: var(--navy-mid) !important;
    }}
    .sig-image {{
      -webkit-print-color-adjust: exact;
      print-color-adjust: exact;
    }}
    /* .brand-word sits on the dark navy banner (not flattened in print),
       so navy would be invisible — use a light gold fill instead. */
    .brand-word {{
      -webkit-text-fill-color: var(--gold-strong) !important;
      color: var(--gold-strong) !important;
    }}
  }}
</style>
</head>
<body>
  <div class="sheet">
    <header class="banner">
      <div class="brand-lockup">
        <img class="logo-mark" src="{logo_src}" alt="PHINS emblem"
             onerror="this.onerror=null;this.src='{html.escape(logo_http, quote=True)}'"/>
        <div class="brand-copy">
          <div class="brand-word">PHINS</div>
          <div class="brand-tag">Insurance · Life &amp; Disability</div>
        </div>
      </div>
      <div class="seal">
        <strong>Policy Contract</strong>
        Integrity seal<br/><code>{seal_short}…</code>
      </div>
    </header>

    <div class="pad">
      <p class="lede">This contract is issued from the actuarial pricing center rates,
        fine-tuned by underwriting for this customer, and hash-sealed for data integrity.</p>

      <div class="grid">
        <div class="stat"><div class="lbl">Policy</div><div class="val">{policy_id}</div></div>
        <div class="stat"><div class="lbl">Product</div><div class="val">{product}</div></div>
        <div class="stat"><div class="lbl">Coverage</div><div class="val">${cov:,.0f}</div></div>
        <div class="stat"><div class="lbl">Monthly premium</div><div class="val">${monthly:,.2f}</div></div>
      </div>

      <h2><span class="num">1</span> Policyholder</h2>
      <table>
        <tr><td class="k">Name</td><td class="v">{name}</td></tr>
        <tr><td class="k">Customer ID</td><td class="v">{cust_id}</td></tr>
        <tr><td class="k">Email</td><td class="v">{email}</td></tr>
        <tr><td class="k">Phone</td><td class="v">{phone}</td></tr>
        <tr><td class="k">Electronic signature</td><td class="v">
          <div class="sig">{sig_name}</div>
          {sig_img}
          <div class="sig-meta">{sig_at}</div>
          {sig_hash_line}
        </td></tr>
      </table>

      <h2><span class="num">2</span> Medical &amp; underwriting declarations</h2>
      <table>
        <thead><tr><th>Declaration</th><th>Customer statement</th></tr></thead>
        <tbody>{decl_rows}</tbody>
      </table>

      <h2><span class="num">3</span> Premium &amp; savings</h2>
      <table>
        <tr><td class="k">Actuarial annual (tables {tables_v})</td>
            <td class="v">${actuarial_annual:,.2f}</td></tr>
        <tr><td class="k">Risk premium (annual)</td><td class="v">${risk_annual:,.2f}</td></tr>
        <tr><td class="k">Savings premium (annual)</td><td class="v">${savings_annual:,.2f}</td></tr>
        <tr><td class="k">Underwriting loading</td><td class="v">{loading_pct:.1f}%</td></tr>
        <tr><td class="k">Billed monthly / annual</td>
            <td class="v">${monthly:,.2f} / ${annual:,.2f}</td></tr>
        <tr><td class="k">Config version</td><td class="v">{config_v}</td></tr>
      </table>

      <h2><span class="num">4</span> Billing &amp; payment method</h2>
      <table>
        <tr><td class="k">Billing frequency</td><td class="v">{freq}</td></tr>
        <tr><td class="k">Payment card (last 4)</td><td class="v">**** {card4}</td></tr>
        <tr><td class="k">Next bill</td><td class="v">{due}</td></tr>
        <tr><td class="k">Bill ID</td><td class="v">{bill_id}</td></tr>
      </table>

      <h2><span class="num">5</span> Supporting media</h2>
      <table>
        <thead><tr><th>Kind</th><th>Name</th><th>Integrity</th></tr></thead>
        <tbody>{media_rows}</tbody>
      </table>

      <h2><span class="num">6</span> Portal registration</h2>
      <div class="portal">
        <div>
          <p>Scan to open your PHINS portal / track your application:</p>
          <p><a href="{portal_href}">{portal_href}</a></p>
          {invite_block}
        </div>
        <div class="qr"><img src="{qr_url}" alt="PHINS portal QR" width="140" height="140"/></div>
      </div>
    </div>

    <footer class="foot">
      PHINS · Actuarial pricing center + underwriting fine-tune · Issued {issued}
      <div class="seal-line">Seal {seal_full}</div>
    </footer>
  </div>
</body></html>"""

    from services.phins_document import document_return_markup
    html_doc = html_doc.replace("<body>", "<body>\n" + document_return_markup(), 1)

    return {
        "contract_id": f"CONTRACT-{policy.get('id')}",
        "integrity_hash": seal,
        "html": html_doc,
        "payload": body,
        "filename": f"PHINS_Policy_{policy.get('id')}.html",
        "portal_url": portal_url,
        "track_url": track_url,
        "qr_url": qr_url,
    }


def email_policy_contract(
    *,
    to_email: str,
    customer_name: str,
    contract: Dict[str, Any],
    policy: Dict[str, Any],
) -> Dict[str, Any]:
    """Send the branded policy contract HTML via the platform notification service."""
    if not to_email:
        return {"ok": False, "error": "No customer email"}
    try:
        from services.notification_service import (
            NotificationChannel,
            NotificationPriority,
            NotificationRequest,
            get_notification_service,
        )
        svc = get_notification_service()
        subject = f"Your PHINS Policy Contract — {policy.get('id')}"
        text = (
            f"Dear {customer_name or 'Customer'},\n\n"
            f"Your PHINS policy {policy.get('id')} has been approved.\n"
            f"Coverage: ${float(policy.get('coverage_amount') or 0):,.0f}\n"
            f"Monthly premium: ${float(policy.get('monthly_premium') or 0):,.2f}\n"
            f"Integrity seal: {contract.get('integrity_hash')}\n"
            f"Portal: {contract.get('portal_url')}\n\n"
            "Your full policy contract is included below.\n"
            "A downloadable AES-256 sealed PDF is available in your PHINS portal "
            f"at /api/policies/{policy.get('id')}/contract.pdf — unlock it with the "
            "last 4 digits of the payment card on file for this policy.\n\n"
            "— The PHINS Underwriting Team\n"
        )
        result = svc.send(NotificationRequest(
            channel=NotificationChannel.EMAIL,
            recipient=to_email,
            subject=subject,
            content=text,
            html_content=contract.get("html"),
            customer_id=str(policy.get("customer_id") or ""),
            priority=NotificationPriority.HIGH,
            metadata={
                "type": "policy_contract",
                "policy_id": policy.get("id"),
                "integrity_hash": contract.get("integrity_hash"),
            },
        ))
        ok = bool(getattr(result, "success", False))
        return {
            "ok": ok,
            "result": result.to_dict() if hasattr(result, "to_dict") else str(result),
            "integrity_hash": contract.get("integrity_hash"),
        }
    except Exception as exc:
        logger.warning("Policy contract email failed: %s", exc)
        return {"ok": False, "error": str(exc)}


def email_underwriting_decision_notice(
    *,
    to_email: str,
    customer_name: str,
    decision: str,
    policy_id: Optional[str] = None,
    underwriting_id: Optional[str] = None,
    monthly_premium: Optional[float] = None,
    premium_adjustment_pct: Optional[float] = None,
    reason: Optional[str] = None,
    language: str = "en",
) -> Dict[str, Any]:
    """Notify the applicant when UW accepts (with premium) or rejects."""
    if not to_email:
        return {"ok": False, "error": "No customer email"}
    try:
        from services.notification_service import (
            NotificationChannel,
            NotificationPriority,
            NotificationRequest,
            get_notification_service,
        )
        svc = get_notification_service()
        decision_norm = str(decision or "").strip().lower()
        name = customer_name or "Customer"
        he = str(language or "").lower().startswith("he")
        if decision_norm == "approved":
            loading = float(premium_adjustment_pct or 0)
            monthly = float(monthly_premium or 0)
            if he:
                subject = f"בקשת הביטוח שלך אושרה — {policy_id or ''}"
                loading_line = (
                    f"התאמת חיתום: {loading:.0f}%\n" if abs(loading) >= 0.5 else ""
                )
                text = (
                    f"שלום {name},\n\n"
                    f"שמחים לבשר שהחיתום אישר את הבקשה שלך.\n"
                    f"פוליסה: {policy_id}\n"
                    f"אסמכתא חיתום: {underwriting_id}\n"
                    f"פרמיה חודשית: ${monthly:,.2f}\n"
                    f"{loading_line}"
                    "חוזה הפוליסה נשלח בנפרד לדוא\"ל זה.\n\n"
                    "— צוות החיתום של PHINS\n"
                )
            else:
                subject = f"Your PHINS application was approved — {policy_id or ''}"
                loading_line = (
                    f"Underwriting adjustment: {loading:.0f}%\n"
                    if abs(loading) >= 0.5 else ""
                )
                text = (
                    f"Dear {name},\n\n"
                    f"Underwriting has approved your application.\n"
                    f"Policy: {policy_id}\n"
                    f"Underwriting reference: {underwriting_id}\n"
                    f"Monthly premium: ${monthly:,.2f}\n"
                    f"{loading_line}"
                    "Your full policy contract is sent separately to this email.\n\n"
                    "— The PHINS Underwriting Team\n"
                )
        else:
            reason_text = reason or "Risk assessment"
            if he:
                subject = f"עדכון לגבי בקשת הביטוח שלך — {underwriting_id or ''}"
                text = (
                    f"שלום {name},\n\n"
                    f"לאחר בדיקה, החיתום לא אישר כיסוי בשלב זה.\n"
                    f"אסמכתא: {underwriting_id}\n"
                    f"סיבה: {reason_text}\n\n"
                    "ניתן לפנות אלינו לשאלות נוספות.\n\n"
                    "— צוות החיתום של PHINS\n"
                )
            else:
                subject = f"Update on your PHINS application — {underwriting_id or ''}"
                text = (
                    f"Dear {name},\n\n"
                    f"After review, underwriting did not approve coverage at this time.\n"
                    f"Reference: {underwriting_id}\n"
                    f"Reason: {reason_text}\n\n"
                    "Please contact us if you have questions.\n\n"
                    "— The PHINS Underwriting Team\n"
                )
        result = svc.send(NotificationRequest(
            channel=NotificationChannel.EMAIL,
            recipient=to_email,
            subject=subject,
            content=text,
            customer_id="",
            priority=NotificationPriority.HIGH,
            metadata={
                "type": "underwriting_decision",
                "decision": decision_norm,
                "policy_id": policy_id,
                "underwriting_id": underwriting_id,
            },
        ))
        ok = bool(getattr(result, "success", False))
        return {
            "ok": ok,
            "result": result.to_dict() if hasattr(result, "to_dict") else str(result),
        }
    except Exception as exc:
        logger.warning("Underwriting decision email failed: %s", exc)
        return {"ok": False, "error": str(exc)}


def mint_portal_invite_code(customer_id: str) -> str:
    """Short single-use style portal invite code for the contract QR."""
    return f"PHINS-PORTAL-{str(customer_id or 'CUST')[-6:].upper()}-{secrets.token_hex(3).upper()}"


def resolve_card_last4(
    *,
    policy: Optional[Dict[str, Any]] = None,
    app: Optional[Dict[str, Any]] = None,
    bill: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Resolve the payment-card last-4 used as the PDF unlock password."""
    import re

    candidates: List[Any] = []
    for source in (app or {}, policy or {}, bill or {}):
        if not isinstance(source, dict):
            continue
        payment = source.get("payment_setup") or source.get("payment") or {}
        if isinstance(payment, str):
            try:
                payment = json.loads(payment)
            except (TypeError, ValueError):
                payment = {}
        if isinstance(payment, dict):
            candidates.append(payment.get("card_last4"))
            method = payment.get("payment_method")
            if isinstance(method, dict):
                candidates.append(method.get("card_last4"))
        billing = source.get("billing") or {}
        if isinstance(billing, dict):
            method = billing.get("payment_method") or {}
            if isinstance(method, dict):
                candidates.append(method.get("card_last4"))
        method = source.get("payment_method")
        if isinstance(method, dict):
            candidates.append(method.get("card_last4"))
        candidates.append(source.get("card_last4"))

    for raw in candidates:
        digits = re.sub(r"\D", "", str(raw or ""))
        if len(digits) >= 4:
            return digits[-4:]
    return None


def _chrome_binaries() -> List[str]:
    return [
        os.environ.get("CHROME_BIN") or "",
        os.environ.get("GOOGLE_CHROME_BIN") or "",
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/local/bin/google-chrome",
    ]


def html_to_pdf_bytes(html: str, *, timeout_seconds: int = 90) -> bytes:
    """Render contract HTML to PDF via headless Chrome (design-faithful).

    Set ``PHINS_CONTRACT_PDF_BACKEND=reportlab`` to force the lightweight
    branded fallback (used in automated tests).
    """
    backend = (os.environ.get("PHINS_CONTRACT_PDF_BACKEND") or "chrome").strip().lower()
    if backend in ("reportlab", "stub", "test"):
        return _reportlab_contract_pdf_bytes(html)

    try:
        return _chrome_html_to_pdf_bytes(html, timeout_seconds=timeout_seconds)
    except Exception as chrome_err:
        logger.warning("Chrome contract PDF failed (%s); using reportlab fallback", chrome_err)
        return _reportlab_contract_pdf_bytes(html)


def _chrome_html_to_pdf_bytes(html: str, *, timeout_seconds: int = 90) -> bytes:
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    html_text = str(html or "")
    if not html_text.strip():
        raise ValueError("Contract HTML is empty")

    chrome = next(
        (c for c in _chrome_binaries() if c and shutil.which(c)),
        None,
    )
    if not chrome:
        raise RuntimeError("Chrome/Chromium is not available for PDF rendering")

    with tempfile.TemporaryDirectory(prefix="phins-contract-pdf-") as tmp:
        tmp_path = Path(tmp)
        html_path = tmp_path / "contract.html"
        pdf_path = tmp_path / "contract.pdf"
        profile = tmp_path / "chrome-profile"
        profile.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html_text, encoding="utf-8")

        cmd = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-pdf-header-footer",
            f"--print-to-pdf={pdf_path}",
            html_path.as_uri(),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Chrome PDF render timed out") from exc

        if not pdf_path.exists() or pdf_path.stat().st_size < 100:
            err = (proc.stderr or proc.stdout or "").strip()[:500]
            raise RuntimeError(f"Chrome PDF render failed: {err or 'empty output'}")
        return pdf_path.read_bytes()


def _reportlab_contract_pdf_bytes(html: str) -> bytes:
    """Branded reportlab fallback preserving PHINS navy/gold + integrity text."""
    import re
    from io import BytesIO
    from pathlib import Path

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    text = re.sub(r"<script[\s\S]*?</script>", "", html or "", flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    snippets = [s.strip() for s in re.split(r"(?=\d+\s)", text) if s.strip()][:40]

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter,
        leftMargin=0.7 * inch, rightMargin=0.7 * inch,
        topMargin=0.6 * inch, bottomMargin=0.6 * inch,
    )
    styles = getSampleStyleSheet()
    title = ParagraphStyle(
        "PhinsTitle", parent=styles["Heading1"],
        textColor=colors.HexColor("#0e2f63"), fontSize=18, spaceAfter=8,
    )
    body = ParagraphStyle(
        "PhinsBody", parent=styles["Normal"],
        textColor=colors.HexColor("#12284c"), fontSize=9, leading=12,
    )
    story = []
    logo_path = Path(__file__).resolve().parent.parent / "web_portal" / "static" / "phins-logo.png"
    if logo_path.exists():
        try:
            story.append(Image(str(logo_path), width=0.55 * inch, height=0.55 * inch))
        except Exception:
            pass
    story.append(Paragraph("PHINS Policy Contract (sealed)", title))
    story.append(Paragraph(
        "Actuarial pricing center + underwriting fine-tune · AES-256 encrypted download",
        body,
    ))
    story.append(Spacer(1, 8))
    rows = [[Paragraph(html_lib_escape(s[:240]), body)] for s in snippets[:25]] or [[Paragraph("PHINS sealed contract", body)]]
    table = Table(rows, colWidths=[6.5 * inch])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0e2f63")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#f7e2a0")),
        ("BACKGROUND", (0, 1), (-1, -1), colors.HexColor("#f3f7fd")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#123f82")),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#d7e2f5")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(table)
    doc.build(story)
    return buf.getvalue()


def html_lib_escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def encrypt_pdf_with_password(
    pdf_bytes: bytes,
    *,
    user_password: str,
    owner_password: Optional[str] = None,
) -> bytes:
    """AES-256 encrypt a PDF; ``user_password`` is required to open it."""
    from io import BytesIO

    from pypdf import PdfReader, PdfWriter

    password = str(user_password or "").strip()
    if len(password) < 4:
        raise ValueError("PDF password must be at least 4 characters")

    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter()
    writer.append(reader)
    writer.encrypt(
        user_password=password,
        owner_password=owner_password or f"PHINS-OWNER-{secrets.token_hex(8)}",
        algorithm="AES-256",
    )
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def build_encrypted_policy_contract_pdf(
    *,
    contract: Dict[str, Any],
    card_last4: str,
) -> Dict[str, Any]:
    """Render the sealed HTML contract to an AES-256 PDF locked with card last4."""
    import re

    last4 = re.sub(r"\D", "", str(card_last4 or ""))[-4:]
    if len(last4) != 4:
        raise ValueError("card_last4 is required to lock the policy contract PDF")

    html = contract.get("html") or ""
    integrity = str(contract.get("integrity_hash") or "")
    plain_pdf = html_to_pdf_bytes(html)
    encrypted = encrypt_pdf_with_password(
        plain_pdf,
        user_password=last4,
        owner_password=f"PHINS-OWNER-{integrity[:24] or secrets.token_hex(8)}",
    )
    policy_id = (
        (contract.get("payload") or {}).get("policy_id")
        or str(contract.get("contract_id") or "POLICY").replace("CONTRACT-", "")
    )
    filename = f"PHINS_Policy_{policy_id}_Sealed.pdf"
    return {
        "ok": True,
        "filename": filename,
        "content_type": "application/pdf",
        "pdf_bytes": encrypted,
        "size": len(encrypted),
        "sha256": hashlib.sha256(encrypted).hexdigest(),
        "integrity_hash": integrity,
        "encryption": "AES-256",
        "password_hint": "last_4_digits_of_payment_card_on_file",
        # Never return the password itself.
        "password_source": "card_last4",
    }


def persist_encrypted_contract_document(
    *,
    policy_id: str,
    customer_id: str,
    underwriting_id: Optional[str],
    encrypted_pdf: Dict[str, Any],
    policy_documents: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Store encrypted PDF bytes in the policy document vault (base64)."""
    import base64

    doc_id = f"DOC-CONTRACT-PDF-{policy_id}"
    now = _utc_now_iso()
    record = {
        "id": doc_id,
        "policy_id": policy_id,
        "customer_id": customer_id,
        "underwriting_id": underwriting_id,
        "name": encrypted_pdf.get("filename"),
        "type": "application/pdf",
        "kind": "policy_contract_pdf_encrypted",
        "integrity_hash": encrypted_pdf.get("integrity_hash"),
        "pdf_sha256": encrypted_pdf.get("sha256"),
        "encryption": encrypted_pdf.get("encryption"),
        "password_hint": encrypted_pdf.get("password_hint"),
        "password_source": "card_last4",
        "size": encrypted_pdf.get("size"),
        "data": base64.b64encode(encrypted_pdf["pdf_bytes"]).decode("ascii"),
        "created_date": now,
        "updated_date": now,
    }
    policy_documents[doc_id] = record
    return {
        "id": doc_id,
        "name": record["name"],
        "integrity_hash": record["integrity_hash"],
        "pdf_sha256": record["pdf_sha256"],
        "encryption": record["encryption"],
        "password_hint": record["password_hint"],
        "size": record["size"],
    }


__all__ = [
    "claim_assessment_inputs",
    "claim_declared_conditions",
    "detect_statement_contradictions",
    "detect_claim_statement_contradictions",
    "find_prior_customer_records",
    "build_disclosure_prompt",
    "apply_premium_adjustment",
    "archive_rejected_application",
    "collect_application_media",
    "build_policy_contract",
    "email_policy_contract",
    "mint_portal_invite_code",
    "resolve_card_last4",
    "html_to_pdf_bytes",
    "encrypt_pdf_with_password",
    "build_encrypted_policy_contract_pdf",
    "persist_encrypted_contract_document",
]
