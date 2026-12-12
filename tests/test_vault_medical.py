"""Medical portfolio assembled from a customer's uploaded documents.

Covers the reader, the extractor (English and Hebrew, negation, family
history, the checks on values), the report (whose document it is, what is
accepted, the seal, no plaintext national ID) and the API (who may read it).
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_data_assessment_baseline as corpus  # noqa: E402

from services import customer_identity_service as identity  # noqa: E402
from services.document_processing_service import DocumentProcessingService  # noqa: E402
from services.vault import medical_extract, medical_report  # noqa: E402
from services.vault.reading import DocumentReading, _lines, read_document  # noqa: E402

BASE_URL = os.environ.get("TEST_BASE_URL", "http://localhost:8000")
NATIONAL_ID = corpus.NATIONAL_ID
OTHER_ID = corpus._israeli_id("98765432")

LAB_REPORT = f"""MACCABI HEALTHCARE SERVICES
Laboratory Report
Name: Daniel Levi   I.D. {NATIONAL_ID}   DOB: 14/03/1968
Collected: 12/11/2026

Test                 Result    Unit      Reference range
Hemoglobin           13.1      g/dL      13.5-17.5
Hemoglobin A1c       7.9       %         <5.7
Creatinine           1.7       mg/dL     0.7-1.3
Potassium            5.1       mmol/L    3.5-5.1
Vitamin B12          310       pg/mL     200-900
"""

CARDIOLOGY_LETTER = f"""Cardiology Outpatient Clinic - Consultation Summary
Patient name: Daniel Levi
ID number: {NATIONAL_ID}
Date of visit: 03/12/2026

Background
Known paroxysmal atrial fibrillation and type 2 diabetes. Status post CABG in 2019.
He denies palpitations, syncope or shortness of breath. No evidence of heart failure.
Brother had a myocardial infarction at age 55.

Current medications
1. Eliquis 5 mg BID
2. Entresto 49/51 mg twice daily
"""

OTHER_PERSON_LAB = f"""MACCABI HEALTHCARE SERVICES
Laboratory Report
Name: Maya Levi   I.D. {OTHER_ID}   DOB: 02/05/1971
Collected: 12/11/2026

Test                 Result    Unit      Reference range
Hemoglobin           11.2      g/dL      12.0-16.0
TSH                  2.1       mIU/L     0.4-4.0
"""


def _reading(text: str, name: str = "note.txt") -> DocumentReading:
    return DocumentReading(document_id="DOC-T", file_name=name, sha256="0" * 64, text=text,
                           lines=_lines(text, []), method="plain text")


def _extract(text: str):
    return medical_extract.extract(_reading(text))


def _facts(extraction, kind):
    return [fact for fact in extraction.facts if fact.kind == kind]


def _by_key(extraction, kind):
    return {fact.key: fact for fact in _facts(extraction, kind)}


@pytest.fixture
def vault(tmp_path):
    """A real document service in a temp folder, one customer with an identity on record."""
    service = DocumentProcessingService(storage_root=str(tmp_path / "documents"))
    customers = {"CUST-V1": {"id": "CUST-V1", "name": "Daniel Levi", "dob": "1968-03-14"}}
    identity.set_identity(customers, "CUST-V1", NATIONAL_ID, "IL", source="admin", actor="test")

    def upload(name: str, data, customer_id: str = "CUST-V1"):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        return service.upload_document(
            file_name=name, file_data_b64=base64.b64encode(raw).decode("ascii"), customer_id=customer_id,
            uploaded_by="test", uploaded_by_role="admin", skip_processing=True)

    def report():
        return medical_report.report_for_customer("CUST-V1", customers["CUST-V1"], service)

    return service, customers, upload, report


# ── Extraction ────────────────────────────────────────────────────────────────

def test_english_discharge_summary_is_read_with_its_codes_and_lines():
    extraction = _extract(corpus.MEDICAL_EN)
    assert extraction.document_type == "discharge_summary"
    assert extraction.document_date == "2026-09-07"
    assert extraction.patient["id_last4"] == NATIONAL_ID[-4:]
    assert extraction.patient["id_check_digit_ok"] is True

    conditions = [fact for fact in _facts(extraction, "condition")
                  if fact.subject == "customer" and fact.assertion != "negated"]
    # "Type 2 diabetes mellitus with diabetic nephropathy (E11.21)" names two conditions; the code is the nephropathy's.
    assert {(fact.value.get("concept"), fact.code) for fact in conditions} == {
        ("Atrial fibrillation", "I48.0"), ("Diabetic nephropathy", "E11.21"), ("Type 2 diabetes mellitus", "E11"),
        ("Chronic kidney disease", "N18.31"), ("Hypothyroidism", "E03.9")}
    assert all(fact.basis in medical_extract.LABELLED and fact.line for fact in conditions)

    medicines = _by_key(extraction, "medication")
    assert sorted(medicines) == ["apixaban", "atorvastatin", "bisoprolol", "levothyroxine", "metformin"]
    assert (medicines["levothyroxine"].value["dose"], medicines["levothyroxine"].value["dose_unit"]) == (75.0, "mcg")
    assert medicines["apixaban"].code == "B01AF02"

    labs = {fact.name: fact.value for fact in _facts(extraction, "lab")}
    assert labs["HbA1c"]["value"] == 8.2 and labs["HbA1c"]["flag"] == "high"
    assert labs["eGFR"]["value"] == 48 and labs["eGFR"]["flag"] == "low"
    assert (labs["Creatinine"]["reference"]["low"], labs["Creatinine"]["reference"]["high"]) == (0.7, 1.3)

    assert any(fact.kind == "allergy" and "penicillin" in fact.name.lower() for fact in extraction.facts)
    assert any(fact.kind == "procedure" and fact.value.get("year") == 2019 for fact in extraction.facts)


def test_a_denied_condition_and_a_relatives_condition_are_not_the_customers():
    extraction = _extract(corpus.MEDICAL_EN)
    own = {fact.name.lower() for fact in _facts(extraction, "condition")
           if fact.subject == "customer" and fact.assertion != "negated"}
    assert not any("cancer" in name or "stroke" in name or "chest pain" in name for name in own)

    denied = {fact.name.lower() for fact in _facts(extraction, "condition")
              if fact.subject == "customer" and fact.assertion == "negated"}
    assert any("cancer" in name for name in denied)
    assert any("chest pain" in name for name in denied)

    family = {(fact.subject, fact.name.lower()) for fact in _facts(extraction, "condition")
              if fact.subject != "customer"}
    assert ("relative:father", "stroke") in family
    assert ("relative:mother", "breast cancer") in family


def test_hebrew_visit_summary_is_read_the_same_way():
    extraction = _extract(corpus.MEDICAL_HE)
    assert extraction.document_date == "2026-10-21"
    own = {fact.code for fact in _facts(extraction, "condition")
           if fact.subject == "customer" and fact.assertion != "negated"}
    assert {"I10", "G47.3"} <= own
    assert any(code.startswith("E11") for code in own)
    assert any(code.startswith("N18") for code in own)

    denied = [fact for fact in _facts(extraction, "condition") if fact.assertion == "negated"]
    assert {fact.code for fact in denied} >= {"C80", "R07.4"}
    assert any(fact.subject == "relative:father" and fact.code == "I64" for fact in _facts(extraction, "condition"))

    medicines = _by_key(extraction, "medication")
    assert sorted(medicines) == ["apixaban", "levothyroxine", "metformin"]
    assert medicines["metformin"].value["dose"] == 850.0
    assert any(fact.kind == "functional" and fact.value.get("percent") == 30 for fact in extraction.facts)


def test_hebrew_negation_does_not_fire_inside_another_word():
    # "לאחר" (after) begins with the letters of "לא" (no).
    extraction = _extract("סיכום ביקור\nאבחנות:\n1. סוכרת סוג 2\nרקע: לאחר אשפוז, יתר לחץ דם מאוזן.\n")
    conditions = _facts(extraction, "condition")
    assert conditions and all(fact.assertion != "negated" for fact in conditions)


def test_values_that_cannot_be_right_are_kept_for_review_not_corrected():
    extraction = _extract(
        "Laboratory Report\nDate: 01/02/2026\n"
        "Test   Result   Units   Reference\n"
        "Potassium   51   mmol/L   3.5-5.1\n"
        "Sodium   139   mmol/L   135-145\n"
        "\nVITALS\nBlood pressure 80/120 mmHg.\n")
    labs = {fact.name: fact for fact in _facts(extraction, "lab")}
    assert labs["Potassium"].value["value"] == 51 and labs["Potassium"].problems
    assert not labs["Sodium"].problems
    pressure = next(fact for fact in _facts(extraction, "vital") if "pressure" in fact.name.lower())
    assert pressure.problems


def test_a_combination_strength_is_kept_as_printed():
    extraction = _extract(CARDIOLOGY_LETTER)
    entresto = next(fact for fact in _facts(extraction, "medication") if "entresto" in fact.name.lower())
    assert "49/51" in json.dumps(entresto.value)
    assert entresto.value.get("dose") != 51


def test_an_unknown_lab_row_is_kept_uncoded():
    extraction = _extract(LAB_REPORT)
    b12 = next(fact for fact in _facts(extraction, "lab") if "b12" in fact.name.lower())
    assert b12.value["value"] == 310 and b12.value["unit"] == "pg/mL" and not b12.code


def test_long_digit_runs_are_redacted_in_quotes():
    assert NATIONAL_ID not in medical_extract.redact(f"ID: {NATIONAL_ID} seen")
    assert medical_extract.redact(f"ID: {NATIONAL_ID}").endswith(NATIONAL_ID[-4:])
    assert medical_extract.israeli_id_valid(NATIONAL_ID)
    assert not medical_extract.israeli_id_valid(NATIONAL_ID[:-1] + str((int(NATIONAL_ID[-1]) + 1) % 10))


def test_two_conditions_in_one_code_category_are_two_facts():
    extraction = _extract(
        "Discharge Summary\nDate: 01/02/2026\n\nDiagnoses\n"
        "1. Type 2 diabetes mellitus (E11.9)\n2. Diabetic nephropathy (E11.2)\n"
        "3. Old myocardial infarction (I25.2)\n4. Ischaemic heart disease (I25.1)\n\n"
        "Medications\nMetformin 850 mg twice daily\n")
    conditions = _by_key(extraction, "condition")
    assert len(conditions) == 4
    assert conditions["concept:Type 2 diabetes mellitus"].code == "E11.9"
    assert conditions["concept:Diabetic nephropathy"].code == "E11.2"


# ── Reading stored files ──────────────────────────────────────────────────────

def test_a_pdf_is_read_with_page_and_line(vault):
    service, _customers, upload, _report = vault
    result = upload("discharge.pdf", corpus._pdf_bytes(corpus.MEDICAL_EN))
    record = service.get_document(result.document_id, include_data=True)
    reading = read_document(record, base64.b64decode(record["data"]), service)
    assert reading.method == "PDF text" and not reading.unreadable
    line = next(line for line in reading.lines if "Apixaban" in line.text)
    assert line.page == 1 and line.number > 1
    assert reading.text[line.start:line.end] == line.text


def _image_pdf(image_bytes: bytes) -> bytes:
    """A PDF whose only page is a picture, the way a scanner saves one."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.open(io.BytesIO(image_bytes)).convert("RGB").save(buffer, "PDF", resolution=200.0)
    return buffer.getvalue()


