"""Generated PHINS documents share one letterhead and stay downloadable HTML."""

import importlib.util
import os
import re
import urllib.request
from pathlib import Path

import pytest

from security import confidential_access as ca
from services import link_preview as lp
from services.claims_chat_service import render_fnol_html, render_processing_html
from services.phins_document import (
    brand_mark_script,
    document_return_markup,
    render_phins_document,
)

REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "web_portal" / "static"


def test_shell_includes_logo_gradient_and_wordmark():
    html = render_phins_document(
        title="PHINS sample",
        eyebrow="Sample",
        subtitle="POL-1",
        body_html="<h1>Body</h1><p>alpha</p>",
        footer="footer note",
    )
    assert "phins-doc-banner" in html
    assert "linear-gradient(135deg, #060d1f" in html
    assert "PHINS" in html
    assert "<svg" in html
    assert "alpha" in html
    assert "Go back" in html
    assert "Close" in html
    assert "phinsDocGoBack" in html
    assert html.startswith("<!DOCTYPE html>")
    # chrome is outside the body block; the caller markup is unchanged
    assert html.index("<p>alpha</p>") > html.index("phins-doc-body")


def test_claim_documents_use_the_shared_letterhead():
    facts = {
        "customer_id": "CUST-1",
        "contact_name": "Maya Cohen",
        "contact_email": "maya@example.com",
        "contact_phone": "+972-50-555-0199",
        "policy_id": "POL-1",
        "type": "accident",
        "incident_date": "2026-09-25",
        "incident_location": "Tel Aviv",
        "claimed_amount": "2400.00",
        "provider": "Ichilov",
        "description": "Fell from a bicycle.",
        "nationality": "IL",
        "national_id_last4": "6782",
        "national_id_hash": "abc123",
        "signature_name": "Maya Cohen",
        "signature_method": "drawn_canvas",
        "signature_sha256": "sigsha",
        "consent_version": "phins-claims-consent-v1",
        "media": [],
    }
    checksum = "deadbeef" * 8
    notice = render_fnol_html(facts, checksum)
    processing = render_processing_html(facts, checksum, {
        "claim_id": "CLM-1",
        "notification_id": "PUSH-1",
        "notification_status": "sent",
        "pipeline": {"recommendation": "approve_partial", "fraud_probability": 0.2,
                     "authenticity_probability": 0.8, "risk_level": "low"},
    })
    for doc in (notice, processing):
        assert "phins-doc-wordmark" in doc
        assert "<svg" in doc
        assert "phins-doc-back" in doc
        assert "123456782" not in doc
    assert checksum in notice
    assert "+972-50-555-0199" in notice
    assert "PUSH-1" in processing


def test_brand_mark_sets_copyright_and_rights_line_on_every_wordmark():
    script = (STATIC / "phins-brand-mark.js").read_text(encoding="utf-8")
    assert "All rights reserved" in script
    assert "\\u00A9" in script
    for host in (".phins-logo-text", ".logo-text", ".phins-doc-wordmark",
                 ".lh-name", ".brand-wordmark", ".auth-wordmark", ".brand",
                 ".supplier-detail-wordmark", ".hero-logo + h1",
                 '[class*="wordmark"]', '[class*="logo-text"]'):
        assert f"'{host}'" in script
    # Fitted in layout px, so a scaled container (deck Present mode) still fits.
    assert "offsetWidth" in script
    # The reserved line is tracked to the wordmark width, never wider.
    assert "min-width:100%" in script and "width:0" in script
    assert 'data-phins-mark="off"' in script
    # Inlined into generated documents: a literal end tag would close the element.
    assert "</script" not in script


def test_generated_documents_inline_the_brand_mark_in_the_one_script_element():
    markup = document_return_markup()
    assert markup.count("</script>") == 1
    assert brand_mark_script() in markup
    html = render_phins_document(
        title="Mark", eyebrow="Mark", subtitle="POL-1",
        body_html="<p>figure 42.00</p>",
    )
    assert '<div class="phins-doc-wordmark">PHINS</div>' in html
    assert "All rights reserved" in html
    assert html.count("figure 42.00") == 1


