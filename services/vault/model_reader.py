"""Private model reader: proposals from documents the vault's rules do not read.

A statement of claim, a credit report, a payslip or a policy schedule is sent,
as numbered lines, to a model the operator runs: on the same machine, or at an
address reached over HTTPS. The reader is off until that address is set, and it
never uses the assessment AI's address.

What the model returns is a claim, not a fact:

- The model is asked for a name, a value and a line number. The kind of
  document, whose document it is, and whether a line denies or only alleges
  something are decided here by rule.
- A value is kept only when it is written on the line the model cites, as a
  whole figure or whole words. When it is not, it is kept only if exactly one
  line of the document carries it. Every value that is not kept is listed with
  the reason.
- Identity numbers are hidden before the lines are sent, so no full number is
  sent, stored or returned.
- Everything kept is ``proposed``. Nothing here accepts a proposal, and a
  proposal never replaces what the vault's rules read. Medical documents are
  not sent: the medical rules read them.

Reading is pure: storing the result is ``model_reader_store``.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from services.vault import medical_extract, medical_vocab
from services.vault.reading import DocumentReading, Line

READER_ID = "vault-model-reader"
READER_VERSION = "1"
AGENT_ID = "vault_model_reader"
PROMPT_TYPE = "vault_model_reader"

ENDPOINT_ENV = "PHINS_VAULT_MODEL_ENDPOINT"
MODEL_ENV = "PHINS_VAULT_MODEL_NAME"
API_KEY_ENV = "PHINS_VAULT_MODEL_API_KEY"
TIMEOUT_ENV = "PHINS_VAULT_MODEL_TIMEOUT"
MAX_TOKENS_ENV = "PHINS_VAULT_MODEL_MAX_TOKENS"
BATCH_LINES_ENV = "PHINS_VAULT_MODEL_BATCH_LINES"

MAX_BATCHES = 20
MAX_LINE_CHARS = 1000
MAX_VALUE_CHARS = 200
MAX_LABEL_CHARS = 80
MAX_ITEMS_PER_BATCH = 120
MIN_TIED_CHARS = 6
HEADING_LINES = 8
OWNER_LINES = 12

PROPOSED = "proposed"
MASK = "\u2022"

_HE = "\u05d0-\u05ea"
_HE_PREFIX = "[ובלמהשכ]{0,2}"
_BIDI = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_DIGITS = re.compile(r"\d+(?:[.,]\d+)*")


# ── Whether the reader is on ──────────────────────────────────────────────────

@dataclass(frozen=True)
class ReaderConfig:
    endpoint: str = ""
    model: str = ""
    api_key: str = ""
    timeout: float = 300.0
    max_tokens: int = 4000
    batch_lines: int = 60
    reason: str = ""

    @property
    def enabled(self) -> bool:
        return not self.reason

    @property
    def where(self) -> str:
        host = (urlparse(self.endpoint).hostname or "").lower()
        if not host:
            return ""
        return "this machine" if host in ("127.0.0.1", "localhost", "::1") else host

    def public(self, staff: bool = False) -> Dict[str, Any]:
        """What a page may show. The address is shown to staff only."""
        shown = {"enabled": self.enabled, "model": self.model if self.enabled else ""}
        if staff:
            shown["where"] = self.where if self.enabled else ""
            shown["reason"] = self.reason
        return shown


def _env_number(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def config() -> ReaderConfig:
    """The reader's own settings. It is off unless an address and a model name are set and the address is allowed."""
    endpoint = os.environ.get(ENDPOINT_ENV, "").strip()
    model = os.environ.get(MODEL_ENV, "").strip()
    reason = ""
    if not endpoint:
        reason = f"no model address is set ({ENDPOINT_ENV})"
    elif not model:
        reason = f"no model name is set ({MODEL_ENV})"
    else:
        try:
            from security.network import assert_safe_provider_url

            assert_safe_provider_url(endpoint)
        except ValueError:
            reason = ("the model address is not allowed: it must be on this machine (http://127.0.0.1 or "
                      "http://localhost) or use https")
    return ReaderConfig(
        endpoint=endpoint, model=model, api_key=os.environ.get(API_KEY_ENV, "").strip(),
        timeout=_env_number(TIMEOUT_ENV, 300.0, 5.0, 3600.0),
        max_tokens=int(_env_number(MAX_TOKENS_ENV, 4000, 200, 32000)),
        batch_lines=int(_env_number(BATCH_LINES_ENV, 60, 5, 400)),
        reason=reason,
    )


