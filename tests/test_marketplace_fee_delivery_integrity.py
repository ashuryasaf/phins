"""Platform fee book identity, pre-dispatch tracking, and GMV accrual."""

from __future__ import annotations

import os

import pytest


def test_fee_schedule_honours_supplier_locked_percent():
    from services.supply_chain_ecosystem_service import FeeSchedule

    schedule = FeeSchedule()
    calc = schedule.calculate_commission(
        amount=100.0,
        supplier_type="pharmacy",
        rate_override=20.0,
    )
    assert calc["base_rate_pct"] == 20.0
    assert calc["commission"] == 20.0
    assert calc["supplier_payout"] == 80.0


def test_calculate_order_fees_uses_supplier_commission_rate():
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    svc.suppliers["SUP-FEE-1"] = {
        "id": "SUP-FEE-1",
        "supplier_type": "pharmacy",
        "commission_rate": 12.0,
        "created_date": "2026-01-01T00:00:00+00:00",
        "total_revenue": 0,
        "status": "approved",
    }
    calc = svc.calculate_order_fees("SUP-FEE-1", 200.0)
    assert calc["base_rate_pct"] == 12.0
    assert calc["commission"] == 24.0
    assert calc["supplier_payout"] == 176.0


def test_one_percent_lock_is_not_inflated_to_one_hundred():
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    svc.suppliers["SUP-FEE-1PCT"] = {
        "id": "SUP-FEE-1PCT",
        "supplier_type": "pharmacy",
        "commission_rate": 1.0,
        "created_date": "2026-01-01T00:00:00+00:00",
        "total_revenue": 0,
        "status": "approved",
    }
    calc = svc.calculate_order_fees("SUP-FEE-1PCT", 200.0)
    assert calc["base_rate_pct"] == 1.0
    assert calc["commission"] == 2.0

    svc.suppliers["SUP-FEE-FRAC"] = {
        "id": "SUP-FEE-FRAC",
        "supplier_type": "pharmacy",
        "commission_rate": 0.08,
        "created_date": "2026-01-01T00:00:00+00:00",
        "total_revenue": 0,
        "status": "approved",
    }
    frac = svc.calculate_order_fees("SUP-FEE-FRAC", 200.0)
    assert frac["base_rate_pct"] == 8.0
    assert frac["commission"] == 16.0


def _supplier_row(supplier_id, commission_rate, supplier_type="pharmacy", **extra):
    return {
        "id": supplier_id,
        "supplier_type": supplier_type,
        "commission_rate": commission_rate,
        "created_date": "2026-01-01T00:00:00+00:00",
        "total_revenue": 0,
        "status": "approved",
        **extra,
    }


@pytest.mark.parametrize(
    "stored, percent",
    [
        (11.0, 11.0),      # supply-chain book: percent points
        (8, 8.0),
        (1.0, 1.0),        # a 1% lock is not a 100% fee
        (25.0, 25.0),
        (0.11, 11.0),      # public registration form: fraction
        (0.10, 10.0),      # database column default
        (0.005, 0.5),
        ("12", 12.0),
        (0, None),
        (-3, None),
        (None, None),
        ("", None),
        ("abc", None),
        (float("inf"), None),
        (float("nan"), None),
        (True, None),
    ],
)
def test_commission_rate_percent_reads_both_stored_units(stored, percent):
    from services.supply_chain_ecosystem_service import commission_rate_percent

    assert commission_rate_percent(stored) == percent


@pytest.mark.parametrize("percent", [0.25, 0.5, 0.99, 1.0, 2.5, 8.0, 11.0, 15.0, 25.0])
def test_commission_rate_storage_reads_back_the_same_percent(percent):
    from services.supply_chain_ecosystem_service import (
        commission_rate_for_storage,
        commission_rate_percent,
    )

    assert commission_rate_percent(commission_rate_for_storage(percent)) == pytest.approx(percent, abs=1e-6)


