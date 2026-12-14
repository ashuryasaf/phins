"""Confidential-document access gate (F3).

``web_portal/static`` is served with path-traversal protection only, so before
the gate the investor business plans under ``/internal/`` and the corporate
instruments under ``/legal/`` (cap table, term sheet, shareholders/employment
agreements, financial model) were readable by anyone who knew the URL — and
``robots.txt`` advertises ``/internal/``. The same applies to
``/api/legal-docs/*``, which returns anchored signer names and the signed
content snapshot for a document instance.

These tests pin the decision matrix in ``security.confidential_access`` plus the
HTTP behaviour of the embedded test server.
"""

import os

import pytest
import requests

from security import confidential_access as ca

BASE_URL = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:8000")

TOKEN = "t" * 40


# ---------------------------------------------------------------------------
# Path classification
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "path",
    [
        "/internal/phins-investor-business-plan.html",
        "/internal/",
        "/legal/cap-table.html",
        "/legal/term-sheet.html",
        "/pitch-dashboard.html",
        "/api/legal-docs/registry",
        "/api/legal-docs/sign",
        "/api/legal-docs/verify",
        "/INTERNAL/phins-investor-business-plan.html",  # case-insensitive
    ],
)
def test_confidential_paths_are_recognised(path):
    assert ca.is_confidential_path(path, {}) is True


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/index.html",
        "/dashboard.html",
        "/api/health",
        "/api/fx/rates",
        "/api/platform/facts",
        # Shared assets under a gated prefix must stay readable, otherwise a 401
        # on the stylesheet breaks an authorised page.
        "/legal/legal-docs.css",
        "/legal/legal-docs.js",
    ],
)
def test_public_paths_are_not_gated(path):
    assert ca.is_confidential_path(path, {}) is False


def test_investor_deck_is_one_share_scope_for_both_languages():
    """Staff share either presentation; the switch and the read API stay inside it."""
    en = "/investor-deck.html"
    he = "/investor-deck.he.html"
    root = ca.share_scope_root(en)
    assert root == ca.INVESTOR_DECK_SCOPE_ROOT
    for path in (
        en,
        he,
        "/api/admin/media/investor-deck/presentation",
        "/api/investor-deck/founder-portrait",
    ):
        assert ca.is_confidential_path(path, {}) is True
        assert ca.share_scope_root(path) == root
    assert ca.is_investor_deck_page(he) is True
    assert ca.is_confidential_path("/api/admin/media/investor-deck", {}) is False
    assert ca.share_scope_root("/api/business-plan/model") != root
    env = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": "s" * 32}
    denied = ca.evaluate_access(en, environ=env)
    assert denied.allowed is False
    cookie = ca.mint_share_cookie(share_id="shr_deck", path=he, environ=env)
    header = f"{ca.SHARE_COOKIE_NAME}={cookie}"
    for path in (en, he, "/api/admin/media/investor-deck/presentation"):
        decision = ca.evaluate_access(path, cookie_header=header, environ=env)
        assert decision.allowed is True, path
        assert decision.reason == "share_cookie"
    plan = ca.evaluate_access("/business-plan.html", cookie_header=header, environ=env)
    assert plan.allowed is False
    media = ca.evaluate_access(
        en, session={"role": "media"}, environ=env,
    )
    assert media.allowed is True
    assert media.reason == "staff_session"
    wider = ca.evaluate_access(
        "/pitch-dashboard.html", session={"role": "media"}, environ=env,
    )
    assert wider.allowed is False


def test_customer_cover_is_one_share_scope_for_both_languages():
    """Staff share either language; the switch and the forecast scripts stay inside it."""
    en = "/phins-customer-150k-one-pager.html"
    he = "/phins-customer-150k-one-pager.he.html"
    root = ca.share_scope_root(en)
    assert root == ca.CUSTOMER_COVER_SCOPE_ROOT
    for path in (en, he, "/customer-cover-forecast.js", "/customer-cover-copy.js", "/customer-cover-page.js"):
        assert ca.is_confidential_path(path, {}) is True
        assert ca.share_scope_root(path) == root
    assert ca.is_confidential_path("/risk-reference-rates.js", {}) is False
    assert ca.is_confidential_path("/customer-cover.css", {}) is False
    env = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": "s" * 32}
    denied = ca.evaluate_access(en, environ=env)
    assert denied.allowed is False
    assert denied.reason == "not_configured_production"
    cookie = ca.mint_share_cookie(share_id="shr_cover", path=en, environ=env)
    header = f"{ca.SHARE_COOKIE_NAME}={cookie}"
    for path in (en, he, "/customer-cover-forecast.js"):
        decision = ca.evaluate_access(path, cookie_header=header, environ=env)
        assert decision.allowed is True, path
        assert decision.reason == "share_cookie"
    other = ca.evaluate_access(
        "/pitch-dashboard.html", cookie_header=header, environ=env
    )
    assert other.allowed is False


def test_operator_can_extend_the_gated_list():
    env = {"PHINS_CONFIDENTIAL_PATHS": "/board/ /secret-plan.html"}
    assert ca.is_confidential_path("/board/minutes.html", env) is True
    assert ca.is_confidential_path("/secret-plan.html", env) is True
    assert ca.is_confidential_path("/public.html", env) is False


# ---------------------------------------------------------------------------
# Decision matrix
# ---------------------------------------------------------------------------

def test_staff_session_is_allowed_without_a_token():
    decision = ca.evaluate_access(
        "/legal/cap-table.html",
        session={"role": "admin"},
        environ={"PHINS_ENVIRONMENT": "production"},
    )
    assert decision.allowed is True
    assert decision.reason == "staff_session"


def test_customer_session_is_not_treated_as_staff():
    decision = ca.evaluate_access(
        "/legal/cap-table.html",
        session={"role": "customer"},
        environ={"PHINS_ENVIRONMENT": "production", "PHINS_CONFIDENTIAL_ACCESS_TOKEN": TOKEN},
    )
    assert decision.allowed is False


def test_production_without_token_fails_closed():
    """The core F3 regression: no silent anonymous serving in production."""
    decision = ca.evaluate_access(
        "/internal/phins-investor-business-plan.html",
        environ={"PHINS_ENVIRONMENT": "production"},
    )
    assert decision.allowed is False
    assert decision.reason == "not_configured_production"
    assert decision.status == 503


def test_non_production_without_token_stays_open_for_local_dev():
    decision = ca.evaluate_access(
        "/internal/phins-investor-business-plan.html",
        environ={"PHINS_ENVIRONMENT": "development"},
    )
    assert decision.allowed is True
    assert decision.reason == "non_production_default"


def test_railway_pr_preview_without_token_fails_closed():
    """Public PR-preview hosts must not serve confidential docs anonymously,
    even though they inherit PHINS_ENVIRONMENT=production and the secrets
    policy treats them as non-production for startup purposes."""
    for railway_env in ("pr-539", "phins-pr-539"):
        decision = ca.evaluate_access(
            "/internal/phins-investor-business-plan.html",
            environ={
                "PHINS_ENVIRONMENT": "production",
                "RAILWAY_ENVIRONMENT": railway_env,
            },
        )
        assert decision.allowed is False
        assert decision.reason == "not_configured_production"
        assert decision.status == 503


def test_missing_token_is_denied_when_a_token_is_configured():
    decision = ca.evaluate_access(
        "/internal/phins-investor-business-plan.html",
        environ={"PHINS_CONFIDENTIAL_ACCESS_TOKEN": TOKEN, "PHINS_ENVIRONMENT": "development"},
    )
    assert decision.allowed is False
    assert decision.reason == "token_required"
    assert decision.status == 401


def test_wrong_token_is_denied():
    decision = ca.evaluate_access(
        "/legal/term-sheet.html",
        query_params={"access_token": ["wrong-token"]},
        environ={"PHINS_CONFIDENTIAL_ACCESS_TOKEN": TOKEN},
    )
    assert decision.allowed is False


def test_query_token_is_exchanged_for_a_cookie_and_redirected():
    """The token must not linger in history/Referer/access logs."""
    decision = ca.evaluate_access(
        "/internal/phins-investor-business-plan.html?access_token=" + TOKEN,
        query_params={"access_token": [TOKEN]},
        environ={"PHINS_CONFIDENTIAL_ACCESS_TOKEN": TOKEN},
    )
    assert decision.allowed is True
    assert decision.set_cookie is True
    assert decision.redirect_to == "/internal/phins-investor-business-plan.html"
    assert TOKEN not in decision.redirect_to


def test_valid_cookie_is_allowed_and_carries_a_derived_value():
    cookie = f"{ca.ACCESS_COOKIE_NAME}={ca.cookie_value_for_token(TOKEN)}"
    decision = ca.evaluate_access(
        "/legal/cap-table.html",
        cookie_header=cookie,
        environ={"PHINS_CONFIDENTIAL_ACCESS_TOKEN": TOKEN, "PHINS_ENVIRONMENT": "production"},
    )
    assert decision.allowed is True
    assert decision.reason == "access_cookie"
    # The raw shared secret is never placed in the cookie jar.
    assert ca.cookie_value_for_token(TOKEN) != TOKEN
    assert TOKEN not in ca.cookie_value_for_token(TOKEN)


def test_explicit_public_optout_is_honoured():
    decision = ca.evaluate_access(
        "/internal/phins-investor-business-plan.html",
        environ={"PHINS_ENVIRONMENT": "production", "PHINS_CONFIDENTIAL_DOCS_PUBLIC": "true"},
    )
    assert decision.allowed is True
    assert decision.reason == "explicitly_public"
    assert decision.warnings


def test_investor_token_alias_is_accepted():
    decision = ca.evaluate_access(
        "/internal/phins-investor-business-plan.html",
        cookie_header=f"{ca.ACCESS_COOKIE_NAME}={ca.cookie_value_for_token(TOKEN)}",
        environ={"PHINS_INVESTOR_ACCESS_TOKEN": TOKEN},
    )
    assert decision.allowed is True


def test_non_confidential_path_is_never_gated_even_in_production():
    decision = ca.evaluate_access("/dashboard.html", environ={"PHINS_ENVIRONMENT": "production"})
    assert decision.allowed is True
    assert decision.confidential is False


# ---------------------------------------------------------------------------
# Token handling helpers
# ---------------------------------------------------------------------------

def test_token_comparison_rejects_prefixes():
    assert ca.token_matches(TOKEN[:-1], TOKEN, hashed=False) is False
    assert ca.token_matches(TOKEN + "x", TOKEN, hashed=False) is False
    assert ca.token_matches(TOKEN, TOKEN, hashed=False) is True
    assert ca.token_matches("", TOKEN, hashed=False) is False
    assert ca.token_matches(TOKEN, "", hashed=False) is False


def test_sensitive_query_values_are_redacted_for_logs():
    line = f"GET /internal/plan.html?access_token={TOKEN}&x=1 HTTP/1.1"
    redacted = ca.redact_sensitive_query(line)
    assert TOKEN not in redacted
    assert "access_token=REDACTED" in redacted
    assert "x=1" in redacted
    assert ca.has_sensitive_query(line) is True
    assert ca.has_sensitive_query("GET /internal/plan.html HTTP/1.1") is False