def prompt():
    from prompts import get_prompt

    return get_prompt(PROMPT_TYPE)


def method(settings: ReaderConfig) -> Dict[str, str]:
    """What produced a reading. A reading is stored under these, so a new model or prompt is a new reading."""
    template = prompt()
    return {
        "reader": f"{READER_ID} {READER_VERSION}",
        "model": settings.model,
        "extractor": f"model:{settings.model}",
        "prompt_id": template.prompt_id,
        "prompt_sha256": template.sha256,
        "schema_id": str((template.response_schema or {}).get("$id") or ""),
    }


def build_provider(settings: ReaderConfig, context: Optional[Dict[str, Any]] = None):
    """The model at the reader's own address, through the platform's provider and gateway."""
    from services.llm_providers import OpenAICompatibleProvider

    provider = OpenAICompatibleProvider(
        endpoint=settings.endpoint, api_key=settings.api_key, model=settings.model,
        timeout=settings.timeout, constrain_output=True, max_tokens=settings.max_tokens,
        # Document lines are not left in the gateway's response cache, and a second try asks the model again.
        cache_responses=False)
    provider.agent_id = AGENT_ID
    provider.call_context = dict(context or {})
    try:
        from services.ai_usage_service import get_ai_usage_service

        provider.usage_hook = get_ai_usage_service().usage_hook({
            **{key: value for key, value in (context or {}).items() if key in ("customer_id", "document_id")},
            "prompt_version": prompt().prompt_id, "agent_id": AGENT_ID,
        })
    except Exception:
        provider.usage_hook = None
    return provider


# ── Is the value written on the line ──────────────────────────────────────────

def _fold_map(text: str) -> Tuple[str, List[int]]:
    """Lower-case, single spaces, no thousands separators; and where each kept character came from."""
    text = _BIDI.sub("", str(text))
    folded: List[str] = []
    origin: List[int] = []
    for index, char in enumerate(text):
        if char.isspace():
            if folded and folded[-1] != " ":
                folded.append(" ")
                origin.append(index)
            continue
        if char == "," and index and text[index - 1].isdigit() and re.match(r"\d{3}(?!\d)", text[index + 1:]):
            continue
        for lowered in char.lower():
            folded.append(lowered)
            origin.append(index)
    while folded and folded[-1] == " ":
        folded.pop()
        origin.pop()
    return "".join(folded), origin


def fold(text: str) -> str:
    return _fold_map(text)[0]


def _edge(char: str, before: bool) -> str:
    """A value is a whole figure or whole words, never a part of a longer one."""
    if char.isdigit() or char == MASK:
        return rf"(?<![\w.,/\-{MASK}])" if before else r"(?![\w/\-]|[.,]\d)"
    if re.match(f"[{_HE}]", char):
        # A Hebrew word may carry a one- or two-letter prefix (ל, ב, ה, ו...).
        # The prefix lets the word match; the kept span starts after it.
        return f"(?<![{_HE}]){_HE_PREFIX}" if before else f"(?![{_HE}])"
    if char.isalpha():
        return r"(?<![^\W\d_])" if before else r"(?![^\W\d_])"
    return ""


def _value_pattern(wanted: str) -> str:
    """The value as a whole figure or whole words. A Hebrew prefix is outside the ``kept`` group."""
    return _edge(wanted[0], True) + "(?P<kept>" + re.escape(wanted) + ")" + _edge(wanted[-1], False)


def spans_on_line(value: str, line: str) -> List[Tuple[int, int]]:
    """Where the value is written on the line, each copy in order, as offsets into the line."""
    wanted = fold(value)
    if not wanted:
        return []
    folded, origin = _fold_map(line)
    clean = _BIDI.sub("", str(line))
    found: List[Tuple[int, int]] = []
    for match in re.finditer(_value_pattern(wanted), folded):
        if clean != line:
            return [(0, len(line))]
        start = origin[match.start("kept")]
        end = origin[match.end("kept") - 1] + 1
        span = (start, end)
        if span not in found:
            found.append(span)
    return found


