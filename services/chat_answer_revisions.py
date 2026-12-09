"""Append-only answer history for policy and claim chats.

Every committed answer is a revision. The chain is checksummed: each record
names the previous checksum, and a broken link blocks another edit and blocks
filing. Card numbers, CVVs, and full national IDs are not stored. Staff review
recomputes prior-application matches at read time so the ledger seal can stay
free of other people's files.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("phins.chat_process_review")

POLICY_CATEGORIES = {
    "name": "identity",
    "email": "identity",
    "phone": "identity",
    "country": "identity",
    "city": "identity",
    "dob": "identity",
    "gender": "identity",
    "occupation": "identity",
    "signature": "identity",
    "height": "health",
    "weight": "health",
    "tobacco": "health",
    "medical_conditions": "health",
    "conditions_list": "health",
    "surgery": "health",
    "surgery_list": "health",
    "hazardous": "health",
    "family_history": "health",
    "medications": "health",
    "prior_disclosure": "health",
    "daily_function": "health",
    "coverage_amount": "coverage",
    "coverage_years": "coverage",
    "savings_addon": "coverage",
    "media_offer": "other",
    "billing_frequency": "billing",
    "payment_card": "billing",
    "auto_pay": "billing",
    "consent": "consent",
}

CLAIM_CATEGORIES = {
    "claimant": "identity",
    "profile": "identity",
    "signature": "identity",
    "policy_id": "billing",
    "claim_type": "health",
    "incident_date": "health",
    "incident_location": "health",
    "accident_narrative": "health",
    "provider": "health",
    "claimed_amount": "billing",
    "media_offer": "other",
    "consent": "consent",
}

STEP_LABELS = {
    "name": "Full name",
    "email": "Email",
    "phone": "Mobile",
    "country": "Country",
    "city": "City",
    "dob": "Date of birth",
    "gender": "Gender",
    "occupation": "Occupation",
    "signature": "Signature and identity",
    "height": "Height",
    "weight": "Weight",
    "tobacco": "Tobacco",
    "medical_conditions": "Medical conditions",
    "conditions_list": "Health problems",
    "surgery": "Recent surgery",
    "surgery_list": "Surgery detail",
    "hazardous": "Hazardous activities",
    "family_history": "Family history",
    "medications": "Medications",
    "prior_disclosure": "Health disclosure",
    "daily_function": "Daily function",
    "coverage_amount": "Coverage amount",
    "coverage_years": "Coverage years",
    "savings_addon": "Savings add-on",
    "media_offer": "Attachments",
    "billing_frequency": "Billing frequency",
    "payment_card": "Payment card",
    "auto_pay": "Auto-pay",
    "consent": "Consent",
    "claimant": "Policy holder",
    "profile": "Contact details",
    "policy_id": "Policy",
    "claim_type": "Claim type",
    "incident_date": "Incident date",
    "incident_location": "Incident location",
    "accident_narrative": "What happened",
    "provider": "Provider",
    "claimed_amount": "Claimed amount",
}

# Health and identity answers that the disclosure step was written against.
DISCLOSURE_INVALIDATING = frozenset({
    "name", "email", "dob", "signature",
    "tobacco", "medical_conditions", "conditions_list", "surgery", "surgery_list",
    "hazardous", "family_history", "medications", "daily_function",
})

ASSESSMENT_STEPS = frozenset({
    "dob", "gender", "occupation", "height", "weight", "tobacco",
    "medical_conditions", "conditions_list", "surgery", "surgery_list",
    "hazardous", "family_history", "medications", "daily_function",
})

QUOTE_STEPS = ASSESSMENT_STEPS | frozenset({
    "coverage_amount", "coverage_years", "savings_addon", "billing_frequency",
})

_CATEGORIES = ("identity", "health", "billing", "coverage", "consent", "other")

# Secret process review. Customers, accountants, and actuaries are not in this set.
PROCESS_REVIEW_ROLES = frozenset({
    "admin", "underwriter",
    "claims", "claims_adjuster", "claims_agent", "claims_manager", "adjuster",
})
_INTEGRITY_ERROR = "Answer history failed its integrity check."
_MAX_DISPLAY = 240
_MAX_REJECTED = 50

# These are staff evidence fields, not a serialization of a chat session. In
# particular, never copy transcript meta, the OTP object, raw uploads, signed
# HTML, account credentials, or the pre-verification customer lookup.
_MEDIA_FIELDS = ("id", "kind", "name", "mime_type", "size", "sha256", "duration_seconds",
                 "uploaded_at", "persistent_doc_id", "persistence_status")
_ASSESSMENT_FIELDS = (
    "base_risk age_risk medical_risk lifestyle_risk claims_risk overall_risk risk_category "
    "recommendation_type premium_adjustment confidence exclusions monitoring conditions_of_approval "
    "total_loading engine_version bmi age conditions_considered adl_level adl_level_source adl_pricing_level"
).split()
_QUOTE_FIELDS = (
    "annual monthly quarterly coverage_amount coverage_years quoted_at pricing_source product_id "
    "integrity_hash tables_version config_version savings_formula savings_rate_used savings_premium_annual "
    "risk_premium_annual mortality_premium_annual disability_premium_annual expense_loading_annual "
    "profit_margin_annual adl_level adl_clinical_level adl_level_source adl_legacy_corrected adl_loading "
    "health_loading underwriting_loading disability_excluded adl_declined adl_coverage_cap eligible decline_reason "
    "demographic_mortality_factor demographic_disability_factor smoking_status_used gender_used ethnicity_used "
    "life_sum_used disability_sum_used adl_mortality_multiplier adl_disability_multiplier benefit_pct_used"
).split()
_PIPELINE_FIELDS = ("status", "fraud_probability", "authenticity_probability", "risk_level",
                    "recommendation", "advisory_only")
_JOURNEY_FIELDS = (
    "channel role language step_id category mode contradiction_count edited referrer_type referrer_id "
    "risk_category recommendation confidence adl_level engine_version monthly annual product_id "
    "tables_version config_version pricing_source integrity_hash media_id kind size sha256 "
    "policy_id claim_id underwriting_id decision monthly_premium premium_adjustment_pct reason"
).split()
_SECRET_TEXT = re.compile(
    r"(?i)\bPHINS-(?:CHAT|CLAIM)-[A-F0-9]{6,}\b|data:[^,\s]*;base64,[A-Za-z0-9+/=\s]+"
    r"|\bBearer\s+\S+"
    r"|(?:\b(?:otp(?:[_ ]code)?|cvv|cvc|password|passcode|(?:access|resume)[_ ](?:token|code)|"
    r"national[_ ]?id|id_number|passport(?: number)?)\b['\"]?(?:\s*[:=]\s*|\s+is\s+)['\"]?)[^\s,;}'\"]+"
    r"|\b(?:otp|security code|one.time code|cvv|cvc)\s+\d{3,8}\b"
    r"|(?<!\w)(?:\d[ -]?){12,18}\d(?!\w)"
    r"|(?<!\w)(?:\d{9}|\d{3}-\d{2}-\d{4})(?!\w)"
)


def _review_text(text: str) -> str:
    if text.lstrip().startswith(("{", "[{")):
        return "[structured input withheld]"
    if re.search(r"(?i)(?:recovery phrase|seed phrase|private key|api[_ ]key|(?:access[_ ])?token)"
                 r"['\"]?(?:\s*[:=]\s*|\s+is\s+)\S|-----BEGIN [^-]*PRIVATE KEY-----", text):
        return "[private text withheld]"
    # Do not mistake a generated chat/file reference or an evidence hash for
    # a free-text ID/card number. These exact shapes contain no user payload.
    if re.fullmatch(r"(?:CHAPP|CLCHAT|POL|UW|CLM)-\d{14}-[A-F0-9]{6}|[a-f0-9]{64}", text):
        return text
    return _SECRET_TEXT.sub("[redacted]", text)


def _safe_fields(source: Any, keys: Iterable[str]) -> Dict[str, Any]:
    """Pick only declared scalar fields and scalar lists; never stringify a dict."""
    out = {}
    if not isinstance(source, Mapping):
        return out
    for key in keys:
        value = source.get(key)
        if isinstance(value, str):
            out[key] = _review_text(value)
        elif isinstance(value, (bool, float, int)):
            out[key] = value
        elif isinstance(value, list):
            out[key] = [_review_text(v) if isinstance(v, str) else v for v in value
                        if isinstance(v, (str, bool, float, int))]
    return out


def review_turn(entry: Mapping[str, Any]) -> Dict[str, Any]:
    """Preserve the order and type even for turns whose text must not be shown."""
    row = _safe_fields(entry, ("seq", "role", "kind", "ts", "at"))
    meta = entry.get("meta") if isinstance(entry.get("meta"), Mapping) else {}
    row.update(_safe_fields(meta, ("step",)))
    kind, step = row.get("kind"), row.get("step")
    text = entry.get("text")
    private = (kind in ("resume_code", "paused", "otp_challenge")
               or (row.get("role") == "user" and step in ("payment_card", "signature", "claimant"))
               or (step == "prior_disclosure" and kind == "question")
               or "resume_code" in meta)
    if private:
        row["text_withheld"] = True
    elif isinstance(text, str):
        row["text"] = _review_text(text)
    if not private:
        detail = _safe_fields(meta, ("media_id", "size", "sha256", "mime_type", "edit", "unchanged",
                                     "withdrawn", "edited_at", "category", "policy_id", "claim_id",
                                     "underwriting_id", "decision", "monthly_premium", "premium_adjustment_pct"))
        if row.get("role") == "bot" and kind in ("assessment", "quote"):
            detail.update(_safe_fields(meta.get(kind), _ASSESSMENT_FIELDS if kind == "assessment" else _QUOTE_FIELDS))
        if detail:
            row["details"] = detail
    return row


def collect_review_evidence(session: Mapping[str, Any], kind: str) -> Dict[str, Any]:
    """Snapshot only what was recorded for THIS chat. No reads of linked books."""
    answers = session.get("answers") or {}
    steps = CLAIM_CATEGORIES if kind == "claim" else POLICY_CATEGORIES
    current = _safe_fields(answers, (step for step in steps
                           if step not in ("signature", "payment_card", "profile", "claimant")))
    for step, keys in (
        ("signature", ("name", "method", "image_sha256", "nationality", "national_id_last4")),
        ("payment_card", ("card_last4", "cardholder_name", "expiry_month", "expiry_year")),
        ("profile", ("name", "email", "phone", "edited")),
        ("claimant", ("customer_id",)),
    ):
        if step in steps and isinstance(answers.get(step), Mapping):
            if step == "signature":
                # The review needs only the public pointer; do not open the vault.
                sig = answers[step]
                safe = {**sig, "national_id_last4": _last4(
                    sig.get("national_id_last4") or sig.get("id_last4") or sig.get("id_number"))}
            else:
                safe = redact_answer(step, answers[step])
            current[step] = _safe_fields(safe, keys)
    record = {
        "answers": current,
        "process": {
            **_safe_fields(session, ("channel", "language", "created_at", "updated_at", "verified_via",
                           "email_verified", "phone_verified", "signature_at", "senior_underwriting_id")),
            **_safe_fields(answers, ("consent_accepted_at", "consent_version", "prior_disclosure_at",
                                     "disclosure_mode", "contradiction_codes")),
            **_safe_fields(session.get("facts"), ("questionnaire_version", "payment_destination")),
        },
        "attachments": [_safe_fields(item, _MEDIA_FIELDS) for item in session.get("media") or []
                        if isinstance(item, Mapping)],
        "transcript": [review_turn(row) for row in session.get("transcript") or []
                       if isinstance(row, Mapping)],
        "journey": [{**_safe_fields(row, ("stage", "actor", "ts", "at")),
                     "details": _safe_fields(row.get("meta"), _JOURNEY_FIELDS)} for row in session.get("journey") or []
                    if isinstance(row, Mapping)],
    }
    if kind == "claim":
        processing = session.get("processing") or {}
        record["claim_processing"] = {
            **_safe_fields(processing, ("claim_id", "notification_status", "identity_outcome", "record_sha256")),
            **_safe_fields(session, ("payload_checksum", "document_sha256")),
            **_safe_fields(processing.get("pipeline"), _PIPELINE_FIELDS),
        }
    else:
        record["assessment"] = _safe_fields(session.get("assessment"), _ASSESSMENT_FIELDS)
        record["quote"] = _safe_fields(session.get("quote"), _QUOTE_FIELDS)
        components = (session.get("quote") or {}).get("components")
        if isinstance(components, Mapping):
            from dataclasses import fields
            from services.pricing_kernel import PremiumComponents
            record["quote"]["components"] = _safe_fields(components, (f.name for f in fields(PremiumComponents)))
        record["underwriting_decision"] = _safe_fields(session.get("uw_decision"), (
            "decision", "policy_id", "underwriting_id", "monthly_premium", "premium_adjustment_pct",
            "reason", "decided_at"))
    record["filing"] = _safe_fields(session.get("submission"), (
        "policy_id", "underwriting_id", "claim_id", "submitted_at", "payload_checksum", "document_sha256"))
    if session.get("senior_referral"):
        record["senior_referral"] = _safe_fields(session["senior_referral"], ("underwriting_id", "queued_at"))
    return record


def category_for(step_id: str) -> str:
    return POLICY_CATEGORIES.get(step_id) or CLAIM_CATEGORIES.get(step_id) or "other"


def label_for(step_id: str) -> str:
    return STEP_LABELS.get(step_id) or str(step_id or "").replace("_", " ").title()


def canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def digest(payload: Any) -> str:
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def _clip(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) <= _MAX_DISPLAY:
        return text
    return text[: _MAX_DISPLAY - 1] + "…"


def _last4(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) >= 4:
        return digits[-4:]
    text = str(value or "").strip()
    return text[-4:] if len(text) >= 4 else ""


def identity_pointer(nationality: Any, id_number: Any = None, id_last4: Any = None) -> Dict[str, Optional[str]]:
    """Nationality, last four, and the keyed identity hash. Never the number."""
    raw = str(id_number or "").strip()
    last4 = _last4(raw) or _last4(id_last4)
    hashed = None
    nat = str(nationality or "").strip() or None
    if raw and nat:
        try:
            from services.customer_identity_service import hash_national_id, normalize_national_id

            code, normalized = normalize_national_id(raw, nat)
            hashed = hash_national_id(code, normalized)
            last4 = normalized[-4:]
            nat = code
        except Exception:
            hashed = None
    return {
        "nationality": nat,
        "national_id_last4": last4 or None,
        "national_id_hash": hashed,
    }


def redact_answer(step_id: str, value: Any) -> Any:
    """Value safe to digest and, where noted, to show. No PAN, CVV, or full ID."""
    if step_id == "payment_card" and isinstance(value, dict):
        return {
            "card_last4": _last4(value.get("card_last4") or value.get("card_number")),
            "cardholder_name": value.get("cardholder_name") or "",
            "expiry_month": value.get("expiry_month") or "",
            "expiry_year": value.get("expiry_year") or "",
        }
    if step_id == "signature" and isinstance(value, dict):
        pointer = identity_pointer(
            value.get("nationality"),
            value.get("id_number"),
            value.get("national_id_last4") or value.get("id_last4"),
        )
        # After filing, the number is gone and the stored pointer is the record.
        if not pointer.get("national_id_hash") and value.get("national_id_hash"):
            pointer = {
                "nationality": pointer.get("nationality") or value.get("nationality"),
                "national_id_last4": (
                    pointer.get("national_id_last4")
                    or value.get("national_id_last4")
                    or value.get("id_last4")
                ),
                "national_id_hash": value.get("national_id_hash"),
            }
        return {
            "name": value.get("name") or "",
            "nationality": pointer.get("nationality"),
            "national_id_last4": pointer.get("national_id_last4"),
            "national_id_hash": pointer.get("national_id_hash"),
            "image_sha256": value.get("image_sha256") or value.get("signature_image_sha256") or "",
            "method": value.get("method") or "",
        }
    if step_id == "profile" and isinstance(value, dict):
        return {
            "name": value.get("name") or "",
            "email": value.get("email") or "",
            "phone": value.get("phone") or "",
            "edited": bool(value.get("edited")),
        }
    if isinstance(value, dict):
        blocked = {"card_number", "cvv", "id_number", "signature_data", "data_b64"}
        return {k: v for k, v in value.items() if k not in blocked}
    return value


def safe_display(step_id: str, value: Any) -> str:
    if step_id in ("payment_card", "signature", "profile", "claimant") and not isinstance(value, dict):
        return "Private input withheld"
    if step_id == "claimant":
        return str(value.get("customer_id") or "Claimant lookup")
    if step_id == "payment_card" and isinstance(value, dict):
        last4 = _last4(value.get("card_last4") or value.get("card_number"))
        return f"Card ending {last4}" if last4 else "Card on file"
    if step_id == "signature" and isinstance(value, dict):
        pointer = identity_pointer(
            value.get("nationality"),
            value.get("id_number"),
            value.get("national_id_last4") or value.get("id_last4"),
        )
        last4 = pointer.get("national_id_last4") or ""
        name = value.get("name") or ""
        return f"Signed: {name}" + (f" · ID ••••{last4}" if last4 else "")
    if step_id == "profile" and isinstance(value, dict):
        return f"{value.get('name') or ''} · {value.get('email') or ''}".strip(" ·")
    if step_id == "claimed_amount":
        try:
            return f"${float(value):,.2f}"
        except (TypeError, ValueError):
            return str(value)
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    if isinstance(value, dict):
        redacted = redact_answer(step_id, value)
        return ", ".join(f"{k}: {redacted[k]}" for k in sorted(redacted))
    return str(value if value is not None else "")


def same_answer(step_id: str, previous: Any, current: Any) -> bool:
    return canonical(redact_answer(step_id, previous)) == canonical(redact_answer(step_id, current))


def append_revision(
    revisions: List[Dict[str, Any]],
    *,
    step_id: str,
    action: str,
    at: str,
    previous: Any = None,
    current: Any = None,
    previous_display: Optional[str] = None,
    current_display: Optional[str] = None,
) -> Dict[str, Any]:
    """Append one revision and return it. ``revisions`` is mutated."""
    prev_checksum = revisions[-1]["checksum"] if revisions else ""
    body: Dict[str, Any] = {
        "seq": len(revisions) + 1,
        "step_id": step_id,
        "category": category_for(step_id),
        "action": action,
        "at": at,
        "previous_display": _clip(_review_text(previous_display)) if action != "set" and previous_display else None,
        "current_display": _clip(_review_text(current_display)) if action != "withdrawn" and current_display else None,
        "previous_digest": digest(redact_answer(step_id, previous)) if action != "set" else None,
        "current_digest": None if action == "withdrawn" else digest(redact_answer(step_id, current)),
        "changed": action != "set",
        "prev_checksum": prev_checksum,
    }
    body["checksum"] = digest({k: v for k, v in body.items() if k != "checksum"})
    revisions.append(body)
    return body


def verify_revisions(revisions: Sequence[Mapping[str, Any]]) -> Tuple[bool, str]:
    prev = ""
    for index, rev in enumerate(revisions or []):
        if not isinstance(rev, Mapping):
            return False, _INTEGRITY_ERROR
        body = {k: v for k, v in rev.items() if k != "checksum"}
        if str(rev.get("prev_checksum") or "") != prev:
            return False, _INTEGRITY_ERROR
        if str(rev.get("checksum") or "") != digest(body):
            return False, _INTEGRITY_ERROR
        if str(rev.get("seq")) != str(index + 1):
            return False, _INTEGRITY_ERROR
        prev = str(rev["checksum"])
    return True, ""


def history_gap(revisions: Sequence[Mapping[str, Any]], answers: Mapping[str, Any],
                step_ids: Iterable[str]) -> Optional[str]:
    ok, reason = verify_revisions(revisions)
    if not ok:
        return reason
    recorded = {
        str(rev.get("step_id"))
        for rev in revisions
        if rev.get("action") in ("set", "edit")
    }
    missing = [step_id for step_id in step_ids if step_id in answers and step_id not in recorded]
    if missing:
        return "Answer history is missing a recorded revision for: " + ", ".join(missing)
    return None


def summarize_edits(revisions: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Latest display and edit count per step."""
    summary: Dict[str, Dict[str, Any]] = {}
    for rev in revisions or []:
        step_id = str(rev.get("step_id") or "")
        if not step_id:
            continue
        row = summary.setdefault(step_id, {
            "display": None, "edit_count": 0, "last_edited_at": None, "category": rev.get("category"),
        })
        if rev.get("action") == "withdrawn":
            row["display"] = None
            row["edit_count"] = int(row["edit_count"]) + 1
            row["last_edited_at"] = rev.get("at")
            continue
        if rev.get("current_display"):
            row["display"] = rev.get("current_display")
        if rev.get("action") == "edit":
            row["edit_count"] = int(row["edit_count"]) + 1
            row["last_edited_at"] = rev.get("at")
        row["category"] = rev.get("category") or row.get("category")
    return summary


