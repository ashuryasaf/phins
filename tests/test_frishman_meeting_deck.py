"""The Frishman meeting deck is filled from the plan and never writes it."""

from pathlib import Path

from security import confidential_access
from services.business_plan_document import _PLACEHOLDER
from services.business_plan_model import compute_plan
from services.frishman_meeting_deck import (
    HEBREW_SCENE_KEY_PREFIX,
    SCENE_KEY_PREFIX,
    STORE_NAME,
    STORE_NAME_HE,
    catalog,
    charts,
    fill,
    hebrew_misses,
    placeholder_keys,
    presentation_of,
    spec_for,
)
from services.investor_deck_video import spec_for as deck_spec_for

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "web_portal" / "static" / "frishman-deck.html"


def test_every_slide_figure_comes_from_the_plan_and_the_plan_is_not_written():
    plan = compute_plan(None)
    before = plan["content_hash"]
    english = catalog("en")
    hebrew = catalog("he")
    assert len(english) == len(hebrew) == 16
    assert {row["scene_key"][:3] for row in english} == {SCENE_KEY_PREFIX}
    assert all(row["scene_key"].startswith(HEBREW_SCENE_KEY_PREFIX) for row in hebrew)
    assert spec_for("uf-s01p01")["scene_key"] == "uf-s01p01"
    assert deck_spec_for("uf-s04p02")["deck"] == "frishman"
    assert deck_spec_for("s01p01") is not None and deck_spec_for("s01p01").get("deck") != "frishman"
    assert hebrew_misses() == []
    shown = presentation_of(plan, english, chart_svgs=charts(plan), lang="en")
    hebrew_view = presentation_of(plan, hebrew, chart_svgs=charts(plan, "he"), lang="he")
    assert shown["slide_count"] == 8
    assert shown["scenario"]["active"] is False
    assert shown["scenario"]["content_hash"] == before
    joined = "\n".join(bullet for slide in shown["slides"] for bullet in slide["bullets"])
    assert _PLACEHOLDER.search(joined) is None
    assert "6" in joined and "24" in joined  # seed and pre-money, in millions, from the plan
    assert "hash" not in joined.lower() or before[:8] in joined
    assert any("\u05d0" in bullet for slide in hebrew_view["slides"] for bullet in slide["bullets"])
    assert plan["content_hash"] == before
    assert placeholder_keys()
    for key in placeholder_keys():
        assert "{" + key + "}" not in fill("{" + key + "}", plan)


def test_story_names_the_three_conversations_and_binds_none():
    plan = compute_plan(None)
    text = "\n".join(bullet for slide in presentation_of(plan, lang="en")["slides"] for bullet in slide["bullets"])
    for phrase in ("operational role", "co-founder", "investment", "No commitment", "Nothing is bound"):
        assert phrase in text
    assert "equity" in text
    hebrew = "\n".join(bullet for slide in presentation_of(plan, lang="he")["slides"] for bullet in slide["bullets"])
    for banned in ("fictional", "מדומה"):
        assert banned not in text and banned not in hebrew


def test_srcdoc_frame_reads_embed_and_language_from_the_frame_address():
    """The media lab injects this HTML with srcdoc, so location is about:srcdoc."""
    html = PAGE.read_text(encoding="utf-8")
    assert "frameElement" in html
    assert "frishman-deck\\.he\\.html" in html
    assert "location.protocol === 'about:'" in html
    assert "framed.indexOf('embed=1')" in html
    assert "phins-deck-lang" in html
    assert "!embedded" in html