def find_on_line(value: str, line: str) -> Optional[Tuple[int, int]]:
    """Where the value is written on the line, as offsets into the line; ``None`` when it is not."""
    found = spans_on_line(value, line)
    return found[0] if found else None


def on_line(value: str, line: str) -> bool:
    return find_on_line(value, line) is not None


# ── Hiding identity numbers ───────────────────────────────────────────────────

# The same ID labels as the medical reader. The number itself may be written with
# a space, a hyphen or a dot, which that pattern does not take.
_ID_LABEL = medical_extract._PATIENT_ID.pattern.split("(?P<id>")[0]
_ID_BODY = r"\d(?:[ .\-]{0,3}\d){4,8}"  # five to nine digits
_LABELLED_ID = re.compile(_ID_LABEL + "(?P<id>" + _ID_BODY + r")(?!\d)", re.IGNORECASE)
_ID_CANDIDATE = re.compile(r"(?<![\d" + MASK + r"])" + _ID_BODY + r"(?!\d)")
_DATE_TEXT = re.compile(r"^\d{1,2}[./\-]\d{1,2}[./\-]\d{2,4}$")
_DECIMAL_TEXT = re.compile(r"^\d+\.\d{1,2}$")
_CASE_NUMBER = re.compile(r"^\d{5,6}-\d{2}-\d{2}$")
_HYPHEN_RANGE = re.compile(r"^\d{3,4}-\d{3,4}$")


def _hidden(printed: str) -> str:
    digits = re.sub(r"\D", "", printed)
    return MASK * max(len(digits) - 4, 0) + digits[-4:]


def _continues_number(text: str, start: int) -> bool:
    """True when ``start`` falls in the tail of a longer number that uses a separator."""
    index = start - 1
    gaps = 0
    while index >= 0 and text[index] in " .-":
        gaps += 1
        index -= 1
        if gaps > 3:
            return False
    return gaps > 0 and index >= 0 and text[index].isdigit()


def _separated_identity(printed: str, digits: str) -> bool:
    """Another person's identity number written with a space, a hyphen or a dot.

    Seven to nine digits written that way are hidden. A date, a decimal amount,
    a court case number and a hyphenated range are left as written, unless that
    case number or range passes the identity check digit.
    """
    if not re.search(r"[ .\-]", printed) or not 7 <= len(digits) <= 9:
        return False
    if _DATE_TEXT.fullmatch(printed) or _DECIMAL_TEXT.fullmatch(printed):
        return False
    if _CASE_NUMBER.fullmatch(printed) or _HYPHEN_RANGE.fullmatch(printed):
        return medical_extract.israeli_id_valid(digits)
    return True


def _mask_identity_text(text: str, customer: Dict[str, Any]) -> str:
    """Hide identity numbers in one line. A date, an amount, a case number and a range stay."""
    from services import customer_identity_service as identity

    def own(match: "re.Match[str]") -> str:
        if _continues_number(match.string, match.start()):
            return match.group()
        printed = match.group()
        digits = re.sub(r"\D", "", printed)
        if 5 <= len(digits) <= 9:
            try:
                if identity.matches(customer, digits) is True:
                    return _hidden(printed)
            except Exception:
                pass
            if _separated_identity(printed, digits):
                return _hidden(printed)
        return printed

    def labelled(match: "re.Match[str]") -> str:
        printed = match.group("id")
        kept = printed.rstrip("-")
        return match.group()[: match.start("id") - match.start()] + _hidden(kept) + printed[len(kept):]

    return _ID_CANDIDATE.sub(own, _LABELLED_ID.sub(labelled, text))


def mask_lines(lines: List[Line], customer: Dict[str, Any]) -> List[str]:
    """Each line as it may leave this module: identity numbers show their last four digits only.

    Hidden are a number printed after an ID label (also when it is written with
    spaces, hyphens or dots), the customer's own number wherever it is printed,
    another person's number of seven to nine digits written with a space, hyphen
    or dot, and any run of seven or more digits, which is the rule the medical
    report uses for its quotes. A date, a decimal amount, a court case number
    and a hyphenated range are left as written.
    """
    return [medical_extract.redact(_mask_identity_text(line.text, customer)) for line in lines]


# ── What kind of document it is ───────────────────────────────────────────────