def edit_counts(revisions: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    counts = {name: 0 for name in _CATEGORIES}
    last_at = None
    total = 0
    for rev in revisions or []:
        if rev.get("action") not in ("edit", "withdrawn"):
            continue
        bucket = str(rev.get("category") or "other")
        if bucket not in counts:
            bucket = "other"
        counts[bucket] += 1
        total += 1
        last_at = rev.get("at") or last_at
    counts["total"] = total
    counts["last_edited_at"] = last_at
    return counts


def intention_shifts(revisions: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """First committed answer versus the latest one, per step that was edited."""
    grouped: Dict[str, List[Mapping[str, Any]]] = {}
    for rev in revisions or []:
        grouped.setdefault(str(rev.get("step_id") or ""), []).append(rev)
    shifts = []
    for step_id, rows in grouped.items():
        if not step_id:
            continue
        edits = [row for row in rows if row.get("action") == "edit"]
        withdrawals = [row for row in rows if row.get("action") == "withdrawn"]
        if not edits and not withdrawals:
            continue
        first = next((row for row in rows if row.get("action") == "set"), rows[0])
        last = rows[-1]
        if last.get("action") == "withdrawn":
            shifts.append({
                "step_id": step_id,
                "label": label_for(step_id),
                "category": last.get("category"),
                "from": first.get("current_display"),
                "to": None,
                "withdrawn": True,
                "edited_at": last.get("at"),
                "edit_count": len(edits) + len(withdrawals),
            })
            continue
        if first.get("current_display") == last.get("current_display"):
            continue
        shifts.append({
            "step_id": step_id,
            "label": label_for(step_id),
            "category": last.get("category"),
            "from": first.get("current_display"),
            "to": last.get("current_display"),
            "withdrawn": False,
            "edited_at": last.get("at"),
            "edit_count": len(edits),
        })
    return shifts


def remember_rejection(session: Dict[str, Any], *, step_id: str, display: str,
                       reason: str, at: str) -> Dict[str, Any]:
    row = {
        "step_id": step_id,
        "label": label_for(step_id),
        "category": category_for(step_id),
        "display": _clip(_review_text(display)),
        "reason": _clip(reason),
        "at": at,
    }
    bucket = session.setdefault("rejected_edits", [])
    bucket.append(row)
    if len(bucket) > _MAX_REJECTED:
        del bucket[:-_MAX_REJECTED]
    return row


def _norm_email(value: Any) -> str:
    return str(value or "").strip().lower()


def _norm_name(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", str(value or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def _name_usable(value: str) -> bool:
    parts = value.split()
    return len(parts) >= 2 and len(value) >= 5


def _record_name(record: Mapping[str, Any]) -> str:
    for key in ("customer_name", "name", "full_name", "contact_name", "signature_name"):
        text = _norm_name(record.get(key))
        if text:
            return text
    return ""


def _record_email(record: Mapping[str, Any]) -> str:
    for key in ("customer_email", "email", "contact_email"):
        text = _norm_email(record.get(key))
        if text:
            return text
    return ""


def match_prior(
    *,
    email: Optional[str],
    name: Optional[str],
    national_id_hash: Optional[str],
    customer_id: Optional[str],
    applications: Mapping[str, Mapping[str, Any]],
    policies: Mapping[str, Mapping[str, Any]],
    claims: Mapping[str, Mapping[str, Any]],
    customers: Mapping[str, Mapping[str, Any]],
    peers: Sequence[Mapping[str, Any]] = (),
    exclude_ids: Iterable[str] = (),
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """Prior files triggered by email, exact name, or identity hash."""
    email_n = _norm_email(email)
    name_n = _norm_name(name)
    name_ok = _name_usable(name_n)
    id_hash = str(national_id_hash or "").strip()
    own_customer = str(customer_id or "").strip()
    excluded = {str(item) for item in exclude_ids if item}

    customers_by_id = {
        str(cid): rec for cid, rec in (customers or {}).items() if isinstance(rec, Mapping)
    }

    def triggers_for(record: Mapping[str, Any], *, linked_customer: str = "") -> List[str]:
        found = []
        if email_n and _record_email(record) == email_n:
            found.append("email")
        if name_ok and _record_name(record) == name_n:
            found.append("name")
        cust_id = linked_customer or str(record.get("customer_id") or "")
        cust = customers_by_id.get(cust_id) or {}
        record_hash = str(
            record.get("national_id_hash")
            or (record.get("customer_identity") or {}).get("national_id_hash")
            or cust.get("national_id_hash")
            or ""
        )
        if id_hash and record_hash and record_hash == id_hash:
            found.append("id")
        return found

    matches: List[Dict[str, Any]] = []

    def add(kind: str, record_id: str, record: Mapping[str, Any], trigs: List[str]) -> None:
        if not trigs or record_id in excluded:
            return
        when = (
            record.get("submitted_date") or record.get("created_date")
            or record.get("created_at") or record.get("filed_date") or record.get("updated_at")
        )
        matches.append({
            "kind": kind,
            "id": record_id,
            "status": record.get("status"),
            "triggered_by": trigs,
            "label": record.get("customer_name") or record.get("name") or record.get("contact_name") or _record_email(record) or record_id,
            "when": when,
        })

    for app_id, app in (applications or {}).items():
        if not isinstance(app, Mapping):
            continue
        add("application", str(app.get("id") or app_id), app, triggers_for(app))
    for pol_id, pol in (policies or {}).items():
        if not isinstance(pol, Mapping):
            continue
        add("policy", str(pol.get("id") or pol_id), pol, triggers_for(pol))
    for claim_id, claim in (claims or {}).items():
        if not isinstance(claim, Mapping):
            continue
        add("claim", str(claim.get("id") or claim_id), claim, triggers_for(claim))

    for peer in peers or []:
        if not isinstance(peer, Mapping):
            continue
        peer_id = str(peer.get("id") or "")
        if not peer_id or peer_id in excluded:
            continue
        trigs = []
        if email_n and _norm_email(peer.get("email")) == email_n:
            trigs.append("email")
        peer_name = _norm_name(peer.get("name"))
        if name_ok and _name_usable(peer_name) and peer_name == name_n:
            trigs.append("name")
        if id_hash and str(peer.get("national_id_hash") or "") == id_hash:
            trigs.append("id")
        if trigs:
            add("chat", peer_id, {
                "id": peer_id,
                "status": peer.get("status"),
                "customer_name": peer.get("name"),
                "customer_email": peer.get("email"),
                "updated_at": peer.get("updated_at"),
            }, trigs)

    # Same identity on a customer row pulls that customer's other files even
    # when the email on the file differs. Those files are already added when
    # the hash sits on the file; this covers a customer match whose files were
    # stored only with customer_id.
    if id_hash:
        matched_customers = [
            cid for cid, rec in customers_by_id.items()
            if str(rec.get("national_id_hash") or "") == id_hash and cid != own_customer
        ]
        already = {item["id"] for item in matches}
        for cid in matched_customers:
            for app_id, app in (applications or {}).items():
                if not isinstance(app, Mapping):
                    continue
                if str(app.get("customer_id") or "") != cid:
                    continue
                record_id = str(app.get("id") or app_id)
                if record_id in already or record_id in excluded:
                    continue
                add("application", record_id, app, ["id"])
                already.add(record_id)

    matches.sort(key=lambda item: str(item.get("when") or ""), reverse=True)
    # Stable trigger order for tests and the staff page.
    for item in matches:
        item["triggered_by"] = sorted(set(item["triggered_by"]))
    return matches[:limit]


def _health_block(answers: Mapping[str, Any]) -> Dict[str, Any]:
    conditions = answers.get("conditions_list") or ""
    if not conditions and answers.get("medical_conditions") == "no":
        conditions = "none declared"
    narrative = answers.get("accident_narrative") or ""
    return {
        "height": answers.get("height"),
        "weight": answers.get("weight"),
        "tobacco": answers.get("tobacco"),
        "medical_conditions": answers.get("medical_conditions"),
        "main_problems": _clip(str(conditions)) if conditions else None,
        "surgery": answers.get("surgery"),
        "surgery_detail": _clip(str(answers.get("surgery_list") or "")) or None,
        "medications": _clip(str(answers.get("medications") or "")) or None,
        "family_history": answers.get("family_history"),
        "hazardous": answers.get("hazardous"),
        "daily_function": answers.get("daily_function"),
        "disclosure": _clip(str(answers.get("prior_disclosure") or "")) or None,
        "claim_type": answers.get("claim_type"),
        "what_happened": _clip(str(narrative)) if narrative else None,
        "provider": answers.get("provider"),
        "incident_date": answers.get("incident_date"),
        "incident_location": answers.get("incident_location"),
    }


def _billing_block(answers: Mapping[str, Any]) -> Dict[str, Any]:
    card = answers.get("payment_card") if isinstance(answers.get("payment_card"), dict) else {}
    amount = answers.get("claimed_amount")
    return {
        "billing_frequency": answers.get("billing_frequency"),
        "auto_pay": answers.get("auto_pay"),
        "card_last4": _last4(card.get("card_last4") or card.get("card_number")) or None,
        "cardholder_name": card.get("cardholder_name") or None,
        "expiry_month": card.get("expiry_month") or None,
        "expiry_year": card.get("expiry_year") or None,
        "policy_id": answers.get("policy_id"),
        "claimed_amount": amount,
    }


def subject_from_policy(session: Mapping[str, Any]) -> Dict[str, Any]:
    contact = session.get("contact") or {}
    answers = session.get("answers") or {}
    sig = answers.get("signature") if isinstance(answers.get("signature"), dict) else {}
    pointer = identity_pointer(
        answers.get("nationality") or sig.get("nationality"),
        answers.get("id_number") or sig.get("id_number"),
        answers.get("national_id_last4") or sig.get("national_id_last4") or sig.get("id_last4"),
    )
    if not pointer.get("national_id_hash"):
        stored = answers.get("national_id_hash") or sig.get("national_id_hash")
        if stored:
            pointer = {
                "nationality": (
                    pointer.get("nationality")
                    or answers.get("nationality")
                    or sig.get("nationality")
                ),
                "national_id_last4": (
                    pointer.get("national_id_last4")
                    or answers.get("national_id_last4")
                    or sig.get("national_id_last4")
                ),
                "national_id_hash": stored,
            }
    return {
        "customer_id": session.get("customer_id"),
        "name": contact.get("name") or answers.get("name"),
        "email": contact.get("email") or answers.get("email"),
        "phone": contact.get("phone") or answers.get("phone"),
        "dob": answers.get("dob"),
        "gender": answers.get("gender"),
        "occupation": answers.get("occupation"),
        "city": answers.get("city") or contact.get("city"),
        "country": answers.get("country") or contact.get("country"),
        "nationality": pointer.get("nationality") or answers.get("nationality"),
        "national_id_last4": pointer.get("national_id_last4"),
        "national_id_hash": pointer.get("national_id_hash"),
        "health": _health_block(answers),
        "billing": _billing_block(answers),
        "coverage": {
            "coverage_amount": answers.get("coverage_amount"),
            "coverage_years": answers.get("coverage_years"),
            "savings_addon": answers.get("savings_addon"),
        },
    }


def subject_from_claim(session: Mapping[str, Any]) -> Dict[str, Any]:
    contact = session.get("contact") or {}
    answers = session.get("answers") or {}
    sig = answers.get("signature") if isinstance(answers.get("signature"), dict) else {}
    facts = session.get("facts") or {}
    pointer = identity_pointer(sig.get("nationality"), sig.get("id_number"), sig.get("id_last4"))
    if not pointer.get("national_id_hash") and facts.get("national_id_hash"):
        pointer = {
            "nationality": facts.get("nationality") or pointer.get("nationality"),
            "national_id_last4": facts.get("national_id_last4") or pointer.get("national_id_last4"),
            "national_id_hash": facts.get("national_id_hash"),
        }
    profile = answers.get("profile") if isinstance(answers.get("profile"), dict) else {}
    return {
        "customer_id": session.get("customer_id"),
        "name": contact.get("name") or profile.get("name"),
        "email": contact.get("email") or profile.get("email"),
        "phone": contact.get("phone") or profile.get("phone"),
        "nationality": pointer.get("nationality"),
        "national_id_last4": pointer.get("national_id_last4"),
        "national_id_hash": pointer.get("national_id_hash"),
        "health": _health_block(answers),
        "billing": _billing_block(answers),
        "coverage": {},
    }


def build_seal(session: Mapping[str, Any], *, kind: str) -> Dict[str, Any]:
    """Redacted snapshot safe to ledger. Prior matches are not frozen here."""
    revisions = list(session.get("revisions") or [])
    ok, reason = verify_revisions(revisions)
    subject = subject_from_claim(session) if kind == "claim" else subject_from_policy(session)
    counts = edit_counts(revisions)
    seal = {
        "version": 2,
        "kind": kind,
        "application_id": session.get("id"),
        "status": session.get("status"),
        "revision_head": revisions[-1]["checksum"] if revisions else None,
        "revision_count": len(revisions),
        "edit_count": counts["total"],
        "counts": {k: counts[k] for k in list(_CATEGORIES) + ["total", "last_edited_at"]},
        "integrity_ok": ok,
        "integrity_reason": reason,
        "subject": _plain(subject),
        "revisions": revisions,
        "rejected_edits": list(session.get("rejected_edits") or []),
        "evidence": collect_review_evidence(session, kind),
    }
    seal["seal_sha256"] = digest(seal)
    return seal


def _contradictions(subject: Mapping[str, Any], applications: Mapping[str, Any],
                    claims: Mapping[str, Any], exclude_ids: Iterable[str]) -> List[Dict[str, Any]]:
    health = dict(subject.get("health") or {})
    answers = {
        "tobacco": health.get("tobacco"),
        "medical_conditions": health.get("medical_conditions"),
        "conditions_list": health.get("main_problems"),
        "surgery": health.get("surgery"),
        "medications": health.get("medications"),
        "family_history": health.get("family_history"),
        "hazardous": health.get("hazardous"),
    }
    try:
        from services.underwriting_integrity_service import (
            detect_claim_statement_contradictions,
            detect_statement_contradictions,
        )
    except Exception:
        return []
    excluded = set(exclude_ids)
    def same_person(records):
        for key, row in records.items():
            if not isinstance(row, Mapping) or key in excluded or row.get("id") in excluded:
                continue
            if row.get("chat_application_id") in excluded or row.get("claims_chat_id") in excluded:
                continue
            if subject.get("customer_id") and row.get("customer_id"):
                if subject["customer_id"] == row["customer_id"]:
                    yield row
            elif subject.get("email") and _norm_email(subject["email"]) == _record_email(row):
                yield row
    found = detect_statement_contradictions(answers, list(same_person(applications)))
    # Missing answers are not "no medical conditions" on a claim intake.
    found.extend(row for row in detect_claim_statement_contradictions(answers, list(same_person(claims)))
                 if answers.get("tobacco" if row["field"] == "smoking_status" else row["field"]))
    return found


def build_review(
    *,
    kind: str,
    application_id: str,
    status: str,
    subject: Mapping[str, Any],
    revisions: Sequence[Mapping[str, Any]],
    rejected_edits: Sequence[Mapping[str, Any]] = (),
    evidence: Optional[Mapping[str, Any]] = None,
    filed_seal: Optional[Mapping[str, Any]] = None,
    books: Optional[Mapping[str, Any]] = None,
    peers: Sequence[Mapping[str, Any]] = (),
    exclude_ids: Iterable[str] = (),
) -> Dict[str, Any]:
    ok, reason = verify_revisions(revisions)
    if ok and filed_seal is not None:
        ok, reason, seal_head, _ = _verify_seal_integrity(filed_seal)
        if (filed_seal.get("application_id") != application_id or filed_seal.get("kind", kind) != kind
                or seal_head != (revisions[-1]["checksum"] if revisions else None)):
            ok, reason = False, _INTEGRITY_ERROR
        if ok and filed_seal.get("version") == 2:
            # A filed chat can remain in the session cache. Its mutable answer,
            # transcript and file dictionaries are no longer the filing record.
            subject = filed_seal["subject"]
            evidence = filed_seal["evidence"]
            rejected_edits = filed_seal.get("rejected_edits") or ()
    if not ok:
        return {"ok": True, "kind": kind, "application_id": application_id, "status": status,
                "integrity": {"ok": False, "reason": reason, "revision_count": len(revisions)}}
    counts = edit_counts(revisions)
    books = books or {}
    matches = match_prior(
        email=subject.get("email"),
        name=subject.get("name"),
        national_id_hash=subject.get("national_id_hash"),
        customer_id=subject.get("customer_id"),
        applications=books.get("applications") or {},
        policies=books.get("policies") or {},
        claims=books.get("claims") or {},
        customers=books.get("customers") or {},
        peers=peers,
        exclude_ids=exclude_ids,
    )
    trigger_set = sorted({flag for item in matches for flag in item.get("triggered_by") or []})
    contradictions = _contradictions(
        subject, books.get("applications") or {}, books.get("claims") or {}, exclude_ids,
    )
    personal = {
        "name": subject.get("name"),
        "email": subject.get("email"),
        "phone": subject.get("phone"),
        "dob": subject.get("dob"),
        "gender": subject.get("gender"),
        "occupation": subject.get("occupation"),
        "city": subject.get("city"),
        "country": subject.get("country"),
        "nationality": subject.get("nationality"),
        "national_id_last4": subject.get("national_id_last4"),
        "customer_id": subject.get("customer_id"),
    }
    quick = {
        "personal": personal,
        "health": subject.get("health") or {},
        "billing": subject.get("billing") or {},
        "coverage": subject.get("coverage") or {},
        "edits": {
            "identity": counts["identity"],
            "health": counts["health"],
            "billing": counts["billing"],
            "coverage": counts["coverage"],
            "other": counts["consent"] + counts["other"],
            "total": counts["total"],
            "last_edited_at": counts["last_edited_at"],
        },
        "prior": {
            "count": len(matches),
            "triggered_by": trigger_set,
            "items": matches,
        },
    }
    full = {
        "evidence": evidence if evidence is not None else {"availability": "Not captured in this seal"},
        "revisions": [dict(rev) for rev in revisions],
        "intention": intention_shifts(revisions),
        "rejected_edits": [
            {**_safe_fields(row, ("step_id", "label", "category", "at", "reason")),
             "display": "Invalid input withheld"} for row in rejected_edits if isinstance(row, Mapping)
        ],
        "contradictions": contradictions,
        "prior": matches,
        "integrity": {
            "ok": ok,
            "reason": reason,
            "head": revisions[-1]["checksum"] if revisions else None,
            "revision_count": len(revisions),
        },
    }
    return {
        "ok": True,
        "kind": kind,
        "application_id": application_id,
        "status": status,
        "_filing_digest": filed_seal.get("seal_sha256") if filed_seal else None,
        "secret": True,
        "quick": quick,
        "full": full,
        "integrity": full["integrity"],
    }


def review_from_seal(seal: Mapping[str, Any], books: Optional[Mapping[str, Any]] = None,
                      peers: Sequence[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    ok, reason, _, count = _verify_seal_integrity(seal)
    if not ok:
        return {"ok": True, "application_id": seal.get("application_id"), "kind": seal.get("kind"),
                "status": "withheld", "source": "ledger",
                "integrity": {"ok": False, "reason": reason, "revision_count": count}}
    subject = seal.get("subject") or {}
    review = build_review(
        kind=str(seal.get("kind") or "policy_application"),
        application_id=str(seal.get("application_id") or ""),
        status=str(seal.get("status") or "submitted"),
        subject=subject,
        revisions=list(seal.get("revisions") or []),
        rejected_edits=list(seal.get("rejected_edits") or []),
        evidence=seal.get("evidence"),
        books=books,
        peers=peers,
        exclude_ids=[str(seal.get("application_id") or "")],
    )
    review["source"] = "ledger"
    return review


def _sequence_no(entry: Mapping[str, Any]) -> Optional[int]:
    try:
        return int(entry.get("sequence_no"))
    except (TypeError, ValueError):
        return None


def latest_seal(entries: Iterable[Mapping[str, Any]], application_id: str,
                event_type: str) -> Optional[Dict[str, Any]]:
    """Return the newest process seal for one chat.

    ``append_event`` stores the event payload as the ledger row itself, so the
    seal usually sits on the entry. A nested ``payload.seal`` is accepted too.
    A higher ``sequence_no`` wins. Rows without one keep the previous last-match
    order. The entries are not modified.
    """
    found = None
    found_seq: Optional[int] = None
    found_pos = -1
    wanted = str(application_id or "")
    for pos, entry in enumerate(entries or []):
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("event_type") or entry.get("type") or "") != event_type:
            continue
        payload = entry.get("payload") if isinstance(entry.get("payload"), Mapping) else {}
        linked = {
            str(entry.get("entity_id") or ""),
            str(entry.get("application_id") or ""),
            str(payload.get("application_id") or ""),
        }
        if wanted not in linked:
            continue
        seal = _seal_payload(entry)
        seq = _sequence_no(entry)
        if seq is None and payload:
            seq = _sequence_no(payload)
        if found is None:
            newer = True
        elif seq is None and found_seq is None:
            newer = pos >= found_pos
        elif seq is None:
            newer = False
        elif found_seq is None or seq > found_seq:
            newer = True
        elif seq == found_seq:
            newer = pos >= found_pos
        else:
            newer = False
        if newer:
            found = seal
            found_seq = seq
            found_pos = pos
    return found


def load_books() -> Dict[str, Dict[str, Any]]:
    try:
        try:
            from web_portal import server as portal
        except ImportError:
            import server as portal  # type: ignore
    except Exception:
        return {"applications": {}, "policies": {}, "claims": {}, "customers": {}}

    def _copy(name: str) -> Dict[str, Any]:
        raw = getattr(portal, name, {}) or {}
        try:
            return {str(k): v for k, v in dict(raw).items() if isinstance(v, dict)}
        except Exception:
            return {}

    return {
        "applications": _copy("UNDERWRITING_APPLICATIONS"),
        "policies": _copy("POLICIES"),
        "claims": _copy("CLAIMS"),
        "customers": _copy("CUSTOMERS"),
    }


# ---------------------------------------------------------------------------
# Staff review presentation. Controls and the AI note are response-only.
# ---------------------------------------------------------------------------

REVIEW_VIEWS = ("quick", "full", "both")
QUICK_REVIEW_SECTIONS = ("identity", "health", "billing", "coverage", "edits", "prior")
FULL_REVIEW_SECTIONS = ("evidence", "intention", "revisions", "contradictions", "rejected", "prior")
ALL_REVIEW_SECTIONS = (
    "identity", "health", "billing", "coverage", "edits", "prior",
    "evidence", "intention", "revisions", "contradictions", "rejected", "ai",
)
_QUICK_FIELDS = {
    "identity": "personal",
    "health": "health",
    "billing": "billing",
    "coverage": "coverage",
    "edits": "edits",
    "prior": "prior",
}
_FULL_FIELDS = {
    "evidence": "evidence",
    "intention": "intention",
    "revisions": "revisions",
    "contradictions": "contradictions",
    "rejected": "rejected_edits",
    "prior": "prior",
}
_HIDDEN_REVIEW_KEYS = frozenset({
    "card_number", "cvv", "id_number", "national_id", "signature_data", "data_b64",
    "password", "passcode", "otp", "otp_code", "resume_code", "verification_id", "token",
    "access_token", "authorization", "storage_path", "record_html", "document_html",
})
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_LONG_DIGITS = re.compile(r"\d{13,}")
_AI_DISCLAIMER = (
    "Advisory explanation of the sealed chat record. It does not underwrite, "
    "decide a claim, change billing, or pay a reward."
)


def _query_value(query: Optional[Mapping[str, Any]], name: str) -> Optional[str]:
    if not query:
        return None
    value = query.get(name)
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None:
        return None
    return str(value)


def _sections_for_view(view: str) -> List[str]:
    if view == "quick":
        return list(QUICK_REVIEW_SECTIONS) + ["ai"]
    if view == "full":
        return list(FULL_REVIEW_SECTIONS) + ["ai"]
    return list(ALL_REVIEW_SECTIONS)


def parse_review_controls(query: Optional[Mapping[str, Any]]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, str]]]:
    """Read view, sections, ask, and narrate. Nothing here is stored."""
    view = (_query_value(query, "view") or "both").strip().lower()
    if view not in REVIEW_VIEWS:
        return None, {"error": "view must be quick, full, or both"}
    raw = _query_value(query, "sections")
    if raw is None or not raw.strip():
        sections = _sections_for_view(view)
    else:
        sections = []
        for piece in raw.split(","):
            name = piece.strip().lower()
            if name and name not in sections:
                sections.append(name)
        if not sections:
            sections = _sections_for_view(view)
        else:
            unknown = [name for name in sections if name not in ALL_REVIEW_SECTIONS]
            if unknown:
                return None, {"error": "Unknown review section"}
    ask = (_query_value(query, "ask") or "").strip()
    if len(ask) > 500:
        return None, {"error": "ask is too long"}
    narrate = (_query_value(query, "narrate") or "").strip().lower() in {"1", "true", "yes", "on"}
    return {"view": view, "sections": sections, "ask": ask, "narrate": narrate}, None


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): (_last4(item) or None if str(key) in ("card_last4", "national_id_last4", "id_last4")
                       else _plain(item))
            for key, item in value.items()
            if str(key).lower() not in _HIDDEN_REVIEW_KEYS
        }
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return _review_text(value) if isinstance(value, str) else value


def _project_review(review: Mapping[str, Any], sections: Sequence[str],
                    integrity: Mapping[str, Any], view: str = "both") -> Dict[str, Any]:
    selected = set(sections)
    # ``prior`` is the one section on both panes. A quick or full view keeps
    # it on that pane, so the shared name does not open the other one.
    quick_selected = selected - {"prior"} if view == "full" else selected
    full_selected = selected - {"prior"} if view == "quick" else selected
    quick_src = review.get("quick") if isinstance(review.get("quick"), Mapping) else {}
    full_src = review.get("full") if isinstance(review.get("full"), Mapping) else {}
    quick: Dict[str, Any] = {}
    for section, key in _QUICK_FIELDS.items():
        if section in quick_selected and key in quick_src:
            quick[key] = _plain(quick_src.get(key))
    full: Dict[str, Any] = {}
    for section, key in _FULL_FIELDS.items():
        if section in full_selected and key in full_src:
            full[key] = _plain(full_src.get(key))
    if full:
        full["integrity"] = {
            "ok": bool(integrity.get("ok")),
            "reason": integrity.get("reason") or "",
            "head": integrity.get("head"),
            "revision_count": integrity.get("revision_count"),
        }
    shown: Dict[str, Any] = {}
    if quick:
        shown["quick"] = quick
    if full:
        shown["full"] = full
    return shown


def _norm_num(token: str) -> str:
    text = str(token).replace(",", "")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _numbers_in(value: Any) -> set:
    if isinstance(value, str):
        blob = value
    else:
        blob = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return {_norm_num(token) for token in _NUMBER.findall(blob)}


def _narrative_template():
    import os

    from prompts import get_prompt

    pinned = os.environ.get("PHINS_ASSESSMENT_NARRATIVE_PROMPT_VERSION", "").strip()
    version = int(pinned) if pinned.isdigit() else None
    return get_prompt("narrative", version=version)


def _add_evidence(lines: List[Dict[str, str]], label: str, value: Any) -> None:
    if value is None or value == "" or value == [] or value == {}:
        return
    if isinstance(value, bool):
        text = "yes" if value else "no"
    else:
        text = str(value).strip()
    if not text:
        return
    lines.append({"label": label, "value": _review_text(text)})


def sealed_evidence(review: Mapping[str, Any]) -> List[Dict[str, str]]:
    """Facts the note may repeat. Last4 and nationality only; no full ID or PAN."""
    quick = review.get("quick") if isinstance(review.get("quick"), Mapping) else {}
    full = review.get("full") if isinstance(review.get("full"), Mapping) else {}
    lines: List[Dict[str, str]] = []
    _add_evidence(lines, "kind", review.get("kind"))
    _add_evidence(lines, "application", review.get("application_id"))
    _add_evidence(lines, "status", review.get("status"))
    integrity = review.get("integrity") if isinstance(review.get("integrity"), Mapping) else {}
    _add_evidence(lines, "answer chain", "intact" if integrity.get("ok") else "failed")
    personal = quick.get("personal") if isinstance(quick.get("personal"), Mapping) else {}
    for key in (
        "name", "email", "phone", "dob", "gender", "occupation", "city", "country",
        "nationality", "national_id_last4",
    ):
        _add_evidence(lines, key.replace("_", " "), personal.get(key))
    health = quick.get("health") if isinstance(quick.get("health"), Mapping) else {}
    for key, value in health.items():
        _add_evidence(lines, str(key).replace("_", " "), value)
    billing = quick.get("billing") if isinstance(quick.get("billing"), Mapping) else {}
    for key in (
        "billing_frequency", "auto_pay", "card_last4", "cardholder_name",
        "expiry_month", "expiry_year", "policy_id", "claimed_amount",
    ):
        _add_evidence(lines, str(key).replace("_", " "), billing.get(key))
    coverage = quick.get("coverage") if isinstance(quick.get("coverage"), Mapping) else {}
    for key, value in coverage.items():
        _add_evidence(lines, str(key).replace("_", " "), value)
    edits = quick.get("edits") if isinstance(quick.get("edits"), Mapping) else {}
    for key in ("identity", "health", "billing", "coverage", "other", "total"):
        if key in edits:
            label = "edit total" if key == "total" else f"{key} edits"
            _add_evidence(lines, label, edits.get(key))
    _add_evidence(lines, "last edit", edits.get("last_edited_at"))
    for row in full.get("intention") or []:
        if not isinstance(row, Mapping):
            continue
        label = row.get("label") or row.get("step_id") or "answer"
        if row.get("withdrawn"):
            _add_evidence(lines, f"intention {label}", f"from {row.get('from') or 'empty'} withdrawn")
        else:
            _add_evidence(
                lines, f"intention {label}",
                f"from {row.get('from') or 'empty'} to {row.get('to') or 'empty'}",
            )
    evidence = full.get("evidence") or {}
    # Use the recorded output, not a fresh score. Free text and file contents
    # are not prompts: attachment analysis cannot be inferred from an upload.
    for group in ("answers", "assessment", "quote", "claim_processing", "underwriting_decision", "process",
                  "filing", "senior_referral"):
        for key, value in (evidence.get(group) or {}).items():
            if isinstance(value, Mapping) or key.endswith(("sha256", "hash")):
                continue
            _add_evidence(lines, f"{group} · {label_for(key)}", value)
    if "attachments" in evidence:
        _add_evidence(lines, "recorded uploads", len(evidence["attachments"]))
        for upload in evidence["attachments"]:
            for key in ("kind", "name", "mime_type", "size", "duration_seconds", "persistence_status"):
                _add_evidence(lines, f"attachment {key}", upload.get(key))
    if "transcript" in evidence:
        _add_evidence(lines, "recorded chat turns", len(evidence["transcript"]))
        for turn in evidence["transcript"]:
            if turn.get("text") and not turn.get("text_withheld"):
                label = f"turn {turn.get('seq', '?')} · {turn.get('role', '')} · {turn.get('kind', '')}"
                _add_evidence(lines, label, turn["text"])
    for item in full.get("contradictions") or ():
        _add_evidence(lines, f"prior contradiction · {item.get('label')}",
                      f"{item.get('current')} versus {item.get('previous')}")
    for item in full.get("rejected_edits") or ():
        _add_evidence(lines, f"rejected edit · {item.get('label')}", item.get("reason"))
    for item in full.get("revisions") or ():
        _add_evidence(lines, f"revision {item.get('seq')} · {item.get('step_id')} · {item.get('action')}",
                      item.get("current_display") or item.get("previous_display"))
    if evidence.get("availability"):
        _add_evidence(lines, "record coverage", evidence["availability"])
    return lines


def _deterministic_explanation(evidence: Sequence[Mapping[str, str]], ask_received: bool) -> str:
    if evidence:
        # The complete evidence list is available to staff and to requested
        # narration. Keep the default note legible even for a long transcript.
        highlights = {"kind", "status", "answer chain", "edit total", "recorded uploads",
                      "recorded chat turns", "record coverage", "assessment · Risk Category",
                      "claim_processing · Recommendation", "claimed amount", "main problems", "what happened"}
        labels = {"claim_processing · Recommendation": "Recommendation at filing"}
        body = " ".join(f"{labels.get(item['label'], item['label'])}: {item['value']}." for item in evidence
                        if item["label"] in highlights)
    else:
        body = "No sealed facts were available for this review."
    focus = ""
    if ask_received:
        focus = (
            " A staff question was applied as focus only; figures in that "
            "question are not treated as facts."
        )
    return (
        body + focus + " This note explains the sealed record. It does not "
        "underwrite, decide a claim, change billing, or pay a reward."
    ).strip()


def _ai_base(template) -> Dict[str, Any]:
    schema = template.response_schema or {}
    return {
        "source": "assessment_ai",
        "mode": "deterministic",
        "advisory": True,
        "needs_review": True,
        "decides": False,
        "summary_text": "",
        "key_points": [],
        "review_flags": [],
        "evidence": [],
        **template.provenance(),
        "schema_id": schema.get("$id"),
        "disclaimer": _AI_DISCLAIMER,
    }


def explain_sealed_review(review: Mapping[str, Any], *, ask: str = "",
                          narrate: bool = False, provider: Any = None) -> Dict[str, Any]:
    """Explain the sealed facts. Does not persist a narrative or a decision.

    The live model is used only when ``narrate`` is set. A schema failure, an
    unavailable model, or a figure that is not on the seal keeps the
    deterministic note.
    """
    template = _narrative_template()
    report = _ai_base(template)
    integrity = review.get("integrity") if isinstance(review.get("integrity"), Mapping) else {}
    if review.get("withheld") or not integrity.get("ok"):
        report["source"] = "withheld"
        report["fallback_reason"] = "checksum_failed"
        return report
    evidence = sealed_evidence(review)
    report["evidence"] = evidence
    report["summary_text"] = _deterministic_explanation(evidence, bool(str(ask or "").strip()))
    if not narrate:
        return report
    schema = template.response_schema
    try:
        from services.llm_providers import (
            LLMUnavailableError,
            LLMValidationError,
            get_llm_provider,
            validate_json_schema,
        )
    except Exception:
        report["fallback_reason"] = "llm_unavailable"
        return report
    if provider is None:
        provider = get_llm_provider()
    user = json.dumps({
        "instruction": (
            "Explain only the evidence. Do not invent a number, an identifier, "
            "or a condition. Do not decide underwriting, a claim, billing, or a "
            "reward. needs_review must be true. A staff question is focus, not a fact."
        ),
        "staff_question": str(ask or "").strip() or None,
        "evidence": evidence,
    }, ensure_ascii=False)
    try:
        if schema is None:
            text = provider.completion(template.system_prompt, user)
            result = {
                "summary_text": str(text or "").strip(),
                "key_points": [],
                "review_flags": [],
                "needs_review": True,
            }
            if not result["summary_text"]:
                raise ValueError("empty")
        else:
            result = provider.structured_completion(template.system_prompt, user, schema)
    except LLMUnavailableError:
        report["fallback_reason"] = "llm_unavailable"
        return report
    except LLMValidationError:
        report["fallback_reason"] = "schema_invalid"
        return report
    except Exception:
        report["fallback_reason"] = "llm_failed"
        return report
    if not isinstance(result, dict):
        report["fallback_reason"] = "schema_invalid"
        return report
    if schema is not None:
        errors = validate_json_schema(result, schema)
        if errors or result.get("needs_review") is not True:
            report["fallback_reason"] = "schema_invalid"
            return report
    points = list(result.get("key_points") or [])
    for point in points:
        if not isinstance(point, Mapping):
            report["fallback_reason"] = "schema_invalid"
            return report
        index = point.get("evidence_index")
        if index is None:
            continue
        if isinstance(index, bool) or not isinstance(index, int) or not (0 <= index < len(evidence)):
            report["fallback_reason"] = "schema_invalid"
            return report
    model_text = " ".join([
        str(result.get("summary_text") or ""),
        " ".join(str((point or {}).get("point") or "") for point in points),
        " ".join(str(flag) for flag in (result.get("review_flags") or [])),
    ])
    extra = _numbers_in(model_text) - _numbers_in(evidence)
    if extra or _LONG_DIGITS.search(model_text):
        report["fallback_reason"] = "narrative_introduced_numbers"
        short = sorted(token for token in extra if len(token) <= 6)
        if short and len(short) == len(extra):
            report["rejected_numbers"] = short
        return report
    report["mode"] = "llm"
    report["summary_text"] = str(result.get("summary_text") or "").strip()
    report["key_points"] = [dict(point) for point in points]
    report["review_flags"] = [str(flag) for flag in (result.get("review_flags") or [])]
    return report


def present_process_review(review: Mapping[str, Any], *, view: str = "both",
                           sections: Optional[Sequence[str]] = None, ask: str = "",
                           narrate: bool = False, provider: Any = None) -> Dict[str, Any]:
    """Copy the review down to the requested sections. The source is not written."""
    view_name = str(view or "both").strip().lower()
    if view_name not in REVIEW_VIEWS:
        view_name = "both"
    selected = list(sections) if sections is not None else _sections_for_view(view_name)
    integrity = review.get("integrity") if isinstance(review.get("integrity"), Mapping) else {}
    withheld = not bool(integrity.get("ok"))
    shown: Dict[str, Any] = {
        "kind": review.get("kind"),
        "application_id": review.get("application_id"),
        "status": review.get("status"),
        "secret": True,
        "source": review.get("source"),
        "integrity": {
            "ok": bool(integrity.get("ok")),
            "reason": integrity.get("reason") or "",
            "withheld": withheld,
            "head": None if withheld else integrity.get("head"),
            "revision_count": integrity.get("revision_count"),
        },
        "controls": {
            "view": view_name,
            "sections": list(selected),
            "ask": str(ask or "").strip() or None,
            "narrate": bool(narrate),
        },
    }
    if withheld:
        shown["withheld"] = True
        if "ai" in selected:
            shown["ai_report"] = explain_sealed_review(
                {"withheld": True, "integrity": {"ok": False}},
                ask=ask, narrate=False,
            )
        return shown
    shown.update(_project_review(review, selected, integrity, view_name))
    if "ai" in selected:
        # A scoped response must not bring hidden sections back via the note.
        context = dict(shown)
        if selected == ["ai"]:
            context.update(_project_review(review, _sections_for_view(view_name), integrity, view_name))
        shown["ai_report"] = explain_sealed_review(
            context, ask=ask, narrate=narrate, provider=provider,
        )
    return shown


def memory_ledger_entries() -> List[Dict[str, Any]]:
    try:
        try:
            from web_portal import server as portal
        except ImportError:
            import server as portal  # type: ignore
        raw = getattr(portal, "TRANSACTION_LEDGER", {}) or {}
        return [entry for entry in raw.values() if isinstance(entry, dict)]
    except Exception as exc:
        logger.warning("Process review ledger scan failed: %s", type(exc).__name__)
        return []


def database_seal_entries(application_id: str, event_type: str) -> List[Dict[str, Any]]:
    """Read one chat's seal rows. Does not copy them into the memory ledger."""
    try:
        try:
            from web_portal import server as portal
        except ImportError:
            import server as portal  # type: ignore
    except Exception:
        return []
    if not (getattr(portal, "USE_DATABASE", False) and getattr(portal, "database_enabled", False)):
        return []
    try:
        from database.manager import DatabaseManager

        with DatabaseManager() as db:
            rows = db.platform_ledger.get_by_entity_event(application_id, event_type, limit=5)
            copied = [row.to_dict() for row in rows or [] if row is not None]
            db.rollback()
            return copied
    except Exception as exc:
        logger.warning(
            "Process review database seal read failed for %s: %s",
            application_id, type(exc).__name__,
        )
        return []


def _past_chat_events(application_id: str, kind: str) -> List[Dict[str, Any]]:
    try:
        from web_portal import server as portal
        if not (portal.USE_DATABASE and portal.database_enabled):
            return []
        from database.manager import DatabaseManager
        entity_type = "claims_chat" if kind == "claim" else "policy_application"
        with DatabaseManager() as db:
            rows = db.platform_ledger.get_by_entity(entity_type, application_id, limit=None)
            copied = [row.to_dict() for row in rows]
            db.rollback()
            return copied
    except Exception as exc:
        logger.warning("Process review chat event read failed: %s", type(exc).__name__)
        return []


def _verified_chat_event(
    row: Mapping[str, Any], app_id: str, entity_type: str,
) -> Optional[Mapping[str, Any]]:
    """Verify the original append_event body, not the SQL index columns."""
    from services.platform_event_ledger_service import compute_entry_hash

    event = row.get("payload", row)
    if (not isinstance(event, Mapping) or event.get("application_id") != app_id
            or event.get("entity_id") != app_id or event.get("entity_type") != entity_type
            or not isinstance(event.get("entry_hash"), str) or not event["entry_hash"]
            or type(event.get("sequence_no")) is not int or event["sequence_no"] < 1
            or not isinstance(event.get("previous_hash"), str)):
        return None
    for key in ("id", "event_type", "entity_type", "entity_id", "sequence_no", "entry_hash"):
        if row.get(key) != event.get(key):
            return None
    if (row.get("previous_hash") or "") != event["previous_hash"]:
        return None
    if (entity_type == "policy_application" and event["event_type"].startswith("journey.")
            and event.get("stage") not in (None, event["event_type"].partition(".")[2])):
        return None
    try:
        computed = compute_entry_hash(dict(event), event["previous_hash"])
    except (TypeError, ValueError, RecursionError):
        return None
    if computed != event["entry_hash"]:
        return None
    return event


def _add_ledger_evidence(review: Dict[str, Any], seal: Mapping[str, Any],
                         entries: Iterable[Mapping[str, Any]]) -> None:
    """Augment a verified seal from actual same-chat events, never reconstruct words."""
    app_id = review["application_id"]
    claim = review["kind"] == "claim"
    entity_type = "claims_chat" if claim else "policy_application"
    message_event = "claims_chat.message" if claim else "chat.message"
    legacy = "evidence" not in seal
    evidence = dict(review["full"]["evidence"])
    turns = list(evidence.get("transcript") or [])
    journey = list(evidence.get("journey") or [])
    media = []
    verified = {}
    refused = set()
    incomplete = False
    seen_results = {}
    extra_turns = []
    extra_journey = []
    for row in entries:
        if not isinstance(row, Mapping) or row.get("entity_id") != app_id:
            continue
        event_type = row.get("event_type")
        if not isinstance(event_type, str):
            continue
        is_journey = event_type == "claims_chat.journey" if claim else event_type.startswith("journey.")
        if event_type != message_event and not is_journey:
            continue
        if not legacy:
            body = row.get("payload", row)
            if (not isinstance(body, Mapping) or (body.get("kind") != "uw_decision"
                    and body.get("stage") not in ("uw_approved", "uw_rejected"))):
                continue
        event_id = row.get("id")
        if not isinstance(event_id, str) or not event_id:
            incomplete = True
            continue
        event = _verified_chat_event(row, app_id, entity_type)
        if (event is None or (event_id in verified
                              and verified[event_id]["entry_hash"] != event["entry_hash"])):
            # A broken or conflicting copy in either book withholds that ID,
            # independently of which copy was encountered first.
            refused.add(event_id)
        else:
            verified[event_id] = event
    if incomplete or refused:
        evidence["availability"] = "One or more supplementary ledger events failed verification and were withheld."
    for event_id, event in verified.items():
        if event_id in refused:
            continue
        seq = event["sequence_no"]
        event_type = event["event_type"]
        meta = event.get("meta") if isinstance(event.get("meta"), Mapping) else {}
        group, result = None, None
        if event_type == message_event:
            turn = review_turn(event)
            # Older policy messages may contain rejected, unvalidated input
            # even on a known step. Claims often recorded no words at all.
            # Some bot templates echoed the name, signature or an open reason.
            reflected = (turn.get("kind") in ("resumed", "submitted", "uw_decision")
                         or (turn.get("kind") in ("question", "ack", "validation_error")
                             and turn.get("step") in (None, "email", "prior_disclosure", "signature")))
            if event.get("text_withheld") or ("text" in turn and (
                    turn.get("role") != "bot" or (legacy and reflected))):
                turn.pop("text", None)
                turn["text_withheld"] = True
            if "at" not in turn and "ts" not in turn:
                turn.update(_safe_fields({"at": event.get("timestamp")}, ("at",)))
            extra_turns.append((seq, turn))
            if turn.get("role") == "bot" and event.get("kind") in ("assessment", "quote"):
                group = event["kind"]
                result = meta.get(group)
        else:
            stage = event.get("stage") or (event_type.partition(".")[2] if not claim else None)
            extra_journey.append((seq, _safe_fields({
                "at": event.get("ts") or event.get("timestamp"), "stage": stage, "actor": event.get("actor")
            }, ("at", "stage", "actor"))))
            if legacy and stage == "media_attached":
                source = event if claim else meta
                media.append((seq, _safe_fields({**source, "id": source.get("media_id")},
                                               ("id", "kind", "size", "sha256"))))
            if not claim and stage in ("assessed", "reassessed"):
                group, result = "assessment", {**meta, "recommendation_type": meta.get("recommendation")}
            elif not claim and stage in ("quoted", "requoted"):
                group, result = "quote", meta
        if legacy and group and seq >= seen_results.get(group, -1):
            values = _safe_fields(result, _ASSESSMENT_FIELDS if group == "assessment" else _QUOTE_FIELDS)
            if values:
                evidence[group] = values
                seen_results[group] = seq
    if extra_turns:
        evidence["transcript"] = turns + [t for _, t in sorted(extra_turns, key=lambda x: x[0])]
    if extra_journey:
        evidence["journey"] = journey + [j for _, j in sorted(extra_journey, key=lambda x: x[0])]
    if media:
        evidence["attachments"] = [m for _, m in sorted(media, key=lambda x: x[0])]
    if legacy and (extra_turns or extra_journey):
        evidence["source"] = "verified_linked_ledger_events"
        coverage = "Verified linked ledger evidence, not part of the original process seal."
        if incomplete or refused:
            coverage += " " + evidence["availability"]
        evidence["availability"] = coverage + " Missing or private chat text is not reconstructed."
    review["full"]["evidence"] = evidence


def _legacy_upload_metadata(evidence: Dict[str, Any], app_id: str, kind: str) -> None:
    """Resolve legacy upload events only against exact chat AND fingerprint.

    Never open bytes, OCR, an identity document, or another customer's book.
    A stored file with different bytes cannot fill in an old upload record.
    """
    manifest = evidence.get("attachments") or []
    if not manifest:
        return
    lane = "claims_chat" if kind == "claim" else "chat_application"
    try:
        from web_portal import server as portal
        if portal.USE_DATABASE and portal.database_enabled:
            from database.manager import DatabaseManager
            with DatabaseManager() as db:
                docs = [r.to_dict() for r in db.documents.get_by_entity(lane, app_id)]
                db.rollback()
        else:
            from services import document_processing_service as documents
            service = documents._default_service  # no first-use directory creation on a read
            if service is None:
                return
            docs = service.list_documents(entity_type=lane, entity_id=app_id,
                                          page_size=len(manifest))["items"]
    except Exception as exc:
        logger.warning("Process review archive metadata read failed: %s", type(exc).__name__)
        return
    for item in manifest:
        matches = [d for d in docs if d.get("entity_type") == lane and d.get("entity_id") == app_id
                   and d.get("sha256_checksum") and d["sha256_checksum"] == item.get("sha256")
                   and d.get("file_size") == item.get("size")]
        if len(matches) == 1:
            doc = matches[0]
            item.update(_safe_fields({"name": doc.get("original_file_name") or doc.get("file_name"),
                                      "persistent_doc_id": doc.get("id"), "mime_type": doc.get("mime_type"),
                                      "metadata_source": "linked_document_catalog"},
                                     ("name", "persistent_doc_id", "mime_type", "metadata_source")))


def serve_process_review(session_review: Mapping[str, Any], application_id: str,
                         event_type: str, query: Optional[Mapping[str, Any]] = None, *,
                         provider: Any = None,
                         memory_entries: Optional[Sequence[Mapping[str, Any]]] = None,
                         db_entries: Optional[Sequence[Mapping[str, Any]]] = None,
                         ) -> Tuple[int, Dict[str, Any]]:
    """One staff read of a policy chat or a claim chat.

    The in-memory session wins while it exists. After it is gone the seal is
    read from the memory ledger, then from the database row. A bad checksum is
    withheld. This function does not write either store.
    """
    controls, error = parse_review_controls(query)
    if error:
        return 400, error
    assert controls is not None
    review = dict(session_review)
    session_digest = review.pop("_filing_digest", None)
    if not session_review.get("ok") or session_review.get("status") == "submitted":
        memory = list(memory_entries) if memory_entries is not None else memory_ledger_entries()
        seal = latest_seal(memory, application_id, event_type)
        if seal is None:
            rows = list(db_entries) if db_entries is not None else database_seal_entries(
                application_id, event_type,
            )
            seal = latest_seal(rows, application_id, event_type)
        if seal is None and not session_review.get("ok"):
            return int(session_review.get("status_code") or 404), {
                "error": session_review.get("error") or "Application not found",
            }
        if seal is not None:
            kind = "claim" if event_type == "claims_chat.process_sealed" else "policy_application"
            if (seal.get("application_id") != application_id or seal.get("kind", kind) != kind
                    or (session_digest and seal.get("seal_sha256") != session_digest)):
                review = {"application_id": application_id, "kind": kind, "source": "ledger",
                          "status": "withheld", "integrity": {"ok": False, "reason": _INTEGRITY_ERROR}}
            else:
                archived = not session_review.get("ok")
                if archived or not _verify_seal_integrity(seal)[0]:
                    review = review_from_seal(seal if "kind" in seal else {**seal, "kind": kind}, load_books())
                if review["integrity"]["ok"] and ((archived and "evidence" not in seal)
                                                   or ("evidence" in seal and kind == "policy_application")):
                    database_events = db_entries if db_entries is not None else _past_chat_events(application_id, kind)
                    _add_ledger_evidence(review, seal, [*memory, *database_events])
                    if "evidence" not in seal:
                        _legacy_upload_metadata(review["full"]["evidence"], application_id, kind)
    shown = present_process_review(
        review,
        view=controls["view"],
        sections=controls["sections"],
        ask=controls["ask"],
        narrate=controls["narrate"],
        provider=provider,
    )
    return 200, shown


# ---------------------------------------------------------------------------
# Staff catalog: every discoverable chat for process review (read-only)
# ---------------------------------------------------------------------------

PROCESS_SEAL_EVENT_TYPES = ("chat.process_sealed", "claims_chat.process_sealed")
_CATALOG_PAGE_DEFAULT = 50
_CATALOG_PAGE_MAX = 200


class _CatalogUnavailable(RuntimeError):
    pass


def _is_suspended(customer_id: Any) -> bool:
    if not customer_id:
        return False
    try:
        try:
            from web_portal import server as portal
        except ImportError:
            import server as portal  # type: ignore
        checker = getattr(portal, "is_suspended_account", None)
        if callable(checker):
            return bool(checker(str(customer_id)))
    except Exception:
        return False
    return False


def _seal_payload(entry: Mapping[str, Any]) -> Dict[str, Any]:
    payload = entry.get("payload") if isinstance(entry.get("payload"), Mapping) else {}
    seal = payload.get("seal") if isinstance(payload.get("seal"), dict) else entry.get("seal")
    app_id = entry.get("entity_id") or entry.get("application_id") or payload.get("application_id")
    kind = "claim" if entry.get("event_type") == "claims_chat.process_sealed" else "policy_application"
    invalid = {"application_id": app_id, "kind": kind, "integrity_ok": False}
    entity_type = "claims_chat" if kind == "claim" else "policy_application"
    if any(row.get("entity_type") and row["entity_type"] != entity_type for row in (entry, payload)):
        return invalid
    if not isinstance(seal, dict) or any(
        linked and linked != app_id for linked in (
            payload.get("entity_id"), entry.get("application_id"), payload.get("application_id"),
            seal.get("application_id"),
        )
    ):
        return invalid
    # Current DB payloads contain the entire original hash input. Historical
    # DB rows with only the event-specific payload cannot replay that hash; the
    # seal's own revision chain (and v2 digest, when present) still must verify.
    canonical_db = any(key in payload for key in ("id", "entry_hash", "sequence_no", "previous_hash"))
    if canonical_db and (not entry.get("entry_hash") or not payload.get("id") or any(
        payload.get(key) != entry.get(key) for key in ("id", "sequence_no", "event_type", "entry_hash")
    ) or (payload.get("previous_hash") or "") != (entry.get("previous_hash") or "")):
        return invalid
    if entry.get("entry_hash") and (canonical_db or not isinstance(entry.get("payload"), Mapping)):
        from services.platform_event_ledger_service import compute_entry_hash
        event = payload if canonical_db else entry
        try:
            computed = compute_entry_hash(dict(event), event.get("previous_hash") or "")
        except (TypeError, ValueError, RecursionError):
            return invalid
        if computed != entry["entry_hash"]:
            return invalid
    return seal


def _entry_application_id(entry: Mapping[str, Any], seal: Mapping[str, Any]) -> str:
    payload = entry.get("payload") if isinstance(entry.get("payload"), Mapping) else {}
    for candidate in (
        seal.get("application_id"),
        entry.get("application_id"),
        entry.get("entity_id"),
        payload.get("application_id"),
    ):
        text = str(candidate or "").strip()
        if text:
            return text
    return ""


def database_process_seal_entries() -> Iterable[Dict[str, Any]]:
    """Stream process seals without hydrating the memory ledger or limiting the roster."""
    try:
        try:
            from web_portal import server as portal
        except ImportError:
            import server as portal  # type: ignore
    except Exception:
        return
    if not (getattr(portal, "USE_DATABASE", False) and getattr(portal, "database_enabled", False)):
        return
    try:
        from database.manager import DatabaseManager

        with DatabaseManager() as db:
            for row in db.platform_ledger.iter_by_event_types(list(PROCESS_SEAL_EVENT_TYPES)):
                yield row.to_dict()
            db.rollback()
    except Exception as exc:
        logger.warning("Process review seal catalog DB scan failed: %s", type(exc).__name__)
        raise _CatalogUnavailable("Could not read the process seal catalog") from exc


def _latest_seal_summaries(
    entries: Iterable[Mapping[str, Any]], *, source: str,
) -> Dict[str, Dict[str, Any]]:
    """Keep only the newest summary per chat, not every seal's full answer history."""
    found: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        event_type = str(entry.get("event_type") or entry.get("type") or "")
        if event_type not in PROCESS_SEAL_EVENT_TYPES:
            continue
        seal = _seal_payload(entry)
        if seal is None:
            continue
        app_id = _entry_application_id(entry, seal)
        if not app_id:
            continue
        seq = _sequence_no(entry)
        payload = entry.get("payload") if isinstance(entry.get("payload"), Mapping) else {}
        if seq is None and payload:
            seq = _sequence_no(payload)
        stamp = str(
            entry.get("timestamp")
            or payload.get("timestamp")
            or seal.get("sealed_at")
            or ""
        )
        # Higher sequence wins. For equal (or missing) sequences the last
        # matching entry wins, the same tie-break used by detail lookup.
        prior_seq = found.get(app_id, {}).get("_seq")
        if prior_seq is not None and (seq is None or seq < prior_seq):
            continue
        row = _summary_from_seal({
            "application_id": app_id,
            "seal": seal,
            "event_type": event_type,
            "source": source,
            "timestamp": stamp,
        })
        for field in ("policy_id", "underwriting_id", "claim_id"):
            row["linked_" + field] = payload.get(field) or entry.get(field)
        subject = seal.get("subject")
        # A broken row may not expose its subject, even to the search filter.
        # Keep only the exclusion decision for the later cross-book merge.
        row["_suspended"] = (
            _is_suspended(entry.get("customer_id") or payload.get("customer_id"))
            or isinstance(subject, Mapping) and _is_suspended(subject.get("customer_id"))
        )
        row["_seq"] = seq
        found[app_id] = row
    return found


def _verify_seal_integrity(seal: Mapping[str, Any]) -> Tuple[bool, str, Optional[str], int]:
    revisions = seal.get("revisions") or []
    if not isinstance(revisions, (list, tuple)):
        return False, _INTEGRITY_ERROR, None, 0
    ok, reason = verify_revisions(revisions)
    head = revisions[-1].get("checksum") if ok and revisions else None
    if ("revision_head" in seal and head != seal["revision_head"]
            or "revision_count" in seal and len(revisions) != seal["revision_count"]):
        ok, reason = False, _INTEGRITY_ERROR
    if any(key in seal for key in ("version", "evidence", "seal_sha256")):
        if (seal.get("version") != 2 or not isinstance(seal.get("evidence"), Mapping)
                or seal.get("seal_sha256") != digest({k: v for k, v in seal.items() if k != "seal_sha256"})):
            ok, reason = False, _INTEGRITY_ERROR
    # Prefer live verification over a stale integrity_ok flag; never repair.
    if seal.get("integrity_ok") is False and ok:
        ok = False
        reason = _INTEGRITY_ERROR
    return ok, reason, head if isinstance(head, str) else None, len(revisions)


def _row_base(**fields: Any) -> Dict[str, Any]:
    row = {
        "application_id": None,
        "kind": None,
        "status": None,
        "source": None,
        "sealed": False,
        "reviewable": False,
        "integrity_ok": None,
        "withheld": False,
        "revision_count": 0,
        "edit_count": 0,
        "revision_head": None,
        "customer_id": None,
        "customer_name": None,
        "customer_email": None,
        "linked_underwriting_id": None,
        "linked_policy_id": None,
        "linked_claim_id": None,
        "has_report": False,
        "report_url": None,
        "created_at": None,
        "updated_at": None,
        "review_url": None,
        "desk_url": None,
        "flags": [],
    }
    row.update(fields)
    return row


def _summary_from_seal(bundle: Mapping[str, Any]) -> Dict[str, Any]:
    seal = bundle.get("seal") or {}
    app_id = str(bundle.get("application_id") or seal.get("application_id") or "")
    event_type = str(bundle.get("event_type") or "")
    kind = "claim" if event_type == "claims_chat.process_sealed" or seal.get("kind") == "claim" else "policy_application"
    ok, reason, head, revision_count = _verify_seal_integrity(seal)
    subject = seal.get("subject") if ok and isinstance(seal.get("subject"), Mapping) else {}
    counts = seal.get("counts") if isinstance(seal.get("counts"), Mapping) else {}
    flags = []
    if not ok:
        flags.append("withheld")
    row = _row_base(
        application_id=app_id,
        kind=kind,
        status=str(seal.get("status") or "submitted"),
        source=str(bundle.get("source") or "ledger"),
        sealed=True,
        reviewable=True,
        integrity_ok=ok,
        withheld=not ok,
        revision_count=revision_count,
        edit_count=int(seal.get("edit_count") or counts.get("total") or 0) if ok else 0,
        revision_head=None if not ok else head,
        customer_id=subject.get("customer_id"),
        customer_name=subject.get("name"),
        customer_email=subject.get("email"),
        created_at=bundle.get("timestamp"),
        updated_at=bundle.get("timestamp") or counts.get("last_edited_at"),
        review_url=f"/chat-process-review.html?id={app_id}" if app_id else None,
        flags=flags,
        integrity_reason="" if ok else (reason or _INTEGRITY_ERROR),
    )
    return row


def _summary_from_live(session_row: Mapping[str, Any], *, kind: str,
                       source: str) -> Dict[str, Any]:
    app_id = str(session_row.get("application_id") or session_row.get("id") or "")
    chain = {key: session_row[key] for key in ("revisions", "revision_head") if key in session_row}
    ok, reason, head, revision_count = _verify_seal_integrity(chain)
    edit_count = edit_counts(chain.get("revisions") or [])["total"] if ok else 0
    flags = ["live_session"]
    if not ok:
        flags.append("withheld")
    status = str(session_row.get("status") or "in_progress")
    if status == "referred_senior_uw":
        flags.append("senior_referral")
    return _row_base(
        application_id=app_id,
        kind=kind,
        status=status,
        source=source,
        sealed=False,
        reviewable=True,
        integrity_ok=ok,
        withheld=not ok,
        revision_count=revision_count,
        edit_count=int(edit_count or 0),
        revision_head=None if not ok else head,
        customer_id=session_row.get("customer_id"),
        customer_name=session_row.get("customer_name") or (session_row.get("contact") or {}).get("name"),
        customer_email=session_row.get("customer_email") or (session_row.get("contact") or {}).get("email"),
        linked_underwriting_id=(session_row.get("senior_referral") or {}).get("underwriting_id") or (
            (session_row.get("submission") or {}).get("underwriting_id")
        ),
        linked_policy_id=((session_row.get("submission") or {}).get("policy_id")
                          or session_row.get("policy_id") or (session_row.get("facts") or {}).get("policy_id")),
        linked_claim_id=session_row.get("claim_id") or (session_row.get("submission") or {}).get("claim_id"),
        created_at=session_row.get("created_at") or session_row.get("created_date"),
        updated_at=session_row.get("updated_at") or session_row.get("created_at") or session_row.get("created_date"),
        review_url=f"/chat-process-review.html?id={app_id}" if app_id else None,
        flags=flags,
        integrity_reason="" if ok else (reason or _INTEGRITY_ERROR),
    )


def _attach_book_links(rows: Mapping[str, Dict[str, Any]], books: Mapping[str, Any]) -> None:
    """Join the catalog against each pointer book once, before filtering and paging."""
    applications = books.get("applications") or {}
    claims = books.get("claims") or {}
    for uw_id, app in list(applications.items()):
        if not isinstance(app, dict):
            continue
        row = rows.get(str(app.get("chat_application_id") or "")) or rows.get(str(uw_id))
        if row and _is_suspended(app.get("customer_id")):
            row["_suspended"] = True
        if not row or row.get("has_report") or row.get("withheld"):
            continue
        row["linked_underwriting_id"] = row.get("linked_underwriting_id") or uw_id
        row["linked_policy_id"] = row.get("linked_policy_id") or app.get("policy_id")
        row["has_report"] = True
        row["report_url"] = f"/risk-assessment-viewer.html?id={uw_id}"
        if not row.get("customer_name"):
            row["customer_name"] = app.get("customer_name")
        if not row.get("customer_email"):
            row["customer_email"] = app.get("customer_email")
        if not row.get("customer_id"):
            row["customer_id"] = app.get("customer_id")
    for claim_id, claim in list(claims.items()):
        if not isinstance(claim, dict):
            continue
        row = rows.get(str(claim.get("claims_chat_id") or ""))
        if row and _is_suspended(claim.get("customer_id")):
            row["_suspended"] = True
        if not row or row.get("withheld"):
            continue
        row["linked_claim_id"] = row.get("linked_claim_id") or claim_id
        row["linked_policy_id"] = row.get("linked_policy_id") or claim.get("policy_id")
        if not row.get("customer_id"):
            row["customer_id"] = claim.get("customer_id")


def _pointer_rows(books: Mapping[str, Any], known: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """UW / claim rows that name a chat id with no live session or seal yet."""
    rows: List[Dict[str, Any]] = []
    applications = books.get("applications") or {}
    claims = books.get("claims") or {}
    for uw_id, app in list(applications.items()):
        if not isinstance(app, dict):
            continue
        chat_id = str(app.get("chat_application_id") or "").strip()
        if not chat_id or chat_id in known:
            continue
        if _is_suspended(app.get("customer_id")):
            continue
        flags = ["pointer_without_seal"]
        if str(app.get("source") or "") == "chat_adl_referral":
            flags.append("adl_referral")
        rows.append(_row_base(
            application_id=chat_id,
            kind="policy_application",
            status=str(app.get("status") or "referred"),
            source="underwriting_pointer",
            sealed=False,
            reviewable=False,
            integrity_ok=None,
            withheld=False,
            customer_id=app.get("customer_id"),
            customer_name=app.get("customer_name"),
            customer_email=app.get("customer_email"),
            linked_underwriting_id=uw_id,
            linked_policy_id=app.get("policy_id"),
            has_report=True,
            report_url=f"/risk-assessment-viewer.html?id={uw_id}",
            created_at=app.get("created_date") or app.get("submitted_date"),
            updated_at=app.get("updated_date") or app.get("submitted_date") or app.get("created_date"),
            review_url=f"/chat-process-review.html?id={chat_id}",
            desk_url="/underwriter-dashboard.html",
            flags=flags,
            note="Chat session and seal are gone; open the linked risk report or underwriting file.",
        ))
    for claim_id, claim in list(claims.items()):
        if not isinstance(claim, dict):
            continue
        chat_id = str(claim.get("claims_chat_id") or "").strip()
        if not chat_id or chat_id in known:
            continue
        if _is_suspended(claim.get("customer_id")):
            continue
        rows.append(_row_base(
            application_id=chat_id,
            kind="claim",
            status=str(claim.get("status") or "filed"),
            source="claim_pointer",
            sealed=False,
            reviewable=False,
            integrity_ok=None,
            withheld=False,
            customer_id=claim.get("customer_id"),
            customer_name=claim.get("customer_name") or claim.get("claimant_name"),
            customer_email=claim.get("customer_email") or claim.get("email"),
            linked_claim_id=claim_id,
            linked_policy_id=claim.get("policy_id"),
            created_at=claim.get("created_date") or claim.get("filed_date"),
            updated_at=claim.get("updated_date") or claim.get("created_date"),
            review_url=f"/chat-process-review.html?id={chat_id}",
            desk_url="/claims-adjuster-dashboard.html",
            flags=["pointer_without_seal"],
            note="Claim chat seal was not found; the claim row still names this chat id.",
        ))
    return rows


def _inquiry_rows() -> List[Dict[str, Any]]:
    try:
        from services.referral_reward_service import list_requests
        requests = list_requests()
    except Exception as exc:
        logger.warning("Process review inquiry catalog failed: %s", type(exc).__name__)
        return []
    rows: List[Dict[str, Any]] = []
    for item in requests or []:
        if not isinstance(item, dict):
            continue
        if _is_suspended(item.get("customer_id")):
            continue
        req_id = str(item.get("id") or "")
        rows.append(_row_base(
            application_id=req_id,
            kind="professional_inquiry",
            status=str(item.get("status") or "open"),
            source="referral_request",
            sealed=False,
            reviewable=False,
            integrity_ok=None,
            customer_id=item.get("customer_id"),
            customer_name=item.get("applicant_name") or item.get("company_name"),
            customer_email=None,
            created_at=item.get("created_at"),
            updated_at=item.get("updated_at") or item.get("created_at"),
            desk_url=f"/professional-inquiry-chat.html?r={req_id}" if req_id else "/customer-management.html",
            flags=["professional_inquiry"],
            note="Professional role inquiry — separate from answer-chain process review.",
            requested_role=item.get("requested_role"),
        ))
    return rows


def _catalog_health(items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    health = {
        "live_apply_sessions": 0,
        "live_claims_sessions": 0,
        "sealed_apply": 0,
        "sealed_claims": 0,
        "pointers_without_seal": 0,
        "withheld": 0,
        "professional_inquiries": 0,
        "reviewable": 0,
        "with_risk_report": 0,
        "total": len(items),
    }
    by_status: Dict[str, int] = {}
    by_kind: Dict[str, int] = {}
    for item in items:
        kind = str(item.get("kind") or "other")
        status = str(item.get("status") or "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        by_status[status] = by_status.get(status, 0) + 1
        if item.get("reviewable"):
            health["reviewable"] += 1
        if item.get("withheld"):
            health["withheld"] += 1
        if item.get("has_report") or item.get("report_url"):
            health["with_risk_report"] += 1
        source = str(item.get("source") or "")
        if source in ("session", "apply_chat", "funnel") and kind == "policy_application":
            health["live_apply_sessions"] += 1
        elif source in ("session", "claims_chat") and kind == "claim":
            health["live_claims_sessions"] += 1
        if item.get("sealed") and kind == "policy_application":
            health["sealed_apply"] += 1
        if item.get("sealed") and kind == "claim":
            health["sealed_claims"] += 1
        if "pointer_without_seal" in (item.get("flags") or []):
            health["pointers_without_seal"] += 1
        if kind == "professional_inquiry":
            health["professional_inquiries"] += 1
    return {
        **health,
        "by_kind": by_kind,
        "by_status": by_status,
        "integrity": {
            "intact": sum(1 for i in items if i.get("integrity_ok") is True),
            "withheld": health["withheld"],
            "unsealed_pointers": health["pointers_without_seal"],
            "unknown": sum(1 for i in items if i.get("integrity_ok") is None),
        },
    }


def build_process_review_catalog(
    *,
    page: int = 1,
    page_size: int = _CATALOG_PAGE_DEFAULT,
    kind: Optional[str] = None,
    q: Optional[str] = None,
    filter_flag: Optional[str] = None,
    memory_entries: Optional[Sequence[Mapping[str, Any]]] = None,
    db_entries: Optional[Sequence[Mapping[str, Any]]] = None,
    include_inquiries: bool = True,
) -> Dict[str, Any]:
    """Read-only roster of every chat staff can open or must chase.

    Merge order (first wins per ``application_id``): live sessions, ledger
    seals (memory then database), underwriting/claim pointers without a seal,
    then professional inquiries (separate ids). Never writes a store, never
    repairs a checksum, never copies database seals into the memory ledger.
    """
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or _CATALOG_PAGE_DEFAULT), _CATALOG_PAGE_MAX))
    # The catalog needs just the two pointer books. DatabaseDict.items()
    # snapshots the book in bulk; dict(store) would re-read every id.
    try:
        from web_portal import server as portal
    except ImportError:
        import server as portal  # type: ignore
    books = {
        "applications": dict(portal.UNDERWRITING_APPLICATIONS.items()),
        "claims": dict(portal.CLAIMS.items()),
    }
    merged: Dict[str, Dict[str, Any]] = {}

    # 1) Read only list fields under the session lock. Intake catalogs omit
    # filed chats by design; the review roster includes them.
    from services.chat_application_service import get_chat_application_service
    from services.claims_chat_service import get_claims_chat_service
    for service, live_kind, source in (
        (get_chat_application_service(), "policy_application", "session"),
        (get_claims_chat_service(), "claim", "claims_chat"),
    ):
        with service._lock:
            for session in service._sessions.values():
                row = _summary_from_live(session, kind=live_kind, source=source)
                if row["application_id"]:
                    merged.setdefault(row["application_id"], row)

    # 2) Seals from memory ledger, then database (DB fills gaps only)
    memory = list(memory_entries) if memory_entries is not None else memory_ledger_entries()
    seal_map = _latest_seal_summaries(memory, source="ledger")
    db_rows = db_entries if db_entries is not None else database_process_seal_entries()
    for app_id, summary in _latest_seal_summaries(db_rows, source="database").items():
        seal_map.setdefault(app_id, summary)

    for app_id, summary in seal_map.items():
        if app_id in merged:
            # Enrich live row with seal metadata; do not drop the live view.
            live = merged[app_id]
            live["sealed"] = True
            live["withheld"] |= summary["withheld"]
            live["_suspended"] = summary["_suspended"]
            for field in ("linked_policy_id", "linked_underwriting_id", "linked_claim_id", "customer_id"):
                live[field] = live[field] or summary[field]
        else:
            merged[app_id] = summary
    _attach_book_links(merged, books)

    # 3) Pointers without seal/session
    for row in _pointer_rows(books, merged):
        merged[str(row["application_id"])] = row

    items = []
    for row in merged.values():
        if row.get("_suspended") or _is_suspended(row.get("customer_id")):
            continue
        if row.get("withheld"):
            # Keep the trace and the warning, not personal or linked-record
            # metadata (including indirect matches through the search filter).
            row = _row_base(
                application_id=row["application_id"], kind=row["kind"], source=row["source"],
                sealed=row["sealed"], status="withheld", withheld=True, integrity_ok=False,
                integrity_reason=_INTEGRITY_ERROR, flags=["withheld"], updated_at=row["updated_at"],
            )
        items.append(row)
    if include_inquiries:
        items.extend(_inquiry_rows())

    kind_filter = str(kind or "").strip().lower()
    flag_filter = str(filter_flag or "").strip().lower()
    query = str(q or "").strip().lower()

    def _match(item: Mapping[str, Any]) -> bool:
        if kind_filter and kind_filter not in ("all", "*"):
            if kind_filter in ("policy", "apply", "policy_application"):
                if item.get("kind") != "policy_application":
                    return False
            elif kind_filter in ("claim", "claims"):
                if item.get("kind") != "claim":
                    return False
            elif kind_filter in ("inquiry", "professional", "professional_inquiry"):
                if item.get("kind") != "professional_inquiry":
                    return False
            elif item.get("kind") != kind_filter:
                return False
        if flag_filter in ("withheld", "broken"):
            if not item.get("withheld"):
                return False
        elif flag_filter in ("unsealed", "pointer", "pointers_without_seal"):
            if "pointer_without_seal" not in (item.get("flags") or []):
                return False
        elif flag_filter in ("sealed",):
            if not item.get("sealed"):
                return False
        elif flag_filter in ("reviewable", "openable"):
            if not item.get("reviewable"):
                return False
        elif flag_filter in ("report", "reports", "risk"):
            if not (item.get("has_report") or item.get("report_url")):
                return False
        if query:
            hay = " ".join([
                str(item.get("application_id") or ""),
                str(item.get("customer_name") or ""),
                str(item.get("customer_email") or ""),
                str(item.get("customer_id") or ""),
                str(item.get("linked_policy_id") or ""),
                str(item.get("linked_underwriting_id") or ""),
                str(item.get("linked_claim_id") or ""),
                str(item.get("status") or ""),
            ]).lower()
            if query not in hay:
                return False
        return True

    filtered = [item for item in items if _match(item)]
    filtered.sort(
        key=lambda item: (str(item.get("updated_at") or item.get("created_at") or ""),
                          str(item.get("application_id") or "")),
        reverse=True,
    )
    total = len(filtered)
    start = (page - 1) * page_size
    page_items = filtered[start:start + page_size]
    # Strip internal scratch keys before return
    clean = []
    for item in page_items:
        row = {k: v for k, v in item.items() if not str(k).startswith("_")}
        clean.append(row)
    health = _catalog_health(filtered)
    return {
        "items": clean,
        "page": page,
        "page_size": page_size,
        "total": total,
        "health": health,
        "report": {
            "title": "Chat process review health",
            "summary": (
                f"{health['reviewable']} reviewable · "
                f"{health['integrity']['intact']} intact · "
                f"{health['withheld']} withheld · "
                f"{health['pointers_without_seal']} missing seals · "
                f"{health['with_risk_report']} with risk report"
            ),
            "integrity": health["integrity"],
            "by_kind": health["by_kind"],
            "by_status": health["by_status"],
        },
        "controls": {
            "kind": kind_filter or "all",
            "q": query or None,
            "filter": flag_filter or None,
        },
    }


def serve_process_review_catalog(session: Optional[Mapping[str, Any]],
                                 query: Optional[Mapping[str, Any]] = None,
                                 ) -> Tuple[int, Dict[str, Any]]:
    """Staff-only catalog endpoint body. Read-only."""
    role = str((session or {}).get("role") or "").lower()
    if role not in PROCESS_REVIEW_ROLES:
        return 403, {"error": "Staff access required"}

    def _qp(name: str, default: Any = None) -> Any:
        if not query:
            return default
        value = query.get(name, default)
        if isinstance(value, list):
            return value[0] if value else default
        return value

    try:
        page = int(_qp("page", 1) or 1)
    except (TypeError, ValueError):
        return 400, {"error": "page must be an integer"}
    try:
        page_size = int(_qp("page_size", _CATALOG_PAGE_DEFAULT) or _CATALOG_PAGE_DEFAULT)
    except (TypeError, ValueError):
        return 400, {"error": "page_size must be an integer"}
    include_inquiries = str(_qp("inquiries", "1") or "1").lower() not in ("0", "false", "no")
    try:
        catalog = build_process_review_catalog(
            page=page,
            page_size=page_size,
            kind=_qp("kind"),
            q=_qp("q"),
            filter_flag=_qp("filter"),
            include_inquiries=include_inquiries,
        )
    except _CatalogUnavailable as exc:
        return 503, {"error": str(exc)}
    catalog["viewer_role"] = role
    catalog["secret"] = True
    return 200, catalog