def test_strip_sensitive_query_preserves_other_params():
    assert ca.strip_sensitive_query(f"/a.html?access_token={TOKEN}") == "/a.html"
    assert ca.strip_sensitive_query(f"/a.html?doc=1&access_token={TOKEN}") == "/a.html?doc=1"
    assert ca.strip_sensitive_query("/a.html?doc=1") == "/a.html?doc=1"


def test_cookie_is_httponly_and_samesite_lax():
    header = ca.access_cookie_header("abc", secure=True, environ={})
    assert "HttpOnly" in header
    assert "SameSite=Lax" in header
    assert "Secure" in header
    assert header.startswith(f"{ca.ACCESS_COOKIE_NAME}=abc")
    # Plain-HTTP local runs must not receive a Secure cookie they cannot send.
    assert "Secure" not in ca.access_cookie_header("abc", secure=False, environ={})


def test_startup_warning_when_production_has_no_token():
    warnings = ca.startup_warnings({"PHINS_ENVIRONMENT": "production"})
    assert any("DENIED in production" in w for w in warnings)


def test_startup_warning_for_a_weak_token():
    warnings = ca.startup_warnings({"PHINS_CONFIDENTIAL_ACCESS_TOKEN": "short"})
    assert any("shorter than 24 characters" in w for w in warnings)


# ---------------------------------------------------------------------------
# HTTP behaviour against the embedded server (test mode: gate stays open)
# ---------------------------------------------------------------------------

def test_confidential_page_is_served_in_test_mode():
    """Test mode is non-production, so local/CI flows keep working."""
    r = requests.get(f"{BASE_URL}/internal/phins-investor-business-plan.html", timeout=10)
    assert r.status_code == 200
    assert "PHINS" in r.text


def test_registry_still_reachable_in_test_mode():
    r = requests.get(
        f"{BASE_URL}/api/legal-docs/registry", params={"doc_id": "LGL-DOES-NOT-EXIST"}, timeout=10
    )
    assert r.status_code == 200
    assert r.json()["total"] == 0


def test_shared_legal_assets_are_not_blocked():
    for asset in ("/legal/legal-docs.css", "/legal/legal-docs.js"):
        r = requests.get(f"{BASE_URL}{asset}", timeout=10)
        assert r.status_code == 200, asset


def test_robots_disallows_the_gated_paths():
    """Defence in depth: the gate is the control, robots stops indexing."""
    r = requests.get(f"{BASE_URL}/robots.txt", timeout=10)
    assert r.status_code == 200
    for path in ("/internal/", "/legal/", "/pitch-dashboard.html"):
        assert f"Disallow: {path}" in r.text, path


@pytest.fixture
def gate_token(monkeypatch):
    """Configure a shared access token on the running embedded server.

    The pytest harness runs the handler in-process, so the gate — which reads
    the environment per request — picks this up immediately.
    """
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)
    return TOKEN


def test_http_confidential_page_denied_without_token(gate_token):
    r = requests.get(
        f"{BASE_URL}/internal/phins-investor-business-plan.html",
        timeout=10,
        allow_redirects=False,
    )
    assert r.status_code == 401
    assert "Access restricted" in r.text
    # The document itself must not leak in the denial body.
    assert "Pre-launch build budget" not in r.text


def test_http_confidential_page_allowed_with_token_then_cookie(gate_token):
    # 1. Token in the query string is accepted, exchanged for a cookie, and the
    #    caller is redirected to the bare URL.
    r = requests.get(
        f"{BASE_URL}/internal/phins-investor-business-plan.html",
        params={"access_token": gate_token},
        timeout=10,
        allow_redirects=False,
    )
    assert r.status_code == 302
    assert r.headers["Location"] == "/internal/phins-investor-business-plan.html"
    assert gate_token not in r.headers["Location"]

    set_cookie = r.headers.get("Set-Cookie", "")
    assert ca.ACCESS_COOKIE_NAME in set_cookie
    assert "HttpOnly" in set_cookie
    # The raw shared secret is never handed back to the browser.
    assert gate_token not in set_cookie

    # 2. The issued cookie alone grants access.
    session = requests.Session()
    session.cookies.set(ca.ACCESS_COOKIE_NAME, ca.cookie_value_for_token(gate_token))
    allowed = session.get(
        f"{BASE_URL}/internal/phins-investor-business-plan.html", timeout=10
    )
    assert allowed.status_code == 200
    assert "PHINS" in allowed.text


def test_frishman_meeting_brief_is_bilingual_and_opens_only_its_document(gate_token, share_store):
    path = "/internal/frishman-meeting.html"
    url = f"{BASE_URL}{path}"
    denied = requests.get(url, params={"lang": "en"}, timeout=10)
    assert denied.status_code == 401
    assert "Where our work meets" not in denied.text

    share = share_store.create_share(path=path, password="meeting-example", max_uses=1)
    with requests.Session() as reader:
        opened = reader.post(f"{BASE_URL}/api/confidential/share-unlock", json={
            "share_id": share["id"], "password": "meeting-example", "path": path,
        }, timeout=10)
        assert opened.status_code == 200
        for query in ({}, {"lang": "en"}):
            page = reader.get(url, params=query, timeout=10)
            assert page.status_code == 200
            assert 'lang="he" dir="rtl"' in page.text
            assert "מהפניה ועד לתוצאה" in page.text and "from referral to outcome" in page.text
        for target in ("/pitch-dashboard.html", "/business-plan.he.html", "/api/business-plan/model",
                       "/internal/frishman-presentation.html", "/internal/frishman-meeting.pdf",
                       "/internal/frishman-meeting.he.pdf"):
            assert reader.get(f"{BASE_URL}{target}", timeout=10).status_code == 401
        assert share_store.get_share(share["id"])["remaining_uses"] == 0


def test_staff_share_picker_opens_only_the_frishman_presentation(gate_token, share_store, monkeypatch, tmp_path):
    import json
    import shutil
    from urllib.parse import urlsplit
    from web_portal import server as portal

    pw = pytest.importorskip("playwright.sync_api")
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chrome/Chromium not installed")
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 500)
    path = "/internal/frishman-presentation.html"
    with pw.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=chrome)
        try:
            staff, guest = browser.new_context(), browser.new_context()
            for context in (staff, guest):
                context.route("**/*", lambda route: route.continue_() if
                              urlsplit(route.request.url).netloc == urlsplit(BASE_URL).netloc else route.abort())
            auth = staff.request.post(BASE_URL + "/api/confidential/admin-unlock", data={
                "username": "admin", "password": "admin123", "next": "/pitch-dashboard.html"
            })
            assert auth.status == 200
            staff.add_init_script(f"localStorage.setItem('phins_auth_token', {json.dumps(auth.json()['token'])})")
            page = staff.new_page()
            page.goto(BASE_URL + "/pitch-dashboard.html#confidential-share-admin")
            select = page.locator("#share-document")
            pw.expect(select.locator(f'option[value="{path}"]')).to_have_text(
                "Dr. Udi Frishman · Meeting presentation · מצגת הפגישה · 13 Dec · עברית / English")
            select.select_option(path)
            page.locator("#share-password").fill("meeting-demo-only")
            page.locator("#share-label").fill("Meeting reader")
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/api/confidential/shares')) as result:
                page.locator("#confidential-share-form button[type=submit]").click()
            assert result.value.status == 201
            share = result.value.json()["share"]
            link = page.locator("#confidential-share-result a").first
            pw.expect(link).to_have_attribute("href", BASE_URL + share["share_url_path"])
            child = guest.new_page()
            child.goto(link.get_attribute("href"))
            form = child.locator("#share-unlock-form")
            form.locator('input[type=password]').fill("meeting-demo-only")
            form.locator('[type=submit]').click()
            pw.expect(child.locator("#position")).to_have_text("שקף 1 מתוך 6")
            child.locator("#next").click()
            child.locator("#language").click()
            pw.expect(child.locator("html")).to_have_attribute("dir", "ltr")
            pw.expect(child.locator("#position")).to_have_text("Slide 2 of 6")
            pw.expect(child.get_by_role("heading", name="The carrier takes the risk. PHINS connects the work.")).to_be_visible()
            child.keyboard.press("ArrowRight")
            child.locator("#language").click()
            pw.expect(child.locator("#position")).to_have_text("שקף 3 מתוך 6")
            pw.expect(child.locator("#phins-capture-watermark")).to_be_attached()
            child.locator(".phins-doc").screenshot(path=tmp_path / "shared-presentation-he.png")
            assert share_store.get_share(share["id"])["remaining_uses"] == 0
            for closed in ["/pitch-dashboard.html", "/internal/frishman-meeting.html",
                           "/business-plan.html", "/api/admin/cashflow/marketplace-outcomes",
                           "/internal/frishman-presentation.pdf", "/internal/frishman-presentation.he.pdf"]:
                assert guest.request.get(BASE_URL + closed).status in (401, 403), closed
        finally:
            browser.close()


def test_http_legal_document_denied_without_token(gate_token):
    r = requests.get(f"{BASE_URL}/legal/cap-table.html", timeout=10, allow_redirects=False)
    assert r.status_code == 401


def test_http_registry_denied_without_token(gate_token):
    """Signature registry leaks signer names + signed content; gate it too."""
    r = requests.get(
        f"{BASE_URL}/api/legal-docs/registry",
        params={"doc_id": "LGL-TERM-SHEET-WHATEVER"},
        timeout=10,
    )
    assert r.status_code == 401
    assert "error" in r.json()


def test_http_sign_denied_without_token(gate_token):
    r = requests.post(
        f"{BASE_URL}/api/legal-docs/sign",
        json={
            "docType": "term-sheet",
            "docInstanceId": "LGL-TERM-SHEET-GATED",
            "role": "Investor",
            "signerName": "Anon",
            "documentHash": "a" * 64,
        },
        timeout=10,
    )
    assert r.status_code == 401


def test_http_public_pages_unaffected_by_the_gate(gate_token):
    for path in ("/", "/api/health", "/api/fx/rates", "/api/platform/facts"):
        r = requests.get(f"{BASE_URL}{path}", timeout=10)
        assert r.status_code == 200, path


def test_repeated_denials_do_not_ban_the_caller(gate_token):
    """A missing/expired token is not an attack.

    Routing denials through ``log_malicious_attempt`` would count toward the
    permanent IP block (MAX_MALICIOUS_ATTEMPTS), so an invited counterparty with
    an expired cookie — or a whole office behind one NAT address — could lock
    itself out. Denials must stay non-punitive and the caller must still be able
    to authenticate afterwards.
    """
    for _ in range(12):
        denied = requests.get(
            f"{BASE_URL}/internal/phins-investor-business-plan.html",
            timeout=10,
            allow_redirects=False,
        )
        assert denied.status_code == 401

    # Public pages still work...
    assert requests.get(f"{BASE_URL}/api/health", timeout=10).status_code == 200
    # ...and presenting the token now succeeds.
    session = requests.Session()
    session.cookies.set(ca.ACCESS_COOKIE_NAME, ca.cookie_value_for_token(gate_token))
    allowed = session.get(
        f"{BASE_URL}/internal/phins-investor-business-plan.html", timeout=10
    )
    assert allowed.status_code == 200


