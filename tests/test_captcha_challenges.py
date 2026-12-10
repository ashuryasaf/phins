"""Interactive human-verification prompts stay answerable and unambiguous."""

import json
import os
import re
import socket
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from services.otp_security_service import (
    OTPSecurityService,
    SimpleCaptchaGenerator,
    captcha_answer_ok,
)


_DYNAMIC_PATTERNS = {
    "What is # + #?",
    "What is # - #?",
    "What is # x #?",
    "Calculate: # + #",
    "Calculate: # - #",
    "Calculate: # x #",
    "Solve: # + # = ?",
    "Solve: # - # = ?",
    "Solve: # x # = ?",
    "(# + #) x # = ?",
    "(# - #) x # = ?",
    "What comes next: #, #, #, #, ?",
    "Which number is the largest: #, #, #, #?",
    "Which number is the smallest: #, #, #, #?",
    "Which of #, #, #, # is not a multiple of #?",
}
_EXACT_QUESTIONS = {item["question"] for item in SimpleCaptchaGenerator.FACT_SPECS}
_EXACT_QUESTIONS.update(
    f'How many letters are in the word "{word}"?'
    for word, _count in SimpleCaptchaGenerator._COUNT_WORDS
)


def _normalize(question: str) -> str:
    return re.sub(r"\d+(?:\.\d+)?", "#", question)


def test_fact_canonical_answers_stay_unique():
    canonical = [item["answers"][0].lower() for item in SimpleCaptchaGenerator.FACT_SPECS]
    assert len(canonical) == len(set(canonical))
    assert len(SimpleCaptchaGenerator.FACT_SPECS) >= 12


def test_each_kind_offers_four_choices_including_the_answer():
    builders = (
        SimpleCaptchaGenerator._prompt_math,
        SimpleCaptchaGenerator._prompt_steps,
        SimpleCaptchaGenerator._prompt_sequence,
        SimpleCaptchaGenerator._prompt_compare,
        SimpleCaptchaGenerator._prompt_pattern,
        SimpleCaptchaGenerator._prompt_fact,
        SimpleCaptchaGenerator._prompt_count,
    )
    seen = set()
    for builder in builders:
        for _ in range(8):
            prompt = builder()
            seen.add(prompt.kind)
            assert len(prompt.options) == 4
            assert len(set(option.lower() for option in prompt.options)) == 4
            assert prompt.answer in prompt.options
            assert SimpleCaptchaGenerator.verify(prompt.answer, prompt.answer)
            for option in prompt.options:
                if option.lower() == prompt.answer.lower():
                    continue
                assert SimpleCaptchaGenerator.verify(prompt.answer, option) is False
            shape = prompt.question if prompt.question in _EXACT_QUESTIONS else _normalize(prompt.question)
            assert shape in _EXACT_QUESTIONS or shape in _DYNAMIC_PATTERNS
    assert seen == {
        "math", "steps", "sequence", "compare", "pattern", "fact", "count",
    }


def test_random_prompts_cover_more_than_one_kind():
    kinds = {SimpleCaptchaGenerator.generate_prompt().kind for _ in range(40)}
    assert len(kinds) >= 4


def test_new_fact_aliases_are_accepted_and_distractors_are_not():
    assert SimpleCaptchaGenerator.verify("twenty-four", "24") is True
    assert SimpleCaptchaGenerator.verify("twenty-four", "עשרים וארבע") is True
    assert SimpleCaptchaGenerator.verify("twenty-four", "twelve") is False
    assert SimpleCaptchaGenerator.verify("cold", "קר") is True
    assert SimpleCaptchaGenerator.verify("cold", "warm") is False
    assert SimpleCaptchaGenerator.verify("tuesday", "יום שלישי") is True
    assert SimpleCaptchaGenerator.verify("4", "four") is False