OTHER = "other"
MEDICAL = "medical"

DOCUMENT_TYPES: Dict[str, Dict[str, Any]] = {
    "legal_claim": {
        "label": "Statement of claim or court paper",
        "headings": ("statement of claim", "statement of defence", "statement of defense", "in the magistrates' court",
                     "in the district court", "in the labour court", "in the labor court", "כתב תביעה", "כתב הגנה",
                     "בבית משפט", "בבית המשפט", "בבית הדין"),
        "words": ("plaintiff", "defendant", "civil case", "case no", "hearing date", "court", "התובע", "התובעת",
                  "הנתבע", "הנתבעת", "מועד דיון"),
    },
    "credit_report": {
        "label": "Credit report",
        "headings": ("credit data report", "credit report", "דוח נתוני אשראי", 'דו"ח נתוני אשראי', "דוח אשראי",
                     'דו"ח אשראי'),
        "words": ("credit score", "credit bureau", "risk grade", "credit inquiries", "outstanding", "late payments",
                  "דירוג אשראי", "ציון אשראי", "לשכת אשראי", "יתרת חוב"),
    },
    "payslip": {
        "label": "Payslip",
        "headings": ("payslip", "pay slip", "salary slip", "pay stub", "תלוש שכר", "תלוש משכורת"),
        "words": ("gross", "net pay", "income tax", "national insurance", "employer", "ברוטו", "נטו לתשלום",
                  "שכר יסוד", "מס הכנסה", "ביטוח לאומי", "מעסיק"),
    },
    "policy_schedule": {
        "label": "Policy schedule",
        "headings": ("policy schedule", "schedule of insurance", "insurance schedule", "דף פרטי ביטוח",
                     "דף פרטי הביטוח", "רשימת הפוליסה", "מפרט הפוליסה"),
        "words": ("policy number", "policyholder", "sum insured", "premium", "beneficiar", "exclusions",
                  "מספר פוליסה", "בעל הפוליסה", "סכום ביטוח", "פרמיה", "מוטבים", "חריגים"),
    },
}
READ_TYPES = tuple(DOCUMENT_TYPES)


def _folded(text: str) -> str:
    return medical_extract._fold(text)


def document_type(lines: List[Line]) -> Dict[str, Any]:
    """The kind of document, from its heading or its wording, with what decided it. ``other`` is a valid answer."""
    headings: List[Tuple[int, str, str]] = []
    for line in lines[:HEADING_LINES]:
        text = _folded(line.text)
        for kind, rule in DOCUMENT_TYPES.items():
            for cue in rule["headings"]:
                if cue in text:
                    headings.append((line.number, kind, cue))
    if headings:
        first_line = min(number for number, _kind, _cue in headings)
        kinds = sorted({kind for number, kind, _cue in headings if number == first_line})
        if len(kinds) == 1:
            cue = next(cue for number, kind, cue in headings if number == first_line and kind == kinds[0])
            return {"type": kinds[0], "label": DOCUMENT_TYPES[kinds[0]]["label"],
                    "evidence": f'the heading "{cue}" on line {first_line}'}
        return {"type": OTHER, "label": "Other document",
                "evidence": f"line {first_line} carries the headings of more than one kind of document"}

    body = " ".join(_folded(line.text) for line in lines)
    found = {kind: [cue for cue in rule["words"] if cue in body] for kind, rule in DOCUMENT_TYPES.items()}
    ranked = sorted(found, key=lambda kind: -len(found[kind]))
    best, second = ranked[0], ranked[1]
    if len(found[best]) >= 3 and len(found[best]) > len(found[second]):
        words = ", ".join(f'"{cue}"' for cue in found[best][:4])
        return {"type": best, "label": DOCUMENT_TYPES[best]["label"], "evidence": f"no heading; the words {words}"}
    return {"type": OTHER, "label": "Other document",
            "evidence": "no heading or wording of a court paper, a credit report, a payslip or a policy schedule"}


# ── Whose document it is ──────────────────────────────────────────────────────