def test_dashboards_and_browser_documents_load_the_brand_mark():
    clarity = (STATIC / "ui-clarity.js").read_text(encoding="utf-8")
    assert 'markScript.src = "/phins-brand-mark.js"' in clarity
    helper = (STATIC / "phins-document.js").read_text(encoding="utf-8")
    assert "fetch('/phins-brand-mark.js')" in helper
    base_url = os.environ.get("TEST_BASE_URL", "http://localhost:8000")
    with urllib.request.urlopen(f"{base_url}/phins-brand-mark.js", timeout=10) as resp:
        assert resp.status == 200
        assert "All rights reserved" in resp.read().decode("utf-8")



def test_home_hero_logo_matches_the_brand_mark_host():
    import re

    index = (STATIC / "index.html").read_text(encoding="utf-8")
    # '.hero-logo + h1': the wordmark is the h1 directly after the emblem.
    assert re.search(r'<div class="hero-logo[^"]*">.*?</div>\s*<h1[^>]*>PHINS</h1>', index, re.S)


# ---------------------------------------------------------------------------
# Platform one-pager for prospective investors (English and Hebrew)
# ---------------------------------------------------------------------------

ONE_PAGER_STEM = "phins-platform-one-pager"
ONE_PAGER_EDITIONS = (ONE_PAGER_STEM, f"{ONE_PAGER_STEM}.he")
_HEBREW = re.compile(r"[\u0590-\u05ff]")


def _one_pager_md(stem: str) -> str:
    return (STATIC / "investor-docs" / f"{stem}.md").read_text(encoding="utf-8")


