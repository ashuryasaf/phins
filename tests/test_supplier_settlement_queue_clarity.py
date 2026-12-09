"""Admin supplier cashflow queue: ready vs awaiting, sync from order status."""

from __future__ import annotations

import pytest

from services.supply_chain_ecosystem_service import SupplyChainEcosystemService


def _bare_service() -> SupplyChainEcosystemService:
    import threading

    svc = SupplyChainEcosystemService.__new__(SupplyChainEcosystemService)
    svc.orders = {}
    svc.pending_settlements = {}
    svc.suppliers = {}
    svc.settlement_history = []
    svc.ledger = {}
    svc.ledger_chain = []
    svc.nft_ledger = {}
    svc.secret_key = "TEST"
    svc._settlement_lock = threading.RLock()
    return svc


def test_get_pending_settlements_includes_awaiting_only_suppliers():
    svc = _bare_service()
    svc.orders["ORD-WAIT"] = {
        "id": "ORD-WAIT",
        "supplier_id": "SUP-WAIT",
        "supplier_payout": 55.0,
        "settlement_status": "awaiting_customer_approval",
        "item_name": "Consult",
        "customer_id": "CUST-1",
        "customer_name": "Pat",
    }
    out = svc.get_pending_settlements()
    assert "SUP-WAIT" in out
    assert out["SUP-WAIT"]["ready_for_payout_amount"] == 0.0
    assert out["SUP-WAIT"]["pending_amount"] == 0.0
    assert out["SUP-WAIT"]["awaiting_customer_approval_amount"] == 55.0
    assert out["SUP-WAIT"]["awaiting_customer_approval_orders"] == 1


def test_get_pending_settlements_resyncs_ready_queue_from_order_status():
    svc = _bare_service()
    svc.orders["ORD-READY"] = {
        "id": "ORD-READY",
        "supplier_id": "SUP-READY",
        "supplier_payout": 40.0,
        "settlement_status": "pending_admin_payout",
        "completed_date": "2026-01-02T00:00:00Z",
        "customer_approval": {"approved_at": "2026-01-01T00:00:00Z"},
    }
    # Queue empty after restart — order seal still says ready for admin.
    assert svc.pending_settlements == {}
    out = svc.get_pending_settlements("SUP-READY")
    assert out["ready_for_payout_amount"] == 40.0
    assert out["pending_amount"] == 40.0
    assert len(out["orders"]) == 1
    assert out["orders"][0]["order_id"] == "ORD-READY"
    assert out["orders"][0].get("restored_from_order") is True

    # Idempotent: second sync does not duplicate.
    again = svc.get_pending_settlements("SUP-READY")
    assert again["ready_for_payout_orders"] == 1
    assert len(svc.pending_settlements["SUP-READY"]) == 1


def test_process_settlement_syncs_before_payout(monkeypatch):
    svc = _bare_service()
    svc.orders["ORD-PAY"] = {
        "id": "ORD-PAY",
        "supplier_id": "SUP-PAY",
        "supplier_payout": 12.5,
        "settlement_status": "pending_admin_payout",
        "completed_date": "2026-01-03T00:00:00Z",
        "customer_approval": {},
    }
    monkeypatch.setattr(svc, "_record_ledger_entry", lambda *a, **k: None)
    result = svc.process_settlement("SUP-PAY", processed_by="accountant")
    assert result["success"] is True
    assert float(result["amount"]) == 12.5
    assert svc.orders["ORD-PAY"]["settlement_status"] == "settled"
    assert svc.pending_settlements.get("SUP-PAY") == []


