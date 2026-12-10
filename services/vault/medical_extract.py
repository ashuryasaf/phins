"""Typed extraction for medical documents, by rules, in English and Hebrew.

Input is a ``DocumentReading``. Output is a list of facts, each with what it
says (a coded condition, a dose, a laboratory value with its unit), whom it
is about, whether the document affirms or denies it, and the line it was
read from.

How a value is found decides what it may be used for:

- ``section list``, ``labelled value`` and ``table row`` read a value from
  where the document labels it. Such a fact can be accepted on its own when
  its checks pass.
- ``prose`` reads a term out of a sentence. It is accepted only when a second,
  different document says the same.

Nothing here decides underwriting or a claim, and nothing is written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

from services.vault import medical_vocab as vocab
from services.vault.reading import DocumentReading, Line

EXTRACTOR_ID = "medical-rules"
EXTRACTOR_VERSION = "3"

LABELLED = ("section list", "labelled value", "table row")

_HE = "\u05d0-\u05ea"
_HE_PREFIX = "[ובלמהשכ]{0,2}"
_ICD10 = re.compile(r"(?<![A-Za-z0-9])([A-TV-Z][0-9][0-9AB](?:\.[0-9A-Z]{1,4})?)(?![A-Za-z0-9])")
_ICD_MARKER = re.compile(r"ICD[-\s]?10(?:-CM)?[:\s]*([^\s)(,;]+)", re.IGNORECASE)
_CODE_BRACKETS = re.compile(r"[()]\s*(?:ICD[-\s]?10(?:-CM)?[:\s]*)?[A-Za-z]?\d[\dA-Za-z.]*\s*[()]", re.IGNORECASE)
_NUMBERING = re.compile(r"^\s*(?:\d{1,2}[.)]|[-•*·])\s*")
_NUMBER = r"\d+(?:[.,]\d+)?"
_DATE = re.compile(r"(?<!\d)(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})(?!\d)")
_LONG_DIGITS = re.compile(r"(?<!\d)\d{7,}(?!\d)")
_CLAUSE_END = re.compile(r"\.(?=\s|$)|;")
_WORD = re.compile(r"[^\s,()]+")


def _fold(text: str) -> str:
    """Lower-case with the same length, so offsets still point into the line."""
    return text.lower().replace("\u05f4", '"').replace("\u05f3", "'").replace("\u2019", "'")


def _ocr_fold(text: str) -> str:
    """Letters and digits that OCR confuses, mapped to one form."""
    return text.translate(str.maketrans({"l": "1", "i": "1", "|": "1", "o": "0"}))


def _alias_pattern(alias: str) -> str:
    alias = _fold(alias)
    body = r"[\s\-]+".join(re.escape(part) for part in re.split(r"[\s\-]+", alias) if part)
    if re.search(f"[{_HE}]", alias):
        return f"(?<![{_HE}]){_HE_PREFIX}(?P<term>{body})(?![{_HE}])"
    return f"(?<![a-z0-9])(?P<term>{body})(?![a-z0-9])"


def _compile(entries: List[Tuple[Any, ...]], english_at: int, hebrew_at: int) -> List[Tuple[re.Pattern, int]]:
    compiled = []
    for index, entry in enumerate(entries):
        for alias in tuple(entry[english_at]) + tuple(entry[hebrew_at]):
            compiled.append((re.compile(_alias_pattern(alias)), index))
    return compiled


_CONDITIONS = _compile(vocab.CONDITIONS, 2, 3)
_MEDICATIONS = _compile(vocab.MEDICATIONS, 2, 3)
_LABS = _compile(vocab.LABS, 2, 3)
_PROCEDURES = _compile(vocab.PROCEDURES, 1, 2)
# Names that mix letters and digits (HbA1c) are where OCR swaps l/1 and O/0.
_LABS_OCR = [
    (re.compile(_alias_pattern(_ocr_fold(_fold(alias)))), index)
    for index, entry in enumerate(vocab.LABS)
    for alias in entry[2] if re.search(r"\d", alias)
]

_HEADINGS: List[Tuple[str, str]] = sorted(
    ((_fold(heading), section) for section, headings in vocab.SECTION_HEADINGS.items() for heading in headings),
    key=lambda pair: -len(pair[0]),
)

_DOSE_UNITS = {
    "mg": "mg", 'מ"ג': "mg", "מג": "mg",
    "mcg": "mcg", "µg": "mcg", "μg": "mcg", "ug": "mcg", 'מק"ג': "mcg", "מקג": "mcg",
    "g": "g", "גרם": "g",
    "ml": "mL", 'מ"ל': "mL",
    "iu": "IU", "units": "units", "unit": "units", "יחידות": "units",
}
_DOSE = re.compile(
    rf"(?<![\d/.,])(?P<amount>{_NUMBER}(?:/{_NUMBER})*)\s*(?P<unit>"
    + "|".join(sorted((re.escape(unit) for unit in _DOSE_UNITS), key=len, reverse=True))
    + rf")(?![a-z{_HE}])"
)
_DOSE_CEILING = {"mg": 5000.0, "mcg": 5000.0, "g": 20.0, "mL": 1000.0, "IU": 100000.0, "units": 1000.0}
_FREQUENCIES: List[Tuple[str, str]] = [
    (r"three times (?:a day|daily)|\btid\b|\btds\b|שלוש פעמים ביום|3 פעמים ביום", "three times daily"),
    (r"twice (?:a day|daily)|\bbid\b|\bbd\b|פעמיים ביום", "twice daily"),
    (r"once (?:a day|daily)|\bod\b|\bqd\b|\bdaily\b|פעם ביום|אחת ליום", "once daily"),
    (r"at night|at bedtime|\bnocte\b|\bqhs\b|בערב|לפני השינה|בלילה", "at night"),
    (r"in the morning|בבוקר", "in the morning"),
    (r"as needed|\bprn\b|לפי הצורך", "as needed"),
    (r"once (?:a week|weekly)|\bweekly\b|פעם בשבוע", "once weekly"),
]

_UNIT_TOKEN = re.compile(r"^\s*(%|[a-zµμ^0-9\"'" + _HE + r"]+(?:/[a-zµμ^0-9.\"'" + _HE + r"]+){0,2})")
_REF_RANGE = re.compile(rf"({_NUMBER})\s*[-–]\s*({_NUMBER})")
_REF_BOUND = re.compile(rf"([<>])\s*=?\s*({_NUMBER})")
_TABLE_HEADER_WORDS = ("test", "result", "units", "unit", "reference", "range", "בדיקה", "תוצאה", "יחידות", "טווח", "ערך")
_GENERIC_ROWS = (
    # Columns set apart by a gap or a colon: the name may carry a digit (Vitamin B12).
    re.compile(rf"^(?P<name>\S.{{1,47}}?)(?:\s{{2,}}|\t|\s*:\s*)(?P<value>{_NUMBER})(?P<rest>.*)$"),
    re.compile(rf"^(?P<name>[^\d:]{{2,48}}?)\s+(?P<value>{_NUMBER})(?P<rest>.*)$"),
)


@dataclass
class Fact:
    kind: str
    key: str
    name: str
    value: Dict[str, Any] = field(default_factory=dict)
    subject: str = "customer"
    assertion: str = "affirmed"
    code: str = ""
    code_system: str = ""
    basis: str = "prose"
    checks: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    document_id: str = ""
    line: int = 0
    page: Optional[int] = None
    snippet: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind, "key": self.key, "name": self.name, "value": self.value,
            "subject": self.subject, "assertion": self.assertion,
            "code": self.code, "code_system": self.code_system,
            "basis": self.basis, "checks": list(self.checks), "problems": list(self.problems),
            "document_id": self.document_id, "line": self.line, "page": self.page, "snippet": self.snippet,
            "extractor": EXTRACTOR_ID, "extractor_version": EXTRACTOR_VERSION,
        }


@dataclass
class DocumentExtraction:
    document_type: str = "not_medical"
    type_label: str = "Not a medical document"
    type_evidence: str = ""
    issuer: str = ""
    document_date: str = ""
    patient: Dict[str, Any] = field(default_factory=dict)
    facts: List[Fact] = field(default_factory=list)


# ── Small helpers ─────────────────────────────────────────────────────────────

def redact(text: str) -> str:
    """Hide identifiers in a quoted line: any run of seven or more digits keeps its last four."""
    return _LONG_DIGITS.sub(lambda match: "•" * (len(match.group()) - 4) + match.group()[-4:], text)


def _masker(printed_id: str) -> Callable[[str], str]:
    """Redaction for one document: its patient ID as it is printed, then any long run of digits.

    The printed form matters because an ID written with a hyphen, or one shorter
    than seven digits, is not a single long run.
    """
    printed_id = printed_id.strip("-")
    digits = re.sub(r"\D", "", printed_id)
    masked = "•" * max(len(digits) - 4, 0) + digits[-4:]

    def mask(text: str) -> str:
        if printed_id and printed_id in text:
            text = re.sub(rf"(?<!\d){re.escape(printed_id)}(?!\d)", masked, text)
        return redact(text)

    return mask


def _mask_fact(fact: "Fact", mask: Callable[[str], str], line_text: str) -> None:
    """Nothing a fact carries out of the document keeps an identifier: name, key, quote and printed values."""
    fact.name, fact.key = mask(fact.name), mask(fact.key)
    fact.snippet = mask(" ".join(line_text.split()))[:240] if line_text else mask(fact.snippet)
    fact.problems = [mask(text) for text in fact.problems]
    fact.checks = [mask(text) for text in fact.checks]
    for field_name, value in list(fact.value.items()):
        if isinstance(value, str):
            fact.value[field_name] = mask(value)


def _number(text: str) -> Optional[float]:
    try:
        return float(str(text).replace(",", ".").strip())
    except ValueError:
        return None


def _iso_date(text: str) -> str:
    """Day-month-year as written in Israel, to ISO. '' when it is not a date."""
    match = _DATE.search(text or "")
    if not match:
        return ""
    day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if year < 100:
        year += 2000 if year < 50 else 1900
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def israeli_id_valid(digits: str) -> bool:
    digits = re.sub(r"\D", "", digits or "")
    if not 5 <= len(digits) <= 9:
        return False
    total = 0
    for index, char in enumerate(digits.zfill(9)):
        step = int(char) * (1 if index % 2 == 0 else 2)
        total += step if step < 10 else step - 9
    return total % 10 == 0


def _matches(compiled: List[Tuple[re.Pattern, int]], folded: str) -> List[Tuple[int, int, int]]:
    """Vocabulary hits on a line as (start, end, entry), longest first, never overlapping."""
    found = []
    for pattern, index in compiled:
        for match in pattern.finditer(folded):
            found.append((match.start("term"), match.end("term"), index))
    found.sort(key=lambda hit: (-(hit[1] - hit[0]), hit[0]))
    kept: List[Tuple[int, int, int]] = []
    for hit in found:
        if all(hit[1] <= other[0] or hit[0] >= other[1] for other in kept):
            kept.append(hit)
    return sorted(kept)


def _clause(folded: str, start: int, end: int) -> Tuple[int, int]:
    """The clause around [start, end): up to a sentence end, a semicolon, or 'but'."""
    left, right = 0, len(folded)
    for match in _CLAUSE_END.finditer(folded):
        if match.end() <= start:
            left = max(left, match.end())
        elif match.start() >= end:
            right = min(right, match.start())
            break
    for word in vocab.CLAUSE_BREAKS:
        at = folded.rfind(word, left, start)
        if at >= 0:
            left = max(left, at + len(word))
        at = folded.find(word, end, right)
        if at >= 0:
            right = min(right, at)
    return left, right


def _trigger_pattern(trigger: str) -> re.Pattern:
    body = r"\s+".join(re.escape(part) for part in trigger.split())
    if re.search(f"[{_HE}]", trigger):
        # A trigger that ends in the prefix ל ("אין עדות ל") is joined to the next word.
        closing = "" if trigger.endswith(" ל") else f"(?![{_HE}])"
        return re.compile(f"(?<![{_HE}])ו?{body}{closing}")
    return re.compile(f"(?<![a-z]){body}(?![a-z])")


_BARE_NEGATIONS = ("no", "לא", "אין")
_NEG_BEFORE = [(_trigger_pattern(t), 2 if t in _BARE_NEGATIONS else 5)
               for t in sorted(vocab.NEGATION_BEFORE_EN + vocab.NEGATION_BEFORE_HE, key=len, reverse=True)]
_NEG_AFTER = [_trigger_pattern(t) for t in vocab.NEGATION_AFTER_EN + vocab.NEGATION_AFTER_HE]
_HISTORICAL = [_trigger_pattern(t) for t in vocab.HISTORICAL_EN + vocab.HISTORICAL_HE]
_RELATIVES_EN = re.compile(r"(?<![a-z])(" + "|".join(vocab.RELATIVES_EN) + r")(?:'s)?(?![a-z])")
_RELATIVES_HE = re.compile(
    f"(?<![{_HE}])[ולש]?(" + "|".join(sorted(vocab.RELATIVES_HE, key=len, reverse=True)) + f")(?![{_HE}])")
# "דוד" is uncle and also the name David; it is a relative only in a family context.
_RELATIVES_ALSO_NAMES = ("דוד", "דודה")
_MOTHER_HE = re.compile(f"(?<![{_HE}])[ול]?אם\\s+(?:" + "|".join(vocab.HE_MOTHER_FOLLOWERS) + f")(?![{_HE}])")


def _words_between(text: str) -> int:
    return len(_WORD.findall(text))


def context(folded: str, start: int, end: int, family_section: bool = False) -> Tuple[str, str]:
    """(assertion, subject) for the term at [start, end) of a folded line."""
    left, right = _clause(folded, start, end)
    before, after = folded[left:start], folded[end:right]

    subject = "customer"
    in_family = family_section or any(phrase in folded[left:right] for phrase in vocab.FAMILY_PHRASES)
    relatives = [(m.end(), vocab.RELATIVES_EN[m.group(1)]) for m in _RELATIVES_EN.finditer(before)]
    relatives += [(m.end(), vocab.RELATIVES_HE[m.group(1)]) for m in _RELATIVES_HE.finditer(before)
                  if in_family or m.group(1) not in _RELATIVES_ALSO_NAMES]
    relatives += [(m.end(), "mother") for m in _MOTHER_HE.finditer(before)]
    if relatives:
        subject = "relative:" + max(relatives)[1]
    elif in_family:
        subject = "relative:unspecified"

    for pattern, reach in _NEG_BEFORE:
        for match in pattern.finditer(before):
            if _words_between(before[match.end():]) <= reach:
                return "negated", subject
    for pattern in _NEG_AFTER:
        match = pattern.search(after)
        if match and _words_between(after[:match.start()]) <= 3:
            return "negated", subject
    for pattern in _HISTORICAL:
        for match in pattern.finditer(before):
            if _words_between(before[match.end():]) <= 3:
                return "historical", subject
    return "affirmed", subject


# ── Sections ──────────────────────────────────────────────────────────────────

def _heading(line: str) -> Tuple[str, str, bool]:
    """(section, rest of the line, opens a block). ('', line, False) when the line is no heading."""
    stripped = line.strip()
    folded = _fold(stripped)
    for heading, section in _HEADINGS:
        if not folded.startswith(heading):
            continue
        tail = stripped[len(heading):]
        if not tail.strip(" :\uff1a"):
            return section, "", True
        if tail.lstrip().startswith((":", "\uff1a")):
            return section, tail.lstrip()[1:].strip(), False
    if sum(1 for word in re.split(r"[\s/|]+", folded) if word in _TABLE_HEADER_WORDS) >= 2 and not re.search(r"\d", folded):
        return "labs", "", True
    words = stripped.rstrip(":").split()
    plain_heading = (
        0 < len(words) <= 6 and not re.search(r"\d", stripped)
        and (stripped.endswith(":") or (stripped.upper() == stripped and re.search(r"[A-Z]{3}", stripped)))
    )
    if plain_heading:
        return "other", "", True
    return "", line, False


def _sections(reading: DocumentReading) -> List[Tuple[Line, str, str, bool]]:
    """Each line with its section, its content, and whether it is only a heading."""
    rows = []
    current = "preamble"
    for line in reading.lines:
        section, rest, opens = _heading(line.text)
        if opens and section == "other" and current == "preamble":
            # A title in capitals above the first real section is still the preamble.
            rows.append((line, "preamble", "", True))
        elif opens:
            current = section
            rows.append((line, section, "", True))
        elif section:
            rows.append((line, section, rest, False))
        else:
            rows.append((line, current, line.text, False))
    return rows


# ── Document type and patient ─────────────────────────────────────────────────

_PATIENT_NAME = re.compile(
    r"(?:patient(?:\s+name)?|name|(?:שם\s+)?המטופל(?:ת)?|שם(?:\s+מלא)?)\s*[:\uff1a]\s*"
    rf"(?P<name>[A-Za-z{_HE}][A-Za-z{_HE}'\- ]{{1,60}}?)"
    r"(?=\s{2,}|\s+(?:id|i\.d\.|dob|date|sex|gender|ת\.?\s?ז|תעודת|מספר|תאריך|מין)\b|\s*[,;|]|\s*\d|\s*$)",
    re.IGNORECASE,
)
_PATIENT_ID = re.compile(
    r"(?:\bid(?:\s+(?:no|number))?\.?|i\.d\.|ת\.?\s?ז\.?|תעודת זהות|מספר זהות|מס'? זהות)\s*[:\uff1a]?\s*(?P<id>\d[\d\-]{4,10})",
    re.IGNORECASE,
)
_PATIENT_DOB = re.compile(r"(?:date of birth|d\.?o\.?b\.?|born|תאריך לידה|ת\. לידה)\s*[:\uff1a]?\s*(?P<date>[\d/.\-]{6,10})", re.IGNORECASE)
_PATIENT_SEX = re.compile(r"(?:sex|gender|מין)\s*[:\uff1a]\s*(?P<sex>male|female|זכר|נקבה|m|f)\b", re.IGNORECASE)
_DOC_DATES: List[Tuple[str, re.Pattern]] = [
    ("discharge", re.compile(r"(?:discharge(?:d)?(?:\s+date)?|תאריך שחרור|שחרור)\s*[:\uff1a]\s*([\d/.\-]{6,10})", re.IGNORECASE)),
    ("visit", re.compile(r"(?:visit date|date of visit|תאריך ביקור|תאריך הביקור)\s*[:\uff1a]\s*([\d/.\-]{6,10})", re.IGNORECASE)),
    ("report", re.compile(
        r"(?<!birth )(?:report date|collection date|collected|date|תאריך הבדיקה|תאריך דגימה|תאריך)\s*[:\uff1a]\s*([\d/.\-]{6,10})",
        re.IGNORECASE)),
    ("admission", re.compile(r"(?:admission(?:\s+date)?|admitted|תאריך אשפוז|תאריך קבלה)\s*[:\uff1a]\s*([\d/.\-]{6,10})", re.IGNORECASE)),
]


def _patient(reading: DocumentReading) -> Dict[str, Any]:
    patient: Dict[str, Any] = {}
    for line in reading.lines[:12]:
        if "name" not in patient:
            match = _PATIENT_NAME.search(line.text)
            if match:
                patient["name"] = " ".join(match.group("name").split())
                patient["name_line"] = line.number
        if "id_last4" not in patient:
            match = _PATIENT_ID.search(line.text)
            if match:
                digits = re.sub(r"\D", "", match.group("id"))
                patient["id_digits"] = digits  # compared with the master, then dropped
                patient["id_printed"] = match.group("id")  # masked wherever it is printed, then dropped
                patient["id_last4"] = digits[-4:]
                patient["id_check_digit_ok"] = israeli_id_valid(digits)
        if "date_of_birth" not in patient:
            match = _PATIENT_DOB.search(line.text)
            if match and _iso_date(match.group("date")):
                patient["date_of_birth"] = _iso_date(match.group("date"))
        if "sex" not in patient:
            match = _PATIENT_SEX.search(line.text)
            if match:
                patient["sex"] = "male" if match.group("sex").lower() in ("male", "m", "זכר") else "female"
    return patient


def _document_date(reading: DocumentReading) -> str:
    for _label, pattern in _DOC_DATES:
        for line in reading.lines[:15]:
            match = pattern.search(line.text)
            if match and _iso_date(match.group(1)):
                return _iso_date(match.group(1))
    return ""


def _document_type(reading: DocumentReading, rows: List[Tuple[Line, str, str, bool]]) -> Tuple[str, str, str]:
    medical_sections = {section for _l, section, _c, _h in rows} & {"diagnoses", "medications", "labs", "history", "family"}
    head = _fold(" \n ".join(line.text for line in reading.lines[:6]))
    whole = _fold(reading.text)
    for type_id, label, phrases in vocab.DOCUMENT_TYPES:
        for phrase in phrases:
            pattern = re.compile(_alias_pattern(phrase))
            if pattern.search(head):
                return type_id, label, f'title has "{phrase}"'
            if medical_sections and pattern.search(whole):
                return type_id, label, f'text has "{phrase}" and a {sorted(medical_sections)[0]} section'
    if len(medical_sections) >= 2:
        return "medical_other", "Medical document", "sections: " + ", ".join(sorted(medical_sections))
    return "not_medical", "Not a medical document", "no medical title and fewer than two medical sections"


# ── Extractors ────────────────────────────────────────────────────────────────

def _fact(kind: str, key: str, name: str, line: Line, reading: DocumentReading, **more: Any) -> Fact:
    return Fact(kind=kind, key=key, name=name, document_id=reading.document_id, line=line.number,
                page=line.page, snippet=redact(" ".join(line.text.split()))[:240], **more)


def _condition_key(concept: str, code: str, name: str) -> str:
    """One row per condition: the vocabulary's concept, else the printed code in full, else the printed name.

    A code category is not a condition: E11 and E11.2 are type 2 diabetes and
    diabetic nephropathy, and I21 and I25 are not the same heart disease.
    """
    if concept:
        return "concept:" + concept
    if code:
        return "code:" + code.upper()
    return "name:" + re.sub(r"\s+", " ", _fold(name)).strip()


def _concept_for_code(code: str) -> Optional[int]:
    """The vocabulary's most specific condition for a printed code: the entry whose code is its longest beginning."""
    printed = code.upper().replace(".", "")
    best, best_length = None, 0
    for index, entry in enumerate(vocab.CONDITIONS):
        known = entry[1].upper().replace(".", "")
        if printed.startswith(known) and len(known) > best_length:
            best, best_length = index, len(known)
    return best