def _blank_png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("L", (400, 300), 255).save(buffer, "PNG")
    return buffer.getvalue()


def test_a_pdf_with_no_words_is_listed_as_not_read(vault):
    service, _customers, upload, report = vault
    result = upload("empty_scan.pdf", _image_pdf(_blank_png()))
    record = service.get_document(result.document_id, include_data=True)
    reading = read_document(record, base64.b64decode(record["data"]), service)
    assert reading.unreadable == "no text could be read from the file" and reading.text == "" and not reading.lines

    row = report()["report"]["documents"][0]
    assert row["used"] is False and row["reason"].startswith("not read")
    assert "not a medical document" not in row["reason"]


def test_a_scan_saved_as_pdf_is_never_read_from_its_raw_bytes(vault):
    """The platform's last resort reads strings out of the file itself; for a scan that is PDF structure, not words."""
    service, _customers, upload, _report = vault
    raw = _image_pdf(_blank_png())
    assert "endobj" in service._extract_pdf_text_with_pages(raw)[0] or not shutil.which("pdftoppm")
    result = upload("scan.pdf", raw)
    record = service.get_document(result.document_id, include_data=True)
    reading = read_document(record, base64.b64decode(record["data"]), service)
    assert "endobj" not in reading.text and reading.unreadable


def test_pages_past_the_readers_limit_are_stated(vault, monkeypatch):
    from services.vault import reading as vault_reading

    _service, _customers, upload, report = vault
    monkeypatch.setattr(vault_reading, "PDF_TEXT_PAGES", 1)
    long_text = corpus.MEDICAL_EN + "\n" * 70 + "Follow-up note on the second page.\n"
    upload("discharge.pdf", corpus._pdf_bytes(long_text))
    body = report()["report"]
    row = body["documents"][0]
    assert row["used"] and row["reading_note"] == "pages 1 to 1 of 2 were read"
    assert any(item["section"] == "Documents" and "pages 1 to 1 of 2" in item["reasons"][0] for item in body["for_review"])


@pytest.mark.skipif(not (shutil.which("tesseract") and shutil.which("pdftoppm")), reason="Tesseract or poppler is not installed")
def test_a_scanned_pdf_says_it_was_read_by_ocr(vault):
    _service, _customers, upload, report = vault
    upload("discharge.pdf", corpus._pdf_bytes(corpus.MEDICAL_EN))
    upload("discharge_scan.pdf", _image_pdf(corpus._scan_bytes(corpus.MEDICAL_EN)))
    body = report()["report"]
    rows = {row["file_name"]: row for row in body["documents"]}
    assert rows["discharge.pdf"]["read_by"] == "PDF text"
    assert rows["discharge_scan.pdf"]["read_by"].startswith("OCR")
    assert rows["discharge_scan.pdf"]["facts"] > 20
    read_by = {row["file_name"]: row["read_by"] for row in body["evidence"]}
    assert read_by["discharge_scan.pdf"].startswith("OCR")


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Tesseract is not installed")
def test_a_scan_gives_the_same_facts_as_its_text(vault):
    _service, _customers, upload, report = vault
    upload("discharge.txt", corpus.MEDICAL_EN)
    upload("discharge_scan.png", corpus._scan_bytes(corpus.MEDICAL_EN))
    rows = {row["file_name"]: row for row in report()["report"]["documents"]}
    assert rows["discharge_scan.png"]["read_by"].startswith("OCR")
    assert rows["discharge_scan.png"]["facts"] == rows["discharge.txt"]["facts"] > 20