# ---------------------------------------------------------------------------
# Admin password unlock + share links
# ---------------------------------------------------------------------------

SECRET = "s" * 40


def test_denial_page_offers_admin_unlock_form():
    decision = ca.AccessDecision(
        allowed=False,
        reason="not_configured_production",
        confidential=True,
        status=503,
    )
    html = ca.denial_html(decision, path="/pitch-dashboard.html")
    assert "admin-unlock-form" in html
    assert "/api/confidential/admin-unlock" in html
    assert "Staff / admin unlock" in html
    # Branded gate surface — logo + PHINS wordmark, no document body leak.
    assert "/phins-logo.svg" in html
    assert "PHINS" in html
    assert "gate-card" in html
    assert "Access restricted" in html
    assert 'value="admin"' in html
    assert "Staff password unlock is required" in ca.denial_payload(decision)["error"]
    assert "Pre-launch build budget" not in html


def test_pitch_dashboard_production_requires_password_unlock():
    """Live pitch-dashboard must stay fail-closed until staff/share unlock."""
    env = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": SECRET}
    denied = ca.evaluate_access("/pitch-dashboard.html", environ=env)
    assert denied.allowed is False
    assert denied.reason == "not_configured_production"
    assert denied.status == 503

    cookie = ca.mint_staff_unlock_cookie(
        username="admin", role="admin", environ=env
    )
    allowed = ca.evaluate_access(
        "/pitch-dashboard.html",
        cookie_header=f"{ca.STAFF_UNLOCK_COOKIE_NAME}={cookie}",
        environ=env,
    )
    assert allowed.allowed is True
    assert allowed.reason == "staff_unlock_cookie"


def test_staff_unlock_cookie_grants_access_without_global_token():
    env = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": SECRET}
    cookie = ca.mint_staff_unlock_cookie(
        username="admin", role="admin", environ=env
    )
    decision = ca.evaluate_access(
        "/pitch-dashboard.html",
        cookie_header=f"{ca.STAFF_UNLOCK_COOKIE_NAME}={cookie}",
        environ=env,
    )
    assert decision.allowed is True
    assert decision.reason == "staff_unlock_cookie"


def test_share_cookie_grants_html_but_not_download():
    env = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": SECRET}
    share_cookie = ca.mint_share_cookie(
        share_id="shr_test",
        path="/pitch-dashboard.html",
        environ=env,
    )
    html_ok = ca.evaluate_access(
        "/pitch-dashboard.html",
        cookie_header=f"{ca.SHARE_COOKIE_NAME}={share_cookie}",
        environ=env,
    )
    assert html_ok.allowed is True
    assert html_ok.reason == "share_cookie"

    download_denied = ca.evaluate_access(
        "/phins_business_plan_executive.pdf",
        cookie_header=f"{ca.SHARE_COOKIE_NAME}={share_cookie}",
        environ=env,
    )
    assert download_denied.allowed is False
    assert download_denied.downloadable is True


def test_mint_share_cookie_rejects_download_paths():
    env = {"SESSION_SECRET_KEY": SECRET}
    with pytest.raises(ValueError):
        ca.mint_share_cookie(
            share_id="shr_x",
            path="/internal/exec-actuary-briefing.pdf",
            environ=env,
        )


def test_share_query_requests_password_form_in_production():
    env = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": SECRET}
    decision = ca.evaluate_access(
        "/pitch-dashboard.html",
        query_params={"share": ["shr_abc"]},
        environ=env,
    )
    assert decision.allowed is False
    assert decision.reason == "share_password_required"
    assert decision.share_id == "shr_abc"
    html = ca.denial_html(decision, path="/pitch-dashboard.html", share_id="shr_abc")
    assert "share-unlock-form" in html
    assert "shr_abc" in html


@pytest.fixture
def share_store(tmp_path, monkeypatch):
    from services import confidential_share_service as css

    css.reset_confidential_share_service_for_tests()
    path = tmp_path / "confidential_shares.json"
    service = css.get_confidential_share_service(data_path=str(path))
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    yield service
    css.reset_confidential_share_service_for_tests()


def test_share_service_rejects_downloadable_targets(share_store):
    from services.confidential_share_service import ShareError

    with pytest.raises(ShareError):
        share_store.create_share(
            path="/phins_business_plan_executive.pdf",
            password="open-sesame",
            max_uses=1,
        )


def test_share_service_single_use_integrity(share_store):
    from services.confidential_share_service import ShareError

    created = share_store.create_share(
        path="/pitch-dashboard.html",
        password="open-sesame",
        max_uses=1,
        label="Once",
    )
    assert created["mode"] == "single"
    public, target = share_store.unlock(created["id"], "open-sesame")
    assert target == "/pitch-dashboard.html"
    assert public["used_count"] == 1
    assert public["status"] == "exhausted"
    # Cookie holders may still view after exhaustion; new unlocks must fail.
    assert share_store.share_is_active_for_path(created["id"], "/pitch-dashboard.html")
    cover = share_store.create_share(
        path="/phins-customer-150k-one-pager.he.html",
        password="open-sesame",
        max_uses=1,
        label="Aspire",
        lang="he",
    )
    assert cover["path"] == "/phins-customer-150k-one-pager.he.html"
    assert cover["lang"] == "he"
    assert cover["scope"] == "/phins-customer-150k-one-pager.html"
    assert share_store.share_is_active_for_path(cover["id"], "/phins-customer-150k-one-pager.html")
    assert share_store.share_is_active_for_path(cover["id"], "/customer-cover-copy.js")
    assert share_store.share_is_active_for_path(cover["id"], "/pitch-dashboard.html") is False
    with pytest.raises(ShareError):
        share_store.unlock(created["id"], "open-sesame")


def test_share_service_multi_use_and_wrong_password(share_store):
    from services.confidential_share_service import ShareError

    created = share_store.create_share(
        path="/legal/cap-table.html",
        password="multi-pass",
        max_uses=3,
    )
    assert created["mode"] == "multi"
    share_store.unlock(created["id"], "multi-pass")
    share_store.unlock(created["id"], "multi-pass")
    assert share_store.get_share(created["id"])["remaining_uses"] == 1
    with pytest.raises(ShareError):
        share_store.unlock(created["id"], "wrong-password")
    # Wrong password must not consume a use.
    assert share_store.get_share(created["id"])["remaining_uses"] == 1


def test_http_open_password_unlock_via_admin_form(gate_token, monkeypatch):
    """Deployment open password entered on the gate form unlocks pitch-dashboard."""
    monkeypatch.setenv("PHINS_ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)

    session = requests.Session()
    unlock = session.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": TOKEN, "next": "/pitch-dashboard.html"},
        timeout=10,
    )
    assert unlock.status_code == 200, unlock.text
    body = unlock.json()
    assert body.get("success") is True
    assert body.get("unlock_mode") == "open_password"
    assert ca.ACCESS_COOKIE_NAME in unlock.headers.get("Set-Cookie", "")

    viewed = session.get(f"{BASE_URL}/pitch-dashboard.html", timeout=10)
    assert viewed.status_code == 200
    assert "Access restricted" not in viewed.text
    assert "pitch-top" in viewed.text or "PHINS" in viewed.text


def test_http_admin_unlock_and_share_flow(gate_token, share_store, monkeypatch):
    """End-to-end: admin unlock → create share → recipient opens with password."""
    monkeypatch.setenv("PHINS_ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    # Keep the global token configured so the gate stays closed for anonymous
    # callers in this harness (test mode is otherwise open).
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)

    denied = requests.get(
        f"{BASE_URL}/pitch-dashboard.html", timeout=10, allow_redirects=False
    )
    assert denied.status_code == 401
    assert "admin-unlock-form" in denied.text

    unlock = requests.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": "admin123", "next": "/pitch-dashboard.html"},
        timeout=10,
    )
    assert unlock.status_code == 200, unlock.text
    unlock_body = unlock.json()
    assert unlock_body.get("success") is True
    assert unlock_body.get("token")
    assert ca.STAFF_UNLOCK_COOKIE_NAME in unlock.headers.get("Set-Cookie", "")

    admin = requests.Session()
    admin.headers["Authorization"] = f"Bearer {unlock_body['token']}"
    # Carry the staff unlock cookie from the unlock response.
    if unlock.cookies:
        admin.cookies.update(unlock.cookies)

    create = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={
            "path": "/pitch-dashboard.html",
            "password": "guest-open",
            "mode": "single",
            "label": "Guest one-shot",
        },
        timeout=10,
    )
    assert create.status_code == 201, create.text
    share = create.json()["share"]
    assert share["mode"] == "single"
    assert "password" not in share
    assert "password_hash" not in share

    # Recipient without auth sees the share password form.
    share_page = requests.get(
        f"{BASE_URL}/pitch-dashboard.html",
        params={"share": share["id"]},
        timeout=10,
        allow_redirects=False,
    )
    assert share_page.status_code == 401
    assert "share-unlock-form" in share_page.text

    recipient = requests.Session()
    opened = recipient.post(
        f"{BASE_URL}/api/confidential/share-unlock",
        json={
            "share_id": share["id"],
            "password": "guest-open",
            "path": "/pitch-dashboard.html",
        },
        timeout=10,
    )
    assert opened.status_code == 200, opened.text
    assert ca.SHARE_COOKIE_NAME in opened.headers.get("Set-Cookie", "")

    viewed = recipient.get(f"{BASE_URL}/pitch-dashboard.html", timeout=10)
    assert viewed.status_code == 200
    assert "Access restricted" not in viewed.text

    # Single-use exhausted for a second recipient.
    second = requests.post(
        f"{BASE_URL}/api/confidential/share-unlock",
        json={
            "share_id": share["id"],
            "password": "guest-open",
            "path": "/pitch-dashboard.html",
        },
        timeout=10,
    )
    assert second.status_code == 400
    assert "remaining uses" in second.json()["error"].lower() or "exhausted" in second.json()["error"].lower()

    # Share cookie must not unlock a downloaded PDF.
    pdf = recipient.get(
        f"{BASE_URL}/phins_business_plan_executive.pdf",
        timeout=10,
        allow_redirects=False,
    )
    # File may 401 (gated) or 404 depending on on-disk casing; never 200 via share.
    assert pdf.status_code != 200


def test_http_create_share_rejects_pdf_target(gate_token, share_store, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    login = requests.post(
        f"{BASE_URL}/api/login",
        json={"username": "admin", "password": "admin123"},
        timeout=10,
    )
    assert login.status_code == 200
    token = login.json()["token"]
    resp = requests.post(
        f"{BASE_URL}/api/confidential/shares",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "path": "/phins_business_plan_executive.pdf",
            "password": "nope",
            "max_uses": 1,
        },
        timeout=10,
    )
    assert resp.status_code == 400
    assert "download" in resp.json()["error"].lower() or "pdf" in resp.json()["error"].lower() or "html" in resp.json()["error"].lower()