def test_supplier_commission_terms_are_the_rate_the_pricer_charges():
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    cases = {
        "points": (_supplier_row("SUP-T-PTS", 11.0), 11.0, "supplier_lock", False),
        "fraction": (_supplier_row("SUP-T-FRAC", 0.12), 12.0, "supplier_lock", False),
        "one": (_supplier_row("SUP-T-ONE", 1.0), 1.0, "supplier_lock", False),
        "blank": (_supplier_row("SUP-T-NONE", None), 9.0, "fee_schedule", False),
        "zero": (_supplier_row("SUP-T-ZERO", 0), 9.0, "fee_schedule", False),
        "unknown type": (_supplier_row("SUP-T-TYPE", None, supplier_type="not_a_type"), 11.0, "fee_schedule", False),
        "over cap": (_supplier_row("SUP-T-CAP", 40.0), 25.0, "supplier_lock", True),
    }
    for label, (row, percent, source, capped) in cases.items():
        svc.suppliers[row["id"]] = row
        before = dict(row)
        terms = svc.supplier_commission_terms(row)
        assert terms == {
            "commission_rate_pct": percent,
            "commission_rate_source": source,
            "commission_rate_capped": capped,
        }, label
        # A large order, so the minimum fee does not hide the rate.
        fees = svc.calculate_order_fees(row["id"], 1000.0)
        assert fees["effective_rate_pct"] == percent, label
        assert fees["commission"] == pytest.approx(10.0 * percent), label
        assert row == before, label


def test_invitation_override_is_charged_and_shown_as_typed():
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    for typed, stored in ((8, 8.0), (0.5, 0.005), (1, 1.0), (25, 25.0), (None, 9.0)):
        svc = SupplyChainEcosystemService()
        code = svc.generate_invitation_code(
            created_by="admin", supplier_type="pharmacy", commission_override=typed,
        )["invitation"]["code"]
        result = svc.register_supplier(
            {
                "company_name": f"Override {typed}",
                "contact_email": f"override-{typed}@example.com",
                "contact_name": "Override Contact",
                "supplier_type": "pharmacy",
                "password": "SupplierPass123!",
                "invitation_code": code,
            }
        )
        assert result["success"], result
        supplier = svc.suppliers[result["supplier_id"]]
        percent = float(typed) if typed is not None else 9.0
        assert supplier["commission_rate"] == pytest.approx(stored)
        assert result["commission_rate_pct"] == pytest.approx(percent)
        assert result["commission_rate_source"] == "supplier_lock"
        assert svc.supplier_commission_terms(supplier)["commission_rate_pct"] == pytest.approx(percent)
        fees = svc.calculate_order_fees(supplier["id"], 1000.0)
        assert fees["effective_rate_pct"] == pytest.approx(percent)
        assert fees["commission"] == pytest.approx(10.0 * percent)


def test_sub_one_percent_lock_stored_before_the_fix_reads_as_typed():
    from services.supply_chain_ecosystem_service import (
        SupplierInvitation,
        SupplyChainEcosystemService,
    )

    svc = SupplyChainEcosystemService()
    # Registration used to copy the typed percent, so 0.5% was stored as 0.5.
    svc.invitations["PHINS-SUP-OLD-A"] = SupplierInvitation(
        code="PHINS-SUP-OLD-A", created_at="2026-01-01T00:00:00+00:00", created_by="admin",
        commission_override=0.5, used_by=["SUP-OLD-A"], used_count=1,
    )
    svc.invitations["PHINS-SUP-OLD-B"] = {
        "code": "PHINS-SUP-OLD-B", "commission_override": 0.75, "used_by": [],
    }
    by_used = _supplier_row("SUP-OLD-A", 0.5)
    by_code = _supplier_row("SUP-OLD-B", 0.75, invitation_code="PHINS-SUP-OLD-B")
    # No invitation says otherwise: the public form's fraction.
    legacy = _supplier_row("SUP-OLD-C", 0.5)
    # The invitation typed a different figure, so it does not vouch for this value.
    differs = _supplier_row("SUP-OLD-D", 0.12, invitation_code="PHINS-SUP-OLD-B")
    for row in (by_used, by_code, legacy, differs):
        svc.suppliers[row["id"]] = row

    assert svc.supplier_commission_terms(by_used)["commission_rate_pct"] == 0.5
    assert svc.supplier_commission_terms(by_code)["commission_rate_pct"] == 0.75
    assert svc.calculate_order_fees("SUP-OLD-A", 1000.0)["commission"] == 5.0
    assert svc.calculate_order_fees("SUP-OLD-B", 1000.0)["commission"] == 7.5

    capped = svc.supplier_commission_terms(legacy)
    assert capped["commission_rate_pct"] == 25.0 and capped["commission_rate_capped"] is True
    assert svc.supplier_commission_terms(differs)["commission_rate_pct"] == 12.0

    # Reading a rate does not rewrite a stored row.
    assert by_used["commission_rate"] == 0.5
    assert by_code["commission_rate"] == 0.75