# ── The report ────────────────────────────────────────────────────────────────

def test_report_from_uploads_is_sealed_and_repeatable(vault):
    _service, _customers, upload, report = vault
    upload("discharge.pdf", corpus._pdf_bytes(corpus.MEDICAL_EN))
    upload("sikum.txt", corpus.MEDICAL_HE)
    upload("labs.txt", LAB_REPORT)
    first = report()
    again = report()
    body = first["report"]

    assert body["summary"]["documents_used"] == 3
    assert body["summary"]["contradictions"] == 0
    assert medical_report.verify_seal(body)
    assert again["report"]["seal"] == body["seal"]
    assert again["report"]["generated_at"]

    names = {item["name"] for item in body["conditions"]}
    assert {"Atrial fibrillation", "Hypothyroidism", "Hypertension"} <= names
    assert all(item["evidence"] for section in ("conditions", "medications", "labs") for item in body[section])
    cited = {ref for item in body["conditions"] for ref in item["evidence"]}
    assert cited <= {row["ref"] for row in body["evidence"]}

    hba1c = next(item for item in body["labs"] if item["name"] == "HbA1c")
    assert [row["date"] for row in hba1c["results"]] == ["2026-09-07", "2026-10-21", "2026-11-12"]

    tampered = json.loads(json.dumps(body))
    tampered["conditions"][0]["name"] = "Something else"
    assert not medical_report.verify_seal(tampered)


def test_the_national_id_is_never_in_the_report(vault):
    _service, _customers, upload, report = vault
    upload("discharge.txt", corpus.MEDICAL_EN)
    upload("other.txt", OTHER_PERSON_LAB)
    out = report()
    text = json.dumps(out, ensure_ascii=False)
    assert NATIONAL_ID not in text and OTHER_ID not in text
    assert NATIONAL_ID[-4:] in out["document_html"]
    assert "phins-document" in out["document_html"] or "PHINS" in out["document_html"]


def test_an_id_printed_in_the_heading_or_beside_a_fact_never_reaches_the_report(vault):
    _service, _customers, upload, report = vault
    hyphenated = f"{NATIONAL_ID[:8]}-{NATIONAL_ID[8]}"
    upload("heading.txt", f"""Patient: Daniel Levi   ID: {NATIONAL_ID}   Date of birth: 14/03/1968
Discharge Summary
Discharge: 07/09/2026

Diagnoses
1. Hypertension (I10) file {NATIONAL_ID}
2. Gout of patient {NATIONAL_ID} (M10.9)

Medications
Zzyprexol {NATIONAL_ID} 5 mg once daily
Allergies: Penicillin, Latex {NATIONAL_ID}
""")
    upload("hyphen.txt", f"""Visit Summary for Daniel Levi, ID: {hyphenated}, born 14/03/1968
Date of visit: 03/10/2026

Diagnoses
1. Asthma (J45.9) card {hyphenated}

Medications
Salbutamol 100 mcg as needed
""")
    upload("other.txt", f"Maya Levi I.D. {OTHER_ID}\n" + OTHER_PERSON_LAB)
    out = report()
    text = json.dumps(out, ensure_ascii=False)
    for secret in (NATIONAL_ID, NATIONAL_ID[:8], hyphenated, OTHER_ID):
        assert secret not in text

    rows = {row["file_name"]: row for row in out["report"]["documents"]}
    assert rows["heading.txt"]["owner"]["status"] == "confirmed"
    assert rows["heading.txt"]["issuer"].startswith("Patient: Daniel Levi") and NATIONAL_ID[-4:] in rows["heading.txt"]["issuer"]
    assert any(item["code"] == "I10" for item in out["report"]["conditions"])
    # A held document names someone else: its heading is not shown at all.
    assert rows["other.txt"]["owner"]["status"] == "held" and rows["other.txt"]["issuer"] == ""
    assert "Maya" not in text


def test_a_result_on_a_row_that_also_carries_an_id_is_kept():
    extraction = _extract(LAB_REPORT + f"Zinc                 95        mcg/dL    70-120    ID: {NATIONAL_ID}\n")
    zinc = next(fact for fact in _facts(extraction, "lab") if fact.name == "Zinc")
    assert zinc.value["value"] == 95.0 and zinc.value["unit"] == "mcg/dL"
    assert (zinc.value["reference"]["low"], zinc.value["reference"]["high"]) == (70.0, 120.0)
    assert NATIONAL_ID not in zinc.snippet and NATIONAL_ID[-4:] in zinc.snippet


def test_a_long_number_in_a_laboratory_table_is_not_a_result():
    extraction = _extract(LAB_REPORT + f"Sample number       {NATIONAL_ID}  mg/dL\nPatient ID: 12345 g/dL\n")
    assert not any(fact.value.get("value") in (float(NATIONAL_ID), 12345.0) for fact in _facts(extraction, "lab"))


def test_two_conditions_in_one_code_category_keep_their_own_rows(vault):
    _service, _customers, upload, report = vault
    upload("discharge.txt", f"""Discharge Summary
Patient: Daniel Levi   ID: {NATIONAL_ID}
Discharge: 07/09/2026

Diagnoses
1. Type 2 diabetes mellitus (E11.9)
2. Diabetic nephropathy (E11.2)
3. Sarcoidosis of lung (D86.0)
4. Sarcoidosis of skin (D86.3)
5. Gout (M10.9)
6. Gout, drug-induced (M10.2)

Medications
Metformin 850 mg twice daily
""")
    upload("letter.txt", CARDIOLOGY_LETTER)
    conditions = {item["name"]: item for item in report()["report"]["conditions"]}
    assert conditions["Type 2 diabetes mellitus"]["code"] == "E11.9"
    assert conditions["Type 2 diabetes mellitus"]["sources"] == 2
    assert conditions["Diabetic nephropathy"]["code"] == "E11.2"
    assert conditions["Diabetic nephropathy"]["as_printed"] == ["Diabetic nephropathy"]
    # Names the vocabulary does not have are told apart by their printed code in full.
    assert conditions["Sarcoidosis of lung"]["code"] == "D86.0" and conditions["Sarcoidosis of skin"]["code"] == "D86.3"
    # Two lines the vocabulary knows as one condition are one row, and both printed codes are kept.
    assert conditions["Gout"]["as_printed"] == ["Gout", "Gout, drug-induced"]
    assert conditions["Gout"]["code"] == "M10" and conditions["Gout"]["codes_printed"] == ["M10.2", "M10.9"]