def test_cross_worker_single_use_is_atomic(tmp_path):
    """Two worker-like service instances must not both consume a single-use share.

    Simulates multi-process deployments: each instance keeps its own in-memory
    map, so only an exclusive file lock + reload-before-mutate keeps
    ``used_count`` honest across concurrent unlocks.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from services.confidential_share_service import (
        ConfidentialShareService,
        ShareError,
    )

    data_path = tmp_path / "confidential_shares.json"
    writer = ConfidentialShareService(data_path=str(data_path))
    created = writer.create_share(
        path="/pitch-dashboard.html",
        password="once-only",
        max_uses=1,
        label="cross-worker",
    )

    worker_a = ConfidentialShareService(data_path=str(data_path))
    worker_b = ConfidentialShareService(data_path=str(data_path))
    # Stale caches: both still see used_count=0 until they reacquire the store.
    assert worker_a.get_share(created["id"])["used_count"] == 0
    assert worker_b.get_share(created["id"])["used_count"] == 0

    outcomes = []

    def _try_unlock(service: ConfidentialShareService) -> str:
        try:
            service.unlock(created["id"], "once-only")
            return "ok"
        except ShareError:
            return "err"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_try_unlock, worker_a), pool.submit(_try_unlock, worker_b)]
        for future in as_completed(futures):
            outcomes.append(future.result())

    assert outcomes.count("ok") == 1, outcomes
    assert outcomes.count("err") == 1, outcomes

    # A third worker must also see exhaustion after reload.
    worker_c = ConfidentialShareService(data_path=str(data_path))
    with pytest.raises(ShareError):
        worker_c.unlock(created["id"], "once-only")
    final = worker_c.get_share(created["id"])
    assert final["used_count"] == 1
    assert final["status"] == "exhausted"


def test_pitch_idle_clock_is_thirty_minutes_and_ignores_other_viewers():
    """Up to 30 minutes of quiet stays open. A different viewer does not."""
    import time

    env = {"SESSION_SECRET_KEY": SECRET}
    subject = "staff:" + "a" * 24
    now = int(time.time())
    fresh = ca.mint_pitch_activity_cookie(subject, now - 1800, environ=env, jti="jti-1")
    assert ca.pitch_idle_state(fresh, subject, now=now, environ=env) == "touch"
    stale = ca.mint_pitch_activity_cookie(subject, now - 1801, environ=env, jti="jti-1")
    assert ca.pitch_idle_state(stale, subject, now=now, environ=env) == "expire"
    assert ca.pitch_idle_state(stale, "share:other", now=now, environ=env) == "start"
    assert ca.pitch_idle_state(None, subject, now=now, environ=env) == "start"
    payload = ca.read_pitch_activity(fresh, env)
    assert payload["jti"] == "jti-1"
    assert payload["sub"] == subject
    cleared = ca.expired_cookie_header(ca.PITCH_ACTIVITY_COOKIE_NAME, secure=False)
    assert "Max-Age=0" in cleared
    assert ca.PITCH_IDLE_TIMEOUT_SECONDS == 1800


def test_pitch_dashboard_logout_and_idle_leave_records_unchanged(
    gate_token, share_store, monkeypatch
):
    """Logout and a 30-minute idle close the view without rewriting records."""
    import json
    import time

    import web_portal.server as portal

    monkeypatch.setenv("PHINS_ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)

    unlock = requests.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": "admin123", "next": "/pitch-dashboard.html"},
        timeout=10,
    )
    assert unlock.status_code == 200, unlock.text
    token = unlock.json()["token"]

    admin = requests.Session()
    admin.headers["Authorization"] = f"Bearer {token}"
    if unlock.cookies:
        admin.cookies.update(unlock.cookies)

    created = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={
            "path": "/pitch-dashboard.html",
            "password": "guest-open",
            "mode": "single",
            "label": "Idle integrity",
        },
        timeout=10,
    )
    assert created.status_code == 201, created.text
    share_id = created.json()["share"]["id"]

    def share_snapshot() -> str:
        with share_store._exclusive_store():
            return json.dumps(share_store._shares, sort_keys=True)

    def business_snapshot() -> str:
        return json.dumps(
            {
                "policies": portal.POLICIES,
                "claims": portal.CLAIMS,
                "customers": portal.CUSTOMERS,
            },
            sort_keys=True,
            default=str,
        )

    viewed = admin.get(f"{BASE_URL}/pitch-dashboard.html", timeout=15)
    assert viewed.status_code == 200, viewed.text[:400]
    assert 'id="pitch-logout"' in viewed.text
    assert "/pitch-session.js" in viewed.text
    assert "PHI Permanent 3+ ADL" in viewed.text
    assert ca.PITCH_ACTIVITY_COOKIE_NAME in admin.cookies

    books = business_snapshot()
    shares = share_snapshot()

    quiet = admin.post(
        f"{BASE_URL}/api/pitch-dashboard/session",
        json={"active": False},
        timeout=10,
    )
    assert quiet.status_code == 200, quiet.text
    quiet_body = quiet.json()
    assert quiet_body["extended"] is False
    assert quiet_body["idle_timeout_seconds"] == 1800
    assert ca.PITCH_ACTIVITY_COOKIE_NAME not in quiet.cookies
    assert share_snapshot() == shares
    assert business_snapshot() == books

    extended = admin.post(
        f"{BASE_URL}/api/pitch-dashboard/session",
        json={"active": True},
        timeout=10,
    )
    assert extended.status_code == 200, extended.text
    assert extended.json()["extended"] is True
    assert ca.PITCH_ACTIVITY_COOKIE_NAME in extended.cookies

    logged_out = admin.post(f"{BASE_URL}/api/pitch-dashboard/logout", json={}, timeout=10)
    assert logged_out.status_code == 200, logged_out.text
    assert logged_out.json()["success"] is True
    assert share_snapshot() == shares
    assert business_snapshot() == books
    assert token not in portal.SESSIONS
    assert ca.STAFF_UNLOCK_COOKIE_NAME not in admin.cookies

    still = requests.post(
        f"{BASE_URL}/api/session/validate",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    assert still.status_code == 401

    # A fresh sign-in, then a stale activity clock, must close the view and
    # leave the share file byte-for-byte as it was after that sign-in.
    unlock_again = requests.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": "admin123", "next": "/pitch-dashboard.html"},
        timeout=10,
    )
    assert unlock_again.status_code == 200, unlock_again.text
    again = requests.Session()
    again.headers["Authorization"] = f"Bearer {unlock_again.json()['token']}"
    if unlock_again.cookies:
        again.cookies.update(unlock_again.cookies)
    opened = again.get(f"{BASE_URL}/pitch-dashboard.html", timeout=15)
    assert opened.status_code == 200
    shares_after_open = share_snapshot()
    books_after_open = business_snapshot()

    jar = {cookie.name: cookie.value for cookie in again.cookies}
    subject = ca.pitch_viewer_subject(
        cookies=jar,
        bearer_token=unlock_again.json()["token"],
        environ=os.environ,
    )
    stale = ca.mint_pitch_activity_cookie(
        subject, int(time.time()) - 1801, environ=os.environ
    )
    again.cookies.set(ca.PITCH_ACTIVITY_COOKIE_NAME, stale)
    closed = again.get(f"{BASE_URL}/pitch-dashboard.html", timeout=15)
    assert closed.status_code == 401
    assert "30 minutes without activity" in closed.text
    assert "PHI Permanent 3+ ADL" not in closed.text
    assert share_snapshot() == shares_after_open
    assert business_snapshot() == books_after_open
    assert share_store.get_share(share_id)["used_count"] == 0
    assert share_store.get_share(share_id)["status"] == "active"


def test_pitch_share_viewer_idle_does_not_rewrite_the_share(gate_token, share_store, monkeypatch):
    """A share opening's password, use count, and NDA stay put on sign-out."""
    import json
    import time

    monkeypatch.setenv("PHINS_ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)

    admin_login = requests.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": "admin123", "next": "/pitch-dashboard.html"},
        timeout=10,
    )
    assert admin_login.status_code == 200, admin_login.text
    admin = requests.Session()
    admin.headers["Authorization"] = f"Bearer {admin_login.json()['token']}"
    if admin_login.cookies:
        admin.cookies.update(admin_login.cookies)
    created = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={
            "path": "/pitch-dashboard.html",
            "password": "guest-open",
            "mode": "multi",
            "label": "Share idle",
            "idle_timeout_seconds": 900,
        },
        timeout=10,
    )
    assert created.status_code == 201, created.text
    share_id = created.json()["share"]["id"]

    recipient = requests.Session()
    opened = recipient.post(
        f"{BASE_URL}/api/confidential/share-unlock",
        json={
            "share_id": share_id,
            "password": "guest-open",
            "path": "/pitch-dashboard.html",
        },
        timeout=10,
    )
    assert opened.status_code == 200, opened.text

    def frozen() -> dict:
        with share_store._exclusive_store():
            record = dict(share_store._shares[share_id])
        return {
            "password_hash": record.get("password_hash"),
            "password_salt": record.get("password_salt"),
            "used_count": record.get("used_count"),
            "status": record.get("status"),
            "nda_acceptances": record.get("nda_acceptances"),
            "sessions": json.loads(json.dumps(record.get("sessions"))),
        }

    before = frozen()
    assert before["used_count"] == 1

    quiet = recipient.post(
        f"{BASE_URL}/api/pitch-dashboard/session",
        json={"active": False},
        timeout=10,
    )
    assert quiet.status_code == 200, quiet.text
    assert quiet.json()["idle_timeout_seconds"] == 900
    assert quiet.json()["extended"] is False
    assert frozen() == before

    jar = {cookie.name: cookie.value for cookie in recipient.cookies}
    subject = ca.pitch_viewer_subject(cookies=jar, environ=os.environ)
    stale = ca.mint_pitch_activity_cookie(subject, int(time.time()) - 901, environ=os.environ)
    recipient.cookies.set(ca.PITCH_ACTIVITY_COOKIE_NAME, stale)
    closed = recipient.get(f"{BASE_URL}/pitch-dashboard.html", timeout=15)
    assert closed.status_code == 401
    assert "30 minutes without activity" in closed.text
    assert frozen() == before

    # The link is still the same opening: one use, not revoked, not rewritten.
    again = share_store.get_share(share_id)
    assert again["status"] == "active"
    assert again["used_count"] == 1


def test_pitch_session_script_does_not_clear_saved_notes():
    """The browser sign-out drops auth tokens only, not the meeting diary."""
    from pathlib import Path

    script = Path("web_portal/static/pitch-session.js").read_text(encoding="utf-8")
    assert "localStorage.clear" not in script
    assert "phins.il.meeting" not in script
    assert "phins.investor.cfg" not in script
    assert "/api/pitch-dashboard/logout" in script
    assert "30 * 60 * 1000" in script


def test_stale_worker_reloads_before_unlock(tmp_path):
    """A worker that never saw the first unlock must still refuse a second use."""
    from services.confidential_share_service import (
        ConfidentialShareService,
        ShareError,
    )

    data_path = tmp_path / "confidential_shares.json"
    worker_a = ConfidentialShareService(data_path=str(data_path))
    created = worker_a.create_share(
        path="/legal/cap-table.html",
        password="relay",
        max_uses=1,
    )
    worker_b = ConfidentialShareService(data_path=str(data_path))
    worker_a.unlock(created["id"], "relay")
    with pytest.raises(ShareError):
        worker_b.unlock(created["id"], "relay")
    assert worker_b.get_share(created["id"])["used_count"] == 1