@pytest.mark.parametrize("bad", [0, 0.0, -5, 25.01, 40, 1100, "abc", "0", float("inf"), float("nan"), True, [8], {"pct": 8}])
def test_invitation_refuses_an_override_the_pricer_would_not_charge(bad):
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    with pytest.raises(ValueError, match="Commission override"):
        svc.generate_invitation_code(created_by="admin", commission_override=bad)
    assert svc.invitations == {}


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_invitation_with_no_override_keeps_the_category_rate(empty):
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    invitation = svc.generate_invitation_code(created_by="admin", commission_override=empty)["invitation"]
    assert invitation["commission_override"] is None


def test_invitation_override_accepts_a_numeric_string_up_to_the_cap():
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    assert svc.generate_invitation_code(
        created_by="admin", commission_override="8.5")["invitation"]["commission_override"] == 8.5
    assert svc.generate_invitation_code(
        created_by="admin", commission_override=25)["invitation"]["commission_override"] == 25.0
    svc.update_fee_schedule({"maximum_fee_pct": 12}, "admin")
    with pytest.raises(ValueError, match="at most 12"):
        svc.generate_invitation_code(created_by="admin", commission_override=15)


@pytest.mark.parametrize(
    "update",
    [
        {"category_adjustments": {"pharmacy": 9, "doctor": "abc"}},
        {"category_adjustments": {"pharmacy": 9, "doctor": -1}},
        {"category_adjustments": {"pharmacy": 9, "doctor": 101}},
        {"category_adjustments": {"pharmacy": 9}, "maximum_fee_pct": None},
        {"category_adjustments": {"pharmacy": 9}, "maximum_fee_pct": 250},
        {"base_commission_pct": 9, "minimum_fee": -1},
        {"base_commission_pct": float("nan")},
        {"category_adjustments": [9]},
        {"base_commission_pct": 9, "volume_discounts": [{"discount_pct": 1}]},
        {"base_commission_pct": 9, "volume_discounts": [{"monthly_volume_min": 10, "discount_pct": 400}]},
        {"base_commission_pct": 9, "promotional_rates": [{"code": "X", "discount_pct": "free"}]},
        {"base_commission_pct": 9, "promotional_rates": "X"},
    ],
)
def test_refused_fee_schedule_update_changes_nothing(update):
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    before = svc.fee_schedule.to_dict()
    ledger_before = len(svc.ledger)
    with pytest.raises(ValueError):
        svc.update_fee_schedule(update, "admin")
    assert svc.fee_schedule.to_dict() == before
    assert len(svc.ledger) == ledger_before


def test_fee_schedule_update_applies_a_valid_change_whole():
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    doctor_before = svc.fee_schedule.category_adjustments["doctor"]
    svc.update_fee_schedule(
        {
            "category_adjustments": {"pharmacy": "9.5"},
            "minimum_fee": 2,
            "maximum_fee_pct": 20,
            "volume_discounts": [{"monthly_volume_min": 5000, "discount_pct": 1.5}],
        },
        "admin",
    )
    schedule = svc.fee_schedule
    assert schedule.category_adjustments["pharmacy"] == 9.5
    assert schedule.category_adjustments["doctor"] == doctor_before
    assert schedule.minimum_fee == 2.0
    assert schedule.maximum_fee_pct == 20.0
    assert schedule.volume_discounts == [{"monthly_volume_min": 5000.0, "discount_pct": 1.5}]
    # A supplier with no lock follows the schedule; a locked one does not.
    unlocked = _supplier_row("SUP-SCHED-A", None)
    locked = _supplier_row("SUP-SCHED-B", 11.0)
    assert svc.supplier_commission_terms(unlocked)["commission_rate_pct"] == 9.5
    assert svc.supplier_commission_terms(locked)["commission_rate_pct"] == 11.0