def test_client_challenge_lists_choices_without_marking_the_answer():
    service = OTPSecurityService()
    created = service.create_captcha_challenge("login")
    assert created.success
    challenge = created.challenge
    payload = challenge.to_client_dict()
    assert payload["options"] == list(challenge.options)
    assert challenge.expected_answer in payload["options"]
    assert "expected_answer" not in payload
    assert "correct" not in payload
    assert payload["challenge_kind"] in {
        "math", "steps", "sequence", "compare", "pattern", "fact", "count",
    }
    wrong = next(option for option in payload["options"] if option != challenge.expected_answer)
    assert captcha_answer_ok(challenge.challenge_id, challenge.expected_answer) is True
    assert captcha_answer_ok(challenge.challenge_id, wrong) is False


_REPO = Path(__file__).resolve().parents[1]


def test_login_captcha_direction_follows_language_and_keeps_the_answer():
    """English flows left to right. Hebrew flows right to left. The stored choice does not."""
    login_js = (_REPO / "web_portal/static/login.js").read_text(encoding="utf-8")
    login_html = (_REPO / "web_portal/static/login.html").read_text(encoding="utf-8")
    assert "function applyCaptchaDirection(" in login_js
    assert "captchaSection.setAttribute('dir', dir)" in login_js
    assert "rtl ? e.key === 'ArrowLeft' : e.key === 'ArrowRight'" in login_js
    assert "button.setAttribute('data-value', String(option))" in login_js
    assert '.captcha-box[dir="ltr"]' in login_html
    assert '.captcha-box[dir="rtl"]' in login_html
    assert "direction: ltr" in login_html.split('.captcha-box[dir="ltr"]', 1)[1].split('.captcha-box[dir="rtl"]', 1)[0]
    assert "direction: rtl" in login_html.split('.captcha-box[dir="rtl"]', 1)[1][:400]


def test_language_switch_keeps_english_hashes_and_skips_record_cells():
    i18n = (_REPO / "web_portal/static/i18n.js").read_text(encoding="utf-8")
    viewer = (_REPO / "web_portal/static/viewer-language.js").read_text(encoding="utf-8")
    assert "applyDirection(lang)" in i18n
    assert "applyLive" in i18n
    assert "if (paintedLang !== lang) paint(lang)" in i18n
    assert "if (started !== applyGen)" in i18n
    assert "PHINS_I18N_LIVE" in i18n
    assert "getComputedStyle" in i18n
    assert "if (document.getElementById('language-selector')) return" not in i18n
    story = (_REPO / "web_portal/static/supplier-storyboards.js").read_text(encoding="utf-8")
    underwriter = (_REPO / "web_portal/static/underwriter-dashboard.html").read_text(encoding="utf-8")
    assert "window.PHINS_I18N_LIVE = true" in story
    assert "PhinsI18n.applyLive" in underwriter
    assert "url.hash = hash" in i18n
    assert "setAttribute('href'" not in i18n
    assert "el.tagName === 'TD'" in i18n
    assert "el.tagName === 'OPTION' && !el.hasAttribute('value')" in i18n
    assert "data-he" in i18n
    assert "url.hash = hash" in viewer
    assert "function sameOriginTarget(" in i18n
    assert "path.charAt(1) === '/'" in i18n
    assert "window.location.replace(url.pathname" not in i18n
    assert "!path.startsWith('//')" in viewer
    admin = (_REPO / "web_portal/static/admin.html").read_text(encoding="utf-8")
    assert "window.location.replace(window.location.pathname +" not in admin
    catalog = json.loads((_REPO / "web_portal/static/locales/he.json").read_text(encoding="utf-8"))
    assert catalog["strings"]["Admin"] == "ניהול"
    assert catalog["strings"]["Quick sum"] == "תרגיל קצר"
    assert catalog["patterns"]["What is # + #?"] == "כמה זה \u2066# + #\u2069?"


def _fill_hebrew_pattern(template: str, numbers: list[str]) -> str:
    out = template
    for number in numbers:
        out = out.replace("#", number, 1)
    return out