# ---------------------------------------------------------------------------
# Corporate, Legal & Funding Center: a link for legal advisers
# ---------------------------------------------------------------------------

_STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web_portal", "static")
_PROD = {"PHINS_ENVIRONMENT": "production", "SESSION_SECRET_KEY": "s" * 32}
_STAFF_HREFS = ('href="/admin', 'href="/pitch-dashboard.html', 'href="/nda-dashboard.html')


def _static_text(rel):
    with open(os.path.join(_STATIC, rel), "r", encoding="utf-8") as fh:
        return fh.read()


def test_legal_center_scope_is_the_hub_and_exactly_the_documents_it_lists():
    import re

    hub = _static_text("corporate-legal-dashboard.html")
    listed = re.findall(r'<a href="(/legal/[a-z0-9-]+\.html)" class="doc-card', hub)
    on_disk = sorted(
        "/legal/" + name for name in os.listdir(os.path.join(_STATIC, "legal")) if name.endswith(".html")
    )
    assert len(listed) == 15 and len(set(listed)) == 15
    assert tuple(listed) == ca.LEGAL_CENTER_DOCUMENTS
    assert sorted(listed) == on_disk
    assert '<div class="stat-val">15</div><div class="stat-lbl">Document Templates</div>' in hub
    assert ca.is_confidential_path(ca.LEGAL_CENTER_PATH, {}) is True
    for path in listed:
        assert ca.is_confidential_path(path, {}) is True
        assert ca.is_legal_center_path(path) is True
        # Each instrument stays its own scope root: the hub covers it one-way.
        assert ca.share_scope_root(path) == path
    assert ca.is_legal_center_path("/legal/legal-docs.js") is False
    assert ca.is_legal_center_path("/pitch-dashboard.html") is False


def test_legal_center_share_opens_the_hub_and_documents_and_nothing_else():
    denied = ca.evaluate_access(ca.LEGAL_CENTER_PATH, environ=_PROD)
    assert denied.allowed is False
    cookie = ca.mint_share_cookie(share_id="shr_legal", path=ca.LEGAL_CENTER_PATH, environ=_PROD)
    header = f"{ca.SHARE_COOKIE_NAME}={cookie}"
    for path in (ca.LEGAL_CENTER_PATH,) + ca.LEGAL_CENTER_DOCUMENTS:
        decision = ca.evaluate_access(path, cookie_header=header, environ=_PROD)
        assert decision.allowed is True, path
        assert decision.reason == "share_cookie"
        assert decision.is_share_viewer is True
    for path in (
        "/pitch-dashboard.html",
        "/business-plan.html",
        "/business-plan.he.html",
        "/investor-deck.html",
        "/reinsurer-deck.html",
        "/phins-customer-150k-one-pager.html",
        "/internal/phins-investor-business-plan.html",
        "/legal/not-on-the-hub.html",
        "/api/legal-docs/sign",
        "/api/legal-docs/verify",
        "/api/legal-docs/registry",
        "/api/business-plan/model",
        "/investor-docs/nba-law-legal-services-request-22nov2026.html",
        "/investor-docs/nba-law-legal-services-request-22nov2026.he.html",
        "/investor-docs/nba-law-legal-services-request-22nov2026.pdf",
        "/investor-docs/nba-law-legal-services-request-22nov2026.he.pdf",
        "/investor-docs/phins-unified-business-plan.pdf",
    ):
        decision = ca.evaluate_access(path, cookie_header=header, environ=_PROD)
        assert decision.allowed is False, path
    # The share cookie is not a staff credential.
    assert ca.verify_staff_unlock_cookie(cookie, _PROD) is None
    staff_jar = f"{ca.STAFF_UNLOCK_COOKIE_NAME}={cookie}"
    assert ca.evaluate_access("/pitch-dashboard.html", cookie_header=staff_jar, environ=_PROD).allowed is False


def test_a_single_instrument_share_does_not_grow_into_the_legal_center():
    cookie = ca.mint_share_cookie(share_id="shr_cap", path="/legal/cap-table.html", environ=_PROD)
    header = f"{ca.SHARE_COOKIE_NAME}={cookie}"
    assert ca.evaluate_access("/legal/cap-table.html", cookie_header=header, environ=_PROD).allowed is True
    for path in (ca.LEGAL_CENTER_PATH, "/legal/term-sheet.html", "/legal/nda.html"):
        assert ca.evaluate_access(path, cookie_header=header, environ=_PROD).allowed is False, path
    assert ca.share_covers(ca.LEGAL_CENTER_PATH, "/legal/cap-table.html") is True
    assert ca.share_covers("/legal/cap-table.html", ca.LEGAL_CENTER_PATH) is False
    assert ca.share_covers("/legal/cap-table.html", "/legal/term-sheet.html") is False
    assert ca.share_covers(ca.LEGAL_CENTER_PATH, "/pitch-dashboard.html") is False
    assert ca.share_covers("/pitch-dashboard.html", ca.LEGAL_CENTER_PATH) is False
    # The scopes that existed before are unchanged.
    assert ca.share_covers("/business-plan.html", "/business-plan.he.html") is True
    assert ca.share_covers("/investor-deck.he.html", "/investor-deck.html") is True
    assert ca.share_covers("/business-plan.html", "/investor-deck.html") is False


def test_legal_center_share_view_is_a_reading_copy_without_staff_links():
    import re

    hub = _static_text("corporate-legal-dashboard.html")
    # The stored page is the staff page: its three staff links are intact.
    for href in _STAFF_HREFS:
        assert href in hub
    assert hub.count("data-phins-staff-only>") == 3
    shared = ca.legal_center_share_html(ca.LEGAL_CENTER_PATH, hub, share_path=ca.LEGAL_CENTER_PATH)
    home = f' data-phins-share-home="{ca.LEGAL_CENTER_PATH}"'
    assert f'<html lang="en" data-phins-share-view="legal-center"{home}>' in shared
    for href in _STAFF_HREFS:
        assert href not in shared
    assert "Back to Admin" not in shared and "NDA Center" not in shared
    for path in ca.LEGAL_CENTER_DOCUMENTS:
        assert f'href="{path}"' in shared
    assert shared.count("Open to read →") == 15
    assert "Open &amp; sign" not in shared and "Open &amp; certify" not in shared
    assert "Signing is closed on this link" in shared
    # Figures and names on the hub are not rewritten.
    for kept in ("PHINS-grounded multi-year model", "Certificate of Incorporation", ">15<"):
        assert kept in shared
    # The reader gets the same banner the stored page has, less the staff links.
    def banner(html):
        return html[html.index('<div class="lc-banner">'):html.index('<div class="container">')]

    expected = re.sub(r"<a [^>]*data-phins-staff-only>.*?</a>", "", banner(hub))
    assert " ".join(banner(shared).split()) == " ".join(expected.split())
    assert banner(shared).count('<img src="/phins-logo.svg" alt="PHINS emblem">') == 1
    for path in ca.LEGAL_CENTER_DOCUMENTS:
        page = _static_text(path.lstrip("/"))
        marked = ca.legal_center_share_html(path, page, share_path=ca.LEGAL_CENTER_PATH)
        assert marked.replace(' data-phins-share-view="legal-center"' + home, "", 1) == page
        # A link to this one instrument, or a reader whose link is unknown,
        # gets the reading copy and no way back to a hub it does not open.
        for own in (path, "", "/pitch-dashboard.html", "/legal/not-on-the-hub.html"):
            single = ca.legal_center_share_html(path, page, share_path=own)
            assert "data-phins-share-home" not in single, (path, own)
            assert single.replace(' data-phins-share-view="legal-center"', "", 1) == page
    # A page that already carries a mark is refused, not trusted.
    for forged in ('<html data-phins-share-home="/corporate-legal-dashboard.html">',
                   '<html data-phins-share-view="legal-center">'):
        with pytest.raises(ValueError):
            ca.legal_center_share_html("/legal/nda.html", forged + "<body></body></html>", share_path="/legal/nda.html")
    # A page outside the legal center is returned as it is.
    assert ca.legal_center_share_html("/pitch-dashboard.html", "<html><a href='/admin.html'>x</a></html>") == (
        "<html><a href='/admin.html'>x</a></html>"
    )
    # Fail closed: an unmarked staff link, or a page that cannot be marked.
    with pytest.raises(ValueError):
        ca.legal_center_share_html(
            ca.LEGAL_CENTER_PATH, '<html lang="en"><a href="/admin.html">Admin</a></html>'
        )
    with pytest.raises(ValueError):
        ca.legal_center_share_html(ca.LEGAL_CENTER_PATH, "<body>no root element</body>")


def test_legal_document_script_closes_signing_on_a_shared_reading_copy():
    js = _static_text("legal/legal-docs.js")
    assert "getAttribute('data-phins-share-view') === 'legal-center'" in js
    assert "this._needsRegistryHydration = !!id && !SHARE_VIEW;" in js
    for guarded in ("commitSignature", "anchor", "voidSignatures", "verify"):
        body = js.split(f"LegalDoc.prototype.{guarded} = function", 1)[1].split("LegalDoc.prototype.", 1)[0]
        assert "if (SHARE_VIEW)" in body, guarded
    header = js.split("LegalDoc.prototype.buildHeader = function", 1)[1].split("LegalDoc.prototype.", 1)[0]
    assert "(SHARE_VIEW" in header
    assert header.index("(SHARE_VIEW") < header.index('href="/admin.html"')
    assert header.index("(SHARE_VIEW") < header.index('href="/pitch-dashboard.html"')
    # The return bar leads back to the hub, and the shared script that every
    # generated document inlines is left as it is.
    init = js.split("window.PhinsLegalDoc = {", 1)[1]
    assert "if (SHARE_VIEW_HOME) { window.location.href = SHARE_VIEW_HOME; return; }" in init
    assert "getAttribute('data-phins-share-home') === '/corporate-legal-dashboard.html'" in js
    # A reader whose link does not open the hub is not sent or linked there.
    assert "(SHARE_VIEW && !SHARE_VIEW_HOME\n        ? ''" in header
    assert js.count("window.location.href = SHARE_VIEW_HOME") == 1
    assert "legal-center" not in _static_text("phins-doc-return.js")
    # The reader gets the document at the full width of the letterhead frame.
    css = _static_text("legal/legal-docs.css")
    scope = 'html[data-phins-share-view="legal-center"]'
    assert scope + " .ld-shell { grid-template-columns: minmax(0, 1fr); }" in css
    assert scope + " .ld-doc-wrap { order: 1; }" in css
    assert scope + " .ld-controls { order: 2; position: static; max-height: none; }" in css
    assert ".ld-shell {\n  max-width: 1400px; margin: 0 auto; padding: 22px 18px 60px;\n" \
           "  display: grid; grid-template-columns: 340px 1fr;" in css