def test_legacy_order_reads_the_shared_store_rate_in_one_unit():
    from services.supplier_management_service import SupplierManagementService

    suppliers, offers, orders = {}, {}, {}
    svc = SupplierManagementService(suppliers_store=suppliers, offers_store=offers, orders_store=orders)
    # One store, two writers: the supply-chain book (11.0) and the public form (0.12).
    for supplier_id, rate, fee in (("SUP-LEG-PTS", 11.0, 22.0), ("SUP-LEG-FRAC", 0.12, 24.0),
                                   ("SUP-LEG-ONE", 1.0, 2.0), ("SUP-LEG-NONE", None, 0.0)):
        suppliers[supplier_id] = _supplier_row(supplier_id, rate, company_name=supplier_id)
        offer_id = f"OFFER-{supplier_id}"
        offers[offer_id] = {"id": offer_id, "supplier_id": supplier_id, "price": 100.0,
                            "name": "Service", "active": True}
        order = orders[svc.create_order("CUST-LEG-1", offer_id, {"quantity": 2})["order_id"]]
        assert order["total_amount"] == 200.0, supplier_id
        assert order["platform_fee"] == fee, supplier_id
        assert order["supplier_payout"] == 200.0 - fee, supplier_id
        assert order["platform_fee"] + order["supplier_payout"] == order["total_amount"], supplier_id


def test_legacy_order_charges_the_rate_the_supply_chain_book_shows():
    from services.supplier_management_service import SupplierManagementService
    from services.supply_chain_ecosystem_service import (
        SupplierInvitation,
        SupplyChainEcosystemService,
    )

    suppliers, offers, orders, invitations = {}, {}, {}, {}
    book = SupplyChainEcosystemService(suppliers_store=suppliers, invitations_store=invitations)
    legacy = SupplierManagementService(suppliers_store=suppliers, offers_store=offers, orders_store=orders)
    legacy.commission_percent_for = (
        lambda supplier: book.supplier_commission_terms(supplier)["commission_rate_pct"])

    # A 0.5% lock stored as typed, before sub-1% locks were stored as a fraction.
    invitations["PHINS-SUP-OLD-L"] = SupplierInvitation(
        code="PHINS-SUP-OLD-L", created_at="2026-01-01T00:00:00+00:00", created_by="admin",
        commission_override=0.5, used_by=["SUP-BOTH-OLD"], used_count=1,
    )
    rows = [
        _supplier_row("SUP-BOTH-OLD", 0.5),                       # 0.5%, vouched by the invitation
        _supplier_row("SUP-BOTH-PTS", 11.0),                      # 11%
        _supplier_row("SUP-BOTH-FRAC", 0.12),                     # 12%
        _supplier_row("SUP-BOTH-CAP", 40.0),                      # held at the 25% cap
        _supplier_row("SUP-BOTH-NONE", None),                     # pharmacy category rate, 9%
    ]
    for row in rows:
        suppliers[row["id"]] = row
        offer_id = f"OFFER-{row['id']}"
        offers[offer_id] = {"id": offer_id, "supplier_id": row["id"], "price": 500.0,
                            "name": "Service", "active": True}
        shown = book.supplier_commission_terms(row)["commission_rate_pct"]
        order = orders[legacy.create_order("CUST-BOTH-1", offer_id, {"quantity": 2})["order_id"]]
        assert order["platform_fee"] == pytest.approx(10.0 * shown), row["id"]
        assert order["platform_fee"] == book.calculate_order_fees(row["id"], 1000.0)["commission"], row["id"]
        assert order["platform_fee"] + order["supplier_payout"] == order["total_amount"], row["id"]

    assert orders and [o["platform_fee"] for o in orders.values()] == [5.0, 110.0, 120.0, 250.0, 90.0]


def test_portal_binds_the_legacy_order_path_to_the_supply_chain_rate():
    import web_portal.server as portal

    if not (portal.supply_chain_enabled and portal.supply_chain_service and portal.supplier_service):
        pytest.skip("supplier services not available")
    assert portal.supplier_service.suppliers is portal.supply_chain_service.suppliers
    for rate in (11.0, 0.12, 0.5, 40.0, None):
        row = _supplier_row("SUP-BIND-1", rate)
        assert portal.supplier_service._commission_percent(row) == (
            portal.supply_chain_service.supplier_commission_terms(row)["commission_rate_pct"])


