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
READER_VERSION = "4"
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
        return f"(?<![{_HE}]){_HE_PREFIX}" if before else f"(?![{_HE}])"
    if char.isalpha():
        return r"(?<![^\W\d_])" if before else r"(?![^\W\d_])"
    return ""


def spans_on_line(value: str, line: str) -> List[Tuple[int, int]]:
    """Every place the value is written on the line, left to right, as offsets into the line.

    A Hebrew prefix letter joined to the word is not part of the value: the span starts after it.
    """
    wanted = fold(value)
    if not wanted:
        return []
    folded, origin = _fold_map(line)
    pattern = _edge(wanted[0], True) + "(?P<value>" + re.escape(wanted) + ")" + _edge(wanted[-1], False)
    whole = _BIDI.sub("", str(line)) != line
    found: List[Tuple[int, int]] = []
    for match in re.finditer(pattern, folded):
        if whole:
            # Offsets are into the line without its direction marks; with them, the whole line is the place.
            return [(0, len(line))]
        found.append((origin[match.start("value")], origin[match.end("value") - 1] + 1))
    return found


def find_on_line(value: str, line: str) -> Optional[Tuple[int, int]]:
    """Where the value is first written on the line, as offsets into the line; ``None`` when it is not."""
    found = spans_on_line(value, line)
    return found[0] if found else None


def on_line(value: str, line: str) -> bool:
    return find_on_line(value, line) is not None


# ── Hiding identity numbers ───────────────────────────────────────────────────

_DIGIT_RUN = re.compile(r"\d+")
_SPACE, _TIGHT = " ", ".-"
_TIGHT_SET = frozenset(_TIGHT)
MAX_ID_DIGITS = 9
# The customer's own number is looked for in groups however they are spaced: "123  456  782", "123 - 456 - 782".
MAX_OWN_DIGITS = 20
OWN_GAP_CHARS = 4
# After an ID label: every group of digits that follows, joined by single spaces, hyphens or dots. How much of it is
# the identity number is decided in ``_labelled``.
_LABELLED_ID = re.compile(medical_extract._ID_LABEL + r"(?P<id>\d+(?:[ .\-]\d+)*)", re.IGNORECASE)


def _hidden(printed: str) -> str:
    digits = re.sub(r"\D", "", printed)
    return MASK * max(len(digits) - 4, 0) + digits[-4:]


def _is_date(groups: List[str]) -> bool:
    if len(groups) != 3:
        return False
    first, month, last = (int(group) for group in groups)
    if not 1 <= month <= 12 or len(groups[1]) > 2:
        return False
    if len(groups[0]) == 4:
        return 1900 <= first <= 2100 and len(groups[2]) <= 2 and 1 <= last <= 31
    return len(groups[0]) <= 2 and 1 <= first <= 31 and len(groups[2]) == 4 and 1900 <= last <= 2100


def _identity_like(groups: List[str], separator: str) -> bool:
    """Seven to nine digits written in groups joined by one kind of separator read as an identity number.

    Not read as one: a date, a figure with decimals, an amount in the millions
    written in thousands (1 200 000), a court case number (45871-03-26) and a
    range of two figures (300-1000).
    """
    if not 7 <= sum(len(group) for group in groups) <= MAX_ID_DIGITS:
        return False
    if len(groups) == 2:
        # 12345678-9 is a number and its check digit. Any other pair is a decimal figure or a range.
        return separator != "." and len(groups[1]) == 1 and len(groups[0]) >= 6
    if _is_date(groups):
        return False
    if separator != "-" and [len(group) for group in groups] == [1, 3, 3]:
        # 1 200 000 or 1.200.000: an amount in the millions, written in thousands.
        return False
    if separator == "-" and len(groups) == 3 and len(groups[1]) == 2 and len(groups[2]) == 2 \
            and 1 <= int(groups[1]) <= 12:
        return False
    return True


@dataclass(frozen=True)
class _Group:
    """One run of digits in a text, and how it sits among its neighbours."""

    start: int
    end: int
    digits: str
    join: Optional[str]  # the single space, hyphen or dot that joins it to the next group
    part: bool           # part of another figure: 1,200 or 01/02/2026, glued to a letter or to a hidden number
    hidden_tail: bool    # the four digits a hidden number keeps