def test_share_service_legal_center_link_needs_a_holder_and_keeps_its_scope(share_store):
    from services.confidential_share_service import ShareError

    with pytest.raises(ShareError) as unnamed:
        share_store.create_share(path=ca.LEGAL_CENTER_PATH, password="counsel-open", max_uses=None)
    assert "adviser" in str(unnamed.value)
    created = share_store.create_share(
        path=ca.LEGAL_CENTER_PATH, password="counsel-open", max_uses=None, label="NBA Law — advisers",
    )
    assert created["path"] == ca.LEGAL_CENTER_PATH
    assert created["scope"] == ca.LEGAL_CENTER_PATH
    assert created["nda_required"] is False
    public, target = share_store.unlock(
        created["id"], "counsel-open", requested_path="/legal/founder-agreement.html"
    )
    assert target == ca.LEGAL_CENTER_PATH
    for path in (ca.LEGAL_CENTER_PATH,) + ca.LEGAL_CENTER_DOCUMENTS:
        assert share_store.share_is_active_for_path(created["id"], path) is True, path
    for path in ("/pitch-dashboard.html", "/business-plan.html", "/legal/not-on-the-hub.html",
                 "/investor-docs/nba-law-legal-services-request-22nov2026.pdf"):
        assert share_store.share_is_active_for_path(created["id"], path) is False, path
    with pytest.raises(ShareError):
        share_store.unlock(created["id"], "counsel-open", requested_path="/pitch-dashboard.html")
    single = share_store.create_share(path="/legal/cap-table.html", password="one-doc", max_uses=3)
    share_store.unlock(single["id"], "one-doc")
    assert share_store.share_is_active_for_path(single["id"], "/legal/cap-table.html") is True
    assert share_store.share_is_active_for_path(single["id"], ca.LEGAL_CENTER_PATH) is False
    assert share_store.share_is_active_for_path(single["id"], "/legal/term-sheet.html") is False
    with pytest.raises(ShareError):
        share_store.unlock(single["id"], "one-doc", requested_path=ca.LEGAL_CENTER_PATH)


def test_http_legal_center_link_for_advisers(gate_token, share_store, monkeypatch):
    """Staff mint the link; the adviser reads the hub and documents and nothing else."""
    monkeypatch.setenv("PHINS_ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)
    hub_url = f"{BASE_URL}{ca.LEGAL_CENTER_PATH}"

    anonymous = requests.get(hub_url, timeout=10, allow_redirects=False)
    assert anonymous.status_code == 401
    assert "Founder Agreement" not in anonymous.text

    unlock = requests.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": "admin123", "next": ca.LEGAL_CENTER_PATH},
        timeout=10,
    )
    assert unlock.status_code == 200, unlock.text
    admin = requests.Session()
    admin.headers["Authorization"] = f"Bearer {unlock.json()['token']}"
    admin.cookies.update(unlock.cookies)

    staff_view = admin.get(hub_url, timeout=10)
    assert staff_view.status_code == 200
    assert "data-phins-share-view" not in staff_view.text.split("<head>", 1)[0]
    for href in _STAFF_HREFS:
        assert href in staff_view.text

    unnamed = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={"path": ca.LEGAL_CENTER_PATH, "password": "counsel-open", "mode": "unlimited"},
        timeout=10,
    )
    assert unnamed.status_code == 400
    assert "adviser" in unnamed.json()["error"]
    create = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={
            "path": ca.LEGAL_CENTER_PATH,
            "password": "counsel-open",
            "mode": "unlimited",
            "label": "NBA Law — advisers",
            "access_window_seconds": 8 * 3600,
        },
        timeout=10,
    )
    assert create.status_code == 201, create.text
    share = create.json()["share"]
    assert share["scope"] == ca.LEGAL_CENTER_PATH
    assert share["share_url_path"] == f"{ca.LEGAL_CENTER_PATH}?share={share['id']}"
    assert "password" not in share

    gate = requests.get(hub_url, params={"share": share["id"]}, timeout=10, allow_redirects=False)
    assert gate.status_code == 401
    assert "share-unlock-form" in gate.text
    assert "Founder Agreement" not in gate.text

    adviser = requests.Session()
    wrong = adviser.post(
        f"{BASE_URL}/api/confidential/share-unlock",
        json={"share_id": share["id"], "password": "not-it", "path": ca.LEGAL_CENTER_PATH},
        timeout=10,
    )
    assert wrong.status_code == 401
    opened = adviser.post(
        f"{BASE_URL}/api/confidential/share-unlock",
        json={"share_id": share["id"], "password": "counsel-open", "path": ca.LEGAL_CENTER_PATH},
        timeout=10,
    )
    assert opened.status_code == 200, opened.text
    assert opened.json()["redirect_to"] == f"{ca.LEGAL_CENTER_PATH}?share={share['id']}"
    set_cookie = opened.headers.get("Set-Cookie", "")
    assert ca.SHARE_COOKIE_NAME in set_cookie
    assert ca.STAFF_UNLOCK_COOKIE_NAME not in set_cookie
    assert ca.ACCESS_COOKIE_NAME not in set_cookie

    hub = adviser.get(hub_url, timeout=10)
    assert hub.status_code == 200
    assert 'data-phins-share-view="legal-center"' in hub.text
    for href in _STAFF_HREFS:
        assert href not in hub.text
    assert hub.text.count("Open to read →") == 15
    assert hub.text.count('<div class="lc-banner">') == 1
    for path in ca.LEGAL_CENTER_DOCUMENTS:
        page = adviser.get(f"{BASE_URL}{path}", timeout=10)
        assert page.status_code == 200, path
        assert 'data-phins-share-view="legal-center"' in page.text, path
        assert f'data-phins-share-home="{ca.LEGAL_CENTER_PATH}"' in page.text, path
        for href in _STAFF_HREFS:
            assert href not in page.text, path

    # Nothing else opens: other confidential pages, downloads, the signature
    # APIs, share management, and the admin API.
    for path in (
        "/pitch-dashboard.html",
        "/business-plan.html",
        "/investor-deck.html",
        "/internal/phins-investor-business-plan.html",
        "/investor-docs/nba-law-legal-services-request-22nov2026.html",
        "/investor-docs/nba-law-legal-services-request-22nov2026.he.pdf",
        "/investor-docs/phins-unified-business-plan.pdf",
    ):
        blocked = adviser.get(f"{BASE_URL}{path}", timeout=10, allow_redirects=False)
        assert blocked.status_code == 401, path
    registry = adviser.get(
        f"{BASE_URL}/api/legal-docs/registry", params={"doc_id": "LGL-NDA-ANY"}, timeout=10
    )
    assert registry.status_code == 401
    before = admin.get(f"{BASE_URL}/api/confidential/document-ledger", timeout=10).json()
    assert before["intact"] is True
    assert before["total"] >= 1  # the link itself was recorded as sent and opened
    signed = adviser.post(
        f"{BASE_URL}/api/legal-docs/sign",
        json={
            "docType": "founder-agreement",
            "docInstanceId": "LGL-FOUNDER-AGREEMENT-ADVISER",
            "role": "Founder",
            "signerName": "Adviser",
            "documentHash": "b" * 64,
        },
        timeout=10,
    )
    assert signed.status_code == 401
    verify = adviser.post(
        f"{BASE_URL}/api/legal-docs/verify",
        json={"docInstanceId": "LGL-FOUNDER-AGREEMENT-ADVISER", "documentHash": "b" * 64},
        timeout=10,
    )
    assert verify.status_code == 401
    after_registry = admin.get(
        f"{BASE_URL}/api/legal-docs/registry", params={"doc_id": "LGL-FOUNDER-AGREEMENT-ADVISER"}, timeout=10
    )
    assert after_registry.status_code == 200
    assert after_registry.json()["total"] == 0
    # The refused calls wrote nothing: the use ledger is the same chain.
    after = admin.get(f"{BASE_URL}/api/confidential/document-ledger", timeout=10).json()
    assert after["intact"] is True
    assert after["total"] == before["total"]
    assert after["items"] == before["items"]
    assert adviser.get(f"{BASE_URL}/api/confidential/shares", timeout=10).status_code == 401
    assert adviser.get(f"{BASE_URL}/api/confidential/signed-documents", timeout=10).status_code == 401
    assert adviser.get(f"{BASE_URL}/api/admin/wallet-withdrawals", timeout=10).status_code == 401
    assert adviser.get(f"{BASE_URL}/api/admin/cashflow/monitoring", timeout=10).status_code == 403
    # The share cookie is not a session: outside its scope the adviser is
    # answered exactly as a visitor who holds no cookie at all.
    for path in (
        "/api/admin/customers",
        "/api/admin/wallet-withdrawals",
        "/api/admin/cashflow/monitoring",
        "/api/admin/cashflow/unified-report",
        "/api/access/surface",
        "/admin.html",
        "/customer-management.html",
    ):
        with_link = adviser.get(f"{BASE_URL}{path}", timeout=10, allow_redirects=False)
        without = requests.get(f"{BASE_URL}{path}", timeout=10, allow_redirects=False)
        assert with_link.status_code == without.status_code, path
        assert with_link.content == without.content, path

    # Revoking the link closes the hub and the documents for that reader.
    revoke = admin.delete(f"{BASE_URL}/api/confidential/shares/{share['id']}", timeout=10)
    assert revoke.status_code == 200, revoke.text
    assert adviser.get(hub_url, timeout=10, allow_redirects=False).status_code == 401
    assert adviser.get(f"{BASE_URL}/legal/term-sheet.html", timeout=10, allow_redirects=False).status_code == 401


# ---------------------------------------------------------------------------
# The gate reads a path the way the file server resolves it
# ---------------------------------------------------------------------------

# Spellings the static handler resolves to the same file as the plain URL.
_OTHER_SPELLINGS = (
    "{path}/",
    "{path}//",
    "{path}/.",
    "/.{path}",
    "/.//{name}",
    "/x/..{path}",
    "//{name}",
    "/.\\{name}",
)


def _spellings(path):
    return [form.format(path=path, name=path.lstrip("/")) for form in _OTHER_SPELLINGS]


def _raw_get(path, headers=None):
    """GET ``path`` exactly as written: ``requests`` would tidy dot segments away."""
    import http.client
    from urllib.parse import urlsplit

    target = urlsplit(BASE_URL)
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=15)
    try:
        conn.putrequest("GET", path)
        for name, value in (headers or {}).items():
            conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "path",
    [
        "/pitch-dashboard.html",
        "/business-plan.html",
        "/corporate-legal-dashboard.html",
        "/legal/cap-table.html",
        "/internal/phins-investor-business-plan.html",
        "/investor-docs/phins-unified-business-plan.pdf",
        "/api/legal-docs/registry",
        "/api/business-plan/model",
    ],
)
def test_another_spelling_of_a_confidential_path_is_still_confidential(path):
    assert ca.is_confidential_path(path) is True
    for spelled in _spellings(path):
        assert ca.normalize_request_path(spelled) == path, spelled
        assert ca.is_confidential_path(spelled) is True, spelled
        assert ca.is_downloadable_document(spelled) is ca.is_downloadable_document(path), spelled
        denied = ca.evaluate_access(spelled, environ=_PROD)
        assert denied.allowed is False and denied.confidential is True, spelled