def _named_condition(index: int, start: int, end: int, text: str, folded: str, line: Line,
                     reading: DocumentReading) -> Fact:
    """A condition a diagnosis line names beside the one its printed code belongs to."""
    name, code, _en, _he, symptom = vocab.CONDITIONS[index]
    assertion, subject = context(folded, start, end)
    fact = _fact("condition", _condition_key(name, code, name), name, line, reading, basis="section list",
                 assertion=assertion, subject=subject, code=code, code_system="ICD-10")
    fact.value = {"as_printed": text[start:end], "concept": name, "concept_code": code, "symptom": symptom,
                  "code_source": "vocabulary"}
    return fact


def _phrase_between(text: str, start: int, end: int) -> str:
    chunk = _ICD_MARKER.sub("", text[start:end])
    chunk = _CODE_BRACKETS.sub("", chunk)
    return chunk.strip(" .,;:-()[]/")


def _phrase_context(folded: str, start: int, end: int) -> Tuple[str, str]:
    """Assertion for the words of this phrase, taken from its last word so a trigger in the phrase counts."""
    words = list(_WORD.finditer(folded[start:end]))
    if not words:
        return "affirmed", "customer"
    return context(folded, start + words[-1].start(), start + words[-1].end())


def _section_fact(facts: List[Fact], concept: str) -> Optional[Fact]:
    """The named fact for this concept. One that has no printed code yet comes first."""
    matches = [fact for fact in facts if fact.value.get("concept") == concept and fact.basis == "section list"]
    for fact in matches:
        if fact.value.get("code_source") != "printed on the document":
            return fact
    return matches[0] if matches else None


