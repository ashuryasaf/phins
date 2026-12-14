"""The private model reader for court papers, credit reports, payslips and policy schedules.

Covers when it is on, what is sent (masked lines of eligible documents only),
what is kept (a value written on its cited line), what is stored (write-once,
encrypted, sealed; a broken record is withheld and not replaced), and who may
read or start a reading through the API.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_data_assessment_baseline as corpus  # noqa: E402

from services import customer_identity_service as identity  # noqa: E402
from services.document_processing_service import DocumentProcessingService  # noqa: E402
from services.llm_providers import LLMValidationError, OpenAICompatibleProvider  # noqa: E402
from services.vault import model_reader, model_reader_store  # noqa: E402
from services.vault.reading import DocumentReading, _lines  # noqa: E402

import web_portal.server as portal  # noqa: E402
from web_portal import api_customer_vault  # noqa: E402

BASE_URL = os.environ.get("TEST_BASE_URL", "http://localhost:8000")
NATIONAL_ID = corpus.NATIONAL_ID
MASK = model_reader.MASK
OTHER_ID = corpus._israeli_id("98765432")
CUSTOMER = "CUST-VMR-1"
LOCAL = "http://127.0.0.1:11434/v1/chat/completions"

CREDIT_REPLY = [
    {"label": "Credit score", "value": "742", "line": 3},
    {"label": "Mortgage outstanding", "value": "864300", "line": 7},
    {"label": "Late payments", "value": "2", "line": 14},
    {"label": "Negative events", "value": "No bankruptcies", "line": 13},
    # None of these is written on the line the model cites.
    {"label": "Late payments", "value": "3", "line": 14},
    {"label": "Original mortgage", "value": "200", "line": 7},
    {"label": "Customer ID", "value": NATIONAL_ID, "line": 2},
    {"label": "Heading", "value": "ACTIVE FACILITIES", "line": 5},
    {"label": "Negative events", "value": "NEGATIVE EVENTS (LAST 36 MONTHS)", "line": 12},
    {"label": "Credit score", "value": "742", "line": 3},
    # A dash in an empty table cell is not a value.
    {"label": "Monthly payment", "value": "-", "line": 9},
]
LEGAL_REPLY = [
    {"label": "Amount of claim", "value": "NIS 486,000", "line": 9},
    {"label": "Insurer's ground", "value": "pre-existing back condition", "line": 14},
    {"label": "Rejection date", "value": "18 November 2025", "line": 14},
    {"label": "Plaintiff's position", "value": "non-disclosure", "line": 15},
    {"label": "Counsel licence", "value": "54321", "line": 18},
    {"label": "Case number", "value": "45871-03-26", "line": 4},
]


class Scripted:
    """A model that answers from a script, keyed by a word in the lines it is sent."""

    def __init__(self, replies, fail_on=None):
        self.replies, self.fail_on, self.sent = replies, fail_on, []

    def structured_completion(self, system_prompt, user_content, schema):
        self.sent.append(user_content)
        if self.fail_on and self.fail_on in user_content:
            raise LLMValidationError("reply did not match the schema")
        for word, facts in self.replies.items():
            if word in user_content:
                return {"facts": facts}
        return {"facts": []}


def _settings(**changes) -> model_reader.ReaderConfig:
    values = {"endpoint": LOCAL, "model": "test-model", "batch_lines": 60}
    values.update(changes)
    return model_reader.ReaderConfig(**values)


def _reading(text: str, name: str = "paper.txt") -> DocumentReading:
    return DocumentReading(document_id="DOC-T", file_name=name, sha256="0" * 64, text=text,
                           lines=_lines(text, []), method="plain text")


@pytest.fixture
def customer():
    customers = {CUSTOMER: {"id": CUSTOMER, "name": "Daniel Levi", "dob": "1968-03-14"}}
    identity.set_identity(customers, CUSTOMER, NATIONAL_ID, "IL", source="admin", actor="test")
    return customers[CUSTOMER]


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    """Readings are kept in this process for these tests; the database store has its own test below."""
    monkeypatch.setattr(model_reader_store, "_db_mode", lambda: False)
    model_reader_store.reset_memory_store()
    yield
    model_reader_store.reset_memory_store()


@pytest.fixture
def vault(tmp_path, customer):
    """A real document service in a temp folder and a reader service driven by a scripted model."""
    documents = DocumentProcessingService(storage_root=str(tmp_path / "documents"))

    def upload(name: str, data, customer_id: str = CUSTOMER):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        return documents.upload_document(
            file_name=name, file_data_b64=base64.b64encode(raw).decode("ascii"), customer_id=customer_id,
            uploaded_by="test", uploaded_by_role="admin", skip_processing=True).document_id

    model = Scripted({"CREDIT DATA REPORT": CREDIT_REPLY, "STATEMENT OF CLAIM": LEGAL_REPLY})
    state = {"settings": _settings()}
    service = model_reader_store.ModelReaderService(
        provider_factory=lambda settings, context: model, settings=lambda: state["settings"])
    return documents, upload, service, model, state


def _read(service, documents, customer, document_id):
    status, body = service.request_read(CUSTOMER, customer, documents, document_id)
    assert service.wait_idle(20)
    return status, body


def _row(service, documents, customer, document_id, staff=True):
    view = service.overview(CUSTOMER, customer, documents, staff=staff)
    return next(row for row in view["documents"] if row["document_id"] == document_id), view


# ── Whether the reader is on ──────────────────────────────────────────────────

def test_the_reader_is_off_until_an_address_and_a_model_are_set(monkeypatch):
    for name in (model_reader.ENDPOINT_ENV, model_reader.MODEL_ENV):
        monkeypatch.delenv(name, raising=False)
    # The assessment AI's settings do not switch this reader on.
    monkeypatch.setenv("PHINS_ASSESSMENT_AI_ENABLED", "true")
    monkeypatch.setenv("PHINS_ASSESSMENT_AI_ENDPOINT", "https://llm.example.com/v1/chat/completions")
    monkeypatch.setenv("PHINS_ASSESSMENT_AI_MODEL", "some-model")
    monkeypatch.setenv("PHINS_ASSESSMENT_AI_API_KEY", "key")
    settings = model_reader.config()
    assert not settings.enabled and settings.endpoint == "" and settings.api_key == ""
    assert settings.public(staff=True)["reason"]

    monkeypatch.setenv(model_reader.ENDPOINT_ENV, LOCAL)
    assert not model_reader.config().enabled
    monkeypatch.setenv(model_reader.MODEL_ENV, "local-model")
    settings = model_reader.config()
    assert settings.enabled and settings.where == "this machine"
    assert settings.public() == {"enabled": True, "model": "local-model"}
    assert settings.public(staff=True)["where"] == "this machine"


@pytest.mark.parametrize("address, allowed, where", [
    ("http://127.0.0.1:8080/v1/chat/completions", True, "this machine"),
    ("http://localhost:11434/v1/chat/completions", True, "this machine"),
    ("https://models.internal.example/v1/chat/completions", True, "models.internal.example"),
    ("http://models.internal.example/v1/chat/completions", False, ""),
    ("http://10.0.0.7:8080/v1/chat/completions", False, ""),
    ("ftp://127.0.0.1/model", False, ""),
])
def test_the_address_rule_is_the_platforms(monkeypatch, address, allowed, where):
    monkeypatch.setenv(model_reader.ENDPOINT_ENV, address)
    monkeypatch.setenv(model_reader.MODEL_ENV, "m")
    settings = model_reader.config()
    assert settings.enabled is allowed
    assert settings.public(staff=True)["where"] == where


def test_the_method_names_the_model_and_the_prompt():
    method = model_reader.method(_settings())
    template = model_reader.prompt()
    assert method["model"] == "test-model" and method["prompt_sha256"] == template.sha256
    assert method["prompt_id"] == "vault-model-reader-v1"
    assert model_reader.method(_settings(model="other")) != method


# ── What a line may carry ─────────────────────────────────────────────────────

def test_a_value_must_be_a_whole_figure_or_whole_words_on_its_line():
    late = "2 late payments over 30 days (Isracard, 03/2025 and 07/2025)."
    assert model_reader.find_on_line("2", late) and not model_reader.find_on_line("3", late)
    row = "Bank Leumi      Mortgage     1,200,000    864,300       5,480     Current"
    assert model_reader.find_on_line("864300", row) and model_reader.find_on_line("864,300", row)
    assert not model_reader.find_on_line("200", row) and not model_reader.find_on_line("64,300", row)
    assert not model_reader.find_on_line("art", "the other party")
    assert model_reader.find_on_line("אלביט מערכות", 'מעסיק: אלביט מערכות בע"מ')
    assert model_reader.find_on_line("28,900.00", "ברוטו: 28,900.00")
    assert not model_reader.find_on_line("8,900.00", "ברוטו: 28,900.00")


def test_identity_numbers_are_hidden_before_a_line_is_sent(customer):
    for text in (corpus.CREDIT_EN, corpus.LEGAL_EN, corpus.PAYSLIP_HE):
        reading = _reading(text)
        masked = "\n".join(model_reader.mask_lines(reading.lines, customer))
        assert NATIONAL_ID not in masked and NATIONAL_ID[-4:] in masked
    # Written with separators, and another person's number under an ID label, are hidden too.
    spaced = f"Subject: Daniel Levi, {NATIONAL_ID[:3]}-{NATIONAL_ID[3:6]}-{NATIONAL_ID[6:]}\nSpouse ID: {OTHER_ID}\n"
    masked = "\n".join(model_reader.mask_lines(_reading(spaced).lines, customer))
    assert NATIONAL_ID[:3] + "-" not in masked and OTHER_ID not in masked
    # Amounts, dates and policy numbers are left as written.
    assert "864,300" in "\n".join(model_reader.mask_lines(_reading(corpus.CREDIT_EN).lines, customer))


@pytest.mark.parametrize("written", [
    "{a} {b} {c}", "{a}-{b}-{c}", "{a}.{b}.{c}", "{a}{b}{c2}-{d}", "{a}{b}{c2} {d}",
])
@pytest.mark.parametrize("label", ["ID: ", "ID No. ", "ת.ז. ", "מספר זהות: ", "Spouse ", "בן זוג "])
def test_another_persons_number_written_in_groups_is_hidden(customer, written, label):
    # Nine digits of another person, written with spaces, hyphens or dots, with and without an ID label.
    number = written.format(a=OTHER_ID[:3], b=OTHER_ID[3:6], c=OTHER_ID[6:], c2=OTHER_ID[6:8], d=OTHER_ID[8])
    [masked] = model_reader.mask_lines(_reading(f"{label}{number}, born 02/05/1971\n").lines, customer)
    digits = re.sub(r"\D", "", masked.split(",")[0])
    assert digits == OTHER_ID[-4:], masked
    assert masked.endswith(", born 02/05/1971")
    # The model's own text is stored under the same rule.
    assert re.sub(r"\D", "", model_reader._shown(f"{label}{number}", 200)) == OTHER_ID[-4:]


@pytest.mark.parametrize("line", [
    "Report date: 01.11.2026, due 01-12-2026, issued 2026-11-01",
    "Civil Case No. 45871-03-26",
    "Credit score: 742 (scale 300-1000)",
    "Bank Leumi Mortgage 1,200,000 864,300 5,480 Current",
    "שכר יסוד 182.00 158.00 28,756.00",
    "Gross 28900.00 net 19234.55",
    "Sum insured 1 200 000 ILS (1.200.000)",
    "Policy number 7741-220915",
    "Tax years 2020-2026",
    "ID: 123456782    Report date: 01/11/2026".replace("123456782", "•••••6782"),
    "Civil Case No. 45871-03-26, hearing 12 2027",
    "Hours 186 rate 45 gross 8370",
    "5000 1200 300 4500",
    "Premium 1 200 000 over 240 months",
    "182.00 158.00 28,756.00 12 5",
])
def test_figures_that_are_not_identity_numbers_are_left_as_written(customer, line):
    assert model_reader.mask_lines(_reading(line + "\n").lines, customer) == [line]


def test_a_number_after_an_id_label_does_not_take_the_next_figure_with_it(customer):
    [masked] = model_reader.mask_lines(_reading(f"ID: {OTHER_ID} 3 late payments, 01/11/2026\n").lines, customer)
    assert masked == f"ID: •••••{OTHER_ID[-4:]} 3 late payments, 01/11/2026"


def _split(number: str, separator: str) -> str:
    return separator.join((number[:3], number[3:6], number[6:]))


@pytest.mark.parametrize("separator", [" ", "-", "."])
@pytest.mark.parametrize("line", [
    "{n} 2026", "12 {n}", "page 3 {n}", "{n} 5", "Account 5 {n} balance 4500", "tel 03 {n}", "Levi,{n}",
    "{n} 01/02/2026", "{n} 12.50", "14 12 2026 {n}", "{n} 1,200", "2026-11-01 {n} 3",
])
def test_a_grouped_number_beside_another_number_is_hidden(customer, separator, line):
    # Another person's nine digits, written in groups, on a line that carries other figures.
    written = line.format(n=_split(OTHER_ID, separator))
    [masked] = model_reader.mask_lines(_reading(written + "\n").lines, customer)
    shown = re.sub(r"\D", "", masked)
    assert OTHER_ID[:5] not in shown and OTHER_ID[1:6] not in shown and OTHER_ID[2:7] not in shown, masked
    assert MASK in masked
    # The model's own text is stored under the same rule, and hiding twice changes nothing.
    assert model_reader._shown(written, 200) == model_reader.hide_numbers(written)
    assert model_reader.hide_numbers(masked) == masked


@pytest.mark.parametrize("line, expected", [
    ("{n} 2026", "{h} 2026"), ("page 3 {n}", "page 3 {h}"), ("Account 5 {n} balance 4500", "Account 5 {h} balance 4500"),
    ("{n} 01/02/2026", "{h} 01/02/2026"), ("{n} 12.50", "{h} 12.50"), ("{n} 1,200", "{h} 1,200"),
])
def test_the_figure_beside_a_hidden_number_is_left_when_it_cannot_be_part_of_it(customer, line, expected):
    hidden = MASK * 5 + OTHER_ID[-4:]
    for separator in (" ", "-", "."):
        written = line.format(n=_split(OTHER_ID, separator))
        assert model_reader.mask_lines(_reading(written + "\n").lines, customer) == [expected.format(h=hidden)]


@pytest.mark.parametrize("written, rest", [
    ("{a} {b} {c}", " 4500"), ("{a} {b} {c}", " 12 2026"), ("{a}-{b}-{c}", " 4500"), ("{a}.{b}.{c}", " 3 late payments"),
    ("{a}{b}{c2} {d}", " 4500"), ("{a}{b}{c2}-{d}", " 4500 12"), ("{a}{b}{c}", " 4 500"), ("{a}{b} {c}", " 250"),
])
@pytest.mark.parametrize("label", ["ID: ", "ID No. ", "ת.ז. ", "מספר זהות: "])
def test_a_labelled_number_written_in_groups_leaves_the_figures_after_it(customer, written, rest, label):
    number = written.format(a=OTHER_ID[:3], b=OTHER_ID[3:6], c=OTHER_ID[6:], c2=OTHER_ID[6:8], d=OTHER_ID[8])
    [masked] = model_reader.mask_lines(_reading(f"{label}{number}{rest}\n").lines, customer)
    assert masked == f"{label}{MASK * 5}{OTHER_ID[-4:]}{rest}"


def test_hiding_twice_changes_nothing_when_a_long_run_stood_after_a_dot():
    # 98.7654324 keeps its 98 after the run is hidden. Read again, 186 45 98 is not a stretch of its own.
    once = model_reader.hide_numbers("186 45 98.7654324 300-1000")
    assert once == f"186 45 98.{MASK * 3}4324 300-1000"
    assert model_reader.hide_numbers(once) == once


def test_a_row_of_whole_figures_that_could_hold_a_number_is_hidden(customer):
    # 186 45 8370 is written the way a nine-digit number in groups is. Nothing on the line says it is not one.
    [masked] = model_reader.mask_lines(_reading("186 45 8370 250\n").lines, customer)
    assert masked == MASK * 8 + "0250"
    # With two spaces between the columns, or decimals, the same figures are a row of figures.
    for row in ("186  45  8370  250", "186.00 45.00 8,370.00 250"):
        assert model_reader.mask_lines(_reading(row + "\n").lines, customer) == [row]


def test_a_labelled_number_does_not_take_a_date_or_an_amount_with_it(customer):
    [masked] = model_reader.mask_lines(_reading("ID: 53124 01/02/2026\nID: 531 246 12.50\n").lines, customer)[:1]
    assert masked == f"ID: {MASK}3124 01/02/2026"
    assert model_reader.hide_numbers("ID: 531 246 12.50") == f"ID: {MASK * 2}1246 12.50"


@pytest.mark.parametrize("line", [
    "{n} 2026", "12 {n}", "ref {n}-2", "5 {n} 4500 12", "tel 03 {n} 7", "A{n}", "{n}, {n}",
])
def test_the_customers_own_number_is_hidden_whatever_stands_beside_it(customer, line):
    for number in (NATIONAL_ID, _split(NATIONAL_ID, " "), _split(NATIONAL_ID, "-"),
                   f"{NATIONAL_ID[:8]}-{NATIONAL_ID[8]}", f"{NATIONAL_ID[:2]} {NATIONAL_ID[2:5]}.{NATIONAL_ID[5:]}"):
        [masked] = model_reader.mask_lines(_reading(line.format(n=number) + "\n").lines, customer)
        shown = re.sub(r"\D", "", masked)
        assert NATIONAL_ID[:6] not in shown and NATIONAL_ID[2:8] not in shown, masked


@pytest.mark.parametrize("written", [
    "{a}  {b}  {c}", "{a}..{b}..{c}", "{a}- {b}- {c}", "{a} - {b} - {c}", "{a} / {b} / {c}", "{a}\u200f-{b}\u200f-{c}",
    "{a} {b}  {c}", "{a}\t{b}\t{c}",
])
def test_the_customers_own_number_is_hidden_however_its_groups_are_spaced(customer, written):
    number = written.format(a=NATIONAL_ID[:3], b=NATIONAL_ID[3:6], c=NATIONAL_ID[6:])
    for line in ("{n}", "ID {n} born 02/05/1971", "ת.ז. {n}", "5 {n} 4500", "Levi,{n}"):
        [masked] = model_reader.mask_lines(_reading(line.format(n=number) + "\n").lines, customer)
        shown = re.sub(r"\D", "", masked)
        assert NATIONAL_ID[:5] not in shown and NATIONAL_ID[1:6] not in shown and NATIONAL_ID[2:7] not in shown, masked
        assert MASK * 5 + NATIONAL_ID[-4:] in masked


def test_the_customers_own_number_of_more_than_nine_digits_is_hidden_in_groups():
    aadhaar = "234567890123"
    customers = {CUSTOMER: {"id": CUSTOMER, "name": "Daniel Levi"}}
    identity.set_identity(customers, CUSTOMER, aadhaar, "IN", source="admin", actor="test")
    for written in ("2345 6789 0123", "2345-6789-0123", "2345  6789  0123", "Aadhaar 2345 6789 0123 issued 2019"):
        [masked] = model_reader.mask_lines(_reading(written + "\n").lines, customers[CUSTOMER])
        assert "2345" not in masked and "6789" not in masked, masked
        assert MASK * 8 + "0123" in masked


@pytest.mark.parametrize("line, expected", [
    # A check digit after a hyphen is hidden with the number.
    ("{a} {b} {c}-2", "{m6}{c}2"), ("Ref {a} {b} {c}-2 due 4500", "Ref {m6}{c}2 due 4500"),
    ("{a} {b} {c2}-{d}", "{m5}{last4}"), ("{a} {b}-7", "{m3}{b}7"),
    # A figure joined to the number by a hyphen does not keep it shown.
    ("tel 03-{a} {b} {c}", "tel 03-{m5}{last4}"), ("{a} {b} {c}-2026", "{m5}{last4}-2026"),
    ("7-{a} {b} {c} 4500", "7-{m5}{last4} 4500"), ("{a} {b} {c}-1000", "{m5}{last4}-1000"),
    # Nine digits are a whole number: what a hyphen or a slash joins to its end is not read as part of it.
    ("{a} {b} {c}-03-26 hearing", "{m5}{last4}-03-26 hearing"), ("{a} {b} {c}/03/2026", "{m5}{last4}/03/2026"),
])
def test_a_grouped_number_joined_to_another_figure_by_a_hyphen_is_hidden(customer, line, expected):
    parts = dict(a=OTHER_ID[:3], b=OTHER_ID[3:6], c=OTHER_ID[6:], c2=OTHER_ID[6:8], d=OTHER_ID[8])
    written = line.format(**parts)
    [masked] = model_reader.mask_lines(_reading(written + "\n").lines, customer)
    assert masked == expected.format(m3=MASK * 3, m5=MASK * 5, m6=MASK * 6, last4=OTHER_ID[-4:], **parts)
    assert model_reader._shown(written, 200) == masked
    assert model_reader.hide_numbers(masked) == masked


@pytest.mark.parametrize("line", [
    "12 345 678.50", "186 45 8370.00", "186.00 45 8370.00", "182.00 45 8370 12.5",
    "12 345 2026-11-01", "01-12-2026 12 345", "2026-11-01 12 345 2026-12-01", "45871-03-26 12 345",
    "12 345-6", "Pages 12 345-350",
    # A single digit after a hyphen is not the check digit of a date or of an amount in the millions.
    "visit 12 03 2026-5 tablets", "2026 11 01-7 days", "paid 1 200 000-3 instalments", "1 250 000-2 units 45 300",
    # Fewer than nine digits before a case number, a date or a reading written with a slash.
    "claim 12 345 45871-03-26", "paid 120 450 12-03-2026", "120 450 12/03/2026", "72 98 120/80",
    "1234 5678 9-11-2026", "12 345 678-03-26 hearing",
])
def test_a_date_or_an_amount_with_decimals_beside_whole_figures_is_left_as_written(customer, line):
    assert model_reader.mask_lines(_reading(line + "\n").lines, customer) == [line]


@pytest.mark.parametrize("line", [
    "room 105 12 03 2026{tail} tablets", "dose 25 1 200 000{tail} instalments", "ward 3 2026 11 01{tail} days",
    "1500 12 03 2026{tail} tablets", "45 300 1 250 000{tail} units",
])
def test_a_digit_after_a_date_or_an_amount_hides_nothing_more_when_a_figure_stands_before_them(customer, line):
    """A figure before a spaced date is hidden with part of it, as nothing says where a number ends.
    The digit after the hyphen is still not the date's check digit, so it adds nothing to what is hidden."""
    [plain] = model_reader.mask_lines(_reading(line.format(tail="") + "\n").lines, customer)
    [tailed] = model_reader.mask_lines(_reading(line.format(tail="-5") + "\n").lines, customer)
    cut = line.index("{tail}") - len(line.format(tail="")) + len(plain)
    assert tailed == plain[:cut] + "-5" + plain[cut:]