def _visit(diagnoses: str, day: str = "07/09/2026") -> str:
    return f"""Visit Summary
Patient: Daniel Levi   ID: {NATIONAL_ID}
Date of visit: {day}

Diagnoses
{diagnoses}

Medications
Metformin 850 mg twice daily
"""


def test_every_condition_a_diagnosis_line_names_is_recorded(vault):
    _service, _customers, upload, report = vault
    upload("visit.txt", _visit("1. Hypertension and hyperlipidaemia\n2. Asthma, no evidence of heart failure"))
    body = report()["report"]
    conditions = {item["name"]: item for item in body["conditions"]}
    assert {"Hypertension", "Hyperlipidaemia", "Asthma"} <= set(conditions)
    assert "Heart failure" not in conditions
    assert any(item["name"] == "Heart failure" for item in body["negative_findings"])


def test_a_code_of_a_condition_the_line_does_not_name_is_not_accepted_on_the_named_row(vault):
    _service, _customers, upload, report = vault
    upload("visit.txt", _visit("1. Type 2 diabetes mellitus (E11.2)"))
    body = report()["report"]
    conditions = {item["name"]: item for item in body["conditions"]}

    diabetes = conditions["Type 2 diabetes mellitus"]
    assert diabetes["status"] == "accepted"
    assert (diabetes["code"], diabetes["code_source"], diabetes["codes_printed"]) == ("E11", "vocabulary", [])

    nephropathy = conditions["Diabetic nephropathy"]
    assert nephropathy["status"] == "review" and nephropathy["code"] == "E11.2"
    assert "only by its code (E11.2), on a line that names Type 2 diabetes mellitus" in nephropathy["reasons"][0]
    assert body["summary"]["conditions"] == 1
    assert any(row["section"] == "Conditions" and row["item"] == "Diabetic nephropathy" for row in body["for_review"])

    # A document that names it makes it the customer's condition, and the code line is one more source line.
    upload("second.txt", _visit("1. Diabetic nephropathy (E11.2)", day="09/10/2026"))
    named = {item["name"]: item for item in report()["report"]["conditions"]}["Diabetic nephropathy"]
    assert named["status"] == "accepted" and named["code"] == "E11.2" and len(named["evidence"]) == 2


def test_one_condition_printed_with_two_codes_is_one_row_that_says_so(vault):
    _service, _customers, upload, report = vault
    for name, code, day in (("first.txt", "E11.9", "07/09/2026"), ("second.txt", "E11.65", "09/10/2026")):
        upload(name, f"""Visit Summary
Patient: Daniel Levi   ID: {NATIONAL_ID}
Date of visit: {day}

Diagnoses
1. Type 2 diabetes mellitus ({code})

Medications
Metformin 850 mg twice daily
""")
    rows = [item for item in report()["report"]["conditions"] if item["name"] == "Type 2 diabetes mellitus"]
    assert len(rows) == 1
    assert rows[0]["code"] == "E11" and rows[0]["code_source"] == "vocabulary"
    assert rows[0]["codes_printed"] == ["E11.65", "E11.9"]
    assert any("E11.65, E11.9" in note for note in rows[0]["notes"])


def test_documents_beyond_the_reading_limit_are_counted_and_stated(vault, monkeypatch):
    _service, _customers, upload, report = vault
    monkeypatch.setattr(medical_report, "MAX_DOCUMENTS", 2)
    upload("labs.txt", LAB_REPORT)
    upload("letter.txt", CARDIOLOGY_LETTER)
    upload("discharge.txt", corpus.MEDICAL_EN)
    out = report()
    summary = out["report"]["summary"]
    assert summary["documents_not_read"] == 1 and summary["documents_uploaded"] == 3
    assert len(out["report"]["documents"]) == 2
    first = out["report"]["for_review"][0]
    assert first["section"] == "Documents" and first["item"] == "1 more stored documents"
    assert "not the customer's whole file" in out["document_html"].replace("&#x27;", "'").replace("&#39;", "'")
    assert medical_report.verify_seal(out["report"])

    monkeypatch.setattr(medical_report, "MAX_DOCUMENTS", 200)
    whole = report()["report"]
    assert whole["summary"]["documents_not_read"] == 0 and len(whole["documents"]) == 3
    assert whole["seal"]["input_hash"] != out["report"]["seal"]["input_hash"]


def test_another_persons_document_is_held_and_adds_nothing(vault):
    _service, _customers, upload, report = vault
    upload("labs.txt", LAB_REPORT)
    upload("other.txt", OTHER_PERSON_LAB)
    body = report()["report"]

    held = next(row for row in body["documents"] if row["file_name"] == "other.txt")
    assert held["owner"]["status"] == "held"
    assert body["summary"]["documents_held"] == 1 and body["summary"]["documents_used"] == 1

    haemoglobin = next(item for item in body["labs"] if item["name"].lower().startswith("h") and "globin" in item["name"].lower()
                       and "a1c" not in item["name"].lower())
    assert [row["text"] for row in haemoglobin["results"]] == ["13.1 g/dL"]
    assert not any(item["name"] == "TSH" for item in body["labs"])
    assert body["contradictions"] == []
    assert any(row["section"] == "Documents" and row["item"] == "other.txt" for row in body["for_review"])


def test_a_document_with_no_identity_on_it_is_not_accepted_on_its_own(vault):
    _service, _customers, upload, report = vault
    upload("anonymous.txt", "Visit summary\nDate: 01/02/2026\nDIAGNOSES\n1. Hypertension (I10)\n")
    body = report()["report"]
    row = body["documents"][0]
    assert row["owner"]["status"] == "unconfirmed"
    assert [item["status"] for item in body["conditions"]] == [medical_report.REVIEW]
    assert body["summary"]["items_accepted"] == 0


def test_a_name_alone_or_a_birth_date_alone_does_not_tie_a_document_to_the_customer(vault):
    _service, _customers, upload, report = vault
    body_text = "Date: 01/02/2026\nDIAGNOSES\n1. Hypertension (I10)\n"
    upload("name_only.txt", "Visit summary\nPatient: Daniel Levi\n" + body_text)
    upload("birth_only.txt", "Visit summary\nDate of birth: 14/03/1968\n" + body_text.replace("01/02", "02/02"))
    body = report()["report"]
    rows = {row["file_name"]: row["owner"] for row in body["documents"]}
    assert rows["name_only.txt"]["status"] == "unconfirmed" and rows["name_only.txt"]["agrees"]
    assert rows["birth_only.txt"]["status"] == "unconfirmed" and rows["birth_only.txt"]["agrees"]
    assert all("another person" in " ".join(owner["notes"]) for owner in rows.values())
    assert body["summary"]["items_accepted"] == 0
    assert [item["status"] for item in body["conditions"]] == [medical_report.REVIEW]