def _groups(text: str) -> List[_Group]:
    found = list(_DIGIT_RUN.finditer(text))
    groups: List[_Group] = []
    for index, match in enumerate(found):
        start, end = match.span()
        before, after = text[start - 1] if start else "", text[end] if end < len(text) else ""
        join = None
        if index + 1 < len(found) and found[index + 1].start() == end + 1 and after in _SPACE + _TIGHT:
            join = after
        tail = before == MASK
        # 98.•••4324 is one figure, as it was before its long run was hidden.
        hidden_next = after in _TIGHT_SET and text[end + 1: end + 2] == MASK
        part = tail or hidden_next or (before.isalpha() or before == "_") or (after.isalpha() or after == "_") \
            or (before in ",/" and start >= 2 and text[start - 2].isdigit()) \
            or (after in ",/" and end + 1 < len(text) and text[end + 1].isdigit())
        groups.append(_Group(start, end, match.group(), join, part, tail))
    return groups


def _replace(text: str, groups: List[_Group], hide: List[bool], linked: List[bool]) -> str:
    """The text with each marked stretch of groups shown as one hidden number."""
    out, at, index = [], 0, 0
    while index < len(groups):
        if not hide[index]:
            index += 1
            continue
        last = index
        while last + 1 < len(groups) and linked[last]:
            last += 1
        out.append(text[at:groups[index].start])
        out.append(_hidden(text[groups[index].start:groups[last].end]))
        at, index = groups[last].end, last + 1
    out.append(text[at:])
    return "".join(out)


def _windows(groups: List[_Group]):
    """Every stretch of groups of up to nine digits joined by one kind of separator, as (first, last, digits, separator)."""
    for first, group in enumerate(groups):
        digits = len(group.digits)
        if digits <= MAX_ID_DIGITS:
            yield first, first, digits, None
        for last in range(first + 1, len(groups)):
            separator = groups[last - 1].join
            if separator is None or separator != groups[first].join:
                break
            digits += len(groups[last].digits)
            if digits > MAX_ID_DIGITS:
                break
            yield first, last, digits, groups[first].join


def _hyphened(groups: List[_Group], index: int) -> List[str]:
    """The figure written with hyphens that the group at ``index`` is part of: 2026-11-01, 45871-03-26, 789-2."""
    first = last = index
    while first and groups[first - 1].join == "-":
        first -= 1
    while groups[last].join == "-":
        last += 1
    return [group.digits for group in groups[first:last + 1]]


def _other_figure(groups: List[_Group], index: int) -> bool:
    """Whether a group joined to its neighbour by a dot or a hyphen is part of a figure that is not an identity number.

    A dot is a decimal point, a date or thousands (12.50, 01.11.2026, 1.200.000).
    A hyphen is one when the hyphened figure is a date or a court case number.
    """
    joins = {groups[index].join, groups[index - 1].join if index else None}
    if "." in joins:
        return True
    figure = _hyphened(groups, index)
    return _is_date(figure) or (len(figure) == 3 and len(figure[1]) == 2 and len(figure[2]) == 2
                                and 1 <= int(figure[1]) <= 12)


def _check_digits(groups: List[_Group], index: int, longest: int, dotted: bool = False) -> bool:
    """Whether the group after ``index`` is a check digit: joined by a hyphen, short, and the end of the figure."""
    if groups[index].join != "-" and not (dotted and groups[index].join == "."):
        return False
    after = groups[index + 1]
    return len(after.digits) <= (longest if groups[index].join == "-" else 1) and not after.part \
        and after.join not in _TIGHT_SET


def _own_windows(text: str, groups: List[_Group]):
    """Every stretch of groups, up to twenty digits, with nothing between them but a few spaces or marks.

    Wider than ``_windows`` on purpose. What it finds is compared with the
    identity on record, so a loose gap cannot hide a number that is not the
    customer's.
    """
    for first, group in enumerate(groups):
        digits = len(group.digits)
        if digits <= MAX_OWN_DIGITS:
            yield first, first, digits
        for last in range(first + 1, len(groups)):
            gap = text[groups[last - 1].end: groups[last].start]
            if len(gap) > OWN_GAP_CHARS or any(char.isalnum() or char in (MASK, "_") for char in gap):
                break
            digits += len(groups[last].digits)
            if digits > MAX_OWN_DIGITS:
                break
            yield first, last, digits


def _date_or_amount(groups: List[_Group], last: int) -> bool:
    """Whether the three spaced groups that end here are a date or an amount in the millions.

    12 03 2026-5 is a date and a figure after it, and 1 200 000-3 an amount and a figure: the digit after the
    hyphen is not their check digit. A figure before them on the line (105 12 03 2026-5) does not make it one.
    """
    if last < 2 or any(group.join != _SPACE or group.part for group in groups[last - 2:last]):
        return False
    written = [group.digits for group in groups[last - 2:last + 1]]
    return _is_date(written) or [len(digits) for digits in written] == [1, 3, 3]