def _apply_printed_code(fact: Fact, code: str, agrees: bool) -> None:
    fact.code, fact.code_system = code, "ICD-10"
    fact.value["code_source"] = "printed on the document"
    if agrees:
        fact.checks.append("ICD-10 code is well formed and agrees with the name")
        return
    concept_code = fact.value.get("concept_code") or ""
    fact.problems.append(
        f"the printed code {code} is not the code this vocabulary has for the name ({concept_code})")
    fact.key = f"code:{code.upper()}|" + _condition_key("", "", str(fact.value.get("as_printed") or fact.name))


def _printed_sibling(owner: Fact, code: str, line: Line, reading: DocumentReading) -> Fact:
    """A second printed code for a condition that already has one."""
    fact = _fact("condition", owner.key, owner.name, line, reading, basis=owner.basis,
                 assertion=owner.assertion, subject=owner.subject, code=code, code_system="ICD-10")
    fact.value = {
        "as_printed": owner.value.get("as_printed") or owner.name,
        "symptom": owner.value.get("symptom", False),
        "code_source": "printed on the document",
    }
    if owner.value.get("concept"):
        fact.value["concept"] = owner.value["concept"]
        fact.value["concept_code"] = owner.value.get("concept_code", "")
    fact.checks.append("ICD-10 code is well formed and agrees with the name")
    return fact


