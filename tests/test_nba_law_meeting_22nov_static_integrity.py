"""NBA Law legal agenda, Sunday 22 November 2026, 12:00–13:00.

The bar, the brief, and the diary row state only canonical plan defaults and
platform defaults, and the diary keeps a browser's saved rows.
"""

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from services.business_plan_model import compute_plan

REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "web_portal" / "static"
DOCS = STATIC / "investor-docs"
SECTION_ID = "nba-law-meeting-22nov"
STEM = "nba-law-meeting-22nov-brief"
COUNTERPARTY = (
    "NBA Law — Naschitz, Brandes, Amir & Co. (introduced by Adv. Keshet "
    "Sirota-Leviner, Partner, Head of Tax, at the 25 October 2026 introduction)"
)


def _html() -> str:
    return (STATIC / "pitch-dashboard.html").read_text(encoding="utf-8")


def _section(html: str) -> str:
    start = html.index(f'<section id="{SECTION_ID}"')
    end = html.index("</section>", start)
    return html[start:end]


def _brief() -> str:
    return (DOCS / f"{STEM}.md").read_text(encoding="utf-8")


def _generator():
    spec = importlib.util.spec_from_file_location(
        "generate_investor_pdfs", REPO / "scripts" / "generate_investor_pdfs.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_section_is_wired_into_the_dashboard():
    html = _html()
    assert f'<a href="#{SECTION_ID}" class="pitch-nav-link">NBA Law 22.11</a>' in html
    assert f'"{SECTION_ID}",' in html
    order = [
        html.index('<section id="reinsurer-ceo-assessment-nov2026"'),
        html.index(f'<section id="{SECTION_ID}"'),
        html.index('<section id="swissre-israel-meeting-16dec2026"'),
    ]
    assert order == sorted(order)
    card = html[html.index('id="unified-business-plan-card"'):]
    card = card[:card.index("</section>")]
    assert f'href="#{SECTION_ID}"' in card
    assert html.count(f'href="#{SECTION_ID}"') >= 4


def test_meeting_facts_and_the_five_issues():
    section = _section(_html())
    assert "Sunday 22 November 2026 · 12:00–13:00 · 60 minutes" in section
    assert "Naschitz, Brandes, Amir &amp; Co." in section
    assert "Keshet Sirota-Leviner" in section
    assert 'href="#nba-law-meeting-25oct"' in section
    for n in range(1, 6):
        assert f'id="nba-22nov-issue-{n}"' in section
    issue_1 = section[section.index('id="nba-22nov-issue-1"'):section.index('id="nba-22nov-issue-2"')]
    for topic in ("Founders", "Seed", "VC and Series A", "Investor NDAs", "Customers", "Employees", "Privacy"):
        assert topic in issue_1, topic
    issue_2 = section[section.index('id="nba-22nov-issue-2"'):section.index('id="nba-22nov-issue-3"')]
    for topic in ("Code ownership", "Policy and process", "Trademark", "NDA"):
        assert topic in issue_2, topic
    assert "Issue 3 · tax" in section
    assert "Issue 4 · Israeli and segmented regulation" in section
    assert "Issue 5 · commercial contracts with the insurer and the reinsurer" in section
    for slot in ("12:00–12:05", "12:05–12:17", "12:17–12:27", "12:27–12:37",
                 "12:37–12:47", "12:47–12:55", "12:55–13:00"):
        assert slot in section
    for href in (f"/investor-docs/{STEM}.html", f"/investor-docs/{STEM}.pdf",
                 "#unified-business-plan-card", "/business-plan.html",
                 "#swissre-israel-meeting-16dec2026", "#il-meeting-diary"):
        assert f'href="{href}"' in section, href


def test_every_cited_artefact_exists():
    section = _section(_html())
    brief = _brief()
    for path in set(re.findall(r'href="(/(?:legal/)?[a-z0-9-]+\.html)"', section)):
        assert (STATIC / path.lstrip("/")).is_file(), path
    for path in set(re.findall(r"`(/(?:legal/)?[a-z0-9-]+\.html)`", brief)):
        assert (STATIC / path.lstrip("/")).is_file(), path
    for anchor in ("nba-law-meeting-25oct", "regulatory-preruling-avi-ovadia",
                   "swissre-israel-meeting-16dec2026", "unified-business-plan-card"):
        assert f'id="{anchor}"' in _html()


def test_figures_are_canonical_plan_and_platform_defaults():
    plan = compute_plan()
    assert plan["plan_version"] == "unified-2026.10-v1" and plan["canonical"]
    funding = plan["funding"]
    factors = {f["id"]: f["default"] for f in plan["factors"]}
    y2027 = plan["anchor_book"]["rows"][0]
    carrier = plan["carrier_view"]["rows"][0]
    assert factors["annual_premium"] == 4518
    assert factors["cession_rate"] == 0.18 and factors["ceding_commission"] == 0.25
    assert y2027["risk_gwp"] == 54_216_000
    assert carrier["ceded_premium"] == 9_758_880 == round(54_216_000 * 0.18)
    assert (funding["seed"], funding["pre_money"], funding["post_money"]) == (6_000_000, 24_000_000, 30_000_000)
    assert funding["series_a_indicative"] == 18_000_000
    uses = [funding["use_of_funds"][k]["amount"] for k in (
        "product_technology", "regulatory_actuarial", "distribution_partnerships", "operations_reserve")]
    assert uses == [2_400_000, 1_200_000, 1_500_000, 900_000] and sum(uses) == 6_000_000

    from services.referral_reward_service import default_config
    from services.wallet_withdrawal_service import DEFAULT_RETENTION_DAYS

    referral = default_config()
    assert referral["fee_cents"] == 65_000 and referral["hold_months"] == 3 and referral["max_layers"] == 3
    assert DEFAULT_RETENTION_DAYS == 3

    section = _section(_html())
    brief = _brief()
    for text in (section, brief):
        for needle in ("unified-2026.10-v1", "4,518", "54,216,000", "6,000,000", "24,000,000",
                       "30,000,000", "18,000,000", "9,758,880", "$650", "3 days"):
            assert needle in text, needle
    for needle in ("2,400,000", "1,200,000", "1,500,000", "900,000"):
        assert needle in section and needle in brief


def test_no_tax_rate_or_outcome_is_stated():
    section = _section(_html())
    brief = _brief()
    visible = re.sub(r"<[^>]+>", " ", section)
    assert set(re.findall(r"\d+(?:\.\d+)?%", visible)) <= {"25%", "75%", "18%"}
    assert set(re.findall(r"\d+(?:\.\d+)?%", brief)) <= {"25%", "75%", "18%", "20%"}
    do_not_open = brief.index("## Do not open")
    claims_text = brief[:do_not_open] + brief[brief.index("## Decision outputs"):]
    assert "A claim that the Authority has approved the product or the MGA." in brief[do_not_open:]
    for text, checked in ((section, section), (brief, claims_text)):
        assert "No legal conclusion" in text
        assert "does not write the platform ledger" in text
        lowered = checked.lower()
        for claim in ("engagement is signed", "nba law is retained", "has approved", "approved the product"):
            assert claim not in lowered, claim


def test_brief_is_registered_and_rendered():
    mod = _generator()
    md_name = f"investor-docs/{STEM}.md"
    assert (md_name, f"investor-docs/{STEM}.pdf",
            "PHINS — NBA Law Legal Agenda (22 November 2026) · "
            "Naschitz Brandes Amir, introduced by Adv. Keshet Sirota-Leviner") in mod.DOCUMENTS
    meta = mod.DESIGNED_BRIEFS[md_name]
    assert meta["html"] == f"investor-docs/{STEM}.html"
    brief = _brief()
    assert "Sunday 22 November 2026" in brief and "12:00–13:00" in brief
    for heading in ("## Issue 1 — Association and contracts", "## Issue 2 — Intellectual property",
                    "## Issue 3 — Tax", "## Issue 4 — Israeli and segmented regulation",
                    "## Issue 5 — Commercial contracts with the insurer and the reinsurer"):
        assert heading in brief
    html_doc = (DOCS / f"{STEM}.html").read_text(encoding="utf-8")
    assert "linear-gradient(135deg, #060d1f 0%, #0e2f63 46%, #123f82 100%)" in html_doc
    assert 'class="phins-doc-logo"' in html_doc
    assert "Space Grotesk" in html_doc
    pdf = (DOCS / f"{STEM}.pdf").read_bytes()
    assert pdf[:5] == b"%PDF-" and b"%%EOF" in pdf[-2048:]


def test_designed_html_is_a_fresh_render_of_the_markdown(tmp_path):
    mod = _generator()
    md_name = f"investor-docs/{STEM}.md"
    title = next(t for src, _pdf, t in mod.DOCUMENTS if src == md_name)
    out = tmp_path / "brief.html"
    mod.write_designed_brief(str(DOCS / f"{STEM}.md"), str(out), mod.DESIGNED_BRIEFS[md_name], title)
    assert out.read_text(encoding="utf-8") == (DOCS / f"{STEM}.html").read_text(encoding="utf-8")


def test_diary_row_on_the_dashboard():
    html = _html()
    assert f'var NBA_22NOV_COUNTERPARTY = "{COUNTERPARTY}"' in html
    assert 'date: "2026-11-22", time: "12:00–13:00 · 60 min", counterparty: NBA_22NOV_COUNTERPARTY' in html


def _run_diary_load(saved: dict) -> list:
    """Run the live diary row export with browser storage and no table mounted."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = _html()
    diary = html.split("<!-- Adjustable admin meeting diary (pinned", 1)[1]
    script_body = diary.split("<script>", 1)[1].split("</script>", 1)[0]
    script = (
        "var store = " + json.dumps(saved) + ";\n"
        "var localStorage = { getItem: function (k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; } };\n"
        "var window = {}; var document = { getElementById: function () { return null; } };\n"
        + script_body
        + "\nprocess.stdout.write(JSON.stringify(window.phinsDiaryRows()));\n"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


SWISS_RE = "Mr. Hillel Damelin — Regional CEO Israel, Swiss Re"
FRISHMAN = "Dr. Udi Frishman"
VERITAS = "Mr. Shay Shafir — CEO, Veritas Insurance Agencies Ltd."


def test_saved_v10_rows_carry_forward_with_only_the_new_rows():
    edited = [
        {"date": "2026-11-12", "time": "10:00", "counterparty": "Mr. Yosi Ben Zvi — CEO, D.N.R. Insurance Agency",
         "location": "Edited", "purpose": "Edited by the user", "status": "Held"},
        {"date": "2026-12-08", "time": "TBC · 60 min", "counterparty": SWISS_RE,
         "location": "TBC", "purpose": "kept", "status": "Scheduled"},
    ]
    rows = _run_diary_load({"phins.il.meeting.diary.v10": json.dumps(edited)})
    assert len(rows) == 5
    assert rows[0] == edited[0]
    # The Swiss Re row keeps everything the browser saved except the meeting date.
    assert rows[3] == dict(edited[1], date="2026-12-16")
    assert rows[2]["counterparty"] == FRISHMAN
    assert rows[1]["date"] == "2026-11-22" and rows[1]["counterparty"] == COUNTERPARTY
    assert rows[1]["time"] == "12:00–13:00 · 60 min" and rows[1]["status"] == "Scheduled"
    assert rows[4]["date"] == "2026-12-28" and rows[4]["counterparty"] == VERITAS

    again = _run_diary_load({"phins.il.meeting.diary.v12": json.dumps(rows)})
    assert again == rows

    v12 = [edited[0]]
    assert _run_diary_load({
        "phins.il.meeting.diary.v12": json.dumps(v12),
        "phins.il.meeting.diary.v11": json.dumps(edited),
        "phins.il.meeting.diary.v10": json.dumps(edited),
    }) == [*v12, rows[2], rows[4]]


def test_saved_v11_rows_move_the_swiss_re_date_and_insert_frishman():
    saved = [
        {"date": "2026-11-22", "time": "12:00", "counterparty": COUNTERPARTY, "location": "Tel Aviv",
         "purpose": "My notes, including the Swiss Re papers before 8 December. 8 December is also a birthday.",
         "status": "Held"},
        {"date": "2026-12-08", "time": "09:30 · 60 min", "counterparty": SWISS_RE, "location": "Edited by the user",
         "purpose": ("Tuesday 8 December 2026. My own note. Pack: Swiss Re Israel 8.12 section + "
                     "/investor-docs/swiss-re-israel-meeting-8dec2026-deck.pdf (+ .he.pdf)."),
         "status": "Confirmed"},
        {"date": "2026-12-08", "time": "18:00", "counterparty": "Someone else", "location": "x",
         "purpose": "A different meeting on 8 December", "status": "Scheduled"},
    ]
    rows = _run_diary_load({"phins.il.meeting.diary.v11": json.dumps(saved)})
    assert len(rows) == 5
    assert rows[0] == dict(saved[0], purpose=(
        "My notes, including the Swiss Re papers before 16 December. 8 December is also a birthday."))
    assert rows[1]["counterparty"] == FRISHMAN
    assert rows[2] == dict(saved[1], date="2026-12-16", purpose=(
        "Wednesday 16 December 2026. My own note. Pack: Swiss Re Israel 16.12 section + "
        "/investor-docs/swiss-re-israel-meeting-16dec2026-deck.pdf (+ .he.pdf)."))
    # Another meeting on the old date is not this meeting and stays where it is.
    assert rows[3] == saved[2]
    assert rows[4]["date"] == "2026-12-28" and rows[4]["counterparty"] == VERITAS
    # The saved v11 rows are read, not written: the same input gives the same rows again.
    assert _run_diary_load({"phins.il.meeting.diary.v11": json.dumps(saved)}) == rows


def test_fresh_browser_gets_the_full_seed():
    rows = _run_diary_load({})
    dates = [r["date"] for r in rows]
    assert dates.count("2026-11-22") == 1
    assert dates.count("2026-12-13") == 1
    assert dates.count("2026-12-28") == 1
    assert dates.index("2026-11-12") < dates.index("2026-11-22") < dates.index("2026-12-13") < dates.index("2026-12-16") < dates.index("2026-12-28")
    veritas = rows[dates.index("2026-12-28")]
    assert veritas["time"] == "13:00 Israel time" and veritas["status"] == "Scheduled"
    assert veritas["counterparty"] == VERITAS and veritas["location"] == "TBC"
    for text in ("Investment sell meeting", "technology sale to Veritas", "local distribution partner",
                 "canonical seed ILS 6,000,000 / 24,000,000 / 30,000,000", "Harel Insurance",
                 "Outcome not recorded", "#veritas-shafir-meeting-28dec"):
        assert text in veritas["purpose"]
    frishman = rows[dates.index("2026-12-13")]
    assert frishman["time"] == "12:00 Israel time" and frishman["status"] == "Scheduled"
    assert frishman["counterparty"] == FRISHMAN and frishman["location"] == "Dr. Frishman’s office, Ramat Gan"
    for text in ("Sunday 13 December", "advisory pilot", "possible business co-founder", "possible investment",
                 "#frishman-meeting-13dec", "/internal/frishman-meeting.html (Hebrew)",
                 "/internal/frishman-meeting.html?lang=en"):
        assert text in frishman["purpose"]
    nba_25 = next(r for r in rows if r["date"] == "2026-10-25")
    assert nba_25["status"] == "Held"


@pytest.mark.parametrize("version", [6, 7, 8, 9, 12])
def test_legacy_export_adds_only_frishman_and_preserves_a_manual_entry(version):
    key = f"phins.il.meeting.diary.v{version}"
    before = {"date": "2026-11-20", "purpose": "User notes", "legacy_field": "keep me"}
    after = {"date": "2026-12-16", "counterparty": "My edited row"}
    rows = _run_diary_load({key: json.dumps([before, after])})
    assert [r["date"] for r in rows] == ["2026-11-20", "2026-12-13", "2026-12-16", "2026-12-28"]
    assert rows[0] == before and rows[2] == after and rows[1]["counterparty"] == FRISHMAN
    assert rows[3]["counterparty"] == VERITAS
    manual = dict(rows[1], counterparty="Udi Frishman", time="09:30", purpose="My private agenda")
    migrated = _run_diary_load({key: json.dumps([after, manual, before])})
    assert migrated[:-1] == [after, manual, before]
    assert migrated[-1]["counterparty"] == VERITAS
    hebrew = dict(manual, counterparty="ד״ר אודי פרישמן")
    hebrew_rows = _run_diary_load({key: json.dumps([before, hebrew])})
    assert hebrew_rows[:-1] == [before, hebrew]
    assert hebrew_rows[-1]["counterparty"] == VERITAS


@pytest.mark.parametrize("current", [[], [{"date": "2026-12-14", "time": "14:00", "counterparty": "New name"}]])
def test_newest_diary_keeps_edits_or_deletion_without_replaying_old_seeds(current):
    assert _run_diary_load({
        "phins.il.meeting.diary.v14": json.dumps(current),
        "phins.il.meeting.diary.v13": json.dumps([{"counterparty": FRISHMAN}]),
    }) == current


def test_saved_v13_diary_inserts_only_the_veritas_meeting():
    saved = [{"date": "2026-12-13", "time": "12:00 Israel time", "counterparty": FRISHMAN,
              "location": "Dr. Frishman’s office, Ramat Gan", "purpose": "kept", "status": "Held"}]
    rows = _run_diary_load({"phins.il.meeting.diary.v13": json.dumps(saved)})
    assert rows[0] == saved[0]
    assert len(rows) == 2 and rows[1]["counterparty"] == VERITAS and rows[1]["date"] == "2026-12-28"
    manual = dict(rows[1], counterparty="Shay Shafir", time="13:30", purpose="My private agenda")
    assert _run_diary_load({"phins.il.meeting.diary.v13": json.dumps([saved[0], manual])}) == [saved[0], manual]
    deleted = [{"date": "2026-12-16", "counterparty": "kept"}]
    deleted_rows = _run_diary_load({"phins.il.meeting.diary.v13": json.dumps(deleted)})
    assert deleted_rows[0] == deleted[0]
    assert all(r.get("counterparty") != FRISHMAN for r in deleted_rows)
    assert deleted_rows[-1]["counterparty"] == VERITAS
    moved = {"date": "2026-12-14", "counterparty": FRISHMAN, "purpose": "moved"}
    moved_rows = _run_diary_load({"phins.il.meeting.diary.v13": json.dumps([moved])})
    assert moved_rows[0] == moved
    assert [r for r in moved_rows if r.get("date") == "2026-12-13"] == []


def test_diary_editor_picker_and_export_follow_edits_and_deletion(tmp_path):
    """Exercise the actual dashboard markup and handlers, isolated from other panels."""
    chrome = shutil.which("google-chrome-stable") or shutil.which("chromium") or shutil.which("google-chrome")
    if not chrome:
        pytest.skip("Chrome/Chromium is not installed")
    html = _html()
    panel = html.split("<!-- Adjustable admin meeting diary -->", 1)[1].split('<div class="exec-integrity-note">', 1)[0]
    scripts = html.split("<!-- Adjustable admin meeting diary (pinned", 1)[1]
    scripts = scripts[scripts.index("<script>"):scripts.index("<!-- Co-partner meetings")]
    run = """
      const byId = id => document.getElementById(id);
      const picker = byId("note-diary-select");
      const index = phinsDiaryRows().findIndex(r => r.counterparty === "Dr. Udi Frishman");
      const row = byId("diary-tbody").rows[index];
      const cell = row.querySelector('[data-col="counterparty"]');
      cell.focus();
      cell.textContent = "Edited name";
      cell.blur();
      picker.value = String(index);
      picker.dispatchEvent(new Event("change"));
      const exported = phinsDiaryRows();
      const result = {
        exportedName: exported[index].counterparty, selectedName: byId("note-counterparty").value,
        selectedDate: byId("note-date").value,         persisted: JSON.parse(localStorage.getItem("phins.il.meeting.diary.v14"))
      };
      row.querySelector("button").click();
      result.afterDelete = phinsDiaryRows();
      result.remainingOptions = Array.from(picker.options, o => o.textContent);
      result.savedAfterDelete = JSON.parse(localStorage.getItem("phins.il.meeting.diary.v14"));
      byId("result").textContent = JSON.stringify(result);
    """
    page = tmp_path / "diary.html"
    page.write_text(
        '<meta charset="utf-8"><script>'
        'localStorage.setItem("phins.il.meeting.diary.v12", \'[{"date":"2026-12-01","counterparty":"Mine","extra":"kept"}]\');'
        'sessionStorage.setItem("phins_token","fixture"); window.fetch = async () => ({ok:true,json:async()=>({items:[]})});'
        '</script>' + panel + scripts + '<pre id="result"></pre><script>setTimeout(() => {'
        + run + '}, 0);</script>',
        encoding="utf-8",
    )
    out = subprocess.run(
        [chrome, "--headless", "--no-sandbox", "--disable-dev-shm-usage", f"--user-data-dir={tmp_path / 'profile'}",
         "--virtual-time-budget=2000", "--dump-dom", page.as_uri()],
        check=True, capture_output=True, text=True, timeout=30,
    )
    result = json.loads(out.stdout.split('<pre id="result">', 1)[1].split("</pre>", 1)[0])
    assert result["exportedName"] == result["selectedName"] == "Edited name"
    assert result["selectedDate"] == "2026-12-13"
    assert result["persisted"][1]["counterparty"] == "Edited name"
    original = {"date": "2026-12-01", "counterparty": "Mine", "extra": "kept"}
    veritas = next(r for r in result["afterDelete"] if r["date"] == "2026-12-28")
    assert result["savedAfterDelete"] == result["afterDelete"] == [original, veritas]
    assert veritas["counterparty"] == VERITAS
    assert len(result["remainingOptions"]) == 3 and result["remainingOptions"][1] == "2026-12-01 — Mine"