@pytest.mark.parametrize("written, hidden, rest", [
    # A check digit after a hyphen or a dot belongs to the number.
    ("{a} {b} {c}-2", "{m6}{c}2", ""), ("{a} {b} {c2}-{d}", "{m5}{last4}", " 4500"),
    ("{a} {b} {c2}.{d}", "{m5}{last4}", " 4500"), ("{a}.{b}.{c}-09", "{m7}{c9}09", " 4500"),
    ("{a} {b} {c}-09", "{m7}{c9}09", ", 12"),
    # Under seven digits the number is not complete, so the next group is taken though it passes nine.
    ("{a} {b} {c}0", "{m6}{c}0", " 12"), ("12 {a}{b}{c}", "{m7}{last4}", " 3 late payments"),
    ("12 {a} {b}{c}", "{m7}{last4}", ""), ("{a}{b} {c}0", "{m6}{c}0", " 250"),
    # A figure joined to its last group by a hyphen does not cut the number short.
    ("{a} {b} {c}", "{m5}{last4}", "-2026"), ("{a} {b[0]}{b[1]} {b[2]}{c}", "{m5}{last4}", "-1000"),
])
@pytest.mark.parametrize("label", ["ID: ", "ת.ז. "])
def test_a_labelled_number_is_hidden_to_its_end(customer, written, hidden, rest, label):
    parts = dict(a=OTHER_ID[:3], b=OTHER_ID[3:6], c=OTHER_ID[6:], c2=OTHER_ID[6:8], d=OTHER_ID[8], c9=OTHER_ID[7:])
    line = f"{label}{written.format(**parts)}{rest}"
    [masked] = model_reader.mask_lines(_reading(line + "\n").lines, customer)
    shown = hidden.format(m5=MASK * 5, m6=MASK * 6, m7=MASK * 7, last4=OTHER_ID[-4:], **parts)
    assert masked == f"{label}{shown}{rest}"
    assert model_reader.hide_numbers(masked) == masked