def _code_only_fact(code: str, concept: int, named: Optional[Tuple[Any, ...]], line: Line,
                    reading: DocumentReading) -> Fact:
    """A printed code whose condition the line does not name.

    The code has no words of its own, so it does not take another name's denial or relative.
    """
    other = vocab.CONDITIONS[concept]
    fact = _fact("condition", _condition_key(other[0], other[1], other[0]), other[0], line, reading,
                 basis="printed code", assertion="affirmed", subject="customer",
                 code=code, code_system="ICD-10")
    fact.value = {"as_printed": code, "concept": other[0], "concept_code": other[1], "symptom": other[4],
                  "code_source": "printed on the document"}
    if named:
        fact.problems.append(
            f"the document gives this condition only by its code ({code}), on a line that names {named[0]}")
    else:
        fact.problems.append(f"the document gives this condition only by its code ({code})")
    return fact


def _record_later_code(facts: List[Fact], text: str, folded: str, hits: List[Tuple[int, int, int]], line: Line,
                       reading: DocumentReading, seg_start: int, code_match: re.Match) -> None:
    """A printed code after the first one, attached to the condition it belongs to."""
    code = code_match.group(1)
    concept = _concept_for_code(code)
    segment_hits = [hit for hit in hits if seg_start <= hit[0] and hit[1] <= code_match.start()]
    if concept is not None:
        owner = _section_fact(facts, vocab.CONDITIONS[concept][0])
        if owner is not None:
            if owner.value.get("code_source") == "printed on the document":
                facts.append(_printed_sibling(owner, code, line, reading))
            else:
                _apply_printed_code(owner, code, agrees=True)
            return
        pool = segment_hits or hits
        category = [hit for hit in pool if vocab.CONDITIONS[hit[2]][1][:3] == code[:3]]
        chosen = (category or pool)
        named = vocab.CONDITIONS[chosen[0][2]] if chosen else None
        facts.append(_code_only_fact(code, concept, named, line, reading))
        return
    if segment_hits:
        category = [hit for hit in segment_hits if vocab.CONDITIONS[hit[2]][1][:3] == code[:3]]
        hit = (category or segment_hits)[0]
        owner = _section_fact(facts, vocab.CONDITIONS[hit[2]][0])
        if owner is not None and owner.value.get("code_source") != "printed on the document":
            _apply_printed_code(owner, code, agrees=bool(category))
            return
    label = _phrase_between(text, seg_start, code_match.start())
    if len(re.findall(rf"[A-Za-z{_HE}]", label)) < 3:
        return
    assertion, subject = _phrase_context(folded, seg_start, code_match.start())
    fact = _fact("condition", _condition_key("", code, label), label, line, reading, basis="section list",
                 assertion=assertion, subject=subject, code=code, code_system="ICD-10")
    fact.value = {"as_printed": label, "symptom": False, "code_source": "printed on the document"}
    fact.checks.append("ICD-10 code is well formed")
    facts.append(fact)