def test_path_spelling_does_not_gate_a_public_page_or_widen_a_share():
    for path in ("/join.html", "/index.html", "/legal/legal-docs.js", "/legal/legal-docs.css"):
        for spelled in [path] + _spellings(path):
            assert ca.is_confidential_path(spelled) is False, spelled
    assert ca.normalize_request_path("") == ""
    assert ca.normalize_request_path("/") == "/"
    assert ca.normalize_request_path("/Legal/Cap-Table.html?share=x#top") == "/legal/cap-table.html"
    # A path cannot climb out of the legal center into another document.
    cookie = ca.mint_share_cookie(share_id="shr_legal", path=ca.LEGAL_CENTER_PATH, environ=_PROD)
    header = f"{ca.SHARE_COOKIE_NAME}={cookie}"
    for climbed in (
        "/corporate-legal-dashboard.html/../pitch-dashboard.html",
        "/corporate-legal-dashboard.html/../business-plan.html",
        "/legal/../pitch-dashboard.html",
        "/legal/cap-table.html/../../pitch-dashboard.html",
        "/legal/cap-table.html/../../investor-docs/phins-unified-business-plan.pdf",
        "/legal/cap-table.html/../not-on-the-hub.html",
        "/legal/./../internal/phins-investor-business-plan.html",
        "/legal/cap-table.html/../../api/legal-docs/sign",
    ):
        assert ca.share_covers(ca.LEGAL_CENTER_PATH, climbed) is False, climbed
        assert ca.evaluate_access(climbed, cookie_header=header, environ=_PROD).allowed is False, climbed
    # A download stays a download however it is spelled, so no share opens it.
    pdf = "/investor-docs/nba-law-legal-services-request-22nov2026.pdf"
    for spelled in _spellings(pdf):
        assert ca.is_downloadable_document(spelled) is True, spelled
        assert ca.evaluate_access(spelled, cookie_header=header, environ=_PROD).allowed is False, spelled


def test_legal_center_share_view_refuses_what_it_cannot_remove_whole():
    page = '<html lang="en"><body>{body}</body></html>'
    refused = (
        # An element that holds another of its own kind would leave its tail.
        '<div data-phins-staff-only><div>inner</div><p>Staff note</p></div>',
        # A mark on a tag the filter does not remove.
        '<nav data-phins-staff-only><span>Staff</span></nav>',
        # Links to a staff dashboard that carry no mark.
        '<a href=/admin.html>Admin</a>',
        "<a href='/pitch-dashboard.html#investor-documents-section'>Documents</a>",
        '<a href="admin-media.html">Media</a>',
        '<a href="./nda-dashboard.html">NDA</a>',
        '<a href="/x/../admin.html">Admin</a>',
        '<a href="https://www.phins.ai/admin.html">Admin</a>',
        '<a href="//phins.ai/pitch-dashboard.html">Pitch</a>',
        '<a HREF = "/Admin.html">Admin</a>',
    )
    for body in refused:
        with pytest.raises(ValueError):
            ca.legal_center_share_html(ca.LEGAL_CENTER_PATH, page.format(body=body))
    # From an instrument, one level up is the site root.
    with pytest.raises(ValueError):
        ca.legal_center_share_html("/legal/nda.html", page.format(body='<a href="../admin.html">Admin</a>'))
    kept = (
        '<a href="/legal/nda.html">NDA</a>',
        '<a href="/privacy-policy.html">Privacy</a>',
        '<a href="https://example.com/admin.html">Another site</a>',
        '<a href="mailto:admin@phins.ai">Write</a>',
        '<span data-phins-staff-only>Staff</span><p>Reader</p>',
    )
    for body in kept:
        shared = ca.legal_center_share_html(ca.LEGAL_CENTER_PATH, page.format(body=body))
        assert 'data-phins-share-view="legal-center"' in shared
        assert "data-phins-staff-only" not in shared
    assert "<p>Reader</p>" in ca.legal_center_share_html(ca.LEGAL_CENTER_PATH, page.format(body=kept[-1]))


_DECK_READER_BAR = (
    '<a id="deck-lang" href="/investor-deck.he.html">עברית</a>'
    '<button type="button" id="deck-prev">Previous</button>'
    '<button type="button" id="deck-next">Next</button>'
    '<button type="button" id="deck-full">Present</button>'
)


def test_investor_deck_share_view_keeps_only_the_reader_controls():
    """The page an addressed deck link opens: language, Previous, Next, Present."""
    source = _static_text("investor-deck.html")
    # A block whose own rule sets display is still closed by ``hidden``.
    assert "[hidden] { display: none !important; }" in source
    markup = source.split("<body>", 1)[1].split("<script", 1)[0]
    assert markup.count("data-phins-staff-only") == 4
    assert sorted(ca.INVESTOR_DECK_READER_CONTROLS) == ["deck-full", "deck-lang", "deck-next", "deck-prev"]
    for path in ca.INVESTOR_DECK_PAGES:
        shared = ca.investor_deck_share_html(path, source)
        assert shared.count('data-phins-share-view="investor-deck"') == 1
        assert '<html lang="en" data-phins-share-view="investor-deck">' in shared
        assert sorted(ca._reader_control_ids(shared)) == sorted(ca.INVESTOR_DECK_READER_CONTROLS)
        kept = shared.split("<body>", 1)[1].split("<script", 1)[0]
        for gone in (
            "deck-mode", "deck-assign", "deck-videos", "deck-combine", "deck-clear", "deck-upload",
            "deck-refresh", "deck-watermark-images", "deck-watermark-set", "deck-watermark-clear",
            "deck-theme-input", "deck-gradient", "deck-wash", "deck-embed-image", "deck-chrome-save",
            "deck-chrome-clear", "deck-scenes", "deck-note", "<select", "<input", "<label", "<fieldset",
            "data-phins-staff", "pitch-dashboard",
        ):
            assert gone not in kept, (path, gone)
        # The slide, its navigation, and the page script are the stored ones.
        for stays in ('id="deck-stage"', 'id="deck-dots"', 'id="deck-pos"', 'id="deck-warn"',
                      'id="deck-status"', '<a class="deck-brand">'):
            assert stays in kept, (path, stays)
        assert shared.split("<script>", 1)[1] == source.split("<script>", 1)[1]
        assert shared.split("<body>", 1)[0].replace(
            ' data-phins-share-view="investor-deck"', "", 1
        ) == source.split("<body>", 1)[0]
        # A page that is already marked is not marked again.
        with pytest.raises(ValueError):
            ca.investor_deck_share_html(path, shared)
    # Any other page is returned as it is.
    assert ca.investor_deck_share_html("/reinsurer-deck.html", source) == source
    assert ca.investor_deck_share_html("/pitch-dashboard.html", "<p>x</p>") == "<p>x</p>"


def test_investor_deck_share_view_refuses_a_control_it_was_not_given():
    page = '<html lang="en"><head></head><body>{body}<script>var a = 1;</script></body></html>'
    shared = ca.investor_deck_share_html("/investor-deck.html", page.format(body=_DECK_READER_BAR))
    assert 'data-phins-share-view="investor-deck"' in shared
    kept = (
        '<span data-phins-staff-only><label>Combine video<select id="deck-mode"></select></label></span>',
        '<section id="deck-assign" data-phins-staff-only><div><input id="deck-upload" type="file"></div></section>',
        '<a class="deck-brand" data-phins-staff-link href="/pitch-dashboard.html#unified-business-plan-card">PHINS</a>',
        '<a class="deck-brand">PHINS</a>',
        '<div id="deck-dots"></div>',
    )
    for body in kept:
        shared = ca.investor_deck_share_html("/investor-deck.he.html", page.format(body=_DECK_READER_BAR + body))
        assert "data-phins-staff" not in shared and "pitch-dashboard" not in shared
        assert "deck-mode" not in shared and "deck-upload" not in shared
    refused = (
        # An editing control with no staff-only mark.
        _DECK_READER_BAR + '<select id="deck-mode"><option>Library video</option></select>',
        _DECK_READER_BAR + '<button type="button" id="deck-combine">Combine with this slide</button>',
        _DECK_READER_BAR + '<input id="deck-upload" type="file">',
        _DECK_READER_BAR + "<button type=button>Unnamed</button>",
        _DECK_READER_BAR + "<label>Slide theme</label>",
        _DECK_READER_BAR + '<a href="/media-library.html">Library</a>',
        # A staff link with no mark, and a staff-only block that would leave its tail.
        _DECK_READER_BAR + '<a id="deck-home" href="/pitch-dashboard.html">Pitch</a>',
        _DECK_READER_BAR + '<div data-phins-staff-only><div>inner</div><button id="deck-clear">x</button></div>',
        _DECK_READER_BAR + '<nav data-phins-staff-only><button id="deck-clear">x</button></nav>',
        # A reader control that is missing or repeated.
        _DECK_READER_BAR.replace('<button type="button" id="deck-full">Present</button>', ""),
        _DECK_READER_BAR + '<button type="button" id="deck-next">Next</button>',
        # A staff address on a reader control.
        _DECK_READER_BAR.replace('href="/investor-deck.he.html"', 'href="/admin-media.html#investor-deck"'),
    )
    for body in refused:
        with pytest.raises(ValueError):
            ca.investor_deck_share_html("/investor-deck.html", page.format(body=body))
    with pytest.raises(ValueError):
        ca.investor_deck_share_html("/investor-deck.html", "<body>" + _DECK_READER_BAR + "</body>")
    with pytest.raises(ValueError):
        ca.investor_deck_share_html("/investor-deck.html", '<html lang="en"><p>no body</p></html>')
    # A block the page script fills with the editor is refused when it has no mark.
    for block in ca.INVESTOR_DECK_STAFF_BLOCKS:
        with pytest.raises(ValueError):
            ca.investor_deck_share_html(
                "/investor-deck.html", page.format(body=_DECK_READER_BAR + f'<section id="{block}"></section>')
            )


_REINSURER_READER_BAR = _DECK_READER_BAR.replace("/investor-deck.he.html", "/reinsurer-deck.he.html")