def check_owner(lines: List[Line], customer: Dict[str, Any]) -> Dict[str, Any]:
    """Tie the document to the customer by a printed ID number.

    ``confirmed``: the customer's ID on record is printed in the document.
    ``held``: an ID with a valid check digit is printed at the top and it is
    not the customer's, and the customer's own is nowhere in the document.
    Anything else is ``unconfirmed``. A name alone ties nothing.
    """
    from services import customer_identity_service as identity
    from services.vault.medical_report import _customer_name, _name_tokens

    agrees: List[str] = []
    disagrees: List[str] = []
    notes: List[str] = []
    printed = 0
    no_record = False
    for line in lines:
        for match in medical_extract._PATIENT_ID.finditer(line.text):
            digits = re.sub(r"\D", "", match.group("id"))
            if len(digits) < 5:
                continue
            printed += 1
            ending = f"ends {digits[-4:]}"
            try:
                verdict = identity.matches(customer, digits)
            except Exception:
                verdict = None
            if verdict is True:
                agrees.append(f"the customer's ID on record ({ending}) is printed on line {line.number}")
            elif verdict is None:
                no_record = True
            elif not medical_extract.israeli_id_valid(digits):
                notes.append(f"the ID printed on line {line.number} ({ending}) fails its check digit and was not compared")
            elif line.number <= lines[min(OWNER_LINES, len(lines)) - 1].number:
                disagrees.append(f"the ID printed on line {line.number} ({ending}) is not the customer's ID on record")
            else:
                notes.append(f"another person's ID ({ending}) is printed on line {line.number}")

    if agrees:
        return {"status": "confirmed", "agrees": agrees[:1], "disagrees": [], "notes": notes}
    if disagrees:
        return {"status": "held", "agrees": [], "disagrees": disagrees, "notes": notes}
    if no_record:
        notes.append("the customer has no ID on record, so the printed ID was not compared")
    elif not printed:
        notes.append("no ID number is printed on the document")
    name = _customer_name(customer)
    if name:
        script, tokens = _name_tokens(name)
        text_script, text_tokens = _name_tokens(" ".join(line.text for line in lines))
        if tokens and (script == text_script or script == "latin") and tokens <= text_tokens:
            notes.append("the customer's name is printed on the document; a name alone can belong to another person")
    return {"status": "unconfirmed", "agrees": [], "disagrees": [], "notes": notes}


# ── What a line says about its value ──────────────────────────────────────────

def _cue(words: Tuple[str, ...]) -> "re.Pattern[str]":
    parts = []
    for word in sorted(words, key=len, reverse=True):
        body = r"\s+".join(re.escape(part) for part in word.split())
        if re.search(f"[{_HE}]", word):
            # A cue that ends in the prefix ל ("אין עדות ל") is joined to the next word.
            parts.append(f"(?<![{_HE}])ו?{body}" + ("" if word.endswith(" ל") else f"(?![{_HE}])"))
        else:
            parts.append(f"(?<![a-z]){body}(?![a-z])")
    return re.compile("|".join(parts))


_DENIAL = _cue(medical_vocab.NEGATION_BEFORE_EN + medical_vocab.NEGATION_BEFORE_HE + ("none", "nil", "not"))
_ALLEGATION = _cue((
    "alleging", "alleged", "allegedly", "alleges", "allegation", "allegations", "claims that", "claimed that",
    "contends", "contended", "asserts", "asserted", "accuses", "accused of",
    "לטענת", "לטענתו", "לטענתה", "נטען", "טוען", "טוענת", "לכאורה",
))
_SENTENCE_END = re.compile(r"\.(?=\s|$)|;")
_NUMBER_SIGN = re.compile(r"(?<![a-z])no\.")

DENIED = "the line says this is absent or denied"
ALLEGED = "the line reports what a party alleges, not an established fact"
RELATIVE = "the line names a family member"
HIDDEN = "part of this number is hidden"
TIED = "the model cited line {cited}; the value is written on line {line} only"


def cautions_for(value: str, line: str, span: Tuple[int, int]) -> List[str]:
    """What the line says about the value, by rule. The model is not asked."""
    folded = _folded(line)
    start, end = span
    found: List[str] = []
    assertion, subject = medical_extract.context(folded, start, end)
    # "No." before a number is the word "number", not a denial.
    if assertion == "negated" or _DENIAL.search(_NUMBER_SIGN.sub(" ", _folded(value))):
        found.append(DENIED)
    left = 0
    for match in _SENTENCE_END.finditer(folded):
        if match.end() <= start:
            left = match.end()
    if _ALLEGATION.search(folded[left:start]) or _ALLEGATION.search(_folded(value)):
        found.append(ALLEGED)
    if subject != "customer":
        found.append(RELATIVE)
    if MASK in value:
        found.append(HIDDEN)
    return found