def _diagnosis_line(line: Line, reading: DocumentReading) -> List[Fact]:
    """The conditions one line of a diagnosis list states.

    Every condition the line names is a fact. Each printed code goes to the
    condition it belongs to, never to another one in the same code category.
    A code for a condition the line does not name is not given another name's
    denial or relative.
    """
    text = _NUMBERING.sub("", line.text).strip()
    folded = _fold(text)
    hits = _matches(_CONDITIONS, folded)
    code_matches = list(_ICD10.finditer(text))
    stated = [match.group(1) for match in code_matches]
    marker = _ICD_MARKER.search(text)
    printed = _CODE_BRACKETS.sub("", text)
    printed = _ICD_MARKER.sub("", printed).strip(" .,;:-()")
    if len(re.findall(rf"[A-Za-z{_HE}]", printed)) < 3:
        return []

    coded = _concept_for_code(stated[0]) if stated else None
    hit = None
    if hits:
        named = [h for h in hits if h[2] == coded]
        category = [h for h in hits if stated and vocab.CONDITIONS[h[2]][1][:3] == stated[0][:3]]
        hit = (named or category or hits)[0]
    entry = vocab.CONDITIONS[hit[2]] if hit else None
    assertion, subject = context(folded, hit[0], hit[1]) if hit else ("affirmed", "customer")
    fact = _fact("condition", "", printed, line, reading, basis="section list", assertion=assertion, subject=subject)
    fact.value = {"as_printed": printed, "symptom": bool(entry and entry[4])}
    vocabulary_categories = {vocab.CONDITIONS[h[2]][1][:3] for h in hits}
    if entry:
        fact.value["concept"], fact.value["concept_code"] = entry[0], entry[1]
    # The code is of a condition the vocabulary knows and the line does not name (E11.2 beside "type 2 diabetes").
    code_names_another = bool(hit and coded is not None and coded != hit[2] and not any(h[2] == coded for h in hits))
    facts = [fact]
    if stated and code_names_another:
        fact.code, fact.code_system = entry[1], "ICD-10"
        fact.value["code_source"] = "vocabulary"
        facts.append(_code_only_fact(stated[0], coded, entry, line, reading))
    elif stated:
        fact.code, fact.code_system = stated[0], "ICD-10"
        fact.value["code_source"] = "printed on the document"
        if vocabulary_categories and stated[0][:3] not in vocabulary_categories:
            fact.problems.append(
                f"the printed code {stated[0]} is not the code this vocabulary has for the name ({entry[1]})")
        else:
            fact.checks.append("ICD-10 code is well formed" + (" and agrees with the name" if vocabulary_categories else ""))
    elif entry:
        fact.code, fact.code_system = entry[1], "ICD-10"
        fact.value["code_source"] = "vocabulary"
        if marker and not _ICD10.fullmatch(marker.group(1).strip(".")):
            fact.value["printed_code_unreadable"] = marker.group(1)
    else:
        fact.value["code_source"] = "none"
    if entry and fact.problems:
        # The name and the printed code point at different conditions: it stands alone for review.
        fact.key = f"code:{fact.code.upper()}|" + _condition_key("", "", printed)
    else:
        fact.key = _condition_key(entry[0] if entry else "", fact.code, printed)

    seen = {hit[2]} if hit else set()
    for start, end, index in sorted(hits):
        if index not in seen:
            seen.add(index)
            facts.append(_named_condition(index, start, end, text, folded, line, reading))
    for previous, code_match in zip(code_matches, code_matches[1:]):
        _record_later_code(facts, text, folded, hits, line, reading, previous.end(), code_match)
    return facts