@pytest.mark.parametrize("line, expected", [
    ("ID: 531 246 12.50", "ID: {m2}1246 12.50"), ("ID: 531 246 01-02-2026", "ID: {m2}1246 01-02-2026"),
    ("ID: 531 246 01.02.2026", "ID: {m2}1246 01.02.2026"), ("ID: 531 246 45871-03-26", "ID: {m2}1246 45871-03-26"),
    ("ID: 53124 2026-11-01", "ID: {m1}3124 2026-11-01"), ("ID: 53124 1,200", "ID: {m1}3124 1,200"),
])
def test_a_labelled_number_stops_before_a_date_an_amount_or_a_case_number(customer, line, expected):
    assert model_reader.mask_lines(_reading(line + "\n").lines, customer) == [expected.format(m1=MASK, m2=MASK * 2)]


@pytest.mark.parametrize("written, rest", [
    # The separator changes inside the number.
    ("{a}-{b} {c}", ""), ("{a} {b}-{c}", ""), ("{a}.{b} {c}", ""), ("{a} {b}.{c}", ""),
    ("{a[0]}-{a[1]}{a[2]}{b[0]}{b[1]} {b[2]}{c}", ""), ("{a} {b[0]}{b[1]}-{b[2]}{c[0]} {c[1]}{c[2]}", ""),
    ("{a}-{b} {c}", " visit 12"), ("{a}-{b[0]}{b[1]} {b[2]}{c}", ", born 02/05/1971"),
    ("{a} {b[0]}{b[1]} {b[2]}.{c}", ""), ("{a}-{b[0]}{b[1]}.{b[2]}{c}", " 2026-11-01"),
    # A dotted span that does not reach nine digits on its own is still part of the number.
    ("{a[0]}{a[1]} {a[2]}{b[0]}{b[1]}.{b[2]}{c[0]}{c[1]} {c[2]}", " 4500"),
    ("{a[0]}{a[1]}-{a[2]}{b[0]} {b[1]}.{b[2]}{c[0]}{c[1]} {c[2]}", " 2026"),
    ("{a} {b[0]}{b[1]}.{b[2]}{c[0]}.{c[1]}{c[2]}", " 2026"),
    # Nine digits are whole: the figure after them is left.
    ("{a}-{b} {c}", " 4500"), ("{a}-{b[0]}{b[1]} {b[2]}{c}", " 300"),
    # It changes after seven digits: the groups that bring the number to nine are still part of it.
    ("{a}{b[0]}{b[1]}-{b[2]}{c[0]} {c[1]}{c[2]}", " 2026"), ("{a}{b} {c[0]}-{c[1]}-{c[2]}", " 12.50"),
    # A figure is joined to its last group by a hyphen or a slash.
    ("{a} {b} {c}", "-03-26"), ("{a} {b} {c}", "/03/2026"), ("{a}{b} {c}", "-03-26 hearing"),
    ("{a}-{b} {c}", "-03-26"), ("{a}{b}{c[0]} {c[1]}{c[2]}", "-03-26"),
])
@pytest.mark.parametrize("label", ["ID: ", "ת.ז. "])
def test_a_labelled_number_is_hidden_whole_when_its_separators_change_or_a_figure_is_joined_to_it(
        customer, written, rest, label):
    parts = dict(a=OTHER_ID[:3], b=OTHER_ID[3:6], c=OTHER_ID[6:])
    [masked] = model_reader.mask_lines(_reading(f"{label}{written.format(**parts)}{rest}\n").lines, customer)
    assert masked == f"{label}{MASK * 5}{OTHER_ID[-4:]}{rest}"
    assert model_reader.hide_numbers(masked) == masked


