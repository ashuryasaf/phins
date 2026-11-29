"""Access-safety hardening: fail-closed mint, resume entropy, role-switch revoke, shell gate."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from security import auth_tokens
from security.access_hierarchy import surface_for_session
from security.secrets_policy import audit_environment_secrets
from services.chat_application_service import ChatPolicyApplicationService
from services.claims_chat_service import ClaimsChatService
from services import referral_reward_service as rewards


def test_mint_auth_token_fails_closed_without_session_secret(monkeypatch):
    import web_portal.server as portal

    monkeypatch.delenv("SESSION_SECRET_KEY", raising=False)
    monkeypatch.delenv("SESSION_SECRET_KEYS_PREVIOUS", raising=False)
    auth_tokens.set_secret_provider_for_tests(lambda: ("", []))
    try:
        with pytest.raises(auth_tokens.TokenSecretError):
            portal._mint_auth_token("admin", "admin", None, datetime.now() + timedelta(hours=1))
    finally:
        auth_tokens.set_secret_provider_for_tests(None)


def test_mint_auth_token_never_returns_v1_prefix(monkeypatch):
    import web_portal.server as portal

    monkeypatch.setenv("SESSION_SECRET_KEY", "a" * 48)
    auth_tokens.set_secret_provider_for_tests(None)
    token, jti = portal._mint_auth_token(
        "admin", "admin", None, datetime.now() + timedelta(hours=1)
    )
    assert token.startswith("phins2_")
    assert jti


def test_secrets_policy_forbids_demo_otp_exposure_in_prod():
    report = audit_environment_secrets({
        "ENVIRONMENT": "production",
        "SESSION_SECRET_KEY": "a" * 48,
        "PHINS_EXPOSE_DEMO_OTP": "true",
    })
    assert not report.ok
    assert any("PHINS_EXPOSE_DEMO_OTP" in e for e in report.errors)


def test_chat_resume_codes_are_128_bit():
    svc = ChatPolicyApplicationService()
    app_id, resume = svc._generate_ids()
    assert app_id.startswith("CHAPP-")
    assert resume.startswith("PHINS-CHAT-")
    hex_part = resume.split("PHINS-CHAT-", 1)[1]
    assert re.fullmatch(r"[0-9A-F]{32}", hex_part), hex_part


def test_claims_resume_codes_are_128_bit():
    svc = ClaimsChatService()
    app_id, resume = svc._generate_ids()
    assert app_id.startswith("CLCHAT-")
    assert resume.startswith("PHINS-CLAIM-")
    hex_part = resume.split("PHINS-CLAIM-", 1)[1]
    assert re.fullmatch(r"[0-9A-F]{32}", hex_part), hex_part


def test_authorize_applicant_requires_email_once_on_file():
    svc = ChatPolicyApplicationService()
    app_id, resume = svc._generate_ids()
    svc._sessions[app_id] = {
        "resume_code": resume,
        "contact": {"email": "dana@example.com"},
        "answers": {},
    }
    assert svc.authorize_applicant(app_id, resume) is False
    assert svc.authorize_applicant(app_id, resume, email="other@example.com") is False
    assert svc.authorize_applicant(app_id, resume, email="dana@example.com") is True
    assert svc.authorize_applicant(app_id, "WRONG", email="dana@example.com") is False


def test_apply_chat_email_edit_refreshes_the_address_later_edits_send():
    """A successful email edit must replace the address the next /edit sends.

    authorize_applicant denies a body whose email no longer matches the
    contact on file. submitAnswer stamps state.email; submitEdit has to
    do the same after the edit is accepted, or every later edit is a 403.
    """
    text = (
        Path(__file__).resolve().parents[1] / "web_portal" / "static" / "apply-chat.js"
    ).read_text(encoding="utf-8")
    edit = text.split("async function submitEdit", 1)[1].split(
        "async function submitAnswer", 1
    )[0]
    answer = text.split("async function submitAnswer", 1)[1].split(
        "async function finalize", 1
    )[0]
    answer_stamp = "state.email = String(value).toLowerCase()"
    edit_stamp = "state.email = String(value).trim().toLowerCase()"
    assert answer_stamp in answer
    assert "editing.id === 'email'" in edit
    assert edit_stamp in edit
    # The current request still presents the previous address. The stamp
    # runs only after that request is accepted.
    assert edit.index("if (state.email) editBody.email = state.email") < edit.index(
        "status >= 400"
    )
    assert edit.index("status >= 400") < edit.index(edit_stamp)


def test_supplier_shell_open_requires_approved_portal_active(monkeypatch):
    customer_id = "CUST-SHELL-HARDEN"

    class _Supply:
        suppliers = {
            "SUP-PENDING": {
                "id": "SUP-PENDING",
                "customer_id": customer_id,
                "status": "pending",
                "portal_active": False,
            }
        }

    monkeypatch.setattr(rewards, "_supply", lambda: _Supply())
    monkeypatch.setattr(rewards, "_ensure_loaded", lambda: None)
    monkeypatch.setattr(rewards, "_approved_request", lambda *_a, **_k: None)
    monkeypatch.setattr(
        rewards, "_find_supplier",
        lambda cid: _Supply.suppliers["SUP-PENDING"] if cid == customer_id else None,
    )

    session = {"role": "customer", "customer_id": customer_id}
    assert rewards.supplier_shell_open(session) is False
    decision = surface_for_session(session, "customer", "/supplier-portal.html")
    assert decision["allowed"] is False

    _Supply.suppliers["SUP-PENDING"]["status"] = "approved"
    _Supply.suppliers["SUP-PENDING"]["portal_active"] = True
    assert rewards.supplier_shell_open(session) is True
    decision = surface_for_session(session, "customer", "/supplier-portal.html")
    assert decision["allowed"] is True


def test_role_switch_revokes_prior_jti(monkeypatch):
    import web_portal.api_referral_rewards as api
    import web_portal.server as portal

    monkeypatch.setenv("SESSION_SECRET_KEY", "s" * 48)
    auth_tokens.set_secret_provider_for_tests(None)

    customer_id = "CUST-SWITCH-HARDEN"
    email = "switch.harden@example.com"
    portal.CUSTOMERS[customer_id] = {"id": customer_id, "email": email, "name": "Switch"}

    expires = datetime.now() + timedelta(hours=1)
    old_token, old_jti = portal._mint_auth_token(email, "customer", customer_id, expires)
    old_session = portal._stamp_session_payload({
        "username": email,
        "role": "customer",
        "customer_id": customer_id,
        "expires": expires.isoformat(),
        "jti": old_jti,
    })
    with portal.STATE_LOCK:
        portal.SESSIONS[old_token] = old_session

    monkeypatch.setattr(rewards, "grant_for", lambda *_a, **_k: {
        "agent_id": "AGT-HARDEN",
        "login_username": email,
    })

    switched = api._switch(old_session, {"role": "agent"}, presented_token=old_token)
    assert switched["role"] == "agent"
    assert switched["token"] != old_token
    assert switched["token"].startswith("phins2_")
    assert auth_tokens.verify_v2_token(old_token) is None
    with portal.STATE_LOCK:
        assert old_token not in portal.SESSIONS
        assert switched["token"] in portal.SESSIONS

    portal.SESSIONS.pop(switched["token"], None)
    portal.CUSTOMERS.pop(customer_id, None)


def test_role_switch_refuses_when_prior_bearer_stays_live(monkeypatch):
    import web_portal.api_referral_rewards as api
    import web_portal.server as portal
    from services.referral_reward_service import RewardError

    monkeypatch.setenv("SESSION_SECRET_KEY", "s" * 48)
    auth_tokens.set_secret_provider_for_tests(None)

    customer_id = "CUST-SWITCH-STUCK"
    email = "switch.stuck@example.com"
    portal.CUSTOMERS[customer_id] = {"id": customer_id, "email": email, "name": "Stuck"}

    expires = datetime.now() + timedelta(hours=1)
    old_token, old_jti = portal._mint_auth_token(email, "customer", customer_id, expires)
    old_session = portal._stamp_session_payload({
        "username": email,
        "role": "customer",
        "customer_id": customer_id,
        "expires": expires.isoformat(),
        "jti": old_jti,
    })
    with portal.STATE_LOCK:
        portal.SESSIONS[old_token] = old_session

    monkeypatch.setattr(rewards, "grant_for", lambda *_a, **_k: {
        "agent_id": "AGT-STUCK",
        "login_username": email,
    })
    # Simulate a revoke that leaves the prior bearer validating.
    monkeypatch.setattr(portal, "_revoke_presented_token", lambda _t: False)
    monkeypatch.setattr(portal, "validate_session", lambda _t: old_session)

    with pytest.raises(RewardError) as raised:
        api._switch(old_session, {"role": "agent"}, presented_token=old_token)
    assert raised.value.status == 503
    assert raised.value.code == "session_revoke_failed"
    # No new session should have been minted into the store under a new key
    # as a side effect of the refused switch.
    with portal.STATE_LOCK:
        assert old_token in portal.SESSIONS

    portal.SESSIONS.pop(old_token, None)
    portal.CUSTOMERS.pop(customer_id, None)


def test_customer_book_read_roles_stay_on_the_historical_allow_list():
    import web_portal.server as portal
    from security.access_hierarchy import OPERATIONAL_STAFF_ROLES

    # Historical staff allow-list + adjuster alias only. Actuary/compliance/
    # founder must not inherit any-customer money writes through this gate.
    assert portal.CUSTOMER_BOOK_READ_ROLES == frozenset({
        "admin",
        "underwriter",
        "claims",
        "claims_adjuster",
        "adjuster",
        "accountant",
    })
    assert portal.CUSTOMER_BOOK_READ_ROLES <= OPERATIONAL_STAFF_ROLES
    for role in ("actuary", "compliance", "founder"):
        assert role not in portal.CUSTOMER_BOOK_READ_ROLES


def test_authorize_customer_data_actuary_does_not_resolve_any_row():
    import web_portal.server as portal

    session = {"username": "actuary", "role": "actuary", "customer_id": None}
    ok, cid, err = portal.authorize_customer_data(session, "CUST-OTHER", "premium")
    assert not ok and cid is None and err
    assert "denied" in err.lower() or "invalid" in err.lower()


def test_authorize_customer_data_agent_session_is_own_row_only(monkeypatch):
    import web_portal.server as portal

    own = "CUST-OWN-AGENT"
    other = "CUST-OTHER-AGENT"
    # Role-switch aware: USERS.role stays customer, session role is agent.
    monkeypatch.setattr(
        portal, "get_session_user",
        lambda _s: {"role": "customer", "customer_id": own},
    )
    session = {
        "username": "agent.own@example.com",
        "role": "agent",
        "customer_id": own,
    }
    assert portal.get_effective_role(session) == "agent"
    ok, cid, err = portal.authorize_customer_data(session, own, "savings")
    assert ok and cid == own and err is None
    denied, cid2, err2 = portal.authorize_customer_data(session, other, "savings")
    assert not denied and cid2 is None and err2
    assert "denied" in err2.lower()