def _joined_figure(text: str, groups: List[_Group], index: int) -> Optional[List[str]]:
    """The figure the group at ``index`` begins when a hyphen or a slash joins it to what follows, else ``None``.

    789-03-26 and 789/03/2026 are ['789', '03', '26'] and ['789', '03', '2026'].
    """
    if groups[index].join == "-":
        figure = [groups[index].digits]
        while groups[index + len(figure) - 1].join == "-":
            figure.append(groups[index + len(figure)].digits)
        return figure
    slashed = re.match(r"(?:/\d+)+", text[groups[index].end:])
    return [groups[index].digits] + slashed.group()[1:].split("/") if slashed else None


def _whole_number_before(text: str, groups: List[_Group], last: int, digits: int) -> bool:
    """Whether nine spaced digits end at a group that a hyphen or a slash joins to something that is not a date.

    Nine digits are a whole identity number, so 123 456 789-03-26 and 123 456 789/03/2026 are the number and
    what follows it. With fewer digits, or when the last group and what follows make a date (120 450 12-03-2026),
    the last group is read as part of what follows.
    """
    figure = _joined_figure(text, groups, last)
    return digits == MAX_ID_DIGITS and figure is not None and not _is_date(figure)


def _hide_grouped(text: str) -> str:
    """Hide every identity-like stretch of groups, whatever number stands beside it.

    A line can carry a number beside other numbers (``5 123 456 789 2026``), and
    nothing says where one ends. Every stretch that reads as an identity number
    is hidden, so stretches that overlap are hidden together. A group that is
    part of another figure (12.50, 1,200, 01/02/2026, 2026-11-01) ends a stretch
    of space-separated groups; it is not counted into it. A figure joined to
    the stretch by a hyphen does not keep it shown (03-123 456 789), and a
    check digit after a hyphen is hidden with it (123 456 78-2).
    """
    groups = _groups(text)
    hide, linked = [False] * len(groups), [False] * len(groups)
    for first, last, digits, separator in _windows(groups):
        if first == last or any(group.part for group in groups[first:last]):
            continue
        whole = separator == _SPACE and _whole_number_before(text, groups, last, digits)
        if groups[last].part and not (whole and text[groups[last].end: groups[last].end + 1] == "/"):
            continue
        written = [group.digits for group in groups[first:last + 1]]
        reads = _identity_like(written, separator)
        if separator == _SPACE:
            if first and groups[first - 1].join in _TIGHT_SET and _other_figure(groups, first):
                continue
            if _check_digits(groups, last, longest=1) and not _date_or_amount(groups, last):
                reads = reads or _identity_like(written + [groups[last + 1].digits], separator)
                last += 1
            elif groups[last].join in _TIGHT_SET and _other_figure(groups, last) and not whole:
                continue
        if reads:
            for index in range(first, last + 1):
                hide[index] = True
            for index in range(first, last):
                linked[index] = True
    return _replace(text, groups, hide, linked)


# How far past a labelled number its text is read, to see what its last group is joined to (/03/2026, ,200).
LABEL_TAIL_CHARS = 12


def _ends_labelled(text: str, groups: List[_Group], index: int, digits: int) -> bool:
    """Whether a labelled number of ``digits`` digits ends at ``index``: the next group belongs to another figure.

    Another figure is a date, an amount with decimals or a comma, a court case number, a reading written with
    a slash. A group that brings the number to nine digits is still part of it when a hyphen or a slash joins
    it to something that is not a date (987 654 324-03-26, 987 654 324/03/2026). So is a group of three or
    more digits that brings it to seven or eight, before a hyphen (12 345 678-03-26). Groups joined by dots are
    part of it when they do not pass nine digits and are neither a date nor an amount
    (987 654.324, 12 345.678, not 531 246 12.50).
    """
    after = groups[index + 1]
    if not after.part and not (after.join in _TIGHT_SET and _other_figure(groups, index + 1)
                               and not _check_digits(groups, index + 1, longest=2, dotted=True)):
        return False
    figure = _joined_figure(text, groups, index + 1)
    if figure is None and after.join == "." and not after.part:
        last = index + 1
        while groups[last].join == ".":
            last += 1
        dotted = groups[index + 1: last + 1]
        written = [group.digits for group in dotted]
        fits = digits + sum(len(part) for part in written) <= MAX_ID_DIGITS
        if not fits or dotted[-1].part:
            return True
        if groups[index].join == ".":
            # The number is already written with dots, so the dotted groups after it are part of it
            # (98-7.654.324). That holds when they could be a date too: 98-7.12.2026 is also nine digits.
            return False
        decimal = len(dotted) == 2 and len(written[1]) <= 2
        return decimal or _is_date(written) or [len(part) for part in written] == [1, 3, 3]
    total = digits + len(after.digits)
    if figure is None or _is_date(figure) or not 7 <= total <= MAX_ID_DIGITS:
        return True
    return total < MAX_ID_DIGITS and (after.join != "-" or len(after.digits) < 3)