@pytest.mark.parametrize("line, expected", [
    # A date or an amount after a number whose separator changed is left as written.
    ("ID: 987-654 12-03-2026", "ID: {m2}7654 12-03-2026"), ("ID: 987-654 12.50", "ID: {m2}7654 12.50"),
    ("ID: 987-654 1,200", "ID: {m2}7654 1,200"), ("ID: 9876543 24/03/2026", "ID: {m3}6543 24/03/2026"),
    # Nine digits are whole, so the figure after them stays; so does the one that would pass nine.
    ("ID: 987-654-324 5", "ID: {m5}4324 5"), ("ID: 98765-43 24 4500", "ID: {m5}4324 4500"),
    ("ID: 98765-432 2026", "ID: {m4}5432 2026"),
    ("ID: 987-65 432 2026", "ID: {m4}5432 2026"), ("ID: 987 65-43 2026", "ID: {m3}6543 2026"),
    ("ID: 98-765 43210 4500", "ID: {m6}3210 4500"),
    # A shorter dotted mixed ID is hidden whole, and the figure after it stays.
    ("ID: 12 345.678 2026", "ID: {m4}5678 2026"), ("ID: 98-76 5.432 2026", "ID: {m4}5432 2026"),
    ("ID: 987 654 1.200.000", "ID: {m2}7654 1.200.000"),
    # Eight digits before a case number's tail are the number.
    ("ID: 98 765 432-03-26", "ID: {m4}5432-03-26"),
    # An amount with decimals at the label, and a short figure before a date, are not a number.
    ("ID: 12.50 300", "ID: 12.50 300"), ("ID: 5 12-03-2026", "ID: 5 12-03-2026"),
    ("ID: 987 654 324.50", "ID: {m2}7654 324.50"), ("ID: 53124 12.50", "ID: {m1}3124 12.50"),
])
def test_a_labelled_number_with_changing_separators_leaves_the_figures_after_it(customer, line, expected):
    shown = expected.format(m1=MASK, m2=MASK * 2, m3=MASK * 3, m4=MASK * 4, m5=MASK * 5, m6=MASK * 6)
    assert model_reader.mask_lines(_reading(line + "\n").lines, customer) == [shown]
    assert model_reader.hide_numbers(shown) == shown


@pytest.mark.parametrize("line, expected", [
    # A dot that reads as a decimal point ends the number before five digits. Nine digits from the label are
    # still one number, so nothing of it is left as printed.
    ("ID: 987 65.43 24", "ID: {m5}4324"), ("ID: 98.76 54324", "ID: {m5}4324"),
    ("ID: 98 76.54 3 24", "ID: {m5}4324"), ("ID: 98.7 654324", "ID: {m5}4324"),
    ("ת.ז. 987 65.43 24, born 02/05/1971", "ת.ז. {m5}4324, born 02/05/1971"),
    # Dots that read as an amount in the millions.
    ("ID 98 7.654.324", "ID {m5}4324"), ("ID: 98 7.654.324 4500", "ID: {m5}4324 4500"),
    # The figure after the nine digits is left; a check digit is hidden with them.
    ("ID: 9876 5.43 24 12.50", "ID: {m5}4324 12.50"), ("ID: 987 65.43 24-1000", "ID: {m5}4324-1000"),
    ("ID: 98.76 54 324/03/2026", "ID: {m5}4324/03/2026"),
    ("ID: 987 65.43 24-2", "ID: {m6}3242"), ("ID: 98 7.65 43-24-2", "ID: {m6}3242"),
    # Dotted groups after a number already written with dots are part of it, also when they could be a date.
    ("ID: 98-7.12.2026", "ID: {m5}2026"), ("ID: 98-7.654.324", "ID: {m5}4324"),
])
def test_nine_digits_after_an_id_label_are_hidden_however_they_are_joined(customer, line, expected):
    shown = expected.format(m5=MASK * 5, m6=MASK * 6)
    assert model_reader.mask_lines(_reading(line + "\n").lines, customer) == [shown]
    assert model_reader.hide_numbers(shown) == shown


@pytest.mark.parametrize("line", [
    # Fewer than nine digits.
    "ID: 12.50 300", "ID: 987 65.43 2", "ID: 3 1.200.000",
    # A date or a court case number is among them, or the ninth digit is inside one.
    "ID: 5 12-03-2026", "ID: 7 01.02.2026", "ID: 12 345-03-26", "ID: 987 65.43 24-03-2026",
    "ID: 12.50 7 12-03-2026 2026-11-01", "ID: 0.75 2026-11-01", "ID: 12.50 45871-03-26 5.432",
    "ID: 98.76 543 24/03/2026", "ID: 987 65.43 24-03-26",
    # One of them is part of another figure, or a dot follows the ninth digit.
    "ID: 4 15.50 1,200", "ID: 98 7.65 120/80", "ID: 12 34 56789.50",
])
def test_a_short_figure_after_an_id_label_is_left_with_the_figures_beside_it(customer, line):
    assert model_reader.mask_lines(_reading(line + "\n").lines, customer) == [line]


@pytest.mark.parametrize("label, line, kept", [
    ("Loan 1,200.50 balance", "Loan 1,200.50 balance 864300", True),
    ("Rate 3.5", "Rate 3.5 balance 864300", True),
    ("Instalment 12.50", "Instalment 12 of 50, balance 864300", False),
    ("Limit 20,000", "Limit 20 accounts, 000 defaults, balance 864300", False),
    ("Loan 2 balance", "Loan 1 balance 864300", False),
])
def test_a_figure_in_the_name_of_an_item_is_read_whole(label, line, kept):
    # 1,200.50 is one figure. Read as 1, 200 and 50 it would pass on a line that carries those three apart.
    reason, number, _where = model_reader.check_item({"label": label, "value": "864300", "line": 1}, {1: line})
    assert (reason == "" and number == 1) if kept else reason == "the name of the item carries a figure that is not on the line"


@pytest.mark.parametrize("text, expected", [
    (corpus.CREDIT_EN, "credit_report"), (corpus.LEGAL_EN, "legal_claim"),
    (corpus.PAYSLIP_HE, "payslip"), (corpus.POLICY_EN, "policy_schedule"),
    ("Dear Daniel,\nThank you for your letter of 3 May.\nYours, Maya\n", model_reader.OTHER),
])
def test_the_document_type_is_decided_by_rules(text, expected):
    kind = model_reader.document_type(_reading(text).lines)
    assert kind["type"] == expected
    assert kind["evidence"] and kind["evidence"].startswith("no heading") is (expected == model_reader.OTHER)


def test_ownership_is_decided_by_the_identity_on_record(customer):
    assert model_reader.check_owner(_reading(corpus.CREDIT_EN).lines, customer)["status"] == "confirmed"
    assert model_reader.check_owner(_reading(corpus.POLICY_EN).lines, customer)["status"] == "unconfirmed"
    another = corpus.CREDIT_EN.replace(NATIONAL_ID, OTHER_ID)
    held = model_reader.check_owner(_reading(another).lines, customer)
    assert held["status"] == "held" and held["disagrees"]
    assert OTHER_ID not in json.dumps(held)
    assert model_reader.check_owner(_reading(corpus.CREDIT_EN).lines, {"id": "X"})["status"] == "unconfirmed"


# ── Reading ───────────────────────────────────────────────────────────────────

def _read_text(text, replies, customer, **settings):
    reading = _reading(text)
    model = Scripted(replies)
    content = model_reader.read(
        reading, customer, kind=model_reader.document_type(reading.lines),
        owner=model_reader.check_owner(reading.lines, customer), settings=_settings(**settings), provider=model)
    return content, model


def test_only_values_written_on_their_line_are_kept(customer):
    content, model = _read_text(corpus.CREDIT_EN, {"CREDIT DATA REPORT": CREDIT_REPLY}, customer)
    kept = {(fact["label"], fact["value"], fact["line"]) for fact in content["facts"]}
    assert kept == {("Credit score", "742", 3), ("Mortgage outstanding", "864,300", 7), ("Late payments", "2", 14),
                    ("Negative events", "No bankruptcies", 13)}
    reasons = {(item["label"], item["value"]): item["reason"] for item in content["dropped"]}
    # "3" is written on line 16, as the number of credit inquiries: it is not moved there under the model's name.
    assert reasons[("Late payments", "3")] == "the value is not written on the cited line"
    assert reasons[("Original mortgage", "200")] == "the value is not written in the document"
    assert "not written" in reasons[("Customer ID", "•••••" + NATIONAL_ID[-4:])]
    assert reasons[("Heading", "ACTIVE FACILITIES")] == "the value is a heading, not a value"
    assert reasons[("Negative events", "NEGATIVE EVENTS (LAST 36 MONTHS)")] == "the value is a heading, not a value"
    assert reasons[("Credit score", "742")] == "repeats an item already kept"
    assert reasons[("Monthly payment", "-")] == "the value is empty"
    assert len(content["dropped"]) == 7

    # Every kept item is a proposal that names the model, and carries the line it was read from.
    for fact in content["facts"]:
        assert fact["status"] == "proposed" and fact["extractor"] == "model:test-model"
        assert model_reader.find_on_line(fact["value"], fact["snippet"])
    # The full ID was not sent, is not kept and is not in what was dropped.
    assert NATIONAL_ID not in "\n".join(model.sent) and NATIONAL_ID not in json.dumps(content)
    assert content["coverage"] == {"lines": 13, "lines_sent": 13, "batches": 1, "not_sent": [], "lines_cut": 0,
                                   "pages_not_read": ""}