def _commission_http(method, path, body=None, token=None):
    import json
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    base = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:8000")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8") or "{}")
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_supplier_portal_profile_carries_the_commission_rate_in_percent():
    import uuid

    import web_portal.server as portal

    if not (portal.supply_chain_enabled and portal.supply_chain_service):
        pytest.skip("supply-chain service not available")

    status, login = _commission_http("POST", "/api/login", {"username": "admin", "password": "admin123"})
    assert status == 200, login
    admin = login["token"]
    tag = uuid.uuid4().hex[:8]
    password = "SupplierPass123!"

    def register(label, supplier_type, override):
        email = f"rate-{label}-{tag}@example.com"
        payload = {
            "company_name": f"Rate {label} {tag}",
            "contact_email": email,
            "contact_name": "Rate Contact",
            "supplier_type": supplier_type,
            "password": password,
        }
        if override == "public form":
            status, registered = _commission_http("POST", "/api/supplier/register", payload)
            approve = "/api/admin/suppliers/{}/approve"
        else:
            status, invited = _commission_http(
                "POST", "/api/supply-chain/invitations",
                {"supplier_type": supplier_type, "commission_override": override}, admin)
            assert status == 201, invited
            payload["invitation_code"] = invited["invitation"]["code"]
            status, registered = _commission_http("POST", "/api/supply-chain/register", payload)
            approve = "/api/supply-chain/suppliers/{}/approve"
        assert status in (200, 201), registered
        supplier_id = registered.get("supplier_id") or registered.get("id")
        status, approved = _commission_http("POST", approve.format(supplier_id), {"notes": "rate"}, admin)
        assert status == 200, approved
        status, session = _commission_http(
            "POST", "/api/supplier/login", {"email": email, "password": password})
        assert status == 200, session
        return supplier_id, session["token"]

    created = []
    try:
        cases = [
            ("category", "other", None, 11.0, 11.0, "supplier_lock"),
            ("override", "pharmacy", 8, 8.0, 8.0, "supplier_lock"),
            ("fraction", "doctor", 0.5, 0.005, 0.5, "supplier_lock"),
            ("public", "delivery", "public form", None, None, "supplier_lock"),
        ]
        for label, supplier_type, override, stored, percent, source in cases:
            supplier_id, token = register(label, supplier_type, override)
            created.append(supplier_id)
            record = portal.SUPPLIERS[supplier_id]
            stored_before = record.get("commission_rate")
            if stored is not None:
                assert stored_before == pytest.approx(stored), label
            else:
                # The public form stores a fraction; its percent is that times 100.
                assert 0 < stored_before < 1, label
                percent = round(stored_before * 100.0, 6)

            status, profile = _commission_http("GET", "/api/supplier/profile", token=token)
            assert status == 200, profile
            assert profile["commission_rate_pct"] == pytest.approx(percent), label
            assert profile["commission_rate_source"] == source, label
            assert profile["commission_rate_capped"] is False, label
            assert "password_hash" not in profile and "bank_details" not in profile, label

            status, admin_view = _commission_http("GET", f"/api/admin/suppliers/{supplier_id}", token=admin)
            assert status == 200, admin_view
            assert admin_view["commission_rate_pct"] == pytest.approx(percent), label

            # The pages read the rate; the stored record keeps its own value and gains no field.
            assert portal.SUPPLIERS[supplier_id].get("commission_rate") == stored_before, label
            assert "commission_rate_pct" not in portal.SUPPLIERS[supplier_id], label

        invitations_before = len(portal.SUPPLIER_INVITATIONS)
        for bad in (0, -5, 40, "abc"):
            status, refused = _commission_http(
                "POST", "/api/supply-chain/invitations",
                {"supplier_type": "other", "commission_override": bad}, admin)
            assert status == 400, (bad, refused)
            assert "Commission override" in refused["error"], bad
        assert len(portal.SUPPLIER_INVITATIONS) == invitations_before
    finally:
        for supplier_id in created:
            portal.SUPPLIERS.pop(supplier_id, None)


def test_supplier_order_money_totals_reads_commission_or_platform_fee():
    import web_portal.server as portal

    rows = [
        {"total_amount": 100, "commission": 11, "supplier_payout": 89},
        {"total_amount": 50, "platform_fee": 5, "supplier_payout": 45},
    ]
    totals = portal.supplier_order_money_totals(rows)
    assert totals["order_value"] == 150.0
    assert totals["platform_fees"] == 16.0
    assert totals["supplier_payouts"] == 134.0


