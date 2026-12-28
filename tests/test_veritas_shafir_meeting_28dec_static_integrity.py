"""Veritas investment-sell meeting, Monday 28 December 2026, 13:00 Israel time.

The bar, the introduction, and the summary state only canonical plan defaults
and sourced counterparty facts. The meeting outcome is not recorded.
"""

import importlib.util
import re
from pathlib import Path

from services.business_plan_model import compute_plan

REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "web_portal" / "static"
DOCS = STATIC / "investor-docs"
SECTION_ID = "veritas-shafir-meeting-28dec"
BRIEF = "veritas-shafir-meeting-28dec2026-brief"
SUMMARY = "veritas-shafir-meeting-28dec2026-summary"
VERITAS = "Mr. Shay Shafir — CEO, Veritas Insurance Agencies Ltd."


def _html() -> str:
    return (STATIC / "pitch-dashboard.html").read_text(encoding="utf-8")


def _section(html: str) -> str:
    start = html.index(f'<section id="{SECTION_ID}"')
    end = html.index("</section>", start)
    return html[start:end]


def _read(stem: str) -> str:
    return (DOCS / f"{stem}.md").read_text(encoding="utf-8")


def _generator():
    spec = importlib.util.spec_from_file_location(
        "generate_investor_pdfs", REPO / "scripts" / "generate_investor_pdfs.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_section_is_wired_into_the_dashboard():
    html = _html()
    assert f'<a href="#{SECTION_ID}" class="pitch-nav-link">Veritas · Shafir 28.12</a>' in html
    assert f'"{SECTION_ID}",' in html
    order = [
        html.index('<section id="swissre-israel-meeting-16dec2026"'),
        html.index(f'<section id="{SECTION_ID}"'),
        html.index('<section id="exec-summary-section"'),
    ]
    assert order == sorted(order)
    card = html[html.index('id="unified-business-plan-card"'):]
    card = card[:card.index("platform-one-pager-card")]
    assert f'href="#{SECTION_ID}"' in card


def test_meeting_facts_four_tracks_and_equivalent_rooms():
    section = _section(_html())
    brief = _read(BRIEF)
    summary = _read(SUMMARY)
    for text in (section, brief, summary):
        assert "Shay Shafir" in text
        assert "28 December 2026" in text
        assert "13:00" in text
        assert "Veritas" in text
        assert "investment sell" in text.lower() or "Investment sell" in text
        assert "Harel" in text
    for text in (brief, summary):
        assert "Yosi Ben Zvi" in text or "Ben Zvi" in text
        assert "Meir Uzan" in text or "Uzan" in text
        assert "Udi Frishman" in text or "Frishman" in text
        assert "Outcome" in text or "outcome" in text
        assert "not recorded" in text.lower() or "Not recorded" in text
    assert 'href="#dnr-benzvi-meeting-12nov"' in section
    assert 'href="#uzan-followup-meeting-28oct"' in section
    assert 'href="#frishman-meeting-13dec"' in section
    assert 'href="#unified-business-plan-card"' in section
    for href in (
        f"/investor-docs/{BRIEF}.html",
        f"/investor-docs/{BRIEF}.pdf",
        f"/investor-docs/{SUMMARY}.html",
        f"/investor-docs/{SUMMARY}.pdf",
        "/business-plan.html",
        "#il-meeting-diary",
    ):
        assert f'href="{href}"' in section, href


def test_figures_are_canonical_and_unbound_terms_stay_unset():
    plan = compute_plan()
    assert plan["plan_version"] == "unified-2026.10-v1" and plan["canonical"]
    assert plan["content_hash"].startswith("9128223e1c222388")
    assert plan["integrity"]["all_hold"] is True
    assert plan["calendar"]["sales_start"] == "2027-06-01"
    funding = plan["funding"]
    rows = plan["anchor_book"]["rows"]
    assert [r["eoy_in_force"] for r in rows[:3]] == [24000.0, 94080.0, 230554.0]
    assert [r["risk_gwp"] for r in rows[:3]] == [54216000.0, 266742720.0, 733348206.0]
    assert (funding["seed"], funding["pre_money"], funding["post_money"]) == (6_000_000, 24_000_000, 30_000_000)
    assert funding["burn_2027"] == 18_846_000
    uses = [funding["use_of_funds"][k]["amount"] for k in (
        "product_technology", "regulatory_actuarial", "distribution_partnerships", "operations_reserve")]
    assert uses == [2_400_000, 1_200_000, 1_500_000, 900_000]
    assert 12_000 * 4_518 == 54_216_000
    assert round(733_348_206 * 0.25) == 183_337_052

    section = _section(_html())
    brief = _read(BRIEF)
    summary = _read(SUMMARY)
    for text in (section, brief, summary):
        for needle in (
            "unified-2026.10-v1", "4,518", "24,000 / 94,080 / 230,554",
            "13,554,000", "66,685,680", "183,337,052",
            "54,216,000", "266,742,720", "733,348,206",
            "6,000,000", "24,000,000", "30,000,000",
            "1 June 2027",
        ):
            assert needle in text, needle
        assert "No Veritas commission" in text or "No commission" in text or "no commission" in text.lower()
        assert "does not write the platform ledger" in text
    for needle in ("2,400,000", "1,200,000", "1,500,000", "900,000", "18,846,000"):
        assert needle in brief and needle in section
    # The current plan date is used. The November briefs' 1 January date is named only as superseded.
    assert "Sales from 1 January 2027" not in brief
    assert "1 January 2027" in brief and "1 June 2027" in brief


def test_no_outcome_price_or_fronting_agreement_is_invented():
    brief = _read(BRIEF)
    summary = _read(SUMMARY)
    section = _section(_html())
    for text in (brief, summary, section):
        lowered = text.lower()
        for claim in ("licence fee of", "commission of"):
            assert claim not in lowered, claim
        assert "no fronting agreement is signed" in lowered or "none is signed" in lowered or "not a signed fronting" in lowered
    assert "none of them is agreed" in brief.lower()
    assert "none is agreed" in section.lower()
    assert "outcome is **not recorded**" in summary.lower()
    assert "That Mr. Shafir agreed to buy technology" in summary
    for track in ("Technology sale", "Local distribution", "Investment", "Harel fronting tag"):
        assert f"| {track} | Not recorded | Not recorded | Not recorded |" in summary
    assert "51-055869-5" in brief and "51-055869-5" in summary
    assert "31 December 2025" in brief
    assert "16 April 2024" in brief
    # 2023 operating figures stay labelled as 2023.
    assert "2023" in brief and "not a 2026 count" in brief


def test_briefs_are_registered_and_rendered():
    mod = _generator()
    srcs = {src for src, _pdf, _title in mod.DOCUMENTS}
    for stem in (BRIEF, SUMMARY):
        md_name = f"investor-docs/{stem}.md"
        assert md_name in srcs
        assert md_name in mod.DESIGNED_BRIEFS
        html_doc = (DOCS / f"{stem}.html").read_text(encoding="utf-8")
        assert "linear-gradient(135deg, #060d1f 0%, #0e2f63 46%, #123f82 100%)" in html_doc
        assert "Space Grotesk" in html_doc
        assert 'class="phins-doc-logo"' in html_doc
        pdf = (DOCS / f"{stem}.pdf").read_bytes()
        assert pdf[:5] == b"%PDF-"
        assert b"%%EOF" in pdf[-2048:]


def test_designed_html_is_a_fresh_render_of_the_markdown(tmp_path):
    mod = _generator()
    for stem in (BRIEF, SUMMARY):
        md_name = f"investor-docs/{stem}.md"
        title = next(t for src, _pdf, t in mod.DOCUMENTS if src == md_name)
        out = tmp_path / f"{stem}.html"
        mod.write_designed_brief(str(DOCS / f"{stem}.md"), str(out), mod.DESIGNED_BRIEFS[md_name], title)
        assert out.read_text(encoding="utf-8") == (DOCS / f"{stem}.html").read_text(encoding="utf-8")


def test_diary_seeds_the_veritas_investment_sell_meeting():
    html = _html()
    assert 'var DIARY_VERSION = 14;' in html
    assert f'var VERITAS_COUNTERPARTY = "{VERITAS}"' in html
    assert 'date: "2026-12-28", time: "13:00 Israel time", counterparty: VERITAS_COUNTERPARTY' in html
    diary = html.split("function buildDefaults()", 1)[1].split("</script>", 1)[0]
    assert "Investment sell meeting" in diary
    assert "Outcome not recorded" in diary


def test_percentages_in_the_pack_are_only_plan_or_sourced_rates():
    brief = _read(BRIEF)
    summary = _read(SUMMARY)
    # 25/75 is the plan split. 9.07% is the seed pre-money as a share of the appraisal.
    # 92/96/88 are the published planning benchmarks already used in the equivalent agency brief.
    allowed = {"25%", "75%", "9.07%", "92%", "96%", "88%", "100%"}
    assert set(re.findall(r"\d+(?:\.\d+)?%", brief)) <= allowed
    assert set(re.findall(r"\d+(?:\.\d+)?%", summary)) <= {"25%", "75%", "100%"}