def test_a_name_with_a_birth_date_or_the_id_number_ties_a_document_to_the_customer(vault):
    _service, _customers, upload, report = vault
    upload("name_and_birth.txt", "Visit summary\nPatient: Daniel Levi\nDate of birth: 14/03/1968\n"
           "Date: 01/02/2026\nDIAGNOSES\n1. Hypertension (I10)\n")
    upload("id_only.txt", f"Visit summary\nID: {NATIONAL_ID}\nDate: 02/02/2026\nDIAGNOSES\n1. Hypothyroidism (E03.9)\n")
    body = report()["report"]
    assert {row["file_name"]: row["owner"]["status"] for row in body["documents"]} == {
        "name_and_birth.txt": "confirmed", "id_only.txt": "confirmed"}
    assert sorted(item["name"] for item in body["conditions"] if item["status"] == medical_report.ACCEPTED) == [
        "Hypertension", "Hypothyroidism"]
    assert NATIONAL_ID not in json.dumps(report())


def test_a_single_sentence_is_for_review_until_a_second_source_agrees(vault):
    _service, _customers, upload, report = vault
    upload("cardiology.txt", CARDIOLOGY_LETTER)
    body = report()["report"]
    brother = next(item for item in body["family_history"] if item["relative"] == "brother")
    assert brother["status"] == medical_report.REVIEW
    assert not any("infarction" in item["name"].lower() for item in body["conditions"])
    assert any("heart failure" in item["name"].lower() for item in body["negative_findings"])
    assert not any("heart failure" in item["name"].lower() for item in body["conditions"])


def test_a_file_whose_bytes_changed_is_withheld(vault):
    service, _customers, upload, report = vault
    result = upload("discharge.txt", corpus.MEDICAL_EN)
    record = service.get_document(result.document_id)
    path = Path(record["storage_path"])
    path.write_text(corpus.MEDICAL_EN.replace("Hypothyroidism", "Hyperthyroidism"), encoding="utf-8")

    body = report()["report"]
    assert body["documents"][0]["integrity"] != "verified"
    assert body["summary"]["documents_withheld"] == 1 and body["summary"]["documents_used"] == 0
    assert body["conditions"] == [] and body["medications"] == []


def test_files_that_are_not_medical_or_not_readable_are_listed_and_not_used(vault):
    _service, _customers, upload, report = vault
    upload("statement.txt", "Bank Hapoalim\nAccount holder Daniel Levi\nOpening balance 18450.00\n")
    upload("book.xlsx", b"PK\x03\x04 not a workbook this reader opens")
    body = report()["report"]
    reasons = {row["file_name"]: row["reason"] for row in body["documents"]}
    assert reasons["statement.txt"].startswith("not a medical document")
    assert reasons["book.xlsx"].startswith("not read")
    assert body["summary"]["documents_used"] == 0 and body["summary"]["documents_uploaded"] == 2


def test_the_order_documents_arrive_in_does_not_change_the_checksum(vault):
    service, customers, upload, _report = vault
    upload("discharge.txt", corpus.MEDICAL_EN)
    upload("sikum.txt", corpus.MEDICAL_HE)
    documents, _not_read = medical_report.assess_customer_documents("CUST-V1", customers["CUST-V1"], service)
    forward = medical_report.build_report("CUST-V1", customers["CUST-V1"], documents)
    backward = medical_report.build_report("CUST-V1", customers["CUST-V1"], list(reversed(documents)))
    assert forward["seal"] == backward["seal"]


def test_mislaka_documents_are_left_out(vault):
    service, customers, upload, _report = vault
    upload("discharge.txt", corpus.MEDICAL_EN)
    seen = {}
    real = service.list_documents

    def spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    service.list_documents = spy
    medical_report.assess_customer_documents("CUST-V1", customers["CUST-V1"], service)
    assert seen.get("exclude_personal_mislaka") is True


# ── The API ───────────────────────────────────────────────────────────────────

import web_portal.server as portal  # noqa: E402
from web_portal import api_customer_vault  # noqa: E402


def _keep_sessions() -> None:
    marked = getattr(portal, "_TEST_PORTS_INITIALIZED", None)
    if isinstance(marked, set):
        marked.add(int(os.environ.get("TEST_PORT", "8000")))


def _session(role: str, username: str, customer_id=None) -> dict:
    token = f"phins_vault-{role}-{customer_id or 'staff'}"
    # Stamped as a login is, so the session holds after an earlier test's crisis drop.
    portal.SESSIONS[token] = portal._stamp_session_payload(
        {"username": username, "role": role, "customer_id": customer_id,
         "expires": "2099-01-01T00:00:00"})
    if role == "customer":
        portal.USERS[username] = {**portal.hash_password("does-not-matter"), "role": "customer",
                                  "name": "Daniel Levi", "customer_id": customer_id}
    _keep_sessions()
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def served_customer():
    """A portal customer with an identity on record and one uploaded document."""
    customer_id = "CUST-VAULT-API"
    portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "Daniel Levi", "dob": "1968-03-14",
                                     "email": "vault.api@example.com"}
    identity.set_identity(portal.CUSTOMERS, customer_id, NATIONAL_ID, "IL", source="admin", actor="test")
    headers = _session("customer", "vault.api@example.com", customer_id)
    response = requests.post(f"{BASE_URL}/api/assessment-center/upload", headers=headers, json={
        "file_name": "discharge_summary.txt", "mime_type": "text/plain", "category": "medical",
        "file_data_b64": base64.b64encode(corpus.MEDICAL_EN.encode("utf-8")).decode("ascii"),
        "customer_id": customer_id,
    })
    assert response.status_code == 201, response.text
    return customer_id, headers


def _url(customer: str) -> str:
    return f"{BASE_URL}/api/vault/customer/{customer}/reports/medical"