def test_pre_dispatch_notice_uses_phins_origin_and_is_idempotent(monkeypatch):
    import services.notification_service as ns
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    monkeypatch.setenv("PHINS_TEST_MODE", "false")
    monkeypatch.setenv("BASE_URL", "https://phins-portal-production.up.railway.app")
    monkeypatch.delenv("WEBHOOK_BASE_URL", raising=False)
    monkeypatch.delenv("TEST_BASE_URL", raising=False)

    svc = SupplyChainEcosystemService()
    order_id = "ORD-DISPATCH-1"
    svc.orders[order_id] = {
        "id": order_id,
        "supplier_id": "SUP-1",
        "customer_id": "CUST-1",
        "item_name": "Rx pack",
        "status": "processing",
        "delivery_method": "courier_delivery",
        "total_amount": 40.0,
        "commission": 4.0,
        "supplier_payout": 36.0,
        "delivery_plan": {
            "requested_location": {
                "city": "Tel Aviv",
                "country": "IL",
                "latitude": 32.08,
                "longitude": 34.78,
            },
            "recommended_method": {
                "method": "courier_delivery",
                "label": "Courier delivery",
                "eta_days": 1,
            },
            "distance_km": 3.2,
        },
        "estimated_delivery": "2026-11-29T12:00:00+00:00",
        "delivery_email_log": [],
    }
    monkeypatch.setattr(
        SupplyChainEcosystemService,
        "_resolve_customer_contact",
        staticmethod(lambda _cid: ("customer@example.com", "Pat")),
    )

    class _Result:
        success = True
        notification_id = "NOTIF-D1"
        error_code = None

    sends = {"n": 0}

    def _deliver(request):
        sends["n"] += 1
        assert "https://www.phins.ai/delivery-tracking.html" in (request.content or "")
        assert "railway.app" not in (request.content or "")
        return _Result()

    monkeypatch.setattr(ns, "deliver_notification", _deliver)
    monkeypatch.setattr(SupplyChainEcosystemService, "_record_ledger_entry", lambda *a, **k: None)

    first = svc.notify_customer_before_dispatch(order_id=order_id, actor="supplier-demo")
    second = svc.notify_customer_before_dispatch(order_id=order_id, actor="supplier-demo")
    assert first["success"] is True
    assert first["delivery_tracking_url"].startswith("https://www.phins.ai/delivery-tracking.html")
    assert "railway.app" not in first["delivery_tracking_url"]
    assert first["customer_email"]["sent"] is True
    assert second["customer_email"]["error"] == "already_sent"
    assert sends["n"] == 1

    public = svc.get_public_delivery_tracking(
        order_id=order_id,
        token=svc.orders[order_id]["delivery_tracking_token"],
    )
    assert public["destination"]["city"] == "Tel Aviv"
    assert public["status"] == "processing"

    # Wrong token must not mint a capability secret.
    before = dict(svc.orders[order_id])
    with pytest.raises(ValueError, match="Invalid tracking token"):
        svc.get_public_delivery_tracking(order_id=order_id, token="wrong-token")
    assert svc.orders[order_id].get("delivery_tracking_token") == before.get("delivery_tracking_token")

    svc.orders[order_id]["tracking_url"] = "javascript:alert(1)"
    public2 = svc.get_public_delivery_tracking(
        order_id=order_id,
        token=svc.orders[order_id]["delivery_tracking_token"],
    )
    assert public2["carrier_tracking_url"] == ""


def test_dispatch_status_sends_pre_dispatch_notice(monkeypatch):
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    order_id = "ORD-DISPATCH-2"
    svc.orders[order_id] = {
        "id": order_id,
        "supplier_id": "SUP-1",
        "customer_id": "CUST-1",
        "item_name": "Device",
        "status": "processing",
        "delivery_method": "pickup_counter",
        "total_amount": 10.0,
        "commission": 1.0,
        "supplier_payout": 9.0,
        "delivery_plan": {
            "recommended_method": {"method": "pickup_counter", "label": "Pickup"},
        },
    }
    monkeypatch.setattr(
        SupplyChainEcosystemService,
        "notify_customer_before_dispatch",
        lambda self, **kwargs: {
            "success": True,
            "delivery_tracking_url": "https://www.phins.ai/delivery-tracking.html?order_id=x&token=y",
            "customer_email": {"sent": True},
        },
    )
    monkeypatch.setattr(SupplyChainEcosystemService, "_record_ledger_entry", lambda *a, **k: None)
    result = svc.update_order_status(order_id, "in_transit", updated_by="supplier-demo")
    assert result["success"] is True
    assert result["order"]["status"] == "in_transit"
    assert result["pre_dispatch_notice"]["success"] is True