def test_addressed_link_keeps_only_the_reader_controls():
    html = PAGE.read_text(encoding="utf-8")
    reading = confidential_access.frishman_deck_share_html("/frishman-deck.html", html)
    assert 'data-phins-share-view="frishman-deck"' in reading
    for control in confidential_access.FRISHMAN_DECK_READER_CONTROLS:
        assert f'id="{control}"' in reading
    for block in confidential_access.FRISHMAN_DECK_STAFF_BLOCKS:
        assert f'id="{block}"' not in reading
    assert confidential_access.share_scope_root("/frishman-deck.he.html") == "/frishman-deck.html"
    assert confidential_access.share_scope_root("/api/admin/media/frishman-deck/presentation") == "/frishman-deck.html"
    assert STORE_NAME != STORE_NAME_HE
    assert confidential_access.is_confidential_path("/frishman-deck.html")
    assert confidential_access.is_confidential_path("/frishman-deck.he.html")
    assert confidential_access.is_confidential_path("/api/admin/media/frishman-deck/presentation")
    assert not confidential_access.is_confidential_path("/api/admin/media/frishman-deck")
    cookie = confidential_access.mint_share_cookie(
        share_id="shr_frishman",
        path="/frishman-deck.html",
        environ={"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": "s" * 32},
    )
    header = f"{confidential_access.SHARE_COOKIE_NAME}={cookie}"
    env = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": "s" * 32}
    for path in ("/frishman-deck.html", "/frishman-deck.he.html", "/api/admin/media/frishman-deck/presentation"):
        decision = confidential_access.evaluate_access(path, cookie_header=header, environ=env)
        assert decision.allowed is True, path
        assert decision.is_share_viewer is True
    for path in ("/investor-deck.html", "/reinsurer-deck.html", "/pitch-dashboard.html"):
        assert confidential_access.evaluate_access(path, cookie_header=header, environ=env).allowed is False, path
    assert not confidential_access.is_confidential_path("/api/admin/media/frishman-deck")