def test_hebrew_captcha_formulas_keep_operand_order():
    """An RTL line reorders 9 x 6 into 6 x 9. The Hebrew formula is an LTR isolate.

    The stored English question and its answer stay unchanged. Only the
    display string pins the expression with U+2066 ... U+2069.
    """
    catalog = json.loads((_REPO / "web_portal/static/locales/he.json").read_text(encoding="utf-8"))
    patterns = catalog["patterns"]
    ltr, end = "\u2066", "\u2069"
    for key in _DYNAMIC_PATTERNS:
        value = patterns[key]
        assert value.index(ltr) < value.index("#")
        assert value.rindex("#") < value.rindex(end)
        assert ltr not in key
    assert _fill_hebrew_pattern(patterns["What is # x #?"], ["9", "6"]) == f"כמה זה {ltr}9 x 6{end}?"
    assert _fill_hebrew_pattern(patterns["What is # - #?"], ["12", "3"]) == f"כמה זה {ltr}12 - 3{end}?"
    assert _fill_hebrew_pattern(patterns["(# + #) x # = ?"], ["8", "1", "4"]) == f"פתרו: {ltr}(8 + 1) x 4 = ?{end}"
    assert _fill_hebrew_pattern(patterns["What comes next: #, #, #, #, ?"], ["2", "4", "6", "8"]) == (
        f"מה המספר הבא: {ltr}2, 4, 6, 8, ?{end}"
    )
    multiple = _fill_hebrew_pattern(patterns["Which of #, #, #, # is not a multiple of #?"], ["8", "6", "4", "7", "3"])
    assert multiple == f"איזה מבין {ltr}8, 6, 4, 7{end} אינו כפולה של {ltr}3{end}?"


def test_platform_pages_receive_the_language_engine_and_documents_do_not():
    from web_portal.server import _inject_platform_i18n, _platform_i18n_enabled

    assert _platform_i18n_enabled("/admin.html")
    assert _platform_i18n_enabled("/underwriter-dashboard.html")
    assert _platform_i18n_enabled("/cashflow-integrity.html")
    assert not _platform_i18n_enabled("/legal/nda.html")
    assert not _platform_i18n_enabled("/investor-deck.html")
    assert not _platform_i18n_enabled("/business-plan.html")
    assert not _platform_i18n_enabled("/internal/frishman-meeting.html")
    page = (
        "<html><head><title>Admin</title></head><body>"
        "<a href=\"/documents.html#archive\">Documents</a>"
        "<td>POL-100</td></body></html>"
    )
    served = _inject_platform_i18n("/admin.html", page)
    assert '<script src="/i18n.js"></script>' in served
    assert 'href="/i18n-rtl.css"' in served
    assert 'href="/documents.html#archive"' in served
    assert served.index("/i18n.js") < served.lower().index("</head>")
    assert _inject_platform_i18n("/legal/nda.html", page) == page
    already = "<html><head><script src=\"/i18n.js\"></script><link rel=\"stylesheet\" href=\"/i18n-rtl.css\"></head><body></body></html>"
    assert _inject_platform_i18n("/dashboard.html", already) == already


def test_scheme_relative_request_does_not_serve_the_login_page():
    """A request-target of //host/page must not return the login document.

    The language switch also refuses to navigate to a path that starts with
    //, which a browser would read as another site.
    """
    base = urlparse(os.environ["TEST_BASE_URL"])
    sock = socket.create_connection((base.hostname, base.port), timeout=5)
    try:
        host = base.hostname.encode()
        sock.sendall(
            b"GET //attacker.example/login.html?lang=en HTTP/1.1\r\n"
            b"Host: " + host + b"\r\n"
            b"Connection: close\r\n\r\n"
        )
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    head, _, body = data.partition(b"\r\n\r\n")
    assert not head.startswith(b"HTTP/1.1 200")
    assert b"captcha" not in body.lower()
    with urllib.request.urlopen(os.environ["TEST_BASE_URL"] + "/login.html", timeout=5) as resp:
        assert resp.status == 200
        assert b"captcha" in resp.read().lower()