def test_complete_order_accrues_gmv_commission(monkeypatch):
    from services import agent_ecosystem_service as agent_svc
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    captured = {}

    def _accrue(principal_type, principal_id, base_amount, source_event_id,
                source_type="policy_premium", currency="USD", basis="premium",
                period="initial"):
        captured.update({
            "principal_type": principal_type,
            "principal_id": principal_id,
            "base_amount": base_amount,
            "source_event_id": source_event_id,
            "basis": basis,
            "source_type": source_type,
        })
        return {"id": "COMM-GMV-1", "amount": round(base_amount * 0.1, 2)}

    monkeypatch.setattr(agent_svc, "accrue_commission", _accrue)

    svc = SupplyChainEcosystemService()
    order_id = "ORD-GMV-1"
    svc.orders[order_id] = {
        "id": order_id,
        "supplier_id": "SUP-1",
        "customer_id": "CUST-GMV",
        "item_name": "Service",
        "status": "delivered",
        "total_amount": 100.0,
        "commission": 11.0,
        "supplier_payout": 89.0,
        "settlement_status": "customer_approved",
        "requires_customer_settlement_approval": True,
    }
    svc.suppliers["SUP-1"] = {"id": "SUP-1", "total_orders": 0, "completed_orders": 0,
                              "total_revenue": 0, "total_commission_paid": 0}
    monkeypatch.setattr(SupplyChainEcosystemService, "_record_ledger_entry", lambda *a, **k: None)
    result = svc.complete_order(order_id, "admin")
    assert result["success"] is True
    assert captured["basis"] == "gmv"
    assert captured["base_amount"] == 100.0
    assert captured["source_event_id"] == "order:ORD-GMV-1"
    assert result["agent_gmv_commission"]["id"] == "COMM-GMV-1"


def test_connection_integrity_gmv_basis_uses_marketplace_orders():
    from services import agent_ecosystem_service as agent_svc

    agent_svc.reset_agent_ecosystem()
    try:
        agent_svc.AGENTS["AGT-GMV"] = {"id": "AGT-GMV", "status": "active", "name": "Gmv Agent"}
        agent_svc.AFFILIATIONS["AFF-GMV"] = {
            "id": "AFF-GMV",
            "agent_id": "AGT-GMV",
            "principal_type": "customer",
            "principal_id": "CUST-GMV",
            "status": "active",
            "commission_rate": 0.10,
            "commission_basis": "gmv",
            "source_invitation_code": None,
        }
        customers = {"CUST-GMV": {"id": "CUST-GMV", "name": "Pat", "referring_agent_id": "AGT-GMV"}}
        orders = {
            "ORD-1": {
                "id": "ORD-1",
                "customer_id": "CUST-GMV",
                "status": "completed",
                "settlement_status": "pending_admin_payout",
                "total_amount": 200.0,
            },
            # customer_approved alone has not accrued GMV commission yet.
            "ORD-PENDING": {
                "id": "ORD-PENDING",
                "customer_id": "CUST-GMV",
                "status": "delivered",
                "settlement_status": "customer_approved",
                "total_amount": 500.0,
            },
        }
        report = agent_svc.connection_integrity(
            customers=customers,
            policies={},
            suppliers={},
            marketplace_orders=orders,
        )
        rows = [c for c in report.get("connections") or [] if c.get("customer_id") == "CUST-GMV"]
        assert rows
        assert rows[0]["commission_basis"] == "gmv"
        assert rows[0]["gmv_basis"] == 200.0
        assert rows[0]["gmv_order_count"] == 1
        assert rows[0]["expected_commission"] == 20.0
        # No accrued commission yet → shortfall warning, not silent pass.
        assert rows[0]["commission_consistent"] is False
    finally:
        agent_svc.reset_agent_ecosystem()