def test_frishman_deck_page_shows_plan_figures_in_both_languages(monkeypatch, tmp_path):
    """A staff reader sees the filled slides, a chart, and the film script."""
    import os
    import shutil

    import pytest
    from web_portal import server as portal

    pw = pytest.importorskip("playwright.sync_api")
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or "/usr/local/bin/google-chrome"
    if not os.path.exists(chrome):
        pytest.skip("Chrome/Chromium not installed")
    base = os.environ["TEST_BASE_URL"]
    token = "phins_frishman_deck_example"
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 500)
    portal._TEST_PORTS_INITIALIZED.add(int(os.environ["TEST_PORT"]))
    monkeypatch.setitem(portal.SESSIONS, token, portal._stamp_session_payload({
        "role": "admin", "username": "admin", "expires": "2099-01-01T00:00:00",
    }))
    with pw.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=chrome)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
            page.add_init_script(f"localStorage.setItem('phins_token', '{token}')")
            page.goto(base + "/frishman-deck.html", wait_until="networkidle")
            pw.expect(page.locator("#deck-title")).to_have_text("PHINS × Dr. Udi Frishman")
            assert "Loading the plan" not in page.locator("#deck-status").inner_text()
            page.locator("#deck-sheet-toggle").click()
            pw.expect(page.locator("#deck-script")).to_contain_text("uf-s01p01")
            page.locator("#deck-next").click()
            page.locator("#deck-next").click()
            pw.expect(page.locator("#deck-title")).to_contain_text("Israel book")
            pw.expect(page.locator("#deck-chart svg")).to_be_visible()
            assert "₪" in page.locator("#deck-bullets").inner_text()
            page.locator("#deck-next").click()
            pw.expect(page.locator("#deck-title")).to_contain_text("Three roles")
            assert "co-founder" in page.locator("#deck-bullets").inner_text()
            page.evaluate("() => { document.getElementById('deck-lab').style.display='none'; document.getElementById('deck-script').hidden=true; }")
            shot = tmp_path / "frishman_deck_en.png"
            page.screenshot(path=str(shot), full_page=True)
            page.goto(base + "/frishman-deck.he.html", wait_until="networkidle")
            pw.expect(page.locator("html")).to_have_attribute("dir", "rtl")
            pw.expect(page.locator("#deck-title")).to_contain_text("פרישמן")
            hebrew = page.locator("#deck-bullets").inner_text()
            assert "התוכנית" in hebrew or "פגישה" in hebrew or "ד״ר" in hebrew
            page.evaluate("() => { const lab = document.getElementById('deck-lab'); if (lab) lab.style.display='none'; }")
            page.screenshot(path=str(tmp_path / "frishman_deck_he.png"), full_page=True)
            artifacts = Path("/opt/cursor/artifacts")
            if artifacts.is_dir():
                (artifacts / "frishman_deck_en.png").write_bytes(shot.read_bytes())
                (artifacts / "frishman_deck_he.png").write_bytes((tmp_path / "frishman_deck_he.png").read_bytes())
            page.goto(base + "/frishman-deck.html?lang=en&edit=1", wait_until="domcontentloaded")
            href = page.locator("#deck-lang").get_attribute("href")
            assert href == "/frishman-deck.he.html?edit=1"
            page.goto(base + "/frishman-deck.html?embed=1", wait_until="networkidle")
            pw.expect(page.locator("#deck-title")).to_have_text("PHINS × Dr. Udi Frishman")
            assert page.locator("#deck-lab").inner_html().strip() == ""
            page.evaluate("() => { const input = document.createElement('input'); input.id = 'caret-probe'; document.body.append(input); }")
            held = page.locator("#deck-title").inner_text()
            page.locator("#caret-probe").focus()
            page.keyboard.press("ArrowRight")
            assert page.locator("#deck-title").inner_text() == held
            page.locator("#deck-title").click()
            page.keyboard.press("ArrowRight")
            assert page.locator("#deck-title").inner_text() != held
            raw = page.evaluate(
                """async () => {
                  const token = localStorage.getItem('phins_token');
                  const response = await fetch('/frishman-deck.he.html', {
                    headers: {Authorization: 'Bearer ' + token},
                    credentials: 'same-origin',
                    cache: 'no-store'
                  });
                  if (!response.ok) throw new Error(String(response.status));
                  return await response.text();
                }"""
            )
            assert 'id="deck-count"' in raw
            page.evaluate(
                """(html) => {
                  window.__deckLang = [];
                  window.addEventListener('message', (event) => {
                    if (event.data && event.data.type === 'phins-deck-lang') window.__deckLang.push(event.data.lang);
                  });
                  const frame = document.createElement('iframe');
                  frame.id = 'srcdoc-probe';
                  frame.setAttribute('data-src', '/frishman-deck.he.html?embed=1&edit=1');
                  frame.setAttribute('style', 'width:1100px;height:720px;border:0');
                  document.body.append(frame);
                  frame.srcdoc = html;
                }""",
                raw,
            )
            probe = page.frame_locator("#srcdoc-probe")
            pw.expect(probe.locator("html")).to_have_attribute("lang", "he")
            pw.expect(probe.locator("html")).to_have_attribute("dir", "rtl")
            pw.expect(probe.locator("#deck-title")).to_contain_text("פרישמן")
            hosted = page.evaluate(
                """() => {
                  const doc = document.getElementById('srcdoc-probe').contentDocument;
                  return {
                    embed: doc.body.classList.contains('is-embed'),
                    lab: doc.getElementById('deck-lab').innerHTML.trim(),
                    href: doc.getElementById('deck-lang').getAttribute('href'),
                    protocol: doc.defaultView.location.protocol
                  };
                }"""
            )
            assert hosted["protocol"] == "about:"
            assert hosted["embed"] is True
            assert hosted["lab"] == ""
            assert hosted["href"] == "#"
            page.evaluate(
                """() => document.getElementById('srcdoc-probe').contentDocument.getElementById('deck-lang').click()"""
            )
            assert page.evaluate("() => window.__deckLang") == ["en"]
        finally:
            browser.close()