# ── Checking what the model returned ──────────────────────────────────────────

def _shown(text: Any, limit: int, customer: Optional[Dict[str, Any]] = None) -> str:
    """Model text as it may be stored: one line, no identity number, cut to ``limit``."""
    cleaned = " ".join(_BIDI.sub("", str(text if text is not None else "")).split())
    if customer is not None:
        cleaned = _mask_identity_text(cleaned, customer)
    cleaned = medical_extract.redact(cleaned)
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _is_heading(value: str, label: str, line: str) -> bool:
    """The value is the whole of a line that is a heading: no figure and no colon, or the item's own name first."""
    if fold(value) != fold(line):
        return False
    if not re.search(r"\d|:", line):
        return True
    return ":" not in line and fold(line).startswith(fold(label))


def check_item(item: Dict[str, Any], by_number: Dict[int, str]) -> Tuple[str, int, Optional[Tuple[int, int]]]:
    """(reason it is not kept, line, where on the line). The reason is '' when the item is kept."""
    value = str(item.get("value") or "")
    label = str(item.get("label") or "")
    cited = item.get("line")
    if not re.sub(r"[\W_]", "", fold(value)):
        return "the value is empty", 0, None
    if not fold(label):
        return "the item has no name", 0, None
    if len(value) > MAX_VALUE_CHARS:
        return f"the value is longer than {MAX_VALUE_CHARS} characters", 0, None

    line_number = 0
    span = None
    if isinstance(cited, int) and not isinstance(cited, bool) and cited in by_number:
        span = find_on_line(value, by_number[cited])
        if span:
            line_number = cited
    if not span:
        carrying = [number for number, text in by_number.items() if on_line(value, text)]
        if not carrying:
            return "the value is not written in the document", 0, None
        # A short value ("3", "B") is on some other line by chance: under the model's name it would be a false item.
        if len(re.sub(r"[\W_]", "", fold(value))) < MIN_TIED_CHARS:
            return "the value is not written on the cited line", 0, None
        if len(carrying) > 1:
            return "the value is not on the cited line and more than one line carries it", 0, None
        line_number = carrying[0]
        span = find_on_line(value, by_number[line_number])

    line = by_number[line_number]
    if fold(value) == fold(label):
        return "the value only repeats the name of the item", 0, None
    if _is_heading(value, label, line):
        return "the value is a heading, not a value", 0, None
    for figure in _DIGITS.findall(_BIDI.sub("", label)):
        if not on_line(figure, line):
            return "the name of the item carries a figure that is not on the line", 0, None
    return "", line_number, span


def _numbered(lines: List[Line], masked: List[str]) -> str:
    return "\n".join(f"[{line.number}] {text[:MAX_LINE_CHARS]}" for line, text in zip(lines, masked))


def _failure(exc: Exception) -> str:
    """Why a model call failed, without the request or the reply."""
    name = type(exc).__name__
    if name == "LLMValidationError":
        return "the model's reply did not fit the required form"
    if name == "BudgetExceeded":
        return "today's model call budget is used up"
    if name == "CircuitOpen":
        return "the model address has been failing and calls to it are paused"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"the model did not answer ({name}{', HTTP ' + str(status) if status else ''})"


class ReadFailed(Exception):
    """The model did not answer for part of the document. Nothing is stored for a reading that is not whole."""