def test_api_serves_the_customer_their_own_report(served_customer):
    customer_id, headers = served_customer
    response = requests.get(_url("me"), headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["report"]["customer"]["customer_id"] == customer_id
    assert body["report"]["summary"]["documents_used"] == 1
    assert body["report"]["documents"][0]["owner"]["status"] == "confirmed"
    assert "Medical portfolio" in body["document_html"]
    assert NATIONAL_ID not in response.text
    assert requests.get(_url(customer_id), headers=headers).status_code == 200


def test_api_refuses_anonymous_other_customers_and_other_roles(served_customer):
    customer_id, headers = served_customer
    assert requests.get(_url("me")).status_code == 401
    refused = requests.get(_url("CUST-SOMEONE-ELSE"), headers=headers)
    assert refused.status_code == 403 and "error" in refused.json()

    for role in ("actuary", "analyst", "accountant", "agent", "supplier"):
        response = requests.get(_url(customer_id), headers=_session(role, f"{role}-user"))
        assert response.status_code == 403, (role, response.text)
        assert "report" not in response.json()


def test_api_serves_underwriting_claims_and_admin_and_records_the_read(served_customer):
    customer_id, _headers = served_customer
    for role in sorted(api_customer_vault.MEDICAL_STAFF_ROLES):
        response = requests.get(_url(customer_id), headers=_session(role, f"{role}-reader"))
        assert response.status_code == 200, (role, response.text)
        checksum = response.json()["report"]["seal"]["report_sha256"]
        rows = [row for row in portal.audit.recent(200) if row.get("action") == "vault.medical_report.read"
                and row.get("actor") == f"{role}-reader"]
        assert rows and rows[-1]["entity_id"] == customer_id
        assert rows[-1]["details"]["report_sha256"] == checksum
        assert rows[-1]["details"]["role"] == role

    admin = _session("admin", "admin-reader")
    assert requests.get(_url("me"), headers=admin).status_code == 400
    assert requests.get(_url("CUST-DOES-NOT-EXIST"), headers=admin).status_code == 404
    assert requests.get(f"{BASE_URL}/api/vault/unknown", headers=admin).status_code == 404


def test_a_staff_read_is_not_served_when_the_audit_row_is_refused(served_customer, monkeypatch):
    customer_id, _headers = served_customer

    class Refusing:
        def log(self, **_row):
            raise RuntimeError("audit store is down")

    monkeypatch.setattr(portal, "audit", Refusing())
    status, body = api_customer_vault.dispatch_get(
        f"/api/vault/customer/{customer_id}/reports/medical", {"role": "admin", "username": "admin"}, {})
    assert status == 503 and "report" not in body


def test_a_staff_read_is_not_served_when_there_is_no_audit_service(served_customer, monkeypatch):
    customer_id, _headers = served_customer
    path = f"/api/vault/customer/{customer_id}/reports/medical"
    monkeypatch.setattr(portal, "audit", None)
    status, body = api_customer_vault.dispatch_get(path, {"role": "underwriter", "username": "uw"}, {})
    assert status == 503 and "report" not in body
    status, body = api_customer_vault.dispatch_get(
        path, {"role": "customer", "username": "vault.api@example.com", "customer_id": customer_id}, {})
    assert status == 200 and body["report"]["summary"]["documents_used"] == 1


def test_the_page_is_served_in_the_unified_shell_and_linked():
    page = requests.get(f"{BASE_URL}/vault-report.html")
    assert page.status_code == 200
    html = page.text
    assert '<body class="phins-unified" data-phins-vqa="header">' in html
    for asset in ("/phins-theme.css", "/phins-surface.css", "/ui-clarity.js", "/assessments-nav.js", "/phins-logo.svg"):
        assert asset in html
    assert "/api/vault/customer/" in html and "/api/assessment-center/upload" in html
    assert "mislaka" not in html.lower()
    assessment_center = requests.get(f"{BASE_URL}/assessment-center.html").text
    assert 'href="/vault-report.html"' in assessment_center

    # Both headers use the dashboard's pill navigation, from the shared surface stylesheet.
    for served in (html, assessment_center):
        assert '<nav class="phins-nav phins-nav-pills">' in served
    surface = requests.get(f"{BASE_URL}/phins-surface.css").text
    # Only the nav's own links are pills: the Assessments menu inside the nav keeps its own links.
    assert ".phins-nav-pills a" not in surface
    pills = surface[surface.index("body.phins-unified .phins-nav.phins-nav-pills > a,"):]
    assert "text-decoration: none;" in pills[:pills.index("}")]
    assert "border-radius: 8px;" in pills[:pills.index("}")]

    from security import access_hierarchy
    assert "/vault-report.html" in access_hierarchy.SHARED_OPERATIONAL_PAGES


def test_the_page_offers_the_staff_view_to_every_role_the_api_serves():
    import re

    html = (ROOT / "web_portal" / "static" / "vault-report.html").read_text(encoding="utf-8")
    listed = re.search(r"var STAFF_ROLES = \[([^\]]*)\];", html)
    assert listed, "the page no longer lists its staff roles"
    assert set(re.findall(r"'([a-z_]+)'", listed.group(1))) == set(api_customer_vault.MEDICAL_STAFF_ROLES)


def _page_function(html: str, name: str) -> str:
    """The source of one top-level function of the page script."""
    start = html.index(f"  function {name}(")
    depth = 0
    for position in range(html.index("{", start), len(html)):
        depth += {"{": 1, "}": -1}.get(html[position], 0)
        if depth == 0:
            return html[start:position + 1]
    raise AssertionError(f"{name} is not closed")


def _run_page_script(body: str, functions=("toBase64", "sha256Hex", "compareStored", "uploadSummary")):
    import subprocess

    html = (ROOT / "web_portal" / "static" / "vault-report.html").read_text(encoding="utf-8")
    script = "\n".join([_page_function(html, name) for name in functions] + [body])
    completed = subprocess.run(["node", "--input-type=module", "-e", script], check=False,
                               capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_the_page_hashes_and_sends_the_same_bytes():
    import hashlib

    payload = bytes(range(256)) * 400  # crosses the base64 chunk boundary
    result = _run_page_script(f"""
        const bytes = new Uint8Array({len(payload)});
        for (let i = 0; i < bytes.length; i++) bytes[i] = i % 256;
        global.window = {{ crypto: globalThis.crypto }};
        const withCrypto = await sha256Hex(bytes.buffer);
        global.window = {{}};
        const withoutCrypto = await sha256Hex(bytes.buffer);
        console.log(JSON.stringify({{ sha: withCrypto, none: withoutCrypto, b64: toBase64(bytes.buffer) }}));
    """)
    assert result["sha"] == hashlib.sha256(payload).hexdigest()
    assert result["b64"] == base64.b64encode(payload).decode("ascii")
    assert result["none"] == ""


def test_the_page_says_a_checksum_matches_only_when_it_compared_it():
    good, other = "a" * 64, "b" * 64
    result = _run_page_script(f"""
        const report = {{ documents: [
          {{ document_id: 'DOC-1', sha256: '{good.upper()}', integrity: 'verified' }},
          {{ document_id: 'DOC-2', sha256: '{other}', integrity: 'verified' }},
          {{ document_id: 'DOC-3', sha256: '{good}', integrity: 'checksum_mismatch' }},
        ] }};
        const file = (name, id, sha) => ({{ name, documentId: id, sha256: sha }});
        console.log(JSON.stringify({{
          matched: uploadSummary([file('a.pdf', 'DOC-1', '{good}')], [], report),
          differs: uploadSummary([file('a.pdf', 'DOC-1', '{good}'), file('b.pdf', 'DOC-2', '{good}')], [], report),
          withheld: uploadSummary([file('c.pdf', 'DOC-3', '{good}')], [], report),
          noCrypto: uploadSummary([file('a.pdf', 'DOC-1', '')], [], report),
          notListed: uploadSummary([file('d.pdf', 'DOC-9', '{good}')], [], report),
          noReport: uploadSummary([file('a.pdf', 'DOC-1', '{good}')], [], null),
          failed: uploadSummary([file('a.pdf', 'DOC-1', '{good}')], ['e.pdf: 400'], report),
          nothing: uploadSummary([], ['e.pdf: not sent'], report),
        }}));
    """)
    assert result["matched"] == {"message": "1 stored. The stored checksum matches the file you chose.", "kind": "ok"}

    differs = result["differs"]
    assert differs["kind"] == "error"
    assert "b.pdf (stored checksum differs from your file)" in differs["message"]
    assert "1 stored checksums match" in differs["message"] and "Nothing was overwritten" in differs["message"]

    assert result["withheld"]["kind"] == "error"
    assert "c.pdf (stored bytes no longer match their checksum)" in result["withheld"]["message"]

    for case in ("noCrypto", "notListed", "noReport"):
        assert result[case]["kind"] == "", case
        assert "match" not in result[case]["message"], case
        assert "Not compared with your file" in result[case]["message"], case

    assert result["failed"]["kind"] == "error" and "Not stored: e.pdf: 400." in result["failed"]["message"]
    assert "The stored checksum matches" in result["failed"]["message"]
    assert result["nothing"] == {"message": "0 stored. Not stored: e.pdf: not sent.", "kind": "error"}


_PAGE_STATE = """
    var customerId = 'CUST-A', uploading = false, lateFiles = [], staff = true, reportRequests = 0,
        reportShown = { key: null, request: 0 }, activeTab = 'medical';
    const elements = {}, statuses = {}, rendered = [], renderedDocuments = [], posts = [], reportCalls = [], waiting = [];
    function modelChanged() {}
    function $(id) { return elements[id] || (elements[id] = { disabled: false, value: '' }); }
    function isStaff() { return staff; }
    function setStatus(id, text, kind) { statuses[id] = { text, kind: kind || '' }; }
    function render(body) {
      rendered.push(body.report.customer_id);
      renderedDocuments.push((body.report.documents || []).map((row) => row.document_id));
    }
    function readBytes(file) { return Promise.resolve(file.name); }
    function sha256Hex(name) { return Promise.resolve('sha-' + name); }
    function toBase64(name) { return 'b64-' + name; }
    global.window = { location: { href: 'http://phins.test/vault-report.html' }, history: { replaceState() {} } };
    const answer = (status, body) => ({ ok: status < 400, status, json: () => Promise.resolve(body) });
    // Each request waits until the test lets it through, so the test decides what happens in between.
    function api(path, options) {
      return new Promise((resolve) => waiting.push({ path, body: options && JSON.parse(options.body), resolve }));
    }
    const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
    async function next() { await settle(); return waiting.shift(); }
"""


def test_an_upload_stays_with_the_customer_chosen_when_it_started():
    result = _run_page_script(_PAGE_STATE + """
        const locks = () => ['customer-select', 'customer-id', 'open-customer', 'choose-files'].map((id) => $(id).disabled);
        const done = upload([{ name: 'a.pdf', type: 'application/pdf' }, { name: 'b.pdf', type: 'application/pdf' }]);
        const first = await next();
        const lockedDuring = locks(), uploadingDuring = uploading;
        // Files dropped while the upload runs are not sent, and are reported.
        await upload([{ name: 'late.pdf', type: 'application/pdf' }]);
        // Even if the selection moved, the remaining files go to the first customer.
        customerId = 'CUST-B';
        first.resolve(answer(201, { document_id: 'DOC-a' }));
        const second = await next();
        customerId = 'CUST-A';
        second.resolve(answer(201, { document_id: 'DOC-b' }));
        const report = await next();
        report.resolve(answer(200, { report: { customer_id: 'CUST-A', generated_at: '2026-12-11T09:00:00Z', documents: [
          { document_id: 'DOC-a', sha256: 'sha-a.pdf', integrity: 'verified' },
          { document_id: 'DOC-b', sha256: 'sha-b.pdf', integrity: 'verified' } ] } }));
        await done;
        console.log(JSON.stringify({ lockedDuring, uploadingDuring, lockedAfter: locks(), uploadingAfter: uploading,
          owners: [first.body.customer_id, second.body.customer_id], reportPath: report.path,
          nothingElseSent: waiting.length === 0, status: statuses['upload-status'] }));
    """, functions=("reportKey", "compareStored", "uploadSummary", "loadReport", "holdCustomer", "upload"))

    assert result["lockedDuring"] == [True] * 4 and result["uploadingDuring"] is True
    assert result["lockedAfter"] == [False] * 4 and result["uploadingAfter"] is False
    assert result["owners"] == ["CUST-A", "CUST-A"]
    assert result["reportPath"] == "/api/vault/customer/CUST-A/reports/medical"
    assert result["nothingElseSent"] is True
    status = result["status"]
    assert status["kind"] == "error"
    assert "2 stored. Each stored checksum matches the file you chose." in status["text"]
    assert "Not stored: late.pdf: added while another upload was running, not sent." in status["text"]

    html = (ROOT / "web_portal" / "static" / "vault-report.html").read_text(encoding="utf-8")
    assert "if (uploading) return;" in html
    assert "if (uploading) { this.value = customerId; return; }" in html


def test_a_report_that_arrives_after_another_customer_was_chosen_is_not_shown():
    result = _run_page_script(_PAGE_STATE + """
        const forA = loadReport();
        const requestA = await next();
        customerId = 'CUST-B';
        const forB = loadReport();
        const requestB = await next();
        requestB.resolve(answer(200, { report: { customer_id: 'CUST-B', generated_at: '2026-12-11T09:00:00Z', documents: [] } }));
        const shownB = await forB;
        requestA.resolve(answer(200, { report: { customer_id: 'CUST-A', generated_at: '2026-12-11T09:00:00Z', documents: [] } }));
        const shownA = await forA;
        // An answer that fails late does not put an error under the other customer either.
        customerId = 'CUST-A';
        const failing = loadReport();
        const requestFailing = await next();
        customerId = 'CUST-B';
        const before = statuses['report-status'].text;
        requestFailing.resolve(answer(503, { error: 'The access record could not be written.' }));
        const shownFailing = await failing;
        console.log(JSON.stringify({ paths: [requestA.path, requestB.path], rendered,
          shownA, shownB: shownB && shownB.customer_id, shownFailing,
          statusKept: statuses['report-status'].text === before }));
    """, functions=("reportKey", "loadReport"))

    assert result["paths"] == ["/api/vault/customer/CUST-A/reports/medical", "/api/vault/customer/CUST-B/reports/medical"]
    assert result["rendered"] == ["CUST-B"]
    assert result["shownB"] == "CUST-B" and result["shownA"] is None and result["shownFailing"] is None
    assert result["statusKept"] is True


def test_a_customers_own_report_is_shown_when_their_id_arrives_while_it_loads():
    """A customer reads `me`; learning their id meanwhile is not another customer being chosen."""
    result = _run_page_script(_PAGE_STATE + """
        staff = false; customerId = '';
        const own = loadReport();
        const request = await next();
        customerId = 'CUST-A';
        request.resolve(answer(200, { report: { customer_id: 'CUST-A', generated_at: '2026-12-11T09:00:00Z', documents: [] } }));
        const shown = await own;
        console.log(JSON.stringify({ path: request.path, rendered, shown: shown && shown.customer_id }));
    """, functions=("reportKey", "loadReport"))

    assert result == {"path": "/api/vault/customer/me/reports/medical", "rendered": ["CUST-A"], "shown": "CUST-A"}


@pytest.mark.parametrize("late_status", [200, 500])
def test_an_earlier_report_request_that_answers_late_does_not_replace_the_newer_report(late_status):
    result = _run_page_script(_PAGE_STATE + """
        staff = false; customerId = '';
        const report = (documents) => ({ report: { customer_id: 'CUST-A', generated_at: '2026-12-11T09:00:00Z', documents } });
        const early = loadReport();
        const earlyRequest = await next();
        customerId = 'CUST-A';
        const newer = loadReport();
        (await next()).resolve(answer(200, report([{ document_id: 'DOC-new' }])));
        await newer;
        const statusAfterNewer = statuses['report-status'];
        earlyRequest.resolve(answer(LATE, LATE === 200 ? report([]) : { error: 'late failure' }));
        const earlyReport = await early;
        console.log(JSON.stringify({ renderedDocuments, unchanged: statuses['report-status'] === statusAfterNewer,
          kind: statuses['report-status'].kind, earlyReport: earlyReport && earlyReport.documents }));
    """.replace("LATE", str(late_status)), functions=("reportKey", "loadReport"))

    assert result["renderedDocuments"] == [["DOC-new"]]
    assert result["unchanged"] is True and result["kind"] == "ok"
    # The caller still gets its own answer, so an upload can be compared with the report it asked for.
    assert result["earlyReport"] == ([] if late_status == 200 else None)


@pytest.mark.parametrize("failure_first", [True, False])
def test_a_report_newer_than_the_one_on_the_page_is_shown_even_when_a_later_request_fails(failure_first):
    result = _run_page_script(_PAGE_STATE + """
        staff = false;
        const report = (documents) => ({ report: { customer_id: 'CUST-A', generated_at: '2026-12-11T09:00:00Z', documents } });
        const first = loadReport();
        (await next()).resolve(answer(200, report([])));
        await first;
        const second = loadReport(), secondRequest = await next();
        const third = loadReport(), thirdRequest = await next();
        const succeed = () => secondRequest.resolve(answer(200, report([{ document_id: 'DOC-new' }])));
        const fail = () => thirdRequest.resolve(answer(500, { error: 'later failure' }));
        if (FAILURE_FIRST) { fail(); await third; succeed(); await second; }
        else { succeed(); await second; fail(); await third; }
        console.log(JSON.stringify({ renderedDocuments, status: statuses['report-status'] }));
    """.replace("FAILURE_FIRST", "true" if failure_first else "false"), functions=("reportKey", "loadReport"))

    assert result["renderedDocuments"] == [[], ["DOC-new"]]
    # The line under the report is about whichever answer came last.
    assert result["status"]["kind"] == ("ok" if failure_first else "error")


def test_a_report_for_the_customer_staff_went_back_to_is_shown_after_another_customers_report():
    result = _run_page_script(_PAGE_STATE + """
        const report = (id) => ({ report: { customer_id: id, generated_at: '2026-12-11T09:00:00Z', documents: [] } });
        const firstA = loadReport(), requestA = await next();
        customerId = 'CUST-B';
        const forB = loadReport();
        (await next()).resolve(answer(200, report('CUST-B')));
        await forB;
        customerId = 'CUST-A';
        const secondA = loadReport(), failing = await next();
        requestA.resolve(answer(200, report('CUST-A')));
        await firstA;
        failing.resolve(answer(500, { error: 'later failure' }));
        await secondA;
        console.log(JSON.stringify({ rendered }));
    """, functions=("reportKey", "loadReport"))

    assert result["rendered"] == ["CUST-B", "CUST-A"]


def test_the_address_the_page_was_opened_with_does_not_replace_a_customer_staff_chose_meanwhile():
    script = _PAGE_STATE + """
        var role = 'admin', STORED = {};
        const esc = (text) => String(text);
        global.window.location.href = 'http://phins.test/vault-report.html?customer_id=CUST-URL';
        customerId = CHOSEN;
        start();
        (await next()).resolve(answer(200, { role: 'admin' }));
        const list = await next();
        const done = CHOSEN ? upload([{ name: 'a.pdf', type: 'application/pdf' }]) : null;
        const post = CHOSEN ? await next() : null;
        list.resolve(answer(200, { items: [{ customer_id: 'CUST-URL' }, { customer_id: 'CUST-TYPED' }] }));
        await settle(); await settle();
        const afterList = customerId, selected = $('customer-select').value;
        let reportPath = null;
        if (post) {
          post.resolve(answer(201, { document_id: 'DOC-a' }));
          const report = await next();
          reportPath = report.path;
          report.resolve(answer(200, { report: { customer_id: 'CUST-TYPED', generated_at: '2026-12-11T09:00:00Z',
            documents: [{ document_id: 'DOC-a', sha256: 'sha-a.pdf', integrity: 'verified' }] } }));
          await done;
        } else {
          reportPath = (await next()).path;
        }
        console.log(JSON.stringify({ afterList, selected, reportPath, sentFor: post && post.body.customer_id,
          status: statuses['upload-status'] || null }));
    """
    functions = ("reportKey", "compareStored", "uploadSummary", "loadReport", "holdCustomer", "upload", "start")

    chosen = _run_page_script(script.replace("CHOSEN", "'CUST-TYPED'"), functions=functions)
    assert chosen["afterList"] == "CUST-TYPED" and chosen["selected"] == "CUST-TYPED"
    assert chosen["sentFor"] == "CUST-TYPED"
    assert chosen["reportPath"] == "/api/vault/customer/CUST-TYPED/reports/medical"
    assert chosen["status"] == {"text": "1 stored. The stored checksum matches the file you chose.", "kind": "ok"}

    untouched = _run_page_script(script.replace("CHOSEN", "''"), functions=functions)
    assert untouched["afterList"] == "CUST-URL" and untouched["selected"] == "CUST-URL"
    assert untouched["reportPath"] == "/api/vault/customer/CUST-URL/reports/medical"


def test_the_upload_answer_names_the_document_the_report_lists_with_the_files_own_checksum(served_customer):
    """What the page compares: the id the upload returns, and the checksum the report lists for it."""
    import hashlib

    customer_id, headers = served_customer
    payload = corpus.MEDICAL_HE.encode("utf-8")
    stored = requests.post(f"{BASE_URL}/api/assessment-center/upload", headers=headers, json={
        "file_name": "visit_summary.txt", "mime_type": "text/plain", "category": "medical",
        "file_data_b64": base64.b64encode(payload).decode("ascii"), "customer_id": customer_id,
    })
    assert stored.status_code == 201, stored.text
    document_id = stored.json()["document_id"]
    assert document_id

    rows = {row["document_id"]: row for row in requests.get(_url("me"), headers=headers).json()["report"]["documents"]}
    assert rows[document_id]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert rows[document_id]["integrity"] == "verified"

    html = (ROOT / "web_portal" / "static" / "vault-report.html").read_text(encoding="utf-8")
    assert "body.document_id" in html and "response.json()" in _page_function(html, "upload")
    assert "stored with their checksums" not in html


def test_text_from_an_uploaded_file_is_escaped_in_the_document(vault):
    _service, _customers, upload, report = vault
    hostile = corpus.MEDICAL_EN.replace("Hypothyroidism (E03.9)", 'Hypothyroidism <img src=x onerror="alert(1)"> (E03.9)')
    hostile = hostile.replace("Penicillin (rash)", "Penicillin <script>alert(2)</script>")
    upload('<svg onload="alert(3)">.txt', hostile)
    html = report()["document_html"]
    assert "<img src=x" not in html and "<script>alert(2)" not in html and "<svg onload" not in html
    assert "&lt;img src=x" in html or "onerror" not in html