def test_reinsurer_deck_share_view_keeps_only_the_reader_controls():
    """The Swiss Re Israel meeting deck as an addressed link opens it."""
    source = _static_text("reinsurer-deck.html")
    assert "[hidden] { display: none !important; }" in source
    markup = source.split("<body>", 1)[1].split("<script", 1)[0]
    assert markup.count("data-phins-staff-only") == 7
    assert markup.count("data-phins-staff-link") == 1
    # The page script names neither mark, so the reading copy carries none.
    script = source.split("<script>", 1)[1]
    assert "data-phins-staff" not in script
    assert ca.REINSURER_DECK_READER_CONTROLS == ca.INVESTOR_DECK_READER_CONTROLS
    for path in ca.REINSURER_DECK_PAGES:
        shared = ca.reinsurer_deck_share_html(path, source)
        assert ca.deck_share_html(path, source) == shared
        assert shared.count('data-phins-share-view="reinsurer-deck"') == 1
        assert '<html lang="en" data-phins-share-view="reinsurer-deck">' in shared
        assert sorted(ca._reader_control_ids(shared)) == sorted(ca.REINSURER_DECK_READER_CONTROLS)
        kept = shared.split("<body>", 1)[1].split("<script", 1)[0]
        for gone in (
            "deck-mode", "deck-sheet", "deck-factors", "deck-script", "deck-lab", 'id="deck-note"',
            "<select", "<input", "<label", "<fieldset", "data-phins-staff", "pitch-dashboard",
            "Script sheet", "Filmed scenes", "15-second scene",
        ):
            assert gone not in kept, (path, gone)
        for stays in ('id="deck-stage"', 'id="deck-dots"', 'id="deck-pos"', 'id="deck-warn"',
                      'id="deck-meeting"', 'id="deck-status"', 'id="deck-reader-note"',
                      '<a class="deck-brand">'):
            assert stays in kept, (path, stays)
        # The lab script is not on the reading copy until the page asks for it,
        # and the page asks only for a reader who may film.
        assert '<script src="/investor-deck-lab.js"' not in shared
        # The slides and the page script are the stored ones.
        assert shared.split("<script>", 1)[1] == script
        assert shared.split("<body>", 1)[0].replace(
            ' data-phins-share-view="reinsurer-deck"', "", 1
        ) == source.split("<body>", 1)[0]
        with pytest.raises(ValueError):
            ca.reinsurer_deck_share_html(path, shared)
    # Any other page is returned as it is, and each deck keeps its own mark.
    assert ca.reinsurer_deck_share_html("/investor-deck.html", source) == source
    assert ca.reinsurer_deck_share_html("/pitch-dashboard.html", "<p>x</p>") == "<p>x</p>"
    assert ca.deck_share_html("/pitch-dashboard.html", "<p>x</p>") == "<p>x</p>"
    investor = _static_text("investor-deck.html")
    assert ca.deck_share_html("/investor-deck.he.html", investor) == ca.investor_deck_share_html(
        "/investor-deck.he.html", investor
    )


def test_reinsurer_deck_share_view_refuses_a_control_it_was_not_given():
    page = '<html lang="en"><head></head><body>{body}<script>var a = 1;</script></body></html>'
    bar = _REINSURER_READER_BAR
    kept = (
        '<div data-phins-staff-only><label><span id="deck-mode-label">Film</span>'
        '<select id="deck-mode"></select></label></div>',
        '<button type="button" id="deck-sheet-toggle" data-phins-staff-only>Script sheet</button>',
        '<section id="deck-factors" hidden data-phins-staff-only></section>',
        '<a class="deck-brand" data-phins-staff-link href="/pitch-dashboard.html#swissre-israel-meeting-16dec2026">PHINS</a>',
        '<div id="deck-meeting" hidden></div><div id="deck-dots"></div>',
    )
    for body in kept:
        shared = ca.reinsurer_deck_share_html("/reinsurer-deck.he.html", page.format(body=bar + body))
        assert 'data-phins-share-view="reinsurer-deck"' in shared
        assert "data-phins-staff" not in shared and "pitch-dashboard" not in shared
        assert "deck-mode" not in shared and "deck-sheet-toggle" not in shared and "deck-factors" not in shared
    refused = [
        # An editing control with no staff-only mark.
        bar + '<select id="deck-mode"><option>Slides only</option></select>',
        bar + '<button type="button" id="deck-sheet-toggle">Script sheet</button>',
        bar + '<input id="factor-cession_rate" type="range">',
        bar + "<button type=button>Unnamed</button>",
        # A staff link with no mark, and a staff-only block that would leave its tail.
        bar + '<a id="deck-home" href="/pitch-dashboard.html#swissre-israel-meeting-16dec2026">Pitch</a>',
        bar + '<a class="deck-brand" href="/admin-media.html#reinsurer-deck">Lab</a>',
        bar + '<section data-phins-staff-only><section>inner</section><button id="deck-sheet-film">x</button></section>',
        # A reader control that is missing or repeated.
        bar.replace('<button type="button" id="deck-prev">Previous</button>', ""),
        bar + '<a id="deck-lang" href="/reinsurer-deck.html">English</a>',
    ]
    # A block the page script fills (factor sliders, script, sheet, lab) with no mark.
    refused += [bar + f'<section id="{block}"></section>' for block in ca.REINSURER_DECK_STAFF_BLOCKS]
    for body in refused:
        with pytest.raises(ValueError):
            ca.reinsurer_deck_share_html("/reinsurer-deck.html", page.format(body=body))
    with pytest.raises(ValueError):
        ca.reinsurer_deck_share_html("/reinsurer-deck.html", "<body>" + bar + "</body>")


# Marker bytes that are in the file and not on the gate page.
_PLAIN_FILES = {
    "/pitch-dashboard.html": b'id="investor-documents-section"',
    "/legal/cap-table.html": b"/legal/legal-docs.js",
    "/investor-docs/phins-unified-business-plan.pdf": b"%PDF-",
}


def test_http_another_spelling_does_not_open_a_confidential_file(gate_token):
    """A trailing slash or dot segment names the same file and meets the same gate."""
    for path, marker in _PLAIN_FILES.items():
        status, body = _raw_get(path)
        assert status == 401 and marker not in body, path
        for spelled in _spellings(path):
            status, body = _raw_get(spelled)
            assert status in (401, 404), (spelled, status)
            assert marker not in body, spelled
        # Leaving the static root and coming back in is the same file again.
        status, body = _raw_get("/x/../../static" + path)
        assert status in (401, 404), (path, status)
        assert marker not in body, path
    # Public pages and the shared legal assets answer as they did.
    for path in ("/join.html", "/join.html/", "/./join.html", "/legal/legal-docs.js", "/"):
        assert _raw_get(path)[0] == 200, path


def test_http_a_confidential_file_is_served_only_at_its_own_url(gate_token):
    """A reader the gate admits cannot step around a filter keyed on the URL."""
    holder = {"Cookie": f"{ca.ACCESS_COOKIE_NAME}={ca.cookie_value_for_token(TOKEN)}"}
    for path in ("/pitch-dashboard.html", "/legal/cap-table.html"):
        marker = _PLAIN_FILES[path]
        status, body = _raw_get(path, holder)
        assert status == 200 and marker in body, path
        for spelled in _spellings(path) + ["/x/../../static" + path]:
            status, body = _raw_get(spelled, holder)
            if spelled.startswith("//"):
                # The HTTP server reads leading slashes as one before any
                # handler runs, so this one is the plain URL to the gate too.
                assert status == 200, spelled
                continue
            assert status in (401, 404), (spelled, status)
            assert marker not in body, spelled
    # The Hebrew deck pages are served from the one deck file, as before.
    for alias in ("/investor-deck.he.html", "/reinsurer-deck.he.html"):
        assert _raw_get(alias)[0] == 401, alias
        assert _raw_get(alias, holder)[0] == 200, alias


def test_http_single_instrument_link_is_not_offered_the_hub(gate_token, share_store, monkeypatch):
    """A link to one instrument reads that instrument and is not led to a closed hub."""
    monkeypatch.setenv("PHINS_ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)
    unlock = requests.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": "admin123", "next": "/pitch-dashboard.html"},
        timeout=10,
    )
    assert unlock.status_code == 200, unlock.text
    admin = requests.Session()
    admin.headers["Authorization"] = f"Bearer {unlock.json()['token']}"
    admin.cookies.update(unlock.cookies)
    create = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={"path": "/legal/cap-table.html", "password": "one-doc-open", "mode": "multi", "max_uses": 3},
        timeout=10,
    )
    assert create.status_code == 201, create.text
    share = create.json()["share"]
    reader = requests.Session()
    opened = reader.post(
        f"{BASE_URL}/api/confidential/share-unlock",
        json={"share_id": share["id"], "password": "one-doc-open", "path": "/legal/cap-table.html"},
        timeout=10,
    )
    assert opened.status_code == 200, opened.text
    page = reader.get(f"{BASE_URL}/legal/cap-table.html", timeout=10, allow_redirects=False)
    assert page.status_code == 200
    root = page.text.split("<head>", 1)[0]
    assert 'data-phins-share-view="legal-center"' in root
    assert "data-phins-share-home" not in page.text
    for closed in (ca.LEGAL_CENTER_PATH, "/legal/term-sheet.html", "/pitch-dashboard.html"):
        assert reader.get(f"{BASE_URL}{closed}", timeout=10, allow_redirects=False).status_code == 401, closed


def test_http_platform_one_pager_opens_only_on_its_own_link(gate_token, share_store, monkeypatch):
    """The investor one-pager is closed to a visitor; a link opens one HTML edition."""
    monkeypatch.setenv("PHINS_ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET_KEY", SECRET)
    monkeypatch.setenv("PHINS_CONFIDENTIAL_ACCESS_TOKEN", TOKEN)
    en = "/investor-docs/phins-platform-one-pager.html"
    he = "/investor-docs/phins-platform-one-pager.he.html"
    assert {en, he} < set(ca.PLATFORM_ONE_PAGER_FILES) and len(ca.PLATFORM_ONE_PAGER_FILES) == 6
    for path in ca.PLATFORM_ONE_PAGER_FILES:
        closed = requests.get(f"{BASE_URL}{path}", timeout=10, allow_redirects=False)
        assert closed.status_code == 401, path
        assert "The elements of the platform" not in closed.text, path
        assert "מרכיבי הפלטפורמה" not in closed.text, path
    unlock = requests.post(
        f"{BASE_URL}/api/confidential/admin-unlock",
        json={"username": "admin", "password": "admin123", "next": "/pitch-dashboard.html"},
        timeout=10,
    )
    assert unlock.status_code == 200, unlock.text
    admin = requests.Session()
    admin.headers["Authorization"] = f"Bearer {unlock.json()['token']}"
    admin.cookies.update(unlock.cookies)
    for path in ca.PLATFORM_ONE_PAGER_FILES:
        assert admin.get(f"{BASE_URL}{path}", timeout=10, allow_redirects=False).status_code == 200, path
    refused = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={"path": "/investor-docs/phins-platform-one-pager.pdf", "password": "one-pager-open", "mode": "single"},
        timeout=10,
    )
    assert refused.status_code == 400, refused.text
    create = admin.post(
        f"{BASE_URL}/api/confidential/shares",
        json={"path": en, "password": "one-pager-open", "mode": "multi", "max_uses": 3,
              "label": "Prospective investor"},
        timeout=10,
    )
    assert create.status_code == 201, create.text
    share = create.json()["share"]
    assert share["path"] == en and share["nda_required"] is False
    reader = requests.Session()
    opened = reader.post(
        f"{BASE_URL}/api/confidential/share-unlock",
        json={"share_id": share["id"], "password": "one-pager-open", "path": en},
        timeout=10,
    )
    assert opened.status_code == 200, opened.text
    page = reader.get(f"{BASE_URL}{en}", timeout=10, allow_redirects=False)
    assert page.status_code == 200
    assert "The elements of the platform" in page.text and "phins-doc-banner" in page.text
    for closed in (he, "/investor-docs/phins-platform-one-pager.pdf",
                   "/investor-docs/phins-platform-one-pager.md", "/pitch-dashboard.html",
                   "/business-plan.html"):
        assert reader.get(f"{BASE_URL}{closed}", timeout=10, allow_redirects=False).status_code == 401, closed