def _prose_conditions(line: Line, content: str, section: str, reading: DocumentReading) -> List[Fact]:
    facts = []
    folded = _fold(line.text)
    offset = len(line.text) - len(content) if line.text.endswith(content) else 0
    for start, end, index in _matches(_CONDITIONS, folded):
        if start < offset:
            continue
        name, code, _en, _he, symptom = vocab.CONDITIONS[index]
        assertion, subject = context(folded, start, end, family_section=section == "family")
        fact = _fact("condition", _condition_key(name, code, name), name, line, reading,
                     basis="prose", assertion=assertion, subject=subject, code=code, code_system="ICD-10")
        fact.value = {"as_printed": line.text[start:end], "concept": name, "concept_code": code, "symptom": symptom,
                      "code_source": "vocabulary"}
        if subject.startswith("relative"):
            clause_left, clause_right = _clause(folded, start, end)
            clause = folded[clause_left:clause_right]
            age = re.search(r"(?:at age|aged|בגיל)\s*(\d{1,3})", clause)
            if age:
                fact.value["age"] = int(age.group(1))
            if re.search(r"died|deceased|passed away|נפטר", clause):
                fact.value["died"] = True
        facts.append(fact)
    return facts


def _frequency(folded: str) -> str:
    for pattern, label in _FREQUENCIES:
        if re.search(pattern, folded):
            return label
    return ""


def _medications(line: Line, section: str, reading: DocumentReading) -> List[Fact]:
    folded = _fold(line.text)
    hits = _matches(_MEDICATIONS, folded)
    in_list = section == "medications"
    facts = []
    for position, (start, end, index) in enumerate(hits):
        generic, atc, _en, _he = vocab.MEDICATIONS[index]
        if context(folded, start, end)[0] == "negated":
            continue
        reach = hits[position + 1][0] if position + 1 < len(hits) else len(folded)
        dose = _DOSE.search(folded, end, reach)
        if not dose and not in_list:
            continue
        fact = _fact("medication", generic.lower(), generic, line, reading,
                     basis="section list" if in_list else "prose", code=atc, code_system="ATC" if atc else "")
        fact.value = {"as_printed": line.text[start:end], "frequency": _frequency(folded[end:reach])}
        _apply_dose(fact, dose)
        facts.append(fact)
    if facts or not in_list:
        return facts
    # A line in a medication list that names a medicine this vocabulary does not have.
    row = re.match(rf"^\s*(?:\d{{1,2}}[.)]\s*)?(?P<name>[A-Za-z{_HE}][A-Za-z{_HE}'\- ]{{2,40}}?)\s+(?={_NUMBER})", line.text)
    dose = _DOSE.search(folded)
    if row and dose:
        name = row.group("name").strip()
        fact = _fact("medication", _fold(name), name, line, reading, basis="section list")
        fact.value = {"as_printed": name, "frequency": _frequency(folded), "uncoded": True}
        _apply_dose(fact, dose)
        facts.append(fact)
    return facts


def _apply_dose(fact: Fact, dose: Optional[re.Match]) -> None:
    if not dose:
        fact.problems.append("no dose is printed")
        return
    unit = _DOSE_UNITS[dose.group("unit")]
    strengths = [_number(part) for part in dose.group("amount").split("/")]
    # A combination medicine prints one strength per ingredient (49/51 mg); it is kept as printed.
    amount = strengths[0] if len(strengths) == 1 else dose.group("amount")
    fact.value.update({"dose": amount, "dose_unit": unit})
    if any(part is None or part <= 0 or part > _DOSE_CEILING[unit] for part in strengths):
        fact.problems.append(f"the dose {dose.group('amount')} {unit} is outside any plausible range")
    else:
        fact.checks.append("dose and unit read together")


def _unit(text: str) -> Tuple[str, str, int]:
    """(normalised unit, unit as shown, characters consumed)."""
    match = _UNIT_TOKEN.match(text)
    if not match:
        return "", "", 0
    token = match.group(1)
    known = vocab.UNIT_SPELLINGS.get(token) or vocab.UNIT_SPELLINGS.get(token.rstrip(".,;)"))
    return (known[0], known[1], match.end()) if known else ("", "", 0)


def _reference(text: str) -> Dict[str, Any]:
    bound = _REF_BOUND.search(text)
    span = _REF_RANGE.search(text)
    if span and (not bound or span.start() <= bound.start()):
        low, high = _number(span.group(1)), _number(span.group(2))
        if low is not None and high is not None and low < high:
            return {"low": low, "high": high, "text": f"{span.group(1)}–{span.group(2)}"}
    if bound:
        limit = _number(bound.group(2))
        if limit is not None:
            return {"high" if bound.group(1) == "<" else "low": limit, "text": f"{bound.group(1)}{bound.group(2)}"}
    return {}


def _flag(value: float, reference: Dict[str, Any]) -> str:
    if not reference:
        return ""
    if "low" in reference and value < reference["low"]:
        return "low"
    if "high" in reference and value > reference["high"]:
        return "high"
    return "within"


_VALUE_AFTER_NAME = re.compile(rf"^[\s:=()\-–\uff1a]*({_NUMBER})")


def _labs(line: Line, section: str, reading: DocumentReading) -> List[Fact]:
    folded = _fold(line.text)
    hits = _matches(_LABS, folded)
    ocr_matched = False
    if not hits:
        hits = _matches(_LABS_OCR, _ocr_fold(folded))
        ocr_matched = bool(hits)
    last_by_lab: Dict[int, Tuple[int, int]] = {}
    for start, end, index in hits:
        last_by_lab[index] = (start, end)
    facts = []
    for index, (start, end) in sorted(last_by_lab.items(), key=lambda item: item[1]):
        name, loinc, _en, _he, units = vocab.LABS[index]
        value_match = _VALUE_AFTER_NAME.match(folded[end:])
        if not value_match:
            continue
        value = _number(value_match.group(1))
        rest = folded[end + value_match.end():]
        unit, unit_shown, used = _unit(rest)
        reference = _reference(rest[used:])
        fact = _fact("lab", name.lower(), name, line, reading,
                     basis="table row" if section == "labs" else "labelled value",
                     code=loinc, code_system="LOINC" if loinc else "")
        default_unit = next(iter(units))
        fact.value = {"value": value, "unit": unit_shown or vocab.UNIT_SPELLINGS[default_unit][1],
                      "unit_printed": bool(unit), "reference": reference, "flag": _flag(value, reference)}
        low, high = units.get(unit or default_unit, (None, None))
        if low is None:
            fact.problems.append(f"the unit {unit_shown} is not one this test is reported in")
        elif not low <= value <= high:
            fact.problems.append(f"{value} {fact.value['unit']} is outside what is physically possible for {name}")
        else:
            fact.checks.append("value is within the physically possible range for its unit")
        if ocr_matched:
            fact.checks.append("test name matched after allowing for l/1 and O/0 in a scan")
        if not unit:
            fact.value["unit_note"] = "unit not printed; the usual unit is assumed"
        facts.append(fact)
    return facts


