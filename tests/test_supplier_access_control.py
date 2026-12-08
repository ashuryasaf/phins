"""
Supplier access control tests
=============================

Validates that supplier-scoped endpoints do not leak cross-supplier data.

This specifically guards against the common failure mode where suppliers are not
present in the `USERS` dict (staff users), so endpoint logic must use the session's
embedded role to scope correctly.
"""

import json
import os
import shutil
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime
from http.server import HTTPServer
from urllib.request import urlopen, Request
from urllib.error import HTTPError

import pytest

from security import auth_tokens
import web_portal.server as portal


class ServerThread(threading.Thread):
    def __init__(self, port: int):
        super().__init__(daemon=True)
        self.port = port
        self.httpd = HTTPServer(("127.0.0.1", port), portal.PortalHandler)

    def run(self):
        self.httpd.serve_forever()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _post(url: str, payload: dict, token: str | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode("utf-8")
    req = Request(url, data=data, headers=headers)
    with urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.status


def _get(url: str, token: str | None = None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, headers=headers)
    with urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.status


def _reset_supplier_state():
    # Keep dict objects but clear contents (service keeps references).
    with portal.STATE_LOCK:
        portal.SUPPLIERS.clear()
        portal.SUPPLIER_OFFERS.clear()
        portal.SESSIONS.clear()


def test_supplier_login_stores_jti_for_revocation(monkeypatch):
    _reset_supplier_state()

    monkeypatch.setenv("SESSION_SECRET_KEY", "s" * 48)
    auth_tokens.set_secret_provider_for_tests(None)

    port = 8162
    srv = ServerThread(port)
    srv.start()
    time.sleep(0.5)
    base = f"http://127.0.0.1:{port}"

    try:
        reg, status = _post(
            f"{base}/api/supplier/register",
            {
                "company_name": "Supplier JTI",
                "contact_email": "supplier-jti@example.com",
                "contact_name": "Supplier JTI Contact",
                "supplier_type": "delivery",
                "password": "SupJtiPass123!",
            },
        )
        assert status == 200
        supplier_id = reg.get("supplier_id") or reg.get("id")
        assert supplier_id

        admin_login, status = _post(
            f"{base}/api/login",
            {"username": "admin", "password": "admin123"},
        )
        assert status == 200
        admin_token = admin_login["token"]

        _, status = _post(
            f"{base}/api/admin/suppliers/{supplier_id}/approve",
            {"notes": "test approve"},
            token=admin_token,
        )
        assert status == 200

        supplier_login, status = _post(
            f"{base}/api/supplier/login",
            {"email": "supplier-jti@example.com", "password": "SupJtiPass123!"},
        )
        assert status == 200
        token = supplier_login["token"]

        with portal.STATE_LOCK:
            session = portal.SESSIONS[token]

        claims = auth_tokens.verify_v2_token(token)
        assert claims is not None
        assert session["jti"] == claims.jti
        assert int(datetime.fromisoformat(session["expires"]).timestamp()) == int(claims.expires_at)
    finally:
        srv.stop()


def test_supplier_offer_isolation_list_upsert_delete():
    _reset_supplier_state()

    port = 8160
    srv = ServerThread(port)
    srv.start()
    time.sleep(0.5)
    base = f"http://127.0.0.1:{port}"

    try:
        # Admin login via legacy password (enabled in PHINS_TEST_MODE).
        admin_login, status = _post(
            f"{base}/api/login",
            {"username": "admin", "password": "admin123"},
        )
        assert status == 200
        admin_token = admin_login["token"]

        # Register two suppliers
        s1_reg, status = _post(
            f"{base}/api/supplier/register",
            {
                "company_name": "Supplier One",
                "contact_email": "supplier1@example.com",
                "contact_name": "Supplier One Contact",
                "supplier_type": "delivery",
                "password": "SupOnePass123!",
            },
        )
        assert status == 200
        supplier1_id = s1_reg.get("supplier_id") or s1_reg.get("id")
        assert supplier1_id

        s2_reg, status = _post(
            f"{base}/api/supplier/register",
            {
                "company_name": "Supplier Two",
                "contact_email": "supplier2@example.com",
                "contact_name": "Supplier Two Contact",
                "supplier_type": "delivery",
                "password": "SupTwoPass123!",
            },
        )
        assert status == 200
        supplier2_id = s2_reg.get("supplier_id") or s2_reg.get("id")
        assert supplier2_id

        # Approve both suppliers
        _, status = _post(
            f"{base}/api/admin/suppliers/{supplier1_id}/approve",
            {"notes": "test approve"},
            token=admin_token,
        )
        assert status == 200
        _, status = _post(
            f"{base}/api/admin/suppliers/{supplier2_id}/approve",
            {"notes": "test approve"},
            token=admin_token,
        )
        assert status == 200

        # Supplier logins
        s1_login, status = _post(
            f"{base}/api/supplier/login",
            {"email": "supplier1@example.com", "password": "SupOnePass123!"},
        )
        assert status == 200
        s1_token = s1_login["token"]

        s2_login, status = _post(
            f"{base}/api/supplier/login",
            {"email": "supplier2@example.com", "password": "SupTwoPass123!"},
        )
        assert status == 200
        s2_token = s2_login["token"]

        # Create one offer each (supplier-scoped; supplier must not set supplier_id arbitrarily)
        r, status = _post(
            f"{base}/api/supplier/offers/upsert",
            {"category": "delivery", "name": "S1 Delivery", "price": 10.0},
            token=s1_token,
        )
        assert status in (200, 201)
        offer1_id = r["id"]

        r, status = _post(
            f"{base}/api/supplier/offers/upsert",
            {"category": "delivery", "name": "S2 Delivery", "price": 12.0},
            token=s2_token,
        )
        assert status in (200, 201)
        offer2_id = r["id"]

        # Supplier1 must see only their own offers
        s1_offers, status = _get(f"{base}/api/supplier/offers", token=s1_token)
        assert status == 200
        items1 = s1_offers.get("items", [])
        assert {o.get("id") for o in items1} == {offer1_id}
        assert all(o.get("supplier_id") == supplier1_id for o in items1)

        # Supplier2 must see only their own offers
        s2_offers, status = _get(f"{base}/api/supplier/offers", token=s2_token)
        assert status == 200
        items2 = s2_offers.get("items", [])
        assert {o.get("id") for o in items2} == {offer2_id}
        assert all(o.get("supplier_id") == supplier2_id for o in items2)

        # Supplier1 must NOT be able to delete supplier2's offer
        try:
            _post(
                f"{base}/api/supplier/offers/delete",
                {"id": offer2_id},
                token=s1_token,
            )
            assert False, "Expected HTTPError(403) when deleting other supplier's offer"
        except HTTPError as e:
            assert e.code == 403

    finally:
        srv.stop()


@pytest.fixture
def storyboard_desk(monkeypatch):
    base = os.environ["TEST_BASE_URL"] + "/api/supplier/storyboards"
    portal._TEST_PORTS_INITIALIZED.add(int(os.environ["TEST_PORT"]))
    owner = "SUP-" + uuid.uuid4().hex[:12]
    other = owner + "-other"
    customer = "CUST-" + owner
    for sid, cid in [(owner, customer), (other, customer + "-other")]:
        monkeypatch.setitem(portal.SUPPLIERS, sid, {
            "id": sid, "customer_id": cid, "status": "approved", "portal_active": True,
        })
    def token(role, *, sid=owner, cid=customer):
        bearer = "phins_sb_" + uuid.uuid4().hex
        # A stateless supplier login carries its supplier id as username.
        monkeypatch.setitem(portal.SESSIONS, bearer, portal._stamp_session_payload({
            "role": role, "username": sid if role == "supplier" else role + "-reader",
            "customer_id": cid, "expires": "2099-01-01T00:00:00",
        }))
        return bearer

    def call(bearer=None, data=None, suffix=""):
        try:
            return (_get(base + suffix, bearer) if data is None else _post(base + suffix, data, bearer))
        except HTTPError as exc:
            body = json.loads(exc.read())
            assert "error" in body
            return body, exc.code

    return owner, other, token, call


def test_storyboard_desk_round_trip_is_private_and_never_posts_to_books(storyboard_desk):
    owner, other, token, call = storyboard_desk
    mine, theirs = token("supplier"), token("supplier", sid=other, cid=None)
    books = [portal.SUPPLIER_OFFERS, portal.SUPPLIER_ORDERS, portal.SUPPLY_CHAIN_LEDGER,
             portal.HEALTH_WALLETS, portal.PHINS_BALANCE_SHEET]
    before = deepcopy(books)
    draft = {"title": "ביקור בית", "scenes": [
        {"visual": "כניסת הצוות", "narration": "שלום", "seconds": 8},
        {"visual": "Introduce the service", "narration": "", "seconds": 10},
    ]}
    body, status = call(mine, draft)
    assert status == 201, body
    board = body["board"]
    assert board["supplier_id"] == owner and board["scenes"] == draft["scenes"]
    for role in ["customer", "agent"]:
        reader = token(role)
        view, status = call(reader)
        assert status == 200 and view["items"] == [board] and view["can_edit"] is False
        assert call(reader, draft)[1] == 403
        assert call(reader, {"id": board["id"], "revision": 1}, "/delete")[1] == 403
        assert call(token(role, cid="CUST-NO-DESK"))[1] == 403
    assert call()[1] == 401 and call(data=draft)[1] == 401
    for role in ["admin", "media", "underwriter"]:
        staff = token(role)
        assert call(staff)[1] == 403 and call(staff, draft)[1] == 403
    assert call(theirs)[0]["items"] == []
    assert call(theirs, suffix="?supplier_id=" + owner)[1] == 400
    edit = dict(draft, id=board["id"], revision=board["revision"], scenes=draft["scenes"][::-1])
    assert call(theirs, edit)[1] == 404
    assert call(theirs, {"id": board["id"], "revision": 1}, "/delete")[1] == 404
    edited, status = call(mine, edit)
    assert status == 200 and edited["board"]["revision"] == 2
    assert call(mine, edit)[1] == 409
    assert call(mine)[0]["items"][0]["scenes"] == draft["scenes"][::-1]
    assert call(mine, {"id": board["id"], "revision": 1}, "/delete")[1] == 409
    assert call(mine, {"id": board["id"], "revision": 2}, "/delete")[1] == 200
    assert call(mine)[0]["items"] == []
    assert before == books


def test_storyboard_validates_input_and_rechecks_approval(storyboard_desk):
    owner, _, token, call = storyboard_desk
    writer = token("supplier")
    scene = {"visual": "Show the service", "narration": "Welcome", "seconds": 5}
    draft = {"title": "Planning", "scenes": [scene]}
    for fields in ({"title": "  "}, {"title": "x"*121}, {"supplier_id": owner}, {"scenes": []},
                   {"scenes": [scene]*17}, {"scenes": [dict(scene, seconds=True)]},
                   {"scenes": [dict(scene, seconds=0)]}, {"scenes": [dict(scene, seconds=121)]},
                   {"scenes": [dict(scene, visual=None)]}, {"scenes": [dict(scene, narration="x"*1201)]},
                   {"scenes": [dict(scene, asset_id="admin-reference")]}, {"generate": True},
                   {"id": "not-an-id", "revision": 0}):
        assert call(writer, dict(draft, **fields))[1] == 400, fields
    assert call(writer)[0]["total"] == 0
    active = portal.SUPPLIERS[owner]
    for status, portal_active in [("suspended", True), ("approved", False), ("pending", False)]:
        active.update(status=status, portal_active=portal_active)
        assert call(writer)[1] == 403 and call(writer, draft)[1] == 403
        assert call(token("agent"))[1] == 403
    with pytest.raises(HTTPError) as err:
        _get(os.environ["TEST_BASE_URL"] + "/api/admin/media/storyboards", writer)
    assert err.value.code == 403


def test_storyboard_create_retry_cannot_duplicate_or_rewrite_a_draft(storyboard_desk):
    _, other, token, call = storyboard_desk
    me, them = token("supplier"), token("supplier", sid=other, cid=None)
    draft = {"create_key": uuid.uuid4().hex, "title": "Consultation",
             "scenes": [{"visual": "Explain the review", "seconds": 8}]}
    mine, status = call(me, draft)
    assert status == 201
    assert call(me, dict(draft, title="Replacement"))[1] == 409
    assert call(me)[0]["items"] == [mine["board"]]
    theirs, status = call(them, draft)
    assert status == 201 and theirs["board"]["id"] != mine["board"]["id"]


def test_storyboard_database_refusal_never_falls_back_to_memory(storyboard_desk, monkeypatch):
    _, _, token, call = storyboard_desk
    from database.manager import DatabaseManager
    monkeypatch.setattr(portal, "USE_DATABASE", True)
    def unavailable(self):
        raise RuntimeError("offline")
    monkeypatch.setattr(DatabaseManager, "session_scope", unavailable)
    writer = token("supplier")
    assert call(writer, {"title": "Unavailable", "scenes": [{"visual": "Hello", "seconds": 2}]})[1] == 503
    monkeypatch.setattr(portal, "USE_DATABASE", False)
    assert call(writer)[0]["items"] == []


def test_storyboard_browser_edits_reorders_and_reopens_a_hebrew_draft(storyboard_desk, monkeypatch):
    """Optional real-browser integration check; API tests do not depend on Chrome."""
    pw = pytest.importorskip("playwright.sync_api")
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chrome/Chromium not installed")
    _, _, token, call = storyboard_desk
    monkeypatch.setattr(portal, "MAX_REQUESTS_PER_MINUTE", 500)  # Multiple full navigations in one test.
    writer = token("supplier")
    url = os.environ["TEST_BASE_URL"] + "/supplier-portal.html?tab=storyboards&lang=he"
    with pw.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=chrome)
        try:
            page = browser.new_page()
            page.add_init_script(f"localStorage.setItem('phins_token', {json.dumps(writer)})")
            requests = []
            page.on("request", lambda req: requests.append(req.url))
            offers_url = url.split("?")[0]
            page.goto(offers_url + "?lang=he")
            pw.expect(page.locator('[data-tab="offers"]')).to_have_text("ההצעות שלי")
            pw.expect(page.locator("#mobile-nav")).to_contain_text("פורטל הספקים")
            page.evaluate("localStorage.setItem('phins_language','he')")
            page.goto(offers_url)
            pw.expect(page.get_by_role("heading", name="שולחן הספק", exact=True)).to_be_visible()
            page.goto(offers_url + "?lang=en")
            pw.expect(page.locator('[data-tab="offers"]')).to_have_text("My Offers")
            assert not any("/api/supplier/storyboards" in url for url in requests)
            page.goto(url)
            editor = page.locator("#supplier-storyboard-editor")
            pw.expect(editor).to_have_attribute("dir", "rtl")
            editor.get_by_label("שם לוח הסיפור").fill("סרטון שירות")
            editor.get_by_label("מה רואים בסצנה").fill("פתיחה")
            editor.get_by_role("button", name="English").click()
            pw.expect(editor.get_by_label("What the viewer sees")).to_have_value("פתיחה")
            assert call(writer)[0]["items"] == []
            editor.get_by_role("button", name="עברית").click()
            editor.get_by_role("button", name="הוספת סצנה").click()
            editor.get_by_label("מה רואים בסצנה").nth(1).fill("סיום")
            editor.get_by_role("button", name="הקדמה").nth(1).click()
            editor.get_by_role("button", name="שמירת טיוטה").click()
            pw.expect(editor.get_by_role("status")).to_have_text("הטיוטה נשמרה.")
            board = call(writer)[0]["items"][0]
            assert [s["visual"] for s in board["scenes"]] == ["סיום", "פתיחה"]
            page.reload()
            editor.get_by_role("button", name="English").click()
            pw.expect(editor).to_have_attribute("dir", "ltr")
            pw.expect(editor.get_by_label("Storyboard title")).to_have_value("סרטון שירות")
            pw.expect(editor.get_by_label("What the viewer sees").first).to_have_value("סיום")
            page.goto(url.replace("&lang=he", ""))
            pw.expect(editor).to_have_attribute("dir", "ltr")
            pw.expect(editor.get_by_label("Storyboard title")).to_have_value("סרטון שירות")
            assert call(writer, {"id": board["id"], "revision": 1}, "/delete")[1] == 200
        finally:
            browser.close()