def test_the_same_figure_written_twice_on_a_line_is_two_proposals(customer):
    text = "CREDIT DATA REPORT\nCar loan: limit 61,750 outstanding 61,750 monthly 1,850\nCredit score: 742\n"
    reply = [{"label": "Car loan limit", "value": "61,750", "line": 2},
             {"label": "Car loan outstanding", "value": "61750", "line": 2},
             # There is no third 61,750 on the line, and no second 742 on line 3.
             {"label": "Car loan balance", "value": "61,750", "line": 2},
             {"label": "Credit score", "value": "742", "line": 3}, {"label": "Score", "value": "742", "line": 3}]
    content, _model = _read_text(text, {"CREDIT DATA REPORT": reply}, customer)
    kept = [(fact["label"], fact["value"], fact["line"]) for fact in content["facts"]]
    assert kept == [("Car loan limit", "61,750", 2), ("Car loan outstanding", "61,750", 2), ("Credit score", "742", 3)]
    assert [(item["label"], item["reason"]) for item in content["dropped"]] == [
        ("Car loan balance", "repeats an item already kept"), ("Score", "repeats an item already kept")]


def test_a_hebrew_prefix_letter_is_not_part_of_the_value(customer):
    text = "תלוש שכר\nהשכר שולם לאלביט מערכות בחודש אוקטובר\nנטו לתשלום: 19,234.55\n"
    reply = [{"label": "מעסיק", "value": "אלביט מערכות", "line": 2}, {"label": "חודש", "value": "אוקטובר", "line": 2},
             {"label": "נטו", "value": "19,234.55", "line": 3}]
    content, _model = _read_text(text, {"תלוש שכר": reply}, customer)
    assert {fact["label"]: fact["value"] for fact in content["facts"]} == {
        "מעסיק": "אלביט מערכות", "חודש": "אוקטובר", "נטו": "19,234.55"}
    # A value the model returned with its prefix is kept as the model named it.
    assert model_reader.spans_on_line("לאלביט", "שולם לאלביט מערכות") == [(5, 11)]
    assert model_reader.spans_on_line("אלביט", "שולם לאלביט מערכות") == [(6, 11)]


def test_pages_the_text_reader_did_not_read_are_stated_on_the_reading(customer):
    reading = _reading(corpus.CREDIT_EN)
    reading.note = "pages 1 to 40 of 52 were read"
    content = model_reader.read(
        reading, customer, kind={"type": "credit_report"}, owner={"status": "confirmed"}, settings=_settings(),
        provider=Scripted({"CREDIT DATA REPORT": CREDIT_REPLY}))
    assert content["coverage"]["pages_not_read"] == "pages 1 to 40 of 52 were read"


def test_denied_and_alleged_items_carry_a_caution(customer):
    content, _model = _read_text(corpus.CREDIT_EN, {"CREDIT DATA REPORT": CREDIT_REPLY}, customer)
    notes = {fact["label"]: fact["cautions"] for fact in content["facts"]}
    assert notes["Negative events"] == [model_reader.DENIED]
    assert notes["Credit score"] == [] and notes["Late payments"] == []

    content, _model = _read_text(corpus.LEGAL_EN, {"STATEMENT OF CLAIM": LEGAL_REPLY}, customer)
    notes = {fact["label"]: fact["cautions"] for fact in content["facts"]}
    assert notes["Insurer's ground"] == [model_reader.ALLEGED]
    assert notes["Plaintiff's position"] == [model_reader.DENIED]
    assert notes["Rejection date"] == [] and notes["Amount of claim"] == [] and notes["Counsel licence"] == []
    # A value the model tied to the wrong line is kept on the only line that carries it, and says so.
    case = next(fact for fact in content["facts"] if fact["label"] == "Case number")
    assert case["line"] == 2 and case["cautions"] == [model_reader.TIED.format(cited=4, line=2)]


def test_a_hebrew_payslip_is_not_given_false_cautions(customer):
    reply = [{"label": "ביטוח לאומי", "value": "1,410.00", "line": 9}, {"label": "ברוטו", "value": "28900.00", "line": 7},
             {"label": "מעסיק", "value": "אלביט מערכות", "line": 2}, {"label": "ח.פ.", "value": "520043027", "line": 2}]
    content, _model = _read_text(corpus.PAYSLIP_HE, {"תלוש שכר": reply}, customer)
    assert [(fact["value"], fact["cautions"]) for fact in content["facts"]] == [
        ("אלביט מערכות", []), ("28,900.00", []), ("1,410.00", [])]
    # The employer's company number is a long digit run: it is sent hidden, so it cannot be kept in full.
    assert "not written" in content["dropped"][0]["reason"]


def test_a_long_document_is_sent_in_batches_and_the_rest_is_stated(customer, monkeypatch):
    text = "CREDIT DATA REPORT\n" + "".join(f"Facility {n}: outstanding {1000 + n} ILS\n" for n in range(1, 30))
    reading = _reading(text)
    monkeypatch.setattr(model_reader, "MAX_BATCHES", 2)
    model = Scripted({"Facility 12:": [{"label": "Facility 12", "value": "1012", "line": 13}]})
    content = model_reader.read(reading, customer, kind={"type": "credit_report"}, owner={"status": "unconfirmed"},
                                settings=_settings(batch_lines=10), provider=model)
    assert len(model.sent) == 2 and model.sent[1].startswith("Lines 11 to 20 of one document.")
    assert content["coverage"]["lines_sent"] == 20 and content["coverage"]["batches"] == 2
    assert content["coverage"]["not_sent"][0]["from"] == 21 and content["coverage"]["not_sent"][0]["to"] == 30
    assert [fact["value"] for fact in content["facts"]] == ["1012"]


def test_a_failed_batch_fails_the_whole_reading(customer):
    reading = _reading(corpus.CREDIT_EN)
    model = Scripted({"CREDIT DATA REPORT": CREDIT_REPLY}, fail_on="Total outstanding debt")
    with pytest.raises(model_reader.ReadFailed) as failure:
        model_reader.read(reading, customer, kind={"type": "credit_report"}, owner={"status": "confirmed"},
                          settings=_settings(batch_lines=8), provider=model)
    assert "lines 10 to 16" in str(failure.value)
    assert NATIONAL_ID not in str(failure.value)


def test_a_reply_from_which_nothing_is_kept_is_a_failed_reading(customer):
    # The model echoes each line as its own name: every item is dropped, and nothing is left to store.
    echo = [{"label": "Credit score: 742 (scale 300-1000)", "value": "Credit score: 742 (scale 300-1000)", "line": 3},
            {"label": "ACTIVE FACILITIES", "value": "ACTIVE FACILITIES", "line": 5}]
    with pytest.raises(model_reader.ReadFailed) as failure:
        _read_text(corpus.CREDIT_EN, {"CREDIT DATA REPORT": echo}, customer)
    assert "returned 2 items and none could be kept" in str(failure.value)
    assert "the value only repeats the name of the item" in str(failure.value)
    assert NATIONAL_ID not in str(failure.value)
    # A model that returns nothing at all has been heard: that reading stands, with no proposals.
    content, _model = _read_text(corpus.CREDIT_EN, {}, customer)
    assert content["facts"] == [] and content["dropped"] == []


# ── The provider ──────────────────────────────────────────────────────────────