def _generic_lab_row(line: Line, reading: DocumentReading) -> Optional[Fact]:
    """A row of a laboratory table whose test this vocabulary does not have."""
    match = next((m for m in (pattern.match(line.text.strip()) for pattern in _GENERIC_ROWS) if m), None)
    if not match:
        return None
    name = match.group("name").strip(" :-")
    if len(re.findall(rf"[A-Za-z{_HE}]", name)) < 2 or any(word in _fold(name).split() for word in _TABLE_HEADER_WORDS):
        return None
    # A sample, account or ID number is not a result. An ID elsewhere on the row does not cost the row its result.
    if _LONG_DIGITS.search(match.group("value")) or any(
            found.start("id") < match.end("value") and match.start("value") < found.end("id")
            for found in _PATIENT_ID.finditer(line.text.strip())):
        return None
    value = _number(match.group("value"))
    rest = _fold(match.group("rest"))
    unit, unit_shown, used = _unit(rest)
    if not unit:
        # A unit this vocabulary does not list is kept as printed.
        token = _UNIT_TOKEN.match(rest)
        if token and re.search(r"[a-zµμ%]", token.group(1)) and ("/" in token.group(1) or len(token.group(1)) <= 5):
            start = match.start("rest") + token.start(1)
            unit_shown, used = line.text.strip()[start:start + len(token.group(1))], token.end()
    if value is None or not unit_shown:
        return None
    reference = _reference(rest[used:])
    fact = _fact("lab", "name:" + _fold(name), name, line, reading, basis="table row")
    fact.value = {"value": value, "unit": unit_shown, "unit_printed": True, "reference": reference,
                  "flag": _flag(value, reference), "uncoded": True}
    fact.checks.append("read from a row of the laboratory table")
    return fact


_VITALS: List[Tuple[str, str, re.Pattern, str, Tuple[float, float]]] = [
    ("pulse", "Pulse", re.compile(r"(?:pulse|heart rate|\bhr\b|דופק)\s*[:=\-]?\s*(\d{2,3})(?!\s*/)"), "bpm", (25, 250)),
    ("bmi", "BMI", re.compile(rf"\bbmi\b\s*[:=\-]?\s*(\d{{2}}(?:[.,]\d{{1,2}})?)"), "kg/m²", (10, 90)),
    ("height", "Height", re.compile(r"(?:height|גובה)\s*[:=\-]?\s*(\d{3})\s*(?:cm|ס\"מ)"), "cm", (50, 250)),
    ("weight", "Weight", re.compile(rf"(?:weight|משקל)\s*[:=\-]?\s*(\d{{2,3}}(?:[.,]\d)?)\s*(?:kg|ק\"ג)"), "kg", (2, 400)),
    ("temperature", "Temperature", re.compile(rf"(?:temperature|temp|חום)\s*[:=\-]?\s*(\d{{2}}(?:[.,]\d)?)"), "°C", (30, 44)),
    ("spo2", "Oxygen saturation", re.compile(r"(?:spo2|sao2|oxygen saturation|סטורציה|ריווי חמצן)\s*[:=\-]?\s*(\d{2,3})\s*%"), "%", (40, 100)),
    ("lvef", "Left ventricular ejection fraction",
     re.compile(r"(?:lvef|ejection fraction|\bef\b|מקטע פליטה)\s*[:=\-]?\s*(\d{2})\s*%"), "%", (5, 90)),
]
_BLOOD_PRESSURE = re.compile(r"(?:blood pressure|\bbp\b|לחץ דם|ל\"ד)\s*[:=\-]?\s*(\d{2,3})\s*/\s*(\d{2,3})")
_DISABILITY = re.compile(r"(?:אחוזי נכות|נכות רפואית|disability (?:rating|percentage)|percent disability)\s*[:=\-]?\s*(\d{1,3})\s*%")


def _vitals(line: Line, reading: DocumentReading) -> List[Fact]:
    folded = _fold(line.text)
    facts = []
    pressure = _BLOOD_PRESSURE.search(folded)
    if pressure:
        systolic, diastolic = int(pressure.group(1)), int(pressure.group(2))
        fact = _fact("vital", "blood pressure", "Blood pressure", line, reading, basis="labelled value")
        fact.value = {"systolic": systolic, "diastolic": diastolic, "unit": "mmHg", "text": f"{systolic}/{diastolic}"}
        if systolic <= diastolic:
            fact.problems.append("systolic is not above diastolic")
        elif not (60 <= systolic <= 280 and 30 <= diastolic <= 180):
            fact.problems.append("the pressure is outside what is physically possible")
        else:
            fact.checks.append("systolic is above diastolic and both are possible values")
        facts.append(fact)
    for key, name, pattern, unit, (low, high) in _VITALS:
        match = pattern.search(folded)
        if not match:
            continue
        value = _number(match.group(1))
        fact = _fact("vital", key, name, line, reading, basis="labelled value")
        fact.value = {"value": value, "unit": unit, "text": f"{match.group(1)} {unit}".replace(" %", "%")}
        if value is None or not low <= value <= high:
            fact.problems.append(f"{match.group(1)} {unit} is outside what is physically possible for {name.lower()}")
        else:
            fact.checks.append("value is physically possible")
        facts.append(fact)
    by_key = {fact.key: fact for fact in facts}
    if {"height", "weight", "bmi"} <= set(by_key) and not any(by_key[k].problems for k in ("height", "weight", "bmi")):
        computed = by_key["weight"].value["value"] / (by_key["height"].value["value"] / 100) ** 2
        if abs(computed - by_key["bmi"].value["value"]) <= 0.6:
            by_key["bmi"].checks.append("agrees with the height and weight on the same line")
        else:
            by_key["bmi"].problems.append(f"height and weight on the same line give {computed:.1f}")
    disability = _DISABILITY.search(folded)
    if disability:
        percent = int(disability.group(1))
        fact = _fact("functional", "disability rating", "Disability rating", line, reading, basis="labelled value")
        authority = re.search(r"\(([^)]{2,40})\)", line.text[disability.end():])
        fact.value = {"percent": percent, "authority": authority.group(1).strip() if authority else "",
                      "text": f"{percent}%"}
        if 0 <= percent <= 100:
            fact.checks.append("a percentage between 0 and 100")
        else:
            fact.problems.append("not a percentage")
        facts.append(fact)
    return facts