def _dated(groups: List[_Group], last: int) -> bool:
    """Whether a date or a court case number, written with dots or hyphens, starts among the groups before ``last``.

    One that starts before ``last`` and ends after it counts: ``last`` is then in the middle of it.
    """
    for index in range(min(last, len(groups) - 2)):
        joins = {group.join for group in groups[index: index + 2]}
        if len(joins) != 1 or not joins <= _TIGHT_SET:
            continue
        written = [group.digits for group in groups[index: index + 3]]
        if _is_date(written) or ("-" in joins and len(written[1]) == 2 and len(written[2]) == 2
                                 and 1 <= int(written[1]) <= 12):
            return True
    return False


def _whole_labelled(match: "re.Match[str]") -> str:
    """A labelled number that is still shown in full, when the groups from the label hold exactly nine digits.

    ``_labelled`` leaves a number as written when it ends before five digits: a dot read as a decimal point
    ends 123 45.67 89 at 123. Nine digits from an ID label are a whole identity number however they are
    joined (123 45.67 89, 12.34 56789, 98 7.654.324), so they are hidden as one. A check digit after a
    hyphen is hidden with them, and a figure a hyphen or a slash joins to their end is left (89-1000,
    789/03/2026).

    They stay as written when a date or a court case number is among them or begins at the ninth digit
    (5 12-03-2026, 123 45.67 89-03-2026, 12.50 45871-03-26), when one of them is part of another figure
    (1,200, 120/80, 5mg), or when a dot follows the ninth digit (12 34 56789.50).
    """
    printed = match.group("id")
    text = match.string[match.start("id"): match.end("id") + LABEL_TAIL_CHARS]
    groups = _groups(text)
    last, digits = 0, len(groups[0].digits)
    while digits < MAX_ID_DIGITS and groups[last].join is not None and not groups[last].part:
        last += 1
        digits += len(groups[last].digits)
    end = groups[last]
    if not last or digits != MAX_ID_DIGITS or end.join == "." or _dated(groups, last + 1):
        return match.group()
    if end.part:
        # Only a slash after the ninth digit, joining it to something that is not a date.
        figure = _joined_figure(text, groups, last) if text[end.end: end.end + 1] == "/" else None
        if figure is None or _is_date(figure):
            return match.group()
    elif _check_digits(groups, last, longest=2):
        last += 1
    taken = printed[: groups[last].end]
    return match.group()[: match.start("id") - match.start()] + _hidden(taken) + printed[len(taken):]


def _labelled(match: "re.Match[str]") -> str:
    """After an ID label the number starts at the label; this decides where it ends.

    A hyphened or dotted number is taken whole. Groups written with spaces are
    taken until they hold seven digits, and after that while they add up to no
    more than nine, so a figure further along the line is left as written. A
    date or an amount with decimals is not taken. A check digit after a hyphen
    or a dot is. A run of seven or more digits is the number, with its
    hyphened parts.

    When the separator changes before the number holds seven digits
    (987-654 324, 987 654-324, 987 654.324), nothing says where it ends,
    so every group that follows is taken, up to a date or an amount, and
    it ends when it holds nine digits. When it changes after seven
    (98765-43 24), groups are taken while they add up to no more than
    nine. An amount with decimals at the label (12.50 300) is not carried
    on.

    A number that ends with fewer than five digits is left as written
    here. ``_whole_labelled`` looks at it again.
    """
    printed = match.group("id")
    text = match.string[match.start("id"): match.end("id") + LABEL_TAIL_CHARS]
    groups = _groups(text)
    first = groups[0]
    last, digits = 0, len(first.digits)
    if first.join == "-" or (first.join == "." and digits < 7):
        # A run of seven or more digits takes every hyphened part; a shorter start takes up to seven more groups.
        while groups[last].join == first.join and (digits >= 7 or last < 7):
            last += 1
        digits = sum(len(group.digits) for group in groups[: last + 1])
    elif first.join == _SPACE:
        while groups[last].join == _SPACE:
            after = groups[last + 1]
            if _ends_labelled(text, groups, last, digits):
                break
            if digits >= 7 and digits + len(after.digits) > MAX_ID_DIGITS:
                break
            last += 1
            digits += len(after.digits)
    decimal = first.join == "." and last == 1 and len(groups[1].digits) <= 2 and groups[1].join == _SPACE
    if groups[last].join is not None and groups[last].join != first.join and not decimal:
        # The separator changed. Short of seven digits nothing says where the number ends. With seven or more it
        # is carried on to nine at most, as spaced groups are. Nine digits are whole: what follows them is
        # another figure (987-654 324 4500, 987-654 324-03-26).
        while groups[last].join is not None and digits < MAX_ID_DIGITS:
            after = groups[last + 1]
            if _ends_labelled(text, groups, last, digits) or (digits >= 7 and digits + len(after.digits) > MAX_ID_DIGITS):
                break
            last += 1
            digits += len(after.digits)
    if _check_digits(groups, last, longest=2, dotted=True):
        last += 1
    taken = printed[: groups[last].end]
    if len(re.sub(r"\D", "", taken)) < 5:
        return match.group()
    return match.group()[: match.start("id") - match.start()] + _hidden(taken) + printed[len(taken):]