def _investor_pdf_generator():
    path = REPO / "scripts" / "generate_investor_pdfs.py"
    spec = importlib.util.spec_from_file_location("generate_investor_pdfs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The founder's sign-off closes the page. It is the one place a digit appears:
# the two phone numbers.
ONE_PAGER_SIGN_OFF = {ONE_PAGER_STEM: "Kind regards,", f"{ONE_PAGER_STEM}.he": "בברכה,"}
ONE_PAGER_CONTACT_LINKS = [
    ("www.phins.ai", "https://www.phins.ai"),
    ("asaf@phins.ai", "mailto:asaf@phins.ai"),
    ("+972-505712162", "https://wa.me/972505712162"),
    ("+972-3-5558214", "tel:+97235558214"),
]
_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def _one_pager_parts(stem: str):
    """The page above the sign-off, and the sign-off."""
    opening = ONE_PAGER_SIGN_OFF[stem]
    body, found, rest = _one_pager_md(stem).rpartition("\n" + opening)
    assert found, stem
    return body, opening + rest


def _one_pager_texts(mod, stem: str):
    """Every text a reader of this edition sees above the sign-off: body, title, letterhead lines."""
    md_name = f"investor-docs/{stem}.md"
    meta = mod.DESIGNED_BRIEFS[md_name]
    title = next(t for src, _pdf, t in mod.DOCUMENTS if src == md_name)
    return [_one_pager_parts(stem)[0], title, meta["eyebrow"], meta["subtitle"], meta["footer"]]


def test_one_pager_states_no_figure_and_no_term():
    mod = _investor_pdf_generator()
    money_words = re.compile(
        r"\b(seed|series|round|rounds|valuation|pre-money|post-money|dilution|raise|raising|"
        r"term sheet|cap table|million|billion|thousand|percent|ils|usd|nis|shekel|dollar)\b",
        re.IGNORECASE,
    )
    hebrew_money_words = ("סיד", "סבב", "שווי", "לפני הכסף", "אחרי הכסף", "דילול", "גיוס",
                          "מיליון", "מיליארד", "אלפי", "אחוז", "שקל", "דולר", "ש\"ח")
    for stem in ONE_PAGER_EDITIONS:
        for text in _one_pager_texts(mod, stem):
            assert not any(ch.isdigit() for ch in text), (stem, text[:80])
            for symbol in "%$₪€£":
                assert symbol not in text, (stem, symbol)
            assert not money_words.search(text), (stem, money_words.search(text).group(0))
            for word in hebrew_money_words:
                assert word not in text, (stem, word)


def test_one_pager_names_no_counterparty_and_no_internal_detail():
    mod = _investor_pdf_generator()
    withheld = (
        "swiss re", "nba law", "naschitz", "frishman", "aspire", "uzan", "d.n.r", "damelin",
        "unified-20", "risk_reference", "kernel", "pitch-dashboard", "pitch dashboard", "/api/",
        "services/", ".py", "quota share", "quota-share", "ceding", "cession", "adl", "hash",
        "sha-", "http", "www.",
        "נשיץ", "פרישמן", "דמלין", "אוזן", "קווטה", "עמלת", "גיבוב", "טיוטה מספר",
    )
    for stem in ONE_PAGER_EDITIONS:
        for text in _one_pager_texts(mod, stem):
            lowered = text.lower()
            for needle in withheld:
                assert needle not in lowered, (stem, needle)


def test_one_pager_states_the_elements_and_the_status_in_both_languages():
    en, he = _one_pager_md(ONE_PAGER_STEM), _one_pager_md(f"{ONE_PAGER_STEM}.he")
    assert en.startswith("# PHINS — The Platform in One Page")
    assert he.startswith("# PHINS — הפלטפורמה בעמוד אחד")
    for heading in ("## What PHINS is", "## The need", "## The elements of the platform",
                    "## Where PHINS stands"):
        assert heading in en, heading
    for heading in ("## מהי PHINS", "## הצורך", "## מרכיבי הפלטפורמה", "## היכן PHINS עומדת"):
        assert heading in he, heading
    elements = ("Protection", "Savings", "Health marketplace and wallet", "Conversational intake",
                "AI agents", "Actuarial engine", "One trusted record", "Distribution",
                "Partner reporting")
    hebrew_elements = ("הגנה ביטוחית", "חיסכון", "שוק בריאות וארנק בריאות", "הגשה בשיחה",
                       "סוכני בינה מלאכותית", "מנוע אקטוארי", "רשומה אחת מהימנה", "הפצה",
                       "דיווח לשותפים")
    assert [line.split("|")[1].strip() for line in en.splitlines() if line.startswith("| ")][1:] == list(elements)
    assert [line.split("|")[1].strip() for line in he.splitlines() if line.startswith("| ")][1:] == list(hebrew_elements)

    def shape(md):
        lines = md.splitlines()
        return (
            len(lines),
            [i for i, line in enumerate(lines) if line.startswith("## ")],
            [i for i, line in enumerate(lines) if line.startswith("- ")],
            [i for i, line in enumerate(lines) if line.startswith("|")],
            [line.count("|") for line in lines if line.startswith("|")],
        )

    # Same sections, bullets and table cells on the same lines in both editions.
    assert shape(he) == shape(en)
    # The status is stated as it is, and travels with the translation.
    for claim in ("PHINS builds technology and does not carry the insurance risk.",
                  "The contract is in draft and is not yet approved.",
                  "PHINS is not a licensed insurer.",
                  "No agreement with an insurer or a reinsurer is signed, and sales begin only after regulatory approval.",
                  "it is not an offer of securities or of insurance",
                  "shared under a non-disclosure agreement"):
        assert claim in en, claim
    for claim in ("PHINS בונה טכנולוגיה ואינה נושאת בסיכון הביטוחי.",
                  "החוזה נמצא בטיוטה וטרם אושר.",
                  "PHINS אינה מבטח מורשה.",
                  "לא נחתם הסכם עם מבטח או עם מבטח משנה, והמכירות יחלו רק לאחר אישור רגולטורי.",
                  "הוא אינו הצעה של ניירות ערך או של ביטוח",
                  "נמסרים תחת הסכם סודיות"):
        assert claim in he, claim
    for overclaim in ("has approved", "has been approved", "is approved", "agreement was signed",
                      "guarantee", "licensed insurer and"):
        assert overclaim not in en.lower(), overclaim


def test_one_pager_is_one_page_on_the_unified_letterhead(tmp_path):
    from pypdf import PdfReader

    mod = _investor_pdf_generator()
    docs = STATIC / "investor-docs"
    for stem in ONE_PAGER_EDITIONS:
        md_name = f"investor-docs/{stem}.md"
        title = next(t for src, _pdf, t in mod.DOCUMENTS if src == md_name)
        assert (md_name, f"investor-docs/{stem}.pdf", title) in mod.DOCUMENTS
        meta = mod.DESIGNED_BRIEFS[md_name]
        assert meta["html"] == f"investor-docs/{stem}.html"
        hebrew = stem.endswith(".he")
        assert (md_name in mod.RTL_DOCUMENTS) is hebrew
        assert (meta.get("lang") == "he") is hebrew
        page = (docs / f"{stem}.html").read_text(encoding="utf-8")
        assert page.startswith("<!DOCTYPE html>")
        assert ('<html lang="he" dir="rtl">' in page) is hebrew
        assert ('<html lang="en">' in page) is not hebrew
        assert "linear-gradient(135deg, #060d1f 0%, #0e2f63 46%, #123f82 100%)" in page
        assert 'class="phins-doc-logo"' in page and 'class="phins-doc-gold"' in page
        assert "Inter" in page and "Space Grotesk" in page
        assert '<div class="phins-doc-wordmark">PHINS</div>' in page
        assert page.count("<table>") == 1 and page.count("<tr>") == 10
        # The committed page is the render of the committed source.
        out = tmp_path / f"{stem}.html"
        mod.write_designed_brief(str(docs / f"{stem}.md"), str(out), meta, title)
        assert out.read_text(encoding="utf-8") == page
        pdf = docs / f"{stem}.pdf"
        data = pdf.read_bytes()
        assert data[:5] == b"%PDF-" and b"%%EOF" in data[-2048:]
        reader = PdfReader(str(pdf))
        assert len(reader.pages) == 1, stem
        printed = reader.pages[0].extract_text()
        assert "PHINS" in printed and "Page 1" in printed


def test_hebrew_one_pager_reads_right_to_left_without_a_second_wrap():
    """A pre-wrapped right-to-left line fits the frame it is laid in.

    When it does not, the visual-order line is wrapped again and the start of
    the sentence drops to the row below.
    """
    pytest.importorskip("bidi")
    mod = _investor_pdf_generator()
    stem = f"{ONE_PAGER_STEM}.he"
    md_name = f"investor-docs/{stem}.md"
    title = next(t for src, _pdf, t in mod.DOCUMENTS if src == md_name)
    units = [title]
    for line in _one_pager_md(stem).splitlines():
        if not line.strip() or (line.startswith("|") and set(line) <= set("|-: ")):
            continue
        if line.startswith("|"):
            units += [cell.strip() for cell in line.strip().strip("|").split("|")]
        else:
            units.append(re.sub(r"^(#+|>|-)\s*", "", line).strip())
    units = [mod._rtl_plain(unit) for unit in units if _HEBREW.search(unit)]
    assert len(units) >= 28
    for unit in units:
        # A bracket after a Latin word would move to the other side of its run.
        depth = 0
        for ch in mod._bidi_line(unit):
            depth += {"(": 1, ")": -1}.get(ch, 0)
            assert depth >= 0, unit
        assert depth == 0, unit
    if mod._register_hebrew_font() != "PHINSHebrew":
        pytest.skip("no Hebrew-capable font on this host")
    styles = mod._rtl_styles()
    inner = mod.FRAME_WIDTH - 12.0  # reportlab Frame: 6pt padding each side
    keys = ("title", "h1", "h2", "h3", "body", "bullet", "quote")
    seen = []
    real = mod._rtl_paragraph

    def spy(text, style, max_width, links=()):
        para = real(text, style, max_width, links=links)
        lines = mod._rtl_break_lines(text, style.fontName, style.fontSize, max(1.0, max_width))
        seen.append((para, len(lines), style, max_width, text))
        return para

    mod._rtl_paragraph = spy
    try:
        mod.markdown_to_story(_one_pager_md(stem), title, styles)
    finally:
        mod._rtl_paragraph = real
    top_level = 0
    for para, expected_lines, style, max_width, text in seen:
        own = [key for key in keys if styles[key] is style]
        if not own or abs(max_width - mod._rtl_width_for(styles, own[0])) > 0.01:
            continue  # a table cell is laid out in its own column
        top_level += 1
        para.wrap(inner, 100000)
        assert len(para.blPara.lines) == expected_lines, text
    assert top_level >= 9


def test_one_pager_closes_with_the_founders_linked_contact_details():
    from pypdf import PdfReader

    docs = STATIC / "investor-docs"
    assert _one_pager_parts(ONE_PAGER_STEM)[1] == (
        "Kind regards, **Asaf Ashury, Adv.**, Founder\n\n"
        "Web: [www.phins.ai](https://www.phins.ai) | Email: [asaf@phins.ai](mailto:asaf@phins.ai) | "
        "Mobile: [+972-505712162](https://wa.me/972505712162) | Office: [+972-3-5558214](tel:+97235558214)\n"
    )
    hebrew = _one_pager_parts(f"{ONE_PAGER_STEM}.he")[1]
    assert hebrew.startswith("בברכה, **עו״ד אסף אשורי**, מייסד\n\nאתר: [www.phins.ai]")
    # A left-to-right mark keeps the plus sign in front of each number.
    assert hebrew.count("\u200e[+972-") == 2
    for stem in ONE_PAGER_EDITIONS:
        sign_off = _one_pager_parts(stem)[1]
        assert sign_off.endswith("\n") and len(sign_off.splitlines()) == 3, stem
        assert _MD_LINK.findall(sign_off) == ONE_PAGER_CONTACT_LINKS, stem
        # Outside the two phone numbers and their links, the sign-off has no digit either.
        assert not any(ch.isdigit() for ch in _MD_LINK.sub("", sign_off)), stem
        page = (docs / f"{stem}.html").read_text(encoding="utf-8")
        for label, url in ONE_PAGER_CONTACT_LINKS:
            new_tab = ' target="_blank" rel="noopener"' if url.startswith("https://") else ""
            assert f'<a href="{url}"{new_tab}>{label}</a>' in page, (stem, url)
        # The downloaded PDF carries the same four links, each on its label.
        pdf_page = PdfReader(str(docs / f"{stem}.pdf")).pages[0]
        targets = sorted(note.get_object()["/A"]["/URI"] for note in pdf_page["/Annots"])
        assert targets == sorted(url for _label, url in ONE_PAGER_CONTACT_LINKS), stem
        printed = pdf_page.extract_text().replace("\u200e", "")
        for label, _url in ONE_PAGER_CONTACT_LINKS:
            assert label in printed, (stem, label)


def test_contact_links_are_clickable_and_other_links_keep_their_form():
    pytest.importorskip("bidi")
    mod = _investor_pdf_generator()
    blue = mod.LINK_COLOR
    assert mod._inline("Web: [www.phins.ai](https://www.phins.ai)") == (
        f'Web: <a href="https://www.phins.ai" color="{blue}">www.phins.ai</a>')
    assert mod._inline("[mail](mailto:a@b.co) [call](tel:+100)") == (
        f'<a href="mailto:a@b.co" color="{blue}">mail</a> <a href="tel:+100" color="{blue}">call</a>')
    # A link to a page of the site, or to anything that is not a contact, is printed as before.
    assert mod._inline("[the plan](/business-plan.html)") == "the plan (/business-plan.html)"
    assert mod._inline("[x](javascript:alert)") == "x (javascript:alert)"
    assert mod._rtl_plain("נייד: [+972-1](tel:+9721) [x](/y.html)") == "נייד: +972-1 x (/y.html)"
    assert mod._inline_html("[site](https://a.co) [m](mailto:a@b.co) [p](/x.html)") == (
        '<a href="https://a.co" target="_blank" rel="noopener">site</a> '
        '<a href="mailto:a@b.co">m</a> <a href="/x.html">p</a>')
    # In a reordered line each label is linked once, and never inside an address already written.
    lines = mod._rtl_link_lines(
        ["a.co | a.co", "x &amp; y"], [("a.co", "https://a.co"), ("x & y", "mailto:x@a.co"), ("gone", "tel:+1")])
    assert lines == [
        f'<a href="https://a.co" color="{blue}">a.co</a> | a.co',
        f'<a href="mailto:x@a.co" color="{blue}">x &amp; y</a>',
    ]
    assert mod._rtl_link_lines(["plain"], []) == ["plain"]


def test_one_pager_is_listed_for_investors_and_sent_from_the_share_list():
    dash = (STATIC / "pitch-dashboard.html").read_text(encoding="utf-8")
    section = dash[dash.index('<section id="investor-documents-section"'):]
    section = section[:section.index("</section>")]
    card = section[section.index('<div id="platform-one-pager-card"'):]
    card = card[:card.index("</div>\n\n")]
    assert "PHINS — The Platform in One Page" in card
    download = 'target="_blank" rel="noopener" class="exec-dl-btn" download'
    for stem in ONE_PAGER_EDITIONS:
        assert card.count(f'href="/investor-docs/{stem}.html" target="_blank" rel="noopener"') == 1, stem
        assert card.count(f'href="/investor-docs/{stem}.pdf" {download}') == 1, stem
        assert f'<option value="/investor-docs/{stem}.html">' in section, stem
        assert lp.preview_title(f"/investor-docs/{stem}.html") != lp.GENERIC_TITLE
    # The card describes the page and repeats none of the plan's figures.
    assert not any(ch.isdigit() for ch in re.sub(r"<[^>]+>", "", card))
    assert lp.preview_title(f"/investor-docs/{ONE_PAGER_STEM}.html") == "PHINS Platform in One Page"
    assert lp.preview_title(f"/investor-docs/{ONE_PAGER_STEM}.he.html") == "PHINS Platform in One Page (Hebrew)"


def test_one_pager_editions_are_confidential_and_share_only_as_html():
    assert set(ca.PLATFORM_ONE_PAGER_FILES) == {
        f"/investor-docs/{stem}.{ext}" for stem in ONE_PAGER_EDITIONS for ext in ("html", "pdf", "md")
    }
    for path in ca.PLATFORM_ONE_PAGER_FILES:
        assert ca.is_confidential_path(path), path
        assert ca.is_confidential_path(path.upper()), path
        assert ca.is_downloadable_document(path) is not path.endswith(".html"), path
    en, he = (f"/investor-docs/{stem}.html" for stem in ONE_PAGER_EDITIONS)
    # Each language is its own link, and no link opens a download.
    assert ca.share_covers(en, en) and ca.share_covers(he, he)
    assert not ca.share_covers(en, he) and not ca.share_covers(he, en)
    assert not ca.share_covers(en, f"/investor-docs/{ONE_PAGER_STEM}.pdf")
    assert not ca.share_covers(en, "/pitch-dashboard.html")