class _Model(BaseHTTPRequestHandler):
    requests_seen: list = []
    reply: dict = {"facts": []}

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        type(self).requests_seen.append({"body": body, "authorization": self.headers.get("Authorization")})
        payload = json.dumps({"choices": [{"message": {"content": json.dumps(type(self).reply)}}],
                              "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


@pytest.fixture
def model_server():
    from services.external_call_gateway import reset_gateway

    reset_gateway()
    _Model.requests_seen, _Model.reply = [], {"facts": []}
    server = HTTPServer(("127.0.0.1", 0), _Model)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    server.shutdown()
    server.server_close()
    reset_gateway()


def test_the_reader_asks_the_runtime_for_the_schema_and_sends_no_key_it_was_not_given(model_server, customer):
    _Model.reply = {"facts": CREDIT_REPLY[:3]}
    settings = _settings(endpoint=model_server, max_tokens=1234)
    reading = _reading(corpus.CREDIT_EN)
    content = model_reader.read(reading, customer, kind={"type": "credit_report"}, owner={"status": "confirmed"},
                                settings=settings, provider=model_reader.build_provider(settings, {"customer_id": CUSTOMER}))
    assert [fact["value"] for fact in content["facts"]] == ["742", "864,300", "2"]

    sent = _Model.requests_seen[0]
    body = sent["body"]
    assert sent["authorization"] is None
    assert body["model"] == "test-model" and body["max_tokens"] == 1234 and body["temperature"] == 0.0
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == model_reader.prompt().response_schema
    assert body["messages"][0]["content"].startswith(model_reader.prompt().system_prompt)
    lines = body["messages"][1]["content"]
    assert "[3] Credit score: 742" in lines
    assert NATIONAL_ID not in json.dumps(body) and "•" in lines


def test_the_assessment_ai_request_is_unchanged(model_server):
    provider = OpenAICompatibleProvider(endpoint=model_server, api_key="secret", model="m")
    _Model.reply = {"facts": []}
    provider.structured_completion("system", "user", {"type": "object"})
    sent = _Model.requests_seen[0]
    assert sent["authorization"] == "Bearer secret"
    assert set(sent["body"]) == {"model", "messages", "temperature"}
    # The same prompt again is answered from the gateway's response cache, as before.
    provider.structured_completion("system", "user", {"type": "object"})
    assert len(_Model.requests_seen) == 1


def test_the_reader_asks_the_model_again_and_leaves_no_lines_in_the_response_cache(model_server, customer):
    _Model.reply = {"facts": CREDIT_REPLY[:3]}
    settings = _settings(endpoint=model_server)
    for _ in range(2):
        model_reader.read(_reading(corpus.CREDIT_EN), customer, kind={"type": "credit_report"},
                          owner={"status": "confirmed"}, settings=settings,
                          provider=model_reader.build_provider(settings, {"customer_id": CUSTOMER}))
    assert len(_Model.requests_seen) == 2


# ── What is stored ────────────────────────────────────────────────────────────

def test_a_reading_is_stored_encrypted_and_sealed(vault, customer):
    documents, upload, service, _model, _state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    status, body = _read(service, documents, customer, document_id)
    assert status == 202 and body["state"] == "queued"

    [(key, state, record)] = service.store.for_customer(CUSTOMER)
    assert state == "ok" and key == body["reading_id"] and record["id"] == key
    assert record["document_id"] == document_id and record["proposed"] == 4 and record["not_kept"] == 7
    stored = json.dumps(record)
    # What was read is not in the stored record in the clear.
    assert "864,300" not in stored and "Credit score" not in stored and NATIONAL_ID not in stored
    intact, content = model_reader_store.open_record(record)
    assert intact and len(content["facts"]) == 4

    row, view = _row(service, documents, customer, document_id)
    assert row["state"] == "read" and row["by_current_model"] and not row["can_request"]
    assert row["reading"]["record_sha256"] == record["record_sha256"]
    assert view["summary"]["proposals"] == 4 and view["summary"]["readings_withheld"] == 0
    assert NATIONAL_ID not in json.dumps(view)
    # The customer sees the proposals and how many items were not kept, not the items the model made up.
    own, _view = _row(service, documents, customer, document_id, staff=False)
    assert len(own["reading"]["facts"]) == 4 and own["reading"]["dropped"] == [] and own["reading"]["dropped_count"] == 7


def test_a_reading_is_written_once(vault, customer):
    documents, upload, service, model, _state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    _read(service, documents, customer, document_id)
    asked = len(model.sent)
    status, body = _read(service, documents, customer, document_id)
    assert status == 200 and body["state"] == "read" and len(model.sent) == asked

    [(key, _state_, record)] = service.store.for_customer(CUSTOMER)
    changed = dict(record, proposed=99)
    assert service.store.add(changed) is False
    assert service.store.get(key) == ("ok", record)


def test_a_new_model_adds_a_reading_and_replaces_none(vault, customer):
    documents, upload, service, _model, state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    _read(service, documents, customer, document_id)
    first = service.store.for_customer(CUSTOMER)[0][2]

    state["settings"] = _settings(model="newer-model")
    row, _view = _row(service, documents, customer, document_id)
    assert row["state"] == "read" and not row["by_current_model"] and row["can_request"]
    assert row["reading"]["method"]["model"] == "test-model"

    status, _body = _read(service, documents, customer, document_id)
    assert status == 202
    stored = service.store.for_customer(CUSTOMER)
    assert len(stored) == 2 and first in [record for _key, _state, record in stored]
    row, _view = _row(service, documents, customer, document_id)
    assert row["by_current_model"] and row["reading"]["method"]["model"] == "newer-model" and row["other_readings"] == 1


def _tamper(key, change):
    with model_reader_store._MEMORY_LOCK:
        customer_id, text, checksum = model_reader_store._MEMORY[key]
        model_reader_store._MEMORY[key] = change(customer_id, text, checksum)


@pytest.mark.parametrize("how", ["row", "seal", "content"])
def test_a_reading_that_fails_a_check_is_withheld_and_not_replaced(vault, customer, how):
    import hashlib

    documents, upload, service, model, _state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    _read(service, documents, customer, document_id)
    key = service.store.for_customer(CUSTOMER)[0][0]

    def change(customer_id, text, checksum):
        if how == "row":  # the stored bytes no longer match the row checksum
            return customer_id, text.replace('"proposed": 4', '"proposed": 7'), checksum
        record = json.loads(text)
        if how == "seal":  # rewritten together with its row checksum: the record's own seal catches it
            record["proposed"] = 7
        else:  # the encrypted content replaced by another valid blob
            from security.vault import encrypt_json
            record["content"] = encrypt_json({"facts": [{"label": "Credit score", "value": "999"}]}).to_json()
            body = {k: v for k, v in record.items() if k != "record_sha256"}
            record["record_sha256"] = model_reader_store._sha256(body)
        text = json.dumps(record, sort_keys=True, ensure_ascii=False, default=str)
        return customer_id, text, hashlib.sha256(text.encode("utf-8")).hexdigest()

    _tamper(key, change)
    before = model_reader_store._MEMORY[key]
    row, view = _row(service, documents, customer, document_id)
    assert row["state"] == "withheld" and row["reading"] is None and "not replaced" in row["state_reason"]
    assert not row["can_request"] and view["summary"]["readings_withheld"] == 1 and view["summary"]["proposals"] == 0
    assert "999" not in json.dumps(view)

    asked = len(model.sent)
    status, body = _read(service, documents, customer, document_id)
    assert status == 409 and "withheld" in body["error"] and len(model.sent) == asked
    assert model_reader_store._MEMORY[key] == before


def test_a_withheld_reading_does_not_hide_an_earlier_one_that_is_intact(vault, customer):
    documents, upload, service, model, state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    _read(service, documents, customer, document_id)
    earlier = service.store.for_customer(CUSTOMER)[0][0]
    state["settings"] = _settings(model="newer-model")
    _read(service, documents, customer, document_id)
    newer = next(key for key, _state, _record in service.store.for_customer(CUSTOMER) if key != earlier)

    _tamper(newer, lambda customer_id, text, checksum: (customer_id, text.replace('"proposed": 4', '"proposed": 7'), checksum))
    before = dict(model_reader_store._MEMORY)
    for staff in (True, False):
        row, view = _row(service, documents, customer, document_id, staff=staff)
        # The broken reading is still withheld and counted; the earlier one is shown as what it is.
        assert row["state"] == "read" and row["reading"]["id"] == earlier and len(row["reading"]["facts"]) == 4
        assert row["current_withheld"] and not row["by_current_model"] and not row["can_request"]
        assert "withheld and was not replaced" in row["state_reason"] and "earlier" in row["state_reason"]
        assert view["summary"]["readings_withheld"] == 1 and view["summary"]["proposals"] == 4

    asked = len(model.sent)
    status, body = _read(service, documents, customer, document_id)
    assert status == 409 and "withheld" in body["error"] and len(model.sent) == asked
    assert model_reader_store._MEMORY == before


def test_requests_that_arrive_together_start_one_reader(vault, customer, monkeypatch):
    import threading

    documents, upload, _service, _model, state = vault
    gate, running, most = threading.Event(), [], []

    class Slow(Scripted):
        def structured_completion(self, system_prompt, user_content, schema):
            running.append(1)
            most.append(len(running))
            gate.wait(10)
            running.pop()
            return super().structured_completion(system_prompt, user_content, schema)

    model = Slow({"CREDIT DATA REPORT": CREDIT_REPLY, "STATEMENT OF CLAIM": LEGAL_REPLY})
    service = model_reader_store.ModelReaderService(
        provider_factory=lambda settings, context: model, settings=lambda: state["settings"])
    started = []
    real_thread = threading.Thread

    def counted(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        if kwargs.get("name") == "vault-model-reader":
            started.append(thread)
        return thread

    monkeypatch.setattr(model_reader_store.threading, "Thread", counted)
    ids = [upload("credit_report.txt", corpus.CREDIT_EN), upload("claim.txt", corpus.LEGAL_EN)]
    ready = threading.Barrier(8)

    def ask(document_id):
        ready.wait(10)
        service._ensure_worker()
        service.request_read(CUSTOMER, customer, documents, document_id)

    callers = [real_thread(target=ask, args=(ids[index % 2],)) for index in range(8)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(20)
    gate.set()
    assert service.wait_idle(20)
    assert len(started) == 1 and max(most) == 1
    assert len(service.store.for_customer(CUSTOMER)) == 2


def test_nothing_is_stored_without_a_vault_key(vault, customer, monkeypatch):
    from security import vault as security_vault

    documents, upload, service, _model, _state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    monkeypatch.setattr(security_vault, "encrypt_json",
                        lambda data: security_vault.VaultBlob(scheme="plain", ciphertext=json.dumps(data)))
    _read(service, documents, customer, document_id)
    assert service.store.for_customer(CUSTOMER) == []
    row, _view = _row(service, documents, customer, document_id)
    assert row["state"] == "failed" and "no vault key" in row["state_reason"] and row["can_request"]


def test_a_failed_reading_stores_nothing_and_can_be_tried_again(vault, customer):
    documents, upload, service, model, _state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    model.fail_on = "CREDIT DATA REPORT"
    _read(service, documents, customer, document_id)
    assert service.store.for_customer(CUSTOMER) == []
    row, _view = _row(service, documents, customer, document_id)
    assert row["state"] == "failed" and "Nothing was stored" in row["state_reason"] and row["can_request"]
    assert service.progress(CUSTOMER) == [
        {"document_id": document_id, "state": "failed", "reason": row["state_reason"]}]

    # A reply from which nothing is kept is not stored either, so the same model can be asked again.
    model.fail_on = None
    model.replies = {"CREDIT DATA REPORT": [{"label": "ACTIVE FACILITIES", "value": "ACTIVE FACILITIES", "line": 5}]}
    _read(service, documents, customer, document_id)
    assert service.store.for_customer(CUSTOMER) == []
    row, _view = _row(service, documents, customer, document_id)
    assert row["state"] == "failed" and "none could be kept" in row["state_reason"] and row["can_request"]

    model.replies = {"CREDIT DATA REPORT": CREDIT_REPLY}
    status, _body = _read(service, documents, customer, document_id)
    assert status == 202 and service.progress(CUSTOMER) == []
    row, _view = _row(service, documents, customer, document_id)
    assert row["state"] == "read" and len(row["reading"]["facts"]) == 4


def test_only_eligible_documents_are_sent(vault, customer):
    documents, upload, service, model, _state = vault
    medical = upload("discharge_summary.txt", corpus.MEDICAL_EN)
    letter = upload("letter.txt", "Dear Daniel,\nThank you for your letter of 3 May.\nYours, Maya\n")
    another = upload("their_credit.txt", corpus.CREDIT_EN.replace(NATIONAL_ID, OTHER_ID))
    credit = upload("credit_report.txt", corpus.CREDIT_EN)
    someone_else = upload("other_customer.txt", corpus.LEGAL_EN, customer_id="CUST-OTHER")

    for document_id, why in ((medical, "medical"), (letter, "not a court paper"), (another, "held")):
        status, body = _read(service, documents, customer, document_id)
        assert status == 409 and why in body["error"]
    status, body = _read(service, documents, customer, someone_else)
    assert status == 404
    status, body = _read(service, documents, customer, "DOC-NOT-THERE")
    assert status == 404
    assert model.sent == []

    view = service.overview(CUSTOMER, customer, documents, staff=True)
    rows = {row["document_id"]: row for row in view["documents"]}
    assert set(rows) == {medical, letter, another, credit}
    assert [rows[d]["eligible"] for d in (medical, letter, another, credit)] == [False, False, False, True]
    assert rows[medical]["type"] == model_reader.MEDICAL and rows[another]["owner"]["status"] == "held"
    assert rows[credit]["state"] == "not_read" and rows[credit]["can_request"]
    assert view["summary"]["documents_the_model_may_read"] == 1
    assert OTHER_ID not in json.dumps(view) and NATIONAL_ID not in json.dumps(view)
    # Looking at the list sends nothing and stores nothing.
    assert model.sent == [] and service.store.for_customer(CUSTOMER) == []


def test_a_request_is_refused_while_the_reader_is_off(vault, customer):
    documents, upload, service, model, state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    _read(service, documents, customer, document_id)
    state["settings"] = model_reader.ReaderConfig(reason="no model address is set")
    status, body = service.request_read(CUSTOMER, customer, documents, document_id)
    assert status == 409 and "off" in body["error"]
    # A reading stored while it was on is still shown.
    row, view = _row(service, documents, customer, document_id)
    assert view["reader"]["enabled"] is False and row["state"] == "read" and not row["can_request"]


def test_a_request_that_cannot_be_recorded_sends_nothing(vault, customer):
    documents, upload, service, model, _state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)

    def refuse(_candidate, _settings_):
        raise RuntimeError("audit store is down")

    with pytest.raises(RuntimeError):
        service.request_read(CUSTOMER, customer, documents, document_id, before_queue=refuse)
    assert service.wait_idle(5) and model.sent == [] and service.progress(CUSTOMER) == []


@pytest.fixture
def artifact_sessions(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from database.models import AgentArtifact, Base

    engine = create_engine(f"sqlite:///{tmp_path / 'readings.db'}")
    Base.metadata.create_all(engine, tables=[AgentArtifact.__table__])
    yield sessionmaker(bind=engine)
    engine.dispose()


def test_the_database_store_keeps_withholds_and_never_replaces(vault, customer, artifact_sessions, monkeypatch):
    from database.models import AgentArtifact
    from database.repositories.agent_artifact_repository import AgentArtifactRepository

    class Manager:
        """What ``DatabaseManager()`` gives the store: a session that commits on leaving."""

        def __enter__(self):
            self.session = artifact_sessions()
            self.agent_artifacts = AgentArtifactRepository(self.session)
            return self

        def __exit__(self, failed, *_rest):
            self.session.rollback() if failed else self.session.commit()
            self.session.close()

    monkeypatch.setattr(model_reader_store, "_db_mode", lambda: True)
    monkeypatch.setattr(model_reader_store, "_db", Manager)
    documents, upload, service, model, _state = vault
    document_id = upload("credit_report.txt", corpus.CREDIT_EN)
    status, body = _read(service, documents, customer, document_id)
    assert status == 202 and model_reader_store._MEMORY == {}

    session = artifact_sessions()
    row = session.get(AgentArtifact, body["reading_id"])
    assert (row.agent_id, row.kind, row.subject_type, row.subject_id) == (
        model_reader.AGENT_ID, model_reader_store.ARTIFACT_KIND, "customer", CUSTOMER)
    assert "864,300" not in row.payload_json and NATIONAL_ID not in row.payload_json
    # A second service, as after a restart, reads the same stored reading.
    restarted = model_reader_store.ModelReaderService(provider_factory=lambda s, c: model, settings=_settings)
    shown, _view = _row(restarted, documents, customer, document_id)
    assert shown["state"] == "read" and len(shown["reading"]["facts"]) == 4
    assert restarted.request_read(CUSTOMER, customer, documents, document_id)[0] == 200

    row.payload_json = row.payload_json.replace('"proposed": 4', '"proposed": 7')
    session.commit()
    changed, asked = row.payload_json, len(model.sent)
    shown, view = _row(restarted, documents, customer, document_id)
    assert shown["state"] == "withheld" and shown["reading"] is None and view["summary"]["readings_withheld"] == 1
    status, body = _read(restarted, documents, customer, document_id)
    assert status == 409 and len(model.sent) == asked
    session.expire_all()
    assert session.get(AgentArtifact, row.id).payload_json == changed
    session.close()


def test_the_repository_inserts_once_and_reports_a_changed_row(artifact_sessions):
    from database.models import AgentArtifact
    from database.repositories.agent_artifact_repository import AgentArtifactRepository

    session = artifact_sessions()
    repository = AgentArtifactRepository(session)
    record = model_reader_store.seal(CUSTOMER, "DOC-1", "a" * 64, model_reader.method(_settings()),
                                     {"facts": [{"label": "Score", "value": "742"}], "dropped": []}, "2026-12-11T00:00:00+00:00")
    arguments = {"agent_id": model_reader.AGENT_ID, "kind": model_reader_store.ARTIFACT_KIND, "payload": record,
                 "subject_type": "customer", "subject_id": CUSTOMER}
    assert repository.insert_new(record["id"], **arguments) is True
    session.commit()
    assert repository.insert_new(record["id"], **dict(arguments, payload=dict(record, proposed=9))) is False
    session.commit()
    assert repository.load_checked(record["id"]) == ("ok", record)
    assert repository.checked_for_subject(model_reader.AGENT_ID, model_reader_store.ARTIFACT_KIND, "customer", CUSTOMER) == [
        (record["id"], "ok", record)]

    # A row changed behind the repository is reported as a mismatch, is not served, and stays as it is.
    row = session.get(AgentArtifact, record["id"])
    row.payload_json = row.payload_json.replace("742", "999") if "742" in row.payload_json else row.payload_json + " "
    session.commit()
    changed = session.get(AgentArtifact, record["id"]).payload_json
    assert repository.load_checked(record["id"]) == ("mismatch", None)
    assert repository.checked_for_subject(model_reader.AGENT_ID, model_reader_store.ARTIFACT_KIND, "customer", CUSTOMER) == [
        (record["id"], "mismatch", None)]
    assert repository.insert_new(record["id"], **arguments) is False
    session.commit()
    assert session.get(AgentArtifact, record["id"]).payload_json == changed
    session.close()


# ── The API ───────────────────────────────────────────────────────────────────

def _keep_sessions() -> None:
    marked = getattr(portal, "_TEST_PORTS_INITIALIZED", None)
    if isinstance(marked, set):
        marked.add(int(os.environ.get("TEST_PORT", "8000")))


def _session(role: str, username: str, customer_id=None) -> dict:
    token = f"phins_vmr-{role}-{customer_id or 'staff'}"
    portal.SESSIONS[token] = portal._stamp_session_payload(
        {"username": username, "role": role, "customer_id": customer_id, "expires": "2099-01-01T00:00:00"})
    if role == "customer":
        portal.USERS[username] = {**portal.hash_password("does-not-matter"), "role": "customer",
                                  "name": "Daniel Levi", "customer_id": customer_id}
    _keep_sessions()
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def served(monkeypatch):
    """A portal customer with a credit report and a discharge summary, and a scripted model behind the service."""
    customer_id = "CUST-VMR-API"
    portal.CUSTOMERS[customer_id] = {"id": customer_id, "name": "Daniel Levi", "dob": "1968-03-14",
                                     "email": "vmr.api@example.com"}
    identity.set_identity(portal.CUSTOMERS, customer_id, NATIONAL_ID, "IL", source="admin", actor="test")
    headers = _session("customer", "vmr.api@example.com", customer_id)
    ids = {}
    for name, text in (("credit_report.txt", corpus.CREDIT_EN), ("discharge_summary.txt", corpus.MEDICAL_EN)):
        response = requests.post(f"{BASE_URL}/api/assessment-center/upload", headers=headers, json={
            "file_name": name, "mime_type": "text/plain", "category": "general", "customer_id": customer_id,
            "file_data_b64": base64.b64encode(text.encode("utf-8")).decode("ascii")})
        assert response.status_code == 201, response.text
        ids[name] = response.json()["document_id"]

    model = Scripted({"CREDIT DATA REPORT": CREDIT_REPLY})
    service = model_reader_store.ModelReaderService(
        provider_factory=lambda settings, context: model, settings=lambda: _settings())
    monkeypatch.setattr(model_reader_store, "_SERVICE", service)
    return customer_id, headers, ids, service, model


def _api(customer: str, tail: str = "") -> str:
    return f"{BASE_URL}/api/vault/customer/{customer}/model-reader{tail}"


def test_api_staff_send_a_document_and_the_customer_reads_the_proposals(served):
    customer_id, headers, ids, service, _model = served
    admin = _session("admin", "admin")

    listed = requests.get(_api(customer_id), headers=admin)
    assert listed.status_code == 200, listed.text
    rows = {row["file_name"]: row for row in listed.json()["documents"]}
    assert rows["credit_report.txt"]["eligible"] and rows["credit_report.txt"]["can_request"]
    assert not rows["discharge_summary.txt"]["eligible"]
    assert listed.json()["reader"] == {"enabled": True, "model": "test-model", "where": "this machine", "reason": ""}

    sent = requests.post(_api(customer_id, "/read"), headers=admin, json={"document_id": ids["credit_report.txt"]})
    assert sent.status_code == 202 and sent.json()["state"] == "queued", sent.text
    assert service.wait_idle(20)
    status = requests.get(_api(customer_id, "/status"), headers=admin)
    assert status.status_code == 200 and status.json() == {"customer_id": customer_id, "documents": []}

    own = requests.get(_api("me"), headers=headers)
    assert own.status_code == 200, own.text
    body = own.json()
    assert body["reader"] == {"enabled": True, "model": "test-model"}
    row = next(row for row in body["documents"] if row["file_name"] == "credit_report.txt")
    assert row["state"] == "read" and not row["can_request"]
    assert {fact["value"] for fact in row["reading"]["facts"]} == {"742", "864,300", "2", "No bankruptcies"}
    assert all(fact["status"] == "proposed" for fact in row["reading"]["facts"])
    assert NATIONAL_ID not in own.text and NATIONAL_ID not in listed.text

    again = requests.post(_api(customer_id, "/read"), headers=admin, json={"document_id": ids["credit_report.txt"]})
    assert again.status_code == 200 and again.json()["state"] == "read"
    medical = requests.post(_api(customer_id, "/read"), headers=admin, json={"document_id": ids["discharge_summary.txt"]})
    assert medical.status_code == 409 and "medical" in medical.json()["error"]


def test_api_a_customer_cannot_start_a_reading_or_read_another_customers(served):
    customer_id, headers, ids, service, model = served
    refused = requests.post(_api(customer_id, "/read"), headers=headers, json={"document_id": ids["credit_report.txt"]})
    assert refused.status_code == 403 and "error" in refused.json()
    assert requests.post(_api("me", "/read"), headers=headers, json={"document_id": ids["credit_report.txt"]}).status_code == 403
    assert service.wait_idle(5) and model.sent == []

    portal.CUSTOMERS["CUST-VMR-OTHER"] = {"id": "CUST-VMR-OTHER", "name": "Maya Levi"}
    assert requests.get(_api("CUST-VMR-OTHER"), headers=headers).status_code == 403
    assert requests.get(_api("CUST-VMR-OTHER", "/status"), headers=headers).status_code == 403
    assert requests.get(_api(customer_id)).status_code == 401
    assert requests.post(_api(customer_id, "/read"), json={"document_id": "x"}).status_code == 401


def test_api_roles_and_bad_requests(served):
    customer_id, _headers, ids, _service, _model = served
    for role in ("actuary", "accountant", "analyst", "agent", "supplier"):
        session = {"role": role, "username": role}
        assert api_customer_vault.dispatch_get(f"/api/vault/customer/{customer_id}/model-reader", session, {})[0] == 403
        assert api_customer_vault.dispatch_post(
            f"/api/vault/customer/{customer_id}/model-reader/read", session, {"document_id": "x"})[0] == 403
    admin = {"role": "admin", "username": "admin"}
    path = f"/api/vault/customer/{customer_id}/model-reader/read"
    assert api_customer_vault.dispatch_post(path, admin, {}) == (400, {"error": "document_id required"})
    assert api_customer_vault.dispatch_post(path, admin, {"document_id": "DOC-NOT-THERE"})[0] == 404
    assert api_customer_vault.dispatch_post(
        "/api/vault/customer/CUST-NOBODY/model-reader/read", admin, {"document_id": "x"})[0] == 404
    assert api_customer_vault.dispatch_post("/api/vault/customer/x/reports/medical", admin, {})[0] == 404
    for role in sorted(api_customer_vault.MEDICAL_STAFF_ROLES):
        status, body = api_customer_vault.dispatch_get(
            f"/api/vault/customer/{customer_id}/model-reader", {"role": role, "username": role}, {})
        assert status == 200 and body["reader"]["where"] == "this machine"


def test_api_staff_reads_and_requests_are_on_the_audit_trail(served, monkeypatch):
    customer_id, _headers, ids, service, model = served
    rows = []

    class Recording:
        def log(self, **row):
            rows.append(row)

    monkeypatch.setattr(portal, "audit", Recording())
    admin = {"role": "claims", "username": "claims.desk"}
    path = f"/api/vault/customer/{customer_id}/model-reader"
    assert api_customer_vault.dispatch_get(path, admin, {})[0] == 200
    assert api_customer_vault.dispatch_post(path + "/read", admin, {"document_id": ids["credit_report.txt"]})[0] == 202
    assert service.wait_idle(20)
    assert [row["action"] for row in rows] == [
        "vault.model_reader.read", "vault.model_reader.requested", "vault.model_reader.stored"]
    requested = rows[1]
    assert requested["actor"] == "claims.desk" and requested["entity_id"] == customer_id
    assert requested["details"]["document_id"] == ids["credit_report.txt"]
    assert requested["details"]["model"] == "test-model" and requested["details"]["where"] == "this machine"
    # The balance as printed and as a bare number. A shorter needle would also match a checksum's hex.
    written = json.dumps(rows)
    assert NATIONAL_ID not in written and "864,300" not in written and "864300" not in written


def test_api_nothing_is_served_or_sent_when_the_audit_row_is_refused(served, monkeypatch):
    customer_id, headers, ids, service, model = served

    class Refusing:
        def log(self, **_row):
            raise RuntimeError("audit store is down")

    monkeypatch.setattr(portal, "audit", Refusing())
    admin = {"role": "admin", "username": "admin"}
    path = f"/api/vault/customer/{customer_id}/model-reader"
    status, body = api_customer_vault.dispatch_get(path, admin, {})
    assert status == 503 and "documents" not in body
    status, body = api_customer_vault.dispatch_post(path + "/read", admin, {"document_id": ids["credit_report.txt"]})
    assert status == 503 and "error" in body
    assert service.wait_idle(5) and model.sent == [] and service.progress(customer_id) == []
    # The customer's own read needs no staff access record.
    own = {"role": "customer", "username": "vmr.api@example.com", "customer_id": customer_id}
    assert api_customer_vault.dispatch_get(path, own, {})[0] == 200


# ── The page ──────────────────────────────────────────────────────────────────

def test_the_page_shows_the_readings_as_proposals():
    html = (ROOT / "web_portal" / "static" / "vault-report.html").read_text(encoding="utf-8")
    assert "mislaka" not in html.lower()
    assert 'id="tab-model"' in html and 'id="panel-model" hidden' in html
    assert "/model-reader'" in html and "/model-reader/read'" in html and "/model-reader/status'" in html
    assert '<span class="vault-chip review">Proposal</span>' in html
    assert "Every item is a proposal until staff or a second" in html
    # Only staff are given the button, and the page does not send a document on its own.
    assert "if (button && isStaff()) requestRead(" in html
    assert len(re.findall(r"requestRead\(", html)) == 2
    # A customer is told why an unread document has no button.
    assert "doc.state === 'not_read' && reader.enabled && !isStaff()" in html
    # The medical report is sized again when its tab is shown: it may have loaded while hidden.
    assert "frame.onload = fitFrame;" in html and "if (name === 'medical') fitFrame();" in html
    # A view that was waiting for a reading is loaded again when its tab is shown again.
    assert "if (name === 'model' && (modelShownFor !== reportKey() || modelWaiting)) loadModel();" in html
    assert "modelWaiting = waiting;" in html
    # A change of customer or of documents drops an answer that is already on its way, whichever tab is shown.
    changed = html[html.index("function modelChanged()"):html.index("$('tab-medical').addEventListener")]
    assert "modelRequests++;" in changed and changed.index("modelRequests++;") < changed.index("if (activeTab === 'model') loadModel();")
    # Pages the text reader did not read, and a withheld reading beside an earlier one, are stated.
    assert "coverage.pages_not_read" in html and "if (doc.state_reason) notes.push(esc(doc.state_reason));" in html
    served = requests.get(f"{BASE_URL}/vault-report.html")
    assert served.status_code == 200 and 'id="tab-model"' in served.text