def test_storyboard_repository_reopens_and_refuses_a_broken_seal(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from database.models import AgentArtifact, Supplier
    from database.repositories.supplier_repository import SupplierRepository

    url = f"sqlite:///{tmp_path / 'drafts.sqlite'}"
    engine = create_engine(url)
    bid = "SSB-" + uuid.uuid4().hex
    board = {"id": bid, "supplier_id": "SUP-A", "revision": 1, "title": "Consultation"}
    for model in (Supplier, AgentArtifact):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(Supplier(id="SUP-A", company_name="A", supplier_type="healthcare_provider",
                        category="medical", contact_name="A", contact_email="a@example.test",
                        status="approved", portal_active=True))
        repo = SupplierRepository(db)
        assert repo.write_storyboard("SUP-A", bid, None, board) == 201
        db.commit()
    engine.dispose()
    engine = create_engine(url)
    with Session(engine) as db:
        repo = SupplierRepository(db)
        assert repo.storyboard_desk_open("SUP-A")
        assert repo.storyboard_page("SUP-A", 1, 10) == ([board], 1)
        assert repo.storyboard_page("SUP-B", 1, 10) == ([], 0)
        db.get(Supplier, "SUP-A").status = "suspended"
        row = db.get(AgentArtifact, bid)
        row.payload_json = row.payload_json.replace("Consultation", "Changed")
        db.commit()
        assert not repo.storyboard_desk_open("SUP-A")
        with pytest.raises(ValueError, match="Invalid stored storyboard"):
            repo.storyboard_page("SUP-A", 1, 10)
        with pytest.raises(ValueError, match="Invalid stored storyboard"):
            repo.write_storyboard("SUP-A", bid, 1, None)
        assert db.get(AgentArtifact, bid) is not None
    engine.dispose()

