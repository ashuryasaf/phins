"""The medical portfolio: one report assembled from a customer's uploaded documents.

Every line of the report points at the line of the document it was read from.
The report is a pure function of the documents, the customer's identity on
record, and the reader, extractor and vocabulary versions: the same inputs
give the same ``report_sha256``.

What the report does not do:

- It gives no risk score and decides nothing.
- It does not resolve a disagreement between documents. Both values are
  listed with their sources.
- It does not use a document whose stored bytes no longer match their
  checksum, and it does not take facts on trust from a document that names
  someone else.
- It writes nothing. Persisting facts and reports is units U2, U5 and U6 of
  the plan in ``docs/plans/2026-12-10-customer-data-vault-assessment-pipeline.md``.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from services.phins_document import render_phins_document
from services.vault import medical_extract, medical_vocab, reading
from services.vault.medical_extract import DocumentExtraction, Fact
from services.vault.reading import DocumentReading

REPORT_KIND = "medical_portfolio"
REPORT_VERSION = "3"
MAX_DOCUMENTS = 200

ACCEPTED = "accepted"
REVIEW = "review"

_HEBREW = re.compile("[\u05d0-\u05ea]")
_NAME_TOKEN = re.compile("[A-Za-z\u05d0-\u05ea]{2,}")


@dataclass
class AssessedDocument:
    record: Dict[str, Any]
    integrity: str = "verified"
    used: bool = False
    reason: str = ""
    reading: Optional[DocumentReading] = None
    extraction: Optional[DocumentExtraction] = None
    owner: Dict[str, Any] = field(default_factory=dict)

    @property
    def document_id(self) -> str:
        return str(self.record.get("id") or self.record.get("document_id") or "")

    @property
    def file_name(self) -> str:
        return str(self.record.get("original_file_name") or self.record.get("file_name") or "")


# ── Whose document is it ──────────────────────────────────────────────────────

def _customer_name(customer: Dict[str, Any]) -> str:
    joined = " ".join(str(customer.get(part) or "") for part in ("first_name", "last_name")).strip()
    return str(customer.get("name") or customer.get("full_name") or joined or "").strip()


def _customer_birth(customer: Dict[str, Any]) -> str:
    raw = str(customer.get("date_of_birth") or customer.get("dob") or "")[:10]
    return raw if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) else ""


def _name_tokens(name: str) -> Tuple[str, set]:
    script = "hebrew" if _HEBREW.search(name or "") else "latin"
    return script, {token.lower() for token in _NAME_TOKEN.findall(name or "")}


def check_owner(patient: Dict[str, Any], customer: Dict[str, Any]) -> Dict[str, Any]:
    """Compare the person a document names with the customer on record.

    ``held`` is any identifier that disagrees. ``confirmed`` needs none that
    disagrees and either the ID number, or the name together with the date of
    birth. A name alone or a date of birth alone can belong to someone else, so
    that document is ``unconfirmed``, as is one that gives nothing to compare.
    """
    from services import customer_identity_service as identity

    agrees: List[str] = []
    disagrees: List[str] = []
    notes: List[str] = []
    id_agrees = name_agrees = birth_agrees = False

    digits = str(patient.get("id_digits") or "")
    if digits:
        ending = f"ends {digits[-4:]}"
        try:
            verdict = identity.matches(customer, digits)
        except Exception:
            verdict = None
        if verdict is True:
            id_agrees = True
            agrees.append(f"the ID number on the document ({ending}) is the customer's ID on record")
        elif verdict is None:
            notes.append(f"the customer has no ID on record, so the printed ID ({ending}) was not compared")
        elif patient.get("id_check_digit_ok"):
            disagrees.append(f"the ID number on the document ({ending}) is not the customer's ID on record")
        else:
            notes.append(f"the printed ID ({ending}) fails its check digit, so it was probably misread and was not compared")

    printed_name, on_record = str(patient.get("name") or ""), _customer_name(customer)
    if printed_name and on_record:
        printed_script, printed_tokens = _name_tokens(printed_name)
        record_script, record_tokens = _name_tokens(on_record)
        if printed_script != record_script:
            notes.append("the name is printed in a different script from the name on record and was not compared")
        elif printed_tokens and record_tokens:
            shared = printed_tokens & record_tokens
            if len(shared) >= 2 or shared == printed_tokens or shared == record_tokens:
                name_agrees = True
                agrees.append("the patient name is the customer's name on record")
            elif not shared:
                disagrees.append("the patient name on the document is not the customer's name on record")
            else:
                notes.append("the patient name only partly matches the name on record")

    printed_birth, birth_on_record = str(patient.get("date_of_birth") or ""), _customer_birth(customer)
    if printed_birth and birth_on_record:
        if printed_birth == birth_on_record:
            birth_agrees = True
            agrees.append("the date of birth is the customer's date of birth on record")
        else:
            disagrees.append("the date of birth on the document is not the customer's date of birth on record")

    if disagrees:
        status = "held"
    elif id_agrees or (name_agrees and birth_agrees):
        status = "confirmed"
    else:
        status = "unconfirmed"
        if name_agrees or birth_agrees:
            notes.append(
                "a name alone or a date of birth alone can belong to another person; the document is tied to the "
                "customer by the ID number, or by the name together with the date of birth")
        elif not (digits or printed_name or printed_birth):
            notes.append("the document does not name a patient")
    return {"status": status, "agrees": agrees, "disagrees": disagrees, "notes": notes}


# ── Reading and extracting the stored documents ───────────────────────────────

def assess_document(record: Dict[str, Any], customer: Dict[str, Any], document_service: Any) -> AssessedDocument:
    """Read one stored document and extract it. ``record`` is ``get_document(..., include_data=True)``."""
    meta = {key: value for key, value in record.items() if key not in ("data", "data_encoding", "extracted_text")}
    assessed = AssessedDocument(record=meta)
    if record.get("integrity_warning"):
        assessed.integrity = "mismatch"
        assessed.reason = "the stored file no longer matches the checksum recorded at upload; it is withheld"
        return assessed
    try:
        raw = base64.b64decode(record.get("data") or "")
    except Exception:
        raw = b""
    if not raw:
        assessed.integrity = "missing"
        assessed.reason = "the stored file could not be read back; it is withheld"
        return assessed
    if hashlib.sha256(raw).hexdigest() != str(record.get("sha256_checksum") or ""):
        assessed.integrity = "mismatch"
        assessed.reason = "the stored file no longer matches the checksum recorded at upload; it is withheld"
        return assessed

    assessed.reading = reading.read_document(record, raw, document_service)
    if assessed.reading.unreadable:
        assessed.reason = "not read: " + assessed.reading.unreadable
        return assessed
    assessed.extraction = medical_extract.extract(assessed.reading)
    if assessed.extraction.document_type == "not_medical":
        assessed.reason = "not a medical document (" + assessed.extraction.type_evidence + ")"
        return assessed
    assessed.owner = check_owner(assessed.extraction.patient, customer)
    assessed.extraction.patient.pop("id_digits", None)
    assessed.used = True
    return assessed


def assess_customer_documents(customer_id: str, customer: Dict[str, Any],
                              document_service: Any) -> Tuple[List[AssessedDocument], int]:
    """The customer's documents as read, and how many more are stored that this report did not read.

    One report reads at most ``MAX_DOCUMENTS``. The rest are counted, never
    passed over in silence: ``build_report`` states the number.
    """
    listing = document_service.list_documents(
        customer_id=customer_id, page=1, page_size=MAX_DOCUMENTS, exclude_personal_mislaka=True)
    items = listing.get("items") or []
    try:
        stored = int(listing.get("total") or 0)
    except (TypeError, ValueError):
        stored = 0
    not_read = max(stored - len(items), 0)
    assessed = []
    for item in items:
        document_id = str(item.get("id") or item.get("document_id") or "")
        if not document_id or str(item.get("customer_id") or customer_id) != customer_id:
            continue
        record = document_service.get_document(document_id, include_data=True)
        if record:
            assessed.append(assess_document(record, customer, document_service))
    assessed.sort(key=lambda doc: (str(doc.record.get("sha256_checksum") or ""), doc.document_id))
    return assessed, not_read


# ── Deciding what is accepted ─────────────────────────────────────────────────

def _source_key(document: AssessedDocument) -> str:
    """Two files of the same kind, date and patient are one source (a PDF and its scan)."""
    extraction = document.extraction
    if extraction and extraction.document_date:
        return "|".join((extraction.document_type, extraction.document_date, str(extraction.patient.get("id_last4") or "")))
    return "sha:" + str(document.record.get("sha256_checksum") or document.document_id)


def _said(fact: Fact) -> Tuple[str, str, str, str]:
    assertion = "negated" if fact.assertion == "negated" else "stated"
    return fact.kind, fact.key, fact.subject, assertion


def _decide(documents: List[AssessedDocument]) -> List[Dict[str, Any]]:
    """Each fact of the used documents with ``status`` and, for review, the reasons."""
    sources: Dict[Tuple[str, str, str, str], set] = {}
    for document in documents:
        if not document.used or document.owner.get("status") != "confirmed":
            continue
        for fact in document.extraction.facts:
            if not fact.problems:
                sources.setdefault(_said(fact), set()).add(_source_key(document))

    decided = []
    for document in documents:
        owner = document.owner.get("status")
        # A document that names someone else gives the customer's report nothing, not even a line for review.
        if not document.used or owner == "held":
            continue
        for fact in document.extraction.facts:
            reasons: List[str] = []
            if owner == "unconfirmed":
                reasons.append("the document could not be tied to the customer")
            reasons.extend(fact.problems)
            if not reasons and fact.basis not in medical_extract.LABELLED and len(sources.get(_said(fact), ())) < 2:
                reasons.append("read from a sentence in one document and not confirmed by a second document")
            decided.append({
                "fact": fact, "document": document, "status": REVIEW if reasons else ACCEPTED, "reasons": reasons,
            })
    return decided


# ── Assembling the sections ───────────────────────────────────────────────────

class _Evidence:
    """Numbered source lines, shared by every section."""

    def __init__(self) -> None:
        self.rows: List[Dict[str, Any]] = []
        self._refs: Dict[Tuple[str, int], str] = {}

    def ref(self, entry: Dict[str, Any]) -> str:
        fact, document = entry["fact"], entry["document"]
        key = (fact.document_id, fact.line)
        if key not in self._refs:
            self._refs[key] = f"E{len(self.rows) + 1}"
            self.rows.append({
                "ref": self._refs[key], "document_id": fact.document_id, "file_name": document.file_name,
                "page": fact.page, "line": fact.line, "quote": fact.snippet,
                "read_by": document.reading.method if document.reading else "",
            })
        return self._refs[key]


def _groups(entries: Iterable[Dict[str, Any]], key: Callable[[Dict[str, Any]], Any]) -> List[List[Dict[str, Any]]]:
    grouped: Dict[Any, List[Dict[str, Any]]] = {}
    for entry in entries:
        grouped.setdefault(key(entry), []).append(entry)
    return [grouped[group_key] for group_key in sorted(grouped, key=str)]


def _status(group: List[Dict[str, Any]]) -> Tuple[str, List[str]]:
    if any(entry["status"] == ACCEPTED for entry in group):
        return ACCEPTED, []
    reasons: List[str] = []
    for entry in group:
        for reason in entry["reasons"]:
            if reason not in reasons:
                reasons.append(reason)
    return REVIEW, reasons


def _dates(group: List[Dict[str, Any]]) -> List[str]:
    return sorted({str(entry["fact"].value.get("date") or "") for entry in group} - {""})


def _source_count(group: List[Dict[str, Any]]) -> int:
    return len({_source_key(entry["document"]) for entry in group})


def _base(group: List[Dict[str, Any]], evidence: _Evidence) -> Dict[str, Any]:
    status, reasons = _status(group)
    dates = _dates(group)
    return {
        "status": status, "reasons": reasons,
        "evidence": [evidence.ref(entry) for entry in group],
        "sources": _source_count(group),
        "first_documented": dates[0] if dates else "", "last_documented": dates[-1] if dates else "",
    }


def _unique(values: Iterable[Any]) -> List[Any]:
    seen: List[Any] = []
    for value in values:
        if value not in ("", None) and value not in seen:
            seen.append(value)
    return seen


def _condition_item(group: List[Dict[str, Any]], evidence: _Evidence) -> Dict[str, Any]:
    facts = [entry["fact"] for entry in group]
    # The group is one condition (see ``_condition_key``), so the name and the code are of the same thing.
    printed_codes = sorted({fact.code for fact in facts if fact.value.get("code_source") == "printed on the document"})
    concept = next((fact.value.get("concept") for fact in facts if fact.value.get("concept")), "")
    concept_code = next((fact.value.get("concept_code") for fact in facts if fact.value.get("concept_code")), "")
    notes = [f"a code is printed but could not be read ({fact.value['printed_code_unreadable']})"
             for fact in facts if fact.value.get("printed_code_unreadable")]
    if len(printed_codes) == 1:
        code, source = printed_codes[0], "printed on the document"
    else:
        code, source = concept_code, "vocabulary" if concept_code else "none"
        if printed_codes:
            notes.append("the documents print different codes for this condition: " + ", ".join(printed_codes))
    item = _base(group, evidence)
    item.update({
        "name": concept or facts[0].name,
        "as_printed": _unique(fact.value.get("as_printed") or fact.name for fact in facts),
        "code": code,
        "codes_printed": printed_codes,
        "code_system": "ICD-10" if code else "",
        "code_source": source,
        "symptom": all(fact.value.get("symptom") for fact in facts),
        "history_only": all(fact.assertion == "historical" for fact in facts),
        "notes": _unique(notes),
    })
    return item


def _dose_text(value: Dict[str, Any]) -> str:
    if value.get("dose") is None:
        return ""
    amount = value["dose"]
    if isinstance(amount, float) and amount.is_integer():
        amount = int(amount)
    return " ".join(part for part in (f"{amount} {value.get('dose_unit', '')}".strip(), value.get("frequency") or "") if part)


def _number_text(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def build_report(customer_id: str, customer: Dict[str, Any], documents: List[AssessedDocument],
                 generated_at: Optional[str] = None, documents_not_read: int = 0) -> Dict[str, Any]:
    """Assemble the report from assessed documents. Pure: no reads, no writes.

    ``documents_not_read`` is the number of the customer's stored documents that
    were not given to this report; it is stated in the summary and for review.
    """
    from services import customer_identity_service as identity

    # The store's listing order is not part of the input: the same documents
    # give the same report and the same checksum whatever order they arrive in.
    documents = sorted(documents, key=lambda document: (
        (document.extraction.document_date or "") if document.extraction else "",
        document.file_name, document.document_id,
    ))
    decided = _decide(documents)
    evidence = _Evidence()
    contradictions: List[Dict[str, Any]] = []

    def of(kind: str, test: Callable[[Fact], bool] = lambda fact: True) -> List[Dict[str, Any]]:
        return [entry for entry in decided if entry["fact"].kind == kind and test(entry["fact"])]

    def disagree(section: str, item: str, values: List[Tuple[str, List[Dict[str, Any]]]], when: str = "") -> None:
        contradictions.append({
            "section": section, "item": item, "date": when,
            "values": [{"value": text, "evidence": [evidence.ref(entry) for entry in group]} for text, group in values],
        })

    # Conditions: the customer's own, the denied ones, and the family's.
    own = of("condition", lambda fact: fact.subject == "customer" and fact.assertion != "negated")
    denied = of("condition", lambda fact: fact.subject == "customer" and fact.assertion == "negated")
    family = of("condition", lambda fact: fact.subject != "customer")
    problems = [_condition_item(group, evidence) for group in _groups(own, lambda entry: entry["fact"].key)]
    negatives = [_condition_item(group, evidence) for group in _groups(denied, lambda entry: entry["fact"].key)]
    stated_keys = {entry["fact"].key: entry for entry in own}
    for group in _groups(denied, lambda entry: entry["fact"].key):
        key = group[0]["fact"].key
        if key in stated_keys:
            affirmed = [entry for entry in own if entry["fact"].key == key]
            disagree("Conditions", _condition_item(group, evidence)["name"], [("stated", affirmed), ("denied", group)])
    family_history = []
    for group in _groups(family, lambda entry: (entry["fact"].subject, entry["fact"].key, entry["fact"].assertion)):
        item = _condition_item(group, evidence)
        fact = group[0]["fact"]
        item.update({
            "relative": fact.subject.split(":", 1)[1],
            "denied": fact.assertion == "negated",
            "age": next((entry["fact"].value.get("age") for entry in group if entry["fact"].value.get("age")), None),
            "died": any(entry["fact"].value.get("died") for entry in group),
        })
        family_history.append(item)

    medications = []
    for group in _groups(of("medication"), lambda entry: entry["fact"].key):
        fact = group[0]["fact"]
        item = _base(group, evidence)
        by_date = sorted(group, key=lambda entry: str(entry["fact"].value.get("date") or ""))
        latest = by_date[-1]["fact"].value
        item.update({
            "name": fact.name, "code": fact.code, "code_system": fact.code_system,
            "as_printed": _unique(entry["fact"].value.get("as_printed") for entry in group),
            "dose": _dose_text(latest),
            "doses": _unique(_dose_text(entry["fact"].value) for entry in by_date),
        })
        medications.append(item)
        for same_day in _groups(group, lambda entry: str(entry["fact"].value.get("date") or "")):
            doses = _groups([entry for entry in same_day if entry["fact"].value.get("dose") is not None],
                            lambda entry: (entry["fact"].value.get("dose"), entry["fact"].value.get("dose_unit")))
            if len(doses) > 1:
                disagree("Medications", fact.name, [(_dose_text(g[0]["fact"].value), g) for g in doses],
                         str(same_day[0]["fact"].value.get("date") or ""))

    def measured(kind: str, section: str, text: Callable[[Dict[str, Any]], str]) -> List[Dict[str, Any]]:
        items = []
        for group in _groups(of(kind), lambda entry: entry["fact"].key):
            fact = group[0]["fact"]
            item = _base(group, evidence)
            results = []
            for same in _groups(group, lambda entry: (str(entry["fact"].value.get("date") or ""), text(entry["fact"].value))):
                value = same[0]["fact"].value
                status, reasons = _status(same)
                results.append({
                    "date": str(value.get("date") or ""), "text": text(value), "value": value.get("value"),
                    "unit": value.get("unit", ""), "reference": (value.get("reference") or {}).get("text", ""),
                    "flag": value.get("flag", ""), "status": status, "reasons": reasons,
                    "note": value.get("unit_note", ""),
                    "evidence": [evidence.ref(entry) for entry in same],
                })
            results.sort(key=lambda row: (row["date"], row["text"]))
            item.update({"name": fact.name, "code": fact.code, "code_system": fact.code_system,
                         "uncoded": bool(fact.value.get("uncoded")), "results": results, "latest": results[-1]})
            items.append(item)
            for same_day in _groups(group, lambda entry: str(entry["fact"].value.get("date") or "")):
                values = _groups(same_day, lambda entry: text(entry["fact"].value))
                if len(values) > 1:
                    disagree(section, fact.name, [(text(g[0]["fact"].value), g) for g in values],
                             str(same_day[0]["fact"].value.get("date") or ""))
        return items

    labs = measured("lab", "Laboratory results",
                    lambda value: f"{_number_text(value.get('value'))} {value.get('unit', '')}".strip().replace(" %", "%"))
    vitals = measured("vital", "Measurements", lambda value: str(value.get("text") or ""))

    procedures = []
    for group in _groups(of("procedure"), lambda entry: entry["fact"].key):
        item = _base(group, evidence)
        years = _unique(entry["fact"].value.get("year") for entry in group)
        item.update({"name": group[0]["fact"].name, "year": years[0] if len(years) == 1 else None, "years": years})
        procedures.append(item)
        if len(years) > 1:
            disagree("Procedures", group[0]["fact"].name,
                     [(str(year), [e for e in group if e["fact"].value.get("year") == year]) for year in years])

    lifestyle = []
    for group in _groups(of("lifestyle"), lambda entry: entry["fact"].key):
        by_date = sorted(group, key=lambda entry: str(entry["fact"].value.get("date") or ""))
        latest = by_date[-1]["fact"].value
        item = _base(group, evidence)
        details = [latest.get("status", "")]
        if latest.get("quit_year"):
            details.append(f"stopped in {latest['quit_year']}")
        pack_years = next((e["fact"].value.get("pack_years") for e in reversed(by_date) if e["fact"].value.get("pack_years")), None)
        if pack_years:
            details.append(f"{pack_years} pack-years")
        item.update({"name": group[0]["fact"].name, "text": ", ".join(part for part in details if part)})
        lifestyle.append(item)
        if group[0]["fact"].key == "smoking":
            for same_day in _groups(group, lambda entry: str(entry["fact"].value.get("date") or "")):
                statuses = _groups(same_day, lambda entry: entry["fact"].value.get("status"))
                if len(statuses) > 1:
                    disagree("Lifestyle", "Smoking", [(g[0]["fact"].value.get("status"), g) for g in statuses],
                             str(same_day[0]["fact"].value.get("date") or ""))

    allergies = []
    for group in _groups(of("allergy"), lambda entry: entry["fact"].key):
        item = _base(group, evidence)
        item.update({"name": group[0]["fact"].name, "none_known": group[0]["fact"].assertion == "negated",
                     "reaction": next((e["fact"].value.get("reaction") for e in group if e["fact"].value.get("reaction")), "")})
        allergies.append(item)
    named = [entry for entry in of("allergy") if entry["fact"].assertion != "negated"]
    none_known = [entry for entry in of("allergy") if entry["fact"].assertion == "negated"]
    if named and none_known:
        disagree("Allergies", "Allergies", [("an allergy is named", named), ("no known allergies", none_known)])

    functional = []
    for group in _groups(of("functional"), lambda entry: entry["fact"].key):
        item = _base(group, evidence)
        value = sorted(group, key=lambda entry: str(entry["fact"].value.get("date") or ""))[-1]["fact"].value
        item.update({"name": group[0]["fact"].name, "text": value.get("text", ""), "authority": value.get("authority", "")})
        functional.append(item)

    sections = [
        ("Conditions", problems), ("Negative findings", negatives), ("Family history", family_history),
        ("Medications", medications), ("Laboratory results", labs), ("Measurements", vitals),
        ("Procedures", procedures), ("Lifestyle", lifestyle), ("Allergies", allergies), ("Functional status", functional),
    ]
    for_review = [
        {"section": "Documents", "item": document.file_name, "evidence": [],
         "reasons": [f"held with its {len(document.extraction.facts)} facts, which are not in this report: "
                     + "; ".join(document.owner.get("disagrees") or [])]}
        for document in documents if document.used and document.owner.get("status") == "held"
    ]
    for_review += [
        {"section": "Documents", "item": document.file_name, "evidence": [],
         "reasons": ["part of this file was not read: " + document.reading.note]}
        for document in documents if document.used and document.reading and document.reading.note
    ]
    if documents_not_read:
        for_review.insert(0, {
            "section": "Documents", "item": f"{documents_not_read} more stored documents", "evidence": [],
            "reasons": [f"one report reads {MAX_DOCUMENTS} documents; these were not read, so this report is not "
                        "the customer's whole file"]})
    for_review += [
        {"section": title, "item": item["name"], "reasons": item["reasons"], "evidence": item["evidence"]}
        for title, items in sections for item in items if item["status"] == REVIEW
    ]
    for title, items in (("Laboratory results", labs), ("Measurements", vitals)):
        for item in items:
            if item["status"] == REVIEW:
                continue
            for row in item["results"]:
                if row["status"] == REVIEW:
                    for_review.append({"section": title, "item": f"{item['name']} {row['text']}".strip(),
                                       "reasons": row["reasons"], "evidence": row["evidence"]})

    document_rows = []
    for document in documents:
        extraction = document.extraction
        document_rows.append({
            "document_id": document.document_id,
            "file_name": document.file_name,
            "uploaded_at": str(document.record.get("created_date") or document.record.get("uploaded_at") or ""),
            "sha256": str(document.record.get("sha256_checksum") or ""),
            "integrity": document.integrity,
            "used": document.used,
            "reason": document.reason,
            "type": extraction.document_type if extraction else "",
            "type_label": extraction.type_label if extraction else "",
            "type_evidence": extraction.type_evidence if extraction else "",
            # A held document names someone else, so its heading is not shown either.
            "issuer": extraction.issuer if extraction and document.used and document.owner.get("status") != "held" else "",
            "document_date": extraction.document_date if extraction and document.used else "",
            "read_by": document.reading.method if document.reading else "",
            "reading_note": document.reading.note if document.reading and document.used else "",
            "owner": document.owner if document.used else {},
            "facts": len(extraction.facts) if extraction and document.used else 0,
        })

    held = [row for row in document_rows if row["used"] and row["owner"].get("status") == "held"]
    used = [row for row in document_rows if row["used"] and row not in held]
    accepted = sum(1 for _title, items in sections for item in items if item["status"] == ACCEPTED)
    flagged_labs = [item for item in labs if item["status"] == ACCEPTED and item["latest"]["flag"] in ("high", "low")]
    reference = identity.identity_reference(customer) or {}
    report: Dict[str, Any] = {
        "kind": REPORT_KIND,
        "version": REPORT_VERSION,
        "customer": {
            "customer_id": customer_id,
            "name": _customer_name(customer),
            "national_id_masked": reference.get("national_id_masked", ""),
            "nationality": reference.get("nationality", ""),
        },
        "summary": {
            "documents_uploaded": len(document_rows) + documents_not_read,
            "documents_not_read": documents_not_read,
            "documents_used": len(used),
            "documents_withheld": sum(1 for row in document_rows if row["integrity"] != "verified"),
            "documents_held": len(held),
            "items_accepted": accepted,
            "items_for_review": len(for_review),
            "contradictions": len(contradictions),
            "conditions": sum(1 for item in problems if item["status"] == ACCEPTED and not item["symptom"]),
            "medications": sum(1 for item in medications if item["status"] == ACCEPTED),
            "lab_tests": sum(1 for item in labs if item["status"] == ACCEPTED),
            "lab_tests_outside_reference": len(flagged_labs),
            "period": {"from": min((row["document_date"] for row in used if row["document_date"]), default=""),
                       "to": max((row["document_date"] for row in used if row["document_date"]), default="")},
        },
        "documents": document_rows,
        "conditions": problems,
        "negative_findings": negatives,
        "family_history": family_history,
        "medications": medications,
        "labs": labs,
        "vitals": vitals,
        "procedures": procedures,
        "lifestyle": lifestyle,
        "allergies": allergies,
        "functional": functional,
        "for_review": for_review,
        "contradictions": contradictions,
        "evidence": evidence.rows,
        "method": {
            "reader": f"{reading.READER_ID} {reading.READER_VERSION}",
            "extractor": f"{medical_extract.EXTRACTOR_ID} {medical_extract.EXTRACTOR_VERSION}",
            "vocabulary": medical_vocab.VOCAB_VERSION,
            "report": REPORT_VERSION,
        },
    }
    input_hash = _sha256({
        "customer_id": customer_id,
        "customer": [_customer_name(customer), _customer_birth(customer), str(customer.get("national_id_hash") or "")],
        "documents": sorted((row["document_id"], row["sha256"], row["integrity"]) for row in document_rows),
        "documents_not_read": documents_not_read,
        "method": report["method"],
    })
    report["seal"] = {"input_hash": input_hash, "report_sha256": _sha256(report)}
    report["generated_at"] = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    return report


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_seal(report: Dict[str, Any]) -> bool:
    body = {key: value for key, value in report.items() if key not in ("seal", "generated_at")}
    return _sha256(body) == str((report.get("seal") or {}).get("report_sha256") or "")


# ── The document ──────────────────────────────────────────────────────────────

_STYLE = """<style>
.vault-chip{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:600;white-space:nowrap}
.vault-chip.ok{background:#e3f4ec;color:#0f6b45}
.vault-chip.review{background:#fbf1dc;color:#8a5a12}
.vault-chip.alert{background:#fbe6e6;color:#9b2c2c}
.vault-chip.plain{background:#eef1f6;color:#334155}
.vault-ref{font-size:11px;color:var(--phins-muted);white-space:nowrap}
.vault-ref a{color:var(--phins-navy-mid,#1e3a5f);text-decoration:none;border-bottom:1px dotted currentColor}
.vault-quote{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;unicode-bidi:plaintext}
.vault-small{font-size:12px;color:var(--phins-muted)}
.vault-printed{unicode-bidi:plaintext}
.phins-doc h2{margin-top:26px;border-bottom:2px solid var(--phins-gold);padding-bottom:4px}
.phins-doc td{vertical-align:top}
.phins-doc .metric-grid{grid-template-columns:repeat(3,minmax(0,1fr))}
@media (max-width:560px){.phins-doc .metric-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>"""

_RELATIVE_LABELS = {"unspecified": "Family member (not named)"}


def _e(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _refs(refs: List[str]) -> str:
    return '<span class="vault-ref">' + ", ".join(f'<a href="#ev-{_e(ref)}">{_e(ref)}</a>' for ref in _unique(refs)) + "</span>"


def _chip(item: Dict[str, Any]) -> str:
    if item["status"] == ACCEPTED:
        label = "Accepted" + (f" · {item['sources']} sources" if item.get("sources", 1) > 1 else "")
        return f'<span class="vault-chip ok">{_e(label)}</span>'
    return '<span class="vault-chip review">For review</span>'


def _table(headers: List[str], rows: List[List[str]]) -> str:
    head = "".join(f"<th>{_e(header)}</th>" for header in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _printed(values: List[str], name: str) -> str:
    others = [value for value in values if value.lower() != name.lower()]
    if not others:
        return ""
    return '<div class="vault-small vault-printed">as printed: ' + " · ".join(_e(value) for value in others) + "</div>"


def _when(item: Dict[str, Any]) -> str:
    first, last = item.get("first_documented", ""), item.get("last_documented", "")
    if not last:
        return '<span class="vault-small">not dated</span>'
    return _e(last) if first == last else f"{_e(first)} to {_e(last)}"


def _condition_rows(items: List[Dict[str, Any]]) -> List[List[str]]:
    rows = []
    for item in items:
        notes = "".join(f'<div class="vault-small">{_e(note)}</div>' for note in item["notes"])
        code = f"<code>{_e(item['code'])}</code>" if item["code"] else '<span class="vault-small">not coded</span>'
        if item["code"] and item["code_source"] == "vocabulary":
            code += '<div class="vault-small">from the vocabulary</div>'
        elif item["code"]:
            code += '<div class="vault-small">printed</div>'
        kind = " <span class=\"vault-chip plain\">symptom</span>" if item["symptom"] else ""
        kind += " <span class=\"vault-chip plain\">history</span>" if item["history_only"] else ""
        rows.append([f"<strong>{_e(item['name'])}</strong>{kind}{_printed(item['as_printed'], item['name'])}{notes}",
                     code, _when(item), _chip(item), _refs(item["evidence"])])
    return rows


def _flag_chip(flag: str) -> str:
    if flag == "high":
        return '<span class="vault-chip alert">above reference</span>'
    if flag == "low":
        return '<span class="vault-chip alert">below reference</span>'
    if flag == "within":
        return '<span class="vault-chip ok">within reference</span>'
    return '<span class="vault-small">no reference printed</span>'


def render_body(report: Dict[str, Any]) -> str:
    summary = report["summary"]
    customer = report["customer"]
    parts: List[str] = [_STYLE]

    period = summary["period"]
    period_text = (f"{period['from']} to {period['to']}" if period["from"] and period["from"] != period["to"]
                   else (period["from"] or "not dated"))
    identity_text = f" · ID {customer['national_id_masked']}" if customer["national_id_masked"] else ""
    parts.append(f"<h1>Medical portfolio</h1><p class=\"sub\">{_e(customer['name'] or customer['customer_id'])} · "
                 f"{_e(customer['customer_id'])}{_e(identity_text)} · documents dated {_e(period_text)}</p>")

    def metric(value: Any, label: str, tone: str = "") -> str:
        return f'<div class="metric {tone}"><strong>{_e(value)}</strong><span>{_e(label)}</span></div>'

    parts.append('<div class="metric-grid">' + "".join([
        metric(f"{summary['documents_used']} of {summary['documents_uploaded']}", "uploaded documents used"),
        metric(summary["conditions"], "conditions accepted", "ok"),
        metric(summary["medications"], "medicines accepted", "ok"),
        metric(f"{summary['lab_tests_outside_reference']} of {summary['lab_tests']}", "lab tests outside the printed reference",
               "alert" if summary["lab_tests_outside_reference"] else "ok"),
        metric(summary["items_for_review"], "items for review", "warn" if summary["items_for_review"] else "ok"),
        metric(summary["contradictions"], "disagreements between documents", "alert" if summary["contradictions"] else "ok"),
    ]) + "</div>")
    parts.append(
        '<div class="note">This report is assembled from the customer\'s uploaded documents. Each line cites the '
        "line of the document it was read from (E1, E2, … under Evidence). It is not a diagnosis, it carries no "
        "risk score, and it decides nothing. An item is <strong>accepted</strong> when it was read from a labelled "
        "field, list or table row and passed its checks, or when two different documents say the same. Everything "
        "else is listed <strong>for review</strong>.</div>")

    if summary["documents_not_read"]:
        parts.append(
            f'<div class="summary-box"><strong>This report is not the customer\'s whole file.</strong> '
            f"{_e(summary['documents_not_read'])} more stored documents were not read: one report reads "
            f"{MAX_DOCUMENTS} documents.</div>")
    if not summary["documents_used"]:
        parts.append('<div class="summary-box">No medical document has been read for this customer yet. '
                     "Upload a discharge summary, a visit summary, a laboratory report or a prescription.</div>")

    parts.append("<h2>Documents</h2>")
    rows = []
    for document in report["documents"]:
        if document["integrity"] != "verified":
            state = '<span class="vault-chip alert">Withheld</span>'
        elif not document["used"]:
            state = '<span class="vault-chip plain">Not used</span>'
        elif document["owner"].get("status") == "confirmed":
            state = '<span class="vault-chip ok">Customer confirmed</span>'
        elif document["owner"].get("status") == "held":
            state = '<span class="vault-chip alert">Held</span>'
        else:
            state = '<span class="vault-chip review">Owner not confirmed</span>'
        owner = document["owner"]
        why = [document["reason"]] if document["reason"] else (
            owner.get("disagrees", []) + owner.get("agrees", []) + owner.get("notes", []))
        if document["reading_note"]:
            why.append("part of this file was not read: " + document["reading_note"])
        described = (f"{_e(document['type_label'])}<div class=\"vault-small\">{_e(document['document_date'] or 'not dated')}"
                     f" · {_e(document['read_by'])}</div>") if document["used"] else '<span class="vault-small">—</span>'
        rows.append([
            f"<strong class=\"vault-printed\">{_e(document['file_name'])}</strong>"
            f"<div class=\"vault-small vault-printed\">{_e(document['issuer'])}</div>",
            described,
            f"<code>{_e(document['sha256'][:12])}…</code>",
            state + "".join(f'<div class="vault-small">{_e(line)}</div>' for line in why),
            _e(document["facts"]) if document["used"] else "",
        ])
    parts.append(_table(["File", "Type · date · read by", "SHA-256", "State", "Facts"], rows)
                 if rows else '<p class="sub">No documents are stored for this customer.</p>')

    if report["contradictions"]:
        parts.append("<h2>Disagreements between documents</h2>"
                     '<p class="sub">Both values are kept. Nothing is chosen for the customer.</p>')
        parts.append(_table(["Section", "Item", "Date", "Values and their sources"], [[
            _e(row["section"]), f"<strong>{_e(row['item'])}</strong>", _e(row["date"] or "—"),
            "<br>".join(f"{_e(value['value'])} {_refs(value['evidence'])}" for value in row["values"]),
        ] for row in report["contradictions"]]))

    def section(title: str, headers: List[str], rows: List[List[str]], empty: str) -> None:
        parts.append(f"<h2>{_e(title)}</h2>")
        parts.append(_table(headers, rows) if rows else f'<p class="sub">{_e(empty)}</p>')

    section("Conditions", ["Condition", "ICD-10", "Documented", "Status", "Evidence"],
            _condition_rows(report["conditions"]), "No condition was read from the documents.")

    section("Medications", ["Medicine", "ATC", "Dose", "Documented", "Status", "Evidence"], [[
        f"<strong>{_e(item['name'])}</strong>{_printed(item['as_printed'], item['name'])}",
        f"<code>{_e(item['code'])}</code>" if item["code"] else '<span class="vault-small">not coded</span>',
        "<br>".join(_e(dose) for dose in item["doses"]) or '<span class="vault-small">not printed</span>',
        _when(item), _chip(item), _refs(item["evidence"]),
    ] for item in report["medications"]], "No medicine was read from the documents.")

    lab_rows = []
    for item in report["labs"]:
        for index, row in enumerate(item["results"]):
            code = f"<code>{_e(item['code'])}</code>" if item["code"] else '<span class="vault-small">not coded</span>'
            note = f'<div class="vault-small">{_e(row["note"])}</div>' if row["note"] else ""
            lab_rows.append([
                (f"<strong class=\"vault-printed\">{_e(item['name'])}</strong>" if index == 0 else ""),
                code if index == 0 else "",
                _e(row["date"] or "not dated"),
                f"<strong>{_e(row['text'])}</strong>{note}",
                _e(row["reference"]) or "—",
                _flag_chip(row["flag"]),
                _chip({**row, "sources": 1}),
                _refs(row["evidence"]),
            ])
    section("Laboratory results", ["Test", "LOINC", "Date", "Result", "Printed reference", "Against reference", "Status", "Evidence"],
            lab_rows, "No laboratory result was read from the documents.")

    vital_rows = []
    for item in report["vitals"]:
        for index, row in enumerate(item["results"]):
            vital_rows.append([f"<strong>{_e(item['name'])}</strong>" if index == 0 else "", _e(row["date"] or "not dated"),
                               f"<strong>{_e(row['text'])}</strong>", _chip({**row, "sources": 1}), _refs(row["evidence"])])
    section("Measurements", ["Measurement", "Date", "Value", "Status", "Evidence"], vital_rows,
            "No measurement was read from the documents.")

    section("Procedures", ["Procedure", "Year", "Status", "Evidence"], [[
        f"<strong>{_e(item['name'])}</strong>", _e(item["year"] or "—"), _chip(item), _refs(item["evidence"]),
    ] for item in report["procedures"]], "No procedure was read from the documents.")

    section("Lifestyle, allergies and functional status", ["Item", "Recorded", "Documented", "Status", "Evidence"], [[
        f"<strong>{_e(item['name'])}</strong>", f"<span class=\"vault-printed\">{_e(text)}</span>", _when(item), _chip(item),
        _refs(item["evidence"]),
    ] for item, text in (
        [(item, item["text"]) for item in report["lifestyle"]]
        + [({**item, "name": "Allergy"},
            item["name"] if item["none_known"] else item["name"] + (f" ({item['reaction']})" if item["reaction"] else ""))
           for item in report["allergies"]]
        + [(item, item["text"] + (f" ({item['authority']})" if item["authority"] else "")) for item in report["functional"]]
    )], "Nothing was read from the documents.")

    section("Family history", ["Relative", "Condition", "ICD-10", "Detail", "Status", "Evidence"], [[
        _e(_RELATIVE_LABELS.get(item["relative"], item["relative"].capitalize())),
        f"<strong>{_e(item['name'])}</strong>" + (" <span class=\"vault-chip plain\">denied</span>" if item["denied"] else ""),
        f"<code>{_e(item['code'])}</code>" if item["code"] else "",
        _e(", ".join(part for part in (("died" if item["died"] else ""), (f"at age {item['age']}" if item["age"] else "")) if part))
        or "—",
        _chip(item), _refs(item["evidence"]),
    ] for item in report["family_history"]], "No family history was read from the documents.")
    parts.append('<p class="vault-small">A relative\'s condition is never listed as the customer\'s own.</p>')

    section("Negative findings", ["Stated as absent", "ICD-10", "Documented", "Status", "Evidence"],
            _condition_rows(report["negative_findings"]), "No condition is stated as absent in the documents.")
    parts.append('<p class="vault-small">A condition the document denies is never listed as a condition the customer has.</p>')

    section("For review", ["Section", "Item", "Why it is not accepted", "Evidence"], [[
        _e(row["section"]), f"<strong class=\"vault-printed\">{_e(row['item'])}</strong>",
        "<br>".join(_e(reason) for reason in row["reasons"]), _refs(row["evidence"]),
    ] for row in report["for_review"]], "Nothing is waiting for review.")

    section("Evidence", ["Ref", "Document", "Where", "Line as read"], [[
        f'<span id="ev-{_e(row["ref"])}"><strong>{_e(row["ref"])}</strong></span>',
        f'<span class="vault-printed">{_e(row["file_name"])}</span><div class="vault-small">{_e(row["read_by"])}</div>',
        _e((f"page {row['page']}, " if row["page"] else "") + f"line {row['line']}"),
        f'<span class="vault-quote">{_e(row["quote"])}</span>',
    ] for row in report["evidence"]], "No evidence lines.")
    parts.append('<p class="vault-small">Identifiers in a quoted line show only their last four digits.</p>')

    method, seal = report["method"], report["seal"]
    parts.append(
        '<div class="seal"><strong>Seal</strong><br>'
        f"Report SHA-256 <code>{_e(seal['report_sha256'])}</code><br>"
        f"Inputs SHA-256 <code>{_e(seal['input_hash'])}</code><br>"
        f"Reader {_e(method['reader'])} · extractor {_e(method['extractor'])} · vocabulary {_e(method['vocabulary'])} · "
        f"report {_e(method['report'])} · assembled {_e(report['generated_at'])}<br>"
        "The same documents and the same versions give the same report checksum.</div>")
    return "\n".join(parts)


def render_document(report: Dict[str, Any]) -> str:
    customer = report["customer"]
    return render_phins_document(
        title="Medical portfolio · " + (customer["name"] or customer["customer_id"]),
        eyebrow="Customer data vault · Medical",
        subtitle=f"{customer['customer_id']} · {report['summary']['documents_used']} documents",
        body_html=render_body(report),
        footer="Assembled from the customer's uploaded documents. Not a diagnosis and not an underwriting or claims decision.",
    )


def report_for_customer(customer_id: str, customer: Dict[str, Any], document_service: Any,
                        generated_at: Optional[str] = None) -> Dict[str, Any]:
    """Read the customer's stored documents and return the report with its letterhead document."""
    documents, not_read = assess_customer_documents(customer_id, customer or {}, document_service)
    report = build_report(customer_id, customer or {}, documents, generated_at=generated_at, documents_not_read=not_read)
    return {"report": report, "document_html": render_document(report)}
