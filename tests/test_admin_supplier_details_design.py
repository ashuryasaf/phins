"""Integrity checks for the Admin Supplier Details letterhead sheet.

The Supplier Details modal previously used ``background: var(--bg-card)``,
but ``--bg-card`` is undefined on the unified surface, so the panel was
transparent. The redesign must keep every supplier field and action while
rendering an opaque PHINS letterhead sheet.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "web_portal" / "static" / "admin-supplier-dashboard.html"
PORTAL = ROOT / "web_portal" / "static" / "supplier-portal.html"


def _html() -> str:
    return PAGE.read_text(encoding="utf-8")


def test_supplier_details_modal_is_opaque_phins_letterhead():
    html = _html()
    assert 'id="supplier-modal"' in html
    assert "supplier-detail-doc" in html
    assert "supplier-detail-banner" in html
    assert "supplier-detail-gold" in html
    assert 'id="modal-body"' in html
    assert 'id="modal-actions"' in html
    assert 'id="modal-kicker"' in html
    assert 'id="modal-title"' in html
    # Opaque white sheet on the letterhead panel (not undefined --bg-card).
    assert ".modal-content.supplier-detail-doc" in html
    assert "background: #ffffff" in html
    assert "color: #12284c" in html
    modal_css = html.split(".modal-content.supplier-detail-doc")[1].split(".supplier-detail-banner")[0]
    assert "var(--bg-card)" not in modal_css
    assert "#ffffff" in modal_css
    # Primary actions stay pinned outside the scroll pane (sibling, not child).
    scroll_then_actions = html.split('class="supplier-detail-scroll">', 1)[1]
    before_actions, sep, after_actions = scroll_then_actions.partition(
        'class="supplier-detail-actions"'
    )
    assert sep
    assert 'id="modal-body"' in before_actions
    assert before_actions.count("</div>") >= 2  # body + scroll close
    assert 'id="modal-actions"' in after_actions
    assert 'id="modal-body"' not in after_actions


def test_supplier_details_render_preserves_all_fields_and_actions():
    html = _html()
    # Profile / AI / business labels that staff rely on.
    for label in (
        "Company Name",
        "Supplier Type",
        "Contact",
        "Phone",
        "Website",
        "Status",
        "Trust Score",
        "Risk Score",
        "AI Recommendation",
        "Commission Rate",
        "Business Registration",
        "License Number",
        "Description",
        "Address",
    ):
        assert label in html, label

    # Same API + status transitions as before.
    assert "/api/admin/suppliers/${id}" in html
    assert "approveSupplier(" in html
    assert "rejectSupplier(" in html
    assert "suspendSupplier(" in html
    assert "reactivateSupplier(" in html
    assert "formatSupplierAddress" in html
    assert "setSupplierModalTitle" in html
    assert "formatCommissionPct" in html
    # Address parts must be escaped — never raw join of supplier fields.
    assert "].filter(Boolean).map(esc)" in html
    assert "[supplier.address, supplier.city, supplier.state, supplier.postal_code, supplier.country].filter(Boolean).join" not in html
    assert "pctScore(commission)" not in html


def _commission_formatter(page: Path, name: str) -> str:
    """The page's own formatter source, cut out so node can run it."""
    html = page.read_text(encoding="utf-8")
    start = html.index(f"function {name}(")
    return html[start:html.index("\n    }", start) + len("\n    }")]


def test_commission_rate_is_shown_as_the_server_sends_it():
    html = _html()
    portal = PORTAL.read_text(encoding="utf-8")

    # The stored commission_rate has two units; neither page rescales it.
    assert "(n > 0 && n <= 1) ? (n * 100) : n" not in html
    assert "supplier.commission_rate)" not in html
    assert "formatCommissionPct(supplier.commission_rate_pct)" in html
    assert "(data.commission_rate || 0) * 100" not in portal
    assert "data.commission_rate)" not in portal
    assert "formatCommissionRate(data.commission_rate_pct)" in portal

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    cases = [11, 8, 8.5, 0.5, 1, 25, 0, None, "", "abc", -3]
    expected = ["11%", "8%", "8.5%", "0.5%", "1%", "25%", "0%", "N/A", "N/A", "N/A", "N/A"]
    for page, name in ((PAGE, "formatCommissionPct"), (PORTAL, "formatCommissionRate")):
        script = (
            _commission_formatter(page, name)
            + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map({name})));"
        )
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == expected, name


def test_invitation_list_shows_default_for_an_override_registration_ignores():
    html = _html()
    assert "${invitationOverrideLabel(i.commission_override)}" in html
    assert "i.commission_override ? i.commission_override + '%'" not in html
    assert "i.commission_override != null" not in html

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    default = '<span class="muted-text">Default</span>'
    cases = [8, 0.5, "8.5", 25, 0, "0", -5, None, "", "abc", True]
    expected = ["8%", "0.5%", "8.5%", "25%"] + [default] * 7
    script = (
        "const esc = (v) => String(v);\n"
        + _commission_formatter(PAGE, "formatCommissionPct") + "\n"
        + _commission_formatter(PAGE, "invitationOverrideLabel")
        + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(invitationOverrideLabel)));"
    )
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == expected