def test_create_delivery_shipment_notifies_before_booking(monkeypatch):
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    order_id = "ORD-SHIP-1"
    svc.orders[order_id] = {
        "id": order_id,
        "supplier_id": "SUP-SHIP",
        "customer_id": "CUST-1",
        "item_name": "Kit",
        "status": "processing",
        "quantity": 1,
        "total_amount": 25.0,
        "commission": 2.5,
        "supplier_payout": 22.5,
        "delivery_method": "courier_delivery",
    }
    svc.suppliers["SUP-SHIP"] = {
        "id": "SUP-SHIP",
        "company_name": "Ship Co",
        "latitude": 32.08,
        "longitude": 34.78,
        "city": "Tel Aviv",
        "country": "IL",
    }

    sequence = []

    def _notify(self, **kwargs):
        order = self.orders[kwargs["order_id"]]
        status = str(order.get("status") or "").strip().lower()
        if status not in {"confirmed", "processing", "in_transit"}:
            raise ValueError("Pre-dispatch notice is only available after the order is confirmed")
        sequence.append("notify")
        assert order.get("delivery_location")
        return {"success": True, "delivery_tracking_url": "https://www.phins.ai/t"}

    class _Shipment:
        def to_dict(self):
            sequence.append("book")
            return {
                "success": True,
                "shipment_id": "SHP-1",
                "tracking_number": "TRK-1",
                "tracking_url": "https://carrier.example/TRK-1",
                "status": "created",
            }

    class _Connector:
        def create_shipment(self, payload):
            assert payload["destination"]["latitude"] == 32.1
            return _Shipment()

    monkeypatch.setattr(
        SupplyChainEcosystemService,
        "notify_customer_before_dispatch",
        _notify,
    )
    monkeypatch.setattr(
        "services.supply_chain_ecosystem_service.create_delivery_provider_connector",
        lambda _name: _Connector(),
    )
    monkeypatch.setattr(SupplyChainEcosystemService, "_record_ledger_entry", lambda *a, **k: None)

    result = svc.create_delivery_shipment(
        order_id=order_id,
        actor="supplier-demo",
        data={
            "provider": "wolt",
            "delivery_location": {
                "city": "Tel Aviv",
                "country": "IL",
                "latitude": 32.1,
                "longitude": 34.8,
            },
        },
    )
    assert result["success"] is True
    assert sequence == ["notify", "book"]
    assert result["pre_dispatch_notice"]["success"] is True
    assert svc.orders[order_id]["shipment_id"] == "SHP-1"

    # Retry must not rebook — notify again, return existing shipment.
    sequence.clear()
    again = svc.create_delivery_shipment(
        order_id=order_id,
        actor="supplier-demo",
        data={"provider": "wolt"},
    )
    assert again.get("idempotent") is True
    assert sequence == ["notify"]
    assert len(svc.delivery_shipments) == 1

    # After delivery, notify refuses — retry must still return the shipment.
    svc.orders[order_id]["status"] = "delivered"
    sequence.clear()
    late = svc.create_delivery_shipment(
        order_id=order_id,
        actor="supplier-demo",
        data={"provider": "wolt"},
    )
    assert late.get("idempotent") is True
    assert late["success"] is True
    assert late["shipment"]["shipment_id"] == "SHP-1"
    assert late["pre_dispatch_notice"].get("skipped") is True
    assert sequence == []


def test_create_delivery_shipment_refuses_before_booking_when_notify_fails(monkeypatch):
    from services.supply_chain_ecosystem_service import SupplyChainEcosystemService

    svc = SupplyChainEcosystemService()
    order_id = "ORD-SHIP-2"
    svc.orders[order_id] = {
        "id": order_id,
        "supplier_id": "SUP-SHIP",
        "customer_id": "CUST-1",
        "item_name": "Kit",
        "status": "pending",  # not confirmed → notify refuses
        "total_amount": 25.0,
        "commission": 2.5,
        "supplier_payout": 22.5,
        "delivery_method": "courier_delivery",
    }
    svc.suppliers["SUP-SHIP"] = {
        "id": "SUP-SHIP",
        "company_name": "Ship Co",
        "latitude": 32.08,
        "longitude": 34.78,
    }
    booked = {"n": 0}

    class _Connector:
        def create_shipment(self, payload):
            booked["n"] += 1
            return {"success": True, "shipment_id": "SHP-X"}

    monkeypatch.setattr(
        "services.supply_chain_ecosystem_service.create_delivery_provider_connector",
        lambda _name: _Connector(),
    )
    with pytest.raises(ValueError, match="after the order is confirmed"):
        svc.create_delivery_shipment(
            order_id=order_id,
            actor="supplier-demo",
            data={
                "provider": "wolt",
                "delivery_location": {
                    "city": "Tel Aviv",
                    "latitude": 32.1,
                    "longitude": 34.8,
                },
            },
        )
    assert booked["n"] == 0
    assert not svc.delivery_shipments
    # Failed create must not leave a destination stamped on a pending order.
    assert "delivery_location" not in svc.orders[order_id]
    assert "delivery_plan" not in svc.orders[order_id]