def read(reading: DocumentReading, customer: Dict[str, Any], *, kind: Dict[str, Any], owner: Dict[str, Any],
         settings: ReaderConfig, provider: Any, now: Optional[Callable[[], float]] = None) -> Dict[str, Any]:
    """Send the document to the model and keep what is written on the lines it cites.

    Returns the content of a reading. Raises ``ReadFailed`` when a part of the
    document got no answer; a reading with a silent gap is never returned.
    """
    clock = now or time.time
    started = clock()
    template = prompt()
    lines = list(reading.lines)
    masked = mask_lines(lines, customer)
    by_number = {line.number: text for line, text in zip(lines, masked)}
    pages = {line.number: line.page for line in lines}

    size = max(1, settings.batch_lines)
    sendable = lines[: size * MAX_BATCHES]
    not_sent: List[Dict[str, Any]] = []
    if len(sendable) < len(lines):
        not_sent.append({"from": lines[len(sendable)].number, "to": lines[-1].number,
                         "reason": f"the reader sends at most {size * MAX_BATCHES} lines of one document"})

    facts: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    seen: set = set()
    batches = 0
    for offset in range(0, len(sendable), size):
        part = sendable[offset: offset + size]
        part_masked = masked[offset: offset + size]
        content = f"Lines {part[0].number} to {part[-1].number} of one document.\n" + _numbered(part, part_masked)
        try:
            reply = provider.structured_completion(template.system_prompt, content, template.response_schema)
        except Exception as exc:
            raise ReadFailed(f"lines {part[0].number} to {part[-1].number}: {_failure(exc)}") from None
        batches += 1
        items = reply.get("facts") if isinstance(reply, dict) else None
        if not isinstance(items, list):
            raise ReadFailed(f"lines {part[0].number} to {part[-1].number}: the model's reply did not fit the required form")
        if len(items) > MAX_ITEMS_PER_BATCH:
            dropped.append({"label": "", "value": "", "cited_line": None,
                            "reason": f"{len(items) - MAX_ITEMS_PER_BATCH} items beyond the first "
                                      f"{MAX_ITEMS_PER_BATCH} of one reply were not read"})
            items = items[:MAX_ITEMS_PER_BATCH]
        for item in items:
            item = item if isinstance(item, dict) else {}
            reason, number, span = check_item(item, by_number)
            cited = item.get("line") if isinstance(item.get("line"), int) and not isinstance(item.get("line"), bool) else None
            if not reason:
                # The same figure is kept once. A second copy of that value on the line is its own figure.
                occurrences = spans_on_line(str(item.get("value") or ""), by_number[number]) or ([span] if span else [])
                free = next((found for found in occurrences if (number, found) not in seen), None)
                if free is None:
                    reason = "repeats an item already kept"
                else:
                    span = free
            if reason:
                dropped.append({"label": _shown(item.get("label"), MAX_LABEL_CHARS, customer),
                                "value": _shown(item.get("value"), MAX_VALUE_CHARS, customer),
                                "cited_line": cited, "reason": reason})
                continue
            seen.add((number, span))
            line = by_number[number]
            value = line[span[0]: span[1]] if span else str(item.get("value"))
            notes = cautions_for(value, line, span or (0, len(line)))
            if cited != number:
                notes.append(TIED.format(cited=cited if cited is not None else "none", line=number))
            facts.append({
                "label": _shown(item.get("label"), MAX_LABEL_CHARS, customer),
                "value": value,
                "line": number, "page": pages.get(number),
                "snippet": " ".join(line.split())[:MAX_LINE_CHARS],
                "cautions": notes,
                "status": PROPOSED,
                "extractor": f"model:{settings.model}",
            })

    # A reading is written once. One in which the model answered and nothing could be kept would stand in the
    # way of a second try by the same model, so it is a failed reading: nothing is stored.
    if dropped and not facts:
        reasons = sorted({item["reason"] for item in dropped})
        raise ReadFailed(f"the model returned {len(dropped)} items and none could be kept ({'; '.join(reasons)[:300]})")

    facts.sort(key=lambda fact: (fact["line"], fold(fact["label"]), fold(fact["value"])))
    for index, fact in enumerate(facts, start=1):
        fact["id"] = f"P{index}"
    coverage: Dict[str, Any] = {
        "lines": len(lines), "lines_sent": len(sendable), "batches": batches, "not_sent": not_sent,
        "lines_cut": sum(1 for text in masked[: len(sendable)] if len(text) > MAX_LINE_CHARS),
    }
    # Pages the text reader did not read (past its limit, or a page with no words) stay visible.
    if reading.note:
        coverage["not_read"] = reading.note
    return {
        "file_name": reading.file_name,
        "document": kind,
        "owner": owner,
        "read_by": reading.method,
        "facts": facts,
        "dropped": dropped,
        "coverage": coverage,
        "seconds": round(max(clock() - started, 0.0), 1),
    }


def read_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