def test_customer_approved_is_not_payable_until_complete_order(monkeypatch):
    """Bare customer_approved must not Process Payout (avoids double-pay)."""
    svc = _bare_service()
    svc.orders["ORD-CA"] = {
        "id": "ORD-CA",
        "supplier_id": "SUP-CA",
        "supplier_payout": 33.0,
        "status": "delivered",
        "settlement_status": "customer_approved",
        "settlement_phase": "ready_for_payout",
        "customer_id": "CUST-1",
        "item_name": "Visit",
        "total_amount": 40.0,
        "commission": 7.0,
        "customer_approval": {"approved_at": "2026-01-04T00:00:00Z"},
        "requires_customer_settlement_approval": True,
    }
    # Stale queue row for settled peer + mistaken customer_approved queue entry.
    svc.orders["ORD-DONE"] = {
        "id": "ORD-DONE",
        "supplier_id": "SUP-CA",
        "supplier_payout": 99.0,
        "settlement_status": "settled",
    }
    svc.pending_settlements["SUP-CA"] = [
        {"order_id": "ORD-DONE", "amount": 99.0, "settlement_status": "pending_admin_payout"},
        {"order_id": "ORD-CA", "amount": 33.0, "settlement_status": "customer_approved"},
    ]
    svc.suppliers["SUP-CA"] = {"id": "SUP-CA"}
    monkeypatch.setattr(svc, "_record_ledger_entry", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_accrue_gmv_commission_for_order", lambda *a, **k: None)

    out = svc.get_pending_settlements("SUP-CA")
    assert out["ready_for_payout_amount"] == 0.0
    assert out["orders"] == []

    # Paying while only customer_approved must be a no-op (no cash moved).
    skipped = svc.process_settlement("SUP-CA", processed_by="accountant")
    assert float(skipped.get("amount") or 0) == 0.0
    assert svc.orders["ORD-CA"]["settlement_status"] == "customer_approved"

    # After complete_order stamps pending_admin_payout, pay exactly once.
    svc.complete_order("ORD-CA", completed_by="system")
    assert svc.orders["ORD-CA"]["settlement_status"] == "pending_admin_payout"
    paid = svc.process_settlement("SUP-CA", processed_by="accountant")
    assert float(paid["amount"]) == 33.0
    assert paid.get("order_ids") == ["ORD-CA"]
    assert svc.orders["ORD-CA"]["settlement_status"] == "settled"

    # Retrying complete_order after payout finishes fulfillment only — no re-queue.
    try:
        svc.complete_order("ORD-CA", completed_by="retry")
        assert False, "expected already-completed refusal"
    except ValueError:
        pass
    assert svc.pending_settlements.get("SUP-CA") in (None, [])
    assert svc.orders["ORD-CA"]["settlement_status"] == "settled"


def test_complete_order_queues_under_settlement_lock(monkeypatch):
    """complete_order must append under _settlement_lock (same as sync/process)."""
    svc = _bare_service()
    svc.suppliers["SUP-C"] = {"id": "SUP-C"}
    svc.orders["ORD-C"] = {
        "id": "ORD-C",
        "supplier_id": "SUP-C",
        "customer_id": "CUST-1",
        "item_name": "Visit",
        "status": "delivered",
        "settlement_status": "customer_approved",
        "total_amount": 40.0,
        "commission": 7.0,
        "supplier_payout": 33.0,
        "requires_customer_settlement_approval": True,
        "customer_approval": {"approved_at": "2026-01-06T00:00:00Z"},
    }
    monkeypatch.setattr(svc, "_record_ledger_entry", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_accrue_gmv_commission_for_order", lambda *a, **k: None)
    svc.complete_order("ORD-C", completed_by="system")
    assert svc.orders["ORD-C"]["settlement_status"] == "pending_admin_payout"
    assert len(svc.pending_settlements["SUP-C"]) == 1
    # Second complete refuses; queue stays one row.
    try:
        svc.complete_order("ORD-C", completed_by="retry")
        assert False, "expected already-completed refusal"
    except ValueError:
        pass
    assert len(svc.pending_settlements["SUP-C"]) == 1


def test_sync_dedupes_duplicate_queue_rows_and_restores_legacy_completed(monkeypatch):
    svc = _bare_service()
    svc.orders["ORD-LEG"] = {
        "id": "ORD-LEG",
        "supplier_id": "SUP-LEG",
        "supplier_payout": 22.0,
        "status": "completed",
        # Legacy unpaid completed: no settlement_status stamp.
        "completed_date": "2026-01-05T00:00:00Z",
    }
    svc.pending_settlements["SUP-LEG"] = [
        {"order_id": "ORD-LEG", "amount": 22.0, "settlement_status": "pending_admin_payout"},
        {"order_id": "ORD-LEG", "amount": 22.0, "settlement_status": "pending_admin_payout"},
    ]
    monkeypatch.setattr(svc, "_record_ledger_entry", lambda *a, **k: None)
    out = svc.get_pending_settlements("SUP-LEG")
    assert out["ready_for_payout_amount"] == 22.0
    assert len(out["orders"]) == 1
    assert svc.orders["ORD-LEG"]["settlement_status"] == "pending_admin_payout"
    result = svc.process_settlement("SUP-LEG", processed_by="accountant")
    assert float(result["amount"]) == 22.0
    assert svc.orders["ORD-LEG"]["settlement_status"] == "settled"


def test_restart_does_not_requeue_blank_completed_paid_on_ledger(monkeypatch):
    """Blank settlement_status + completed must not Process Payout twice after restart."""
    svc = _bare_service()
    svc.suppliers["SUP-RST"] = {"id": "SUP-RST"}
    svc.orders["ORD-RST"] = {
        "id": "ORD-RST",
        "supplier_id": "SUP-RST",
        "customer_id": "CUST-1",
        "item_name": "Visit",
        "status": "completed",
        "supplier_payout": 44.0,
        "total_amount": 50.0,
        "commission": 6.0,
        "settlement_status": "pending_admin_payout",
        "completed_date": "2026-01-07T00:00:00Z",
    }
    # Real ledger write so the settlement book survives a queue wipe.
    paid = svc.process_settlement("SUP-RST", processed_by="accountant")
    assert float(paid["amount"]) == 44.0
    assert svc.orders["ORD-RST"]["settlement_status"] == "settled"
    assert any(
        str(e.get("entry_type") or "") == "settlement"
        for e in svc.ledger.values()
    )

    # Simulate restart: queue empty, history empty, order stamp wiped (pre-column).
    svc.pending_settlements = {}
    svc.settlement_history = []
    svc.orders["ORD-RST"]["settlement_status"] = ""
    svc.orders["ORD-RST"].pop("settled_at", None)
    svc.orders["ORD-RST"].pop("settled_by", None)
    svc.orders["ORD-RST"]["status"] = "completed"

    out = svc.get_pending_settlements("SUP-RST")
    assert out["ready_for_payout_amount"] == 0.0
    assert out["orders"] == []
    assert svc.orders["ORD-RST"]["settlement_status"] == "settled"
    assert svc.orders["ORD-RST"].get("settled_at")

    again = svc.process_settlement("SUP-RST", processed_by="accountant")
    assert float(again.get("amount") or 0) == 0.0
    assert svc.orders["ORD-RST"]["settlement_status"] == "settled"


def test_completion_keeps_settled_payout_closed(monkeypatch):
    """Completing a paid delivered order must not reopen Process Payout."""
    svc = _bare_service()
    svc.orders["ORD-MAN"] = {
        "id": "ORD-MAN",
        "supplier_id": "SUP-MAN",
        "customer_id": "CUST-1",
        "item_name": "Visit",
        "status": "delivered",
        "total_amount": 40.0,
        "commission": 4.0,
        "supplier_payout": 18.0,
        "settlement_status": "settled",
        "settlement_phase": "paid_out",
        "settled_at": "2026-01-05T00:00:00+00:00",
        "requires_customer_settlement_approval": True,
        "customer_approval": {"approved_at": "2026-01-04T00:00:00Z"},
    }
    svc.suppliers["SUP-MAN"] = {
        "id": "SUP-MAN",
        "total_orders": 0,
        "completed_orders": 0,
        "total_revenue": 0,
        "total_commission_paid": 0,
    }
    monkeypatch.setattr(svc, "_record_ledger_entry", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_accrue_gmv_commission_for_order", lambda *a, **k: None)

    done = svc.complete_order("ORD-MAN", completed_by="admin")
    assert done["success"] is True
    assert done.get("already_settled") is True
    assert svc.orders["ORD-MAN"]["status"] == "completed"
    assert svc.orders["ORD-MAN"]["settlement_status"] == "settled"
    assert svc.pending_settlements.get("SUP-MAN") in (None, [])

    paid = svc.process_settlement("SUP-MAN", processed_by="accountant")
    assert float(paid.get("amount") or 0) == 0.0