def _procedures(line: Line, reading: DocumentReading) -> List[Fact]:
    folded = _fold(line.text)
    facts = []
    seen = set()
    for start, end, index in _matches(_PROCEDURES, folded):
        name = vocab.PROCEDURES[index][0]
        if name in seen or context(folded, start, end)[0] == "negated":
            continue
        seen.add(name)
        left, right = _clause(folded, start, end)
        year = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", folded[end:right]) or re.search(
            r"(?<!\d)((?:19|20)\d{2})(?!\d)", folded[left:start])
        fact = _fact("procedure", name.lower(), name, line, reading, basis="prose")
        fact.value = {"as_printed": line.text[start:end], "year": int(year.group(1)) if year else None}
        facts.append(fact)
    return facts


_SMOKING_WORD = re.compile(r"smok|cigarette|tobacco|עישון|מעשן|לעשן|עישן|סיגריות")
_SMOKING_STATUS: List[Tuple[str, str]] = [
    (r"non[-\s]?smoker|never smoked|does not smoke|doesn't smoke|לא מעשן|אינו מעשן|אינה מעשנת|שולל עישון|שוללת עישון|לא עישן", "never smoked"),
    (r"ex[-\s]?smoker|former smoker|quit|stopped smoking|gave up|הפסיק לעשן|הפסיקה לעשן|מעשן לשעבר|מעשנת לשעבר|עישן בעבר|עישנה בעבר",
     "ex-smoker"),
    (r"smoker|smokes|smoking|מעשן|מעשנת", "smoker"),
]
_ALCOHOL = re.compile(rf"(?:alcohol|אלכוהול)\s*[:\-\uff1a]\s*([^.;]{{2,60}})", re.IGNORECASE)


def _lifestyle(line: Line, reading: DocumentReading) -> List[Fact]:
    folded = _fold(line.text)
    facts = []
    word = _SMOKING_WORD.search(folded)
    if word:
        left, right = _clause(folded, word.start(), word.end())
        clause = folded[left:right]
        for pattern, status in _SMOKING_STATUS:
            if not re.search(pattern, clause):
                continue
            labelled = bool(re.match(r"\s*(?:smoking|smoking status|tobacco|עישון)\s*[:\uff1a]", clause))
            fact = _fact("lifestyle", "smoking", "Smoking", line, reading, basis="labelled value" if labelled else "prose")
            fact.value = {"status": status}
            quit_year = re.search(r"(?:quit|stopped|since|gave up|בשנת|מאז|הפסיק\S*)\D{0,14}((?:19|20)\d{2})", clause)
            if quit_year and status == "ex-smoker":
                fact.value["quit_year"] = int(quit_year.group(1))
            pack_years = re.search(r"(\d{1,3})\s*(?:pack[-\s]?years?|שנות קופסה)", clause)
            if pack_years:
                fact.value["pack_years"] = int(pack_years.group(1))
            facts.append(fact)
            break
    alcohol = _ALCOHOL.search(line.text)
    if alcohol:
        fact = _fact("lifestyle", "alcohol", "Alcohol", line, reading, basis="labelled value")
        fact.value = {"status": alcohol.group(1).strip()}
        facts.append(fact)
    return facts


_NO_ALLERGIES = re.compile(r"no known (?:drug )?allerg|nkda|\bnka\b|לא ידועה רגישות|לא ידועות רגישויות|ללא רגישות|אין רגישות|שולל רגישות")


def _allergies(line: Line, content: str, reading: DocumentReading) -> List[Fact]:
    if _NO_ALLERGIES.search(_fold(line.text)):
        fact = _fact("allergy", "none known", "No known allergies", line, reading, basis="labelled value", assertion="negated")
        fact.value = {"as_printed": content.strip(" .")}
        return [fact]
    facts = []
    for item in re.split(r"[,;]| and | ו(?=\S)", content):
        item = item.strip(" .")
        if len(item) < 2:
            continue
        reaction = re.search(r"\(([^)]+)\)", item)
        name = re.sub(r"\([^)]*\)", "", item).strip()
        if not name:
            continue
        fact = _fact("allergy", _fold(name), name, line, reading, basis="labelled value")
        fact.value = {"as_printed": name, "reaction": reaction.group(1).strip() if reaction else ""}
        facts.append(fact)
    return facts


def extract(reading: DocumentReading) -> DocumentExtraction:
    """Type the document and, when it is medical, read its facts."""
    result = DocumentExtraction()
    if reading.unreadable or not reading.lines:
        result.type_evidence = reading.unreadable or "nothing was read"
        return result
    rows = _sections(reading)
    result.document_type, result.type_label, result.type_evidence = _document_type(reading, rows)
    result.patient = _patient(reading)
    mask = _masker(str(result.patient.pop("id_printed", "")))
    result.issuer = mask(" ".join(reading.lines[0].text.split()))[:120]
    result.document_date = _document_date(reading)
    if result.document_type == "not_medical":
        return result

    for line, section, content, is_heading in rows:
        if is_heading:
            continue
        measured = _vitals(line, reading)
        result.facts.extend(measured)
        if section == "allergies":
            result.facts.extend(_allergies(line, content, reading))
            continue
        if section == "medications":
            result.facts.extend(_medications(line, section, reading))
            continue
        if section == "diagnoses":
            result.facts.extend(_diagnosis_line(line, reading))
            continue
        labs = [] if measured and section != "labs" else _labs(line, section, reading)
        if not labs and not measured and section == "labs":
            row = _generic_lab_row(line, reading)
            labs = [row] if row else []
        result.facts.extend(labs)
        result.facts.extend(_lifestyle(line, reading))
        if section == "preamble":
            continue
        if not labs:
            result.facts.extend(_prose_conditions(line, content, section, reading))
            result.facts.extend(_procedures(line, reading))
            result.facts.extend(_medications(line, section, reading))
    printed_lines = {line.number: line.text for line in reading.lines}
    for fact in result.facts:
        fact.value.setdefault("date", result.document_date)
        _mask_fact(fact, mask, printed_lines.get(fact.line, ""))
    return result
