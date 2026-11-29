"""Access-safety hardening: fail-closed mint, resume entropy, role-switch revoke, shell gate."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta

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