def hide_numbers(text: str) -> str:
    """Identity-like numbers in a text keep their last four digits: a labelled number, a grouped one, a long run."""
    hidden = medical_extract.redact(_hide_grouped(_LABELLED_ID.sub(_labelled, text)))
    # Last, so it only sees a labelled number that nothing above hid any part of.
    return _LABELLED_ID.sub(_whole_labelled, hidden)


def _hide_own(text: str, customer: Dict[str, Any]) -> str:
    """The customer's own number wherever it is printed, alone or in groups, whatever stands beside it."""
    from services import customer_identity_service as identity

    groups = _groups(text)
    hide, linked = [False] * len(groups), [False] * len(groups)
    for first, last, digits in _own_windows(text, groups):
        if digits < 5 or any(group.hidden_tail for group in groups[first:last + 1]):
            continue
        try:
            own = identity.matches(customer, "".join(group.digits for group in groups[first:last + 1])) is True
        except Exception:
            own = False
        if own:
            for index in range(first, last + 1):
                hide[index] = True
            for index in range(first, last):
                linked[index] = True
    return _replace(text, groups, hide, linked)


def mask_lines(lines: List[Line], customer: Dict[str, Any]) -> List[str]:
    """Each line as it may leave this module: identity numbers show their last four digits only.

    Hidden are a number printed after an ID label, the customer's own number
    wherever it is printed, a number of seven to nine digits written in groups
    (with spaces, hyphens or dots) whatever number stands beside it, and any run
    of seven or more digits, which is the rule the medical report uses for its
    quotes.
    """
    # The customer's own number first: it is matched against the record, and a rule that hid part of it would undo that.
    return [hide_numbers(_hide_own(line.text, customer)) for line in lines]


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

def _shown(text: Any, limit: int) -> str:
    """Model text as it may be stored: one line, no identity-like number, cut to ``limit``."""
    cleaned = " ".join(_BIDI.sub("", str(text if text is not None else "")).split())
    cleaned = hide_numbers(cleaned)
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
    taken: set = set()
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
                # A figure written twice on a line is two places. A repeat is an item for a place already kept.
                span = next((place for place in spans_on_line(str(item.get("value")), by_number[number])
                             if (number, place) not in taken), None)
                if span is None:
                    reason = "repeats an item already kept"
            if reason:
                dropped.append({"label": _shown(item.get("label"), MAX_LABEL_CHARS),
                                "value": _shown(item.get("value"), MAX_VALUE_CHARS),
                                "cited_line": cited, "reason": reason})
                continue
            taken.add((number, span))
            line = by_number[number]
            value = line[span[0]: span[1]]
            notes = cautions_for(value, line, span)
            if cited != number:
                notes.append(TIED.format(cited=cited if cited is not None else "none", line=number))
            facts.append({
                "label": _shown(item.get("label"), MAX_LABEL_CHARS),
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
    return {
        "file_name": reading.file_name,
        "document": kind,
        "owner": owner,
        "read_by": reading.method,
        "facts": facts,
        "dropped": dropped,
        "coverage": {
            "lines": len(lines), "lines_sent": len(sendable), "batches": batches, "not_sent": not_sent,
            "lines_cut": sum(1 for text in masked[: len(sendable)] if len(text) > MAX_LINE_CHARS),
            # Pages the text reader did not read were never lines, so they were not sent either.
            "pages_not_read": str(reading.note or ""),
        },
        "seconds": round(max(clock() - started, 0.0), 1),
    }


def read_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
