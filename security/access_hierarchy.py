"""Role surfaces for customer, staff, and other portals.

Customers and staff share a few operational tools (assessments, reports,
billing, documents). Everything else stays on the caller's own dashboard:

* a customer session cannot call ``/api/admin/`` or open a staff dashboard
* a staff session cannot open the customer dashboard or move a customer's
  private money (wallet, savings, pipeline deposit)
* a supplier, agent, or regulator session cannot read another customer's book

The HTTP gate in ``web_portal/server.py`` and the page decision used by
``/api/access/surface`` both call this module so the two stay aligned.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, Optional

ACCESS_DENIED = "Access denied"

# Staff who operate the book: assessments, reports, billing, claims, policies.
OPERATIONAL_STAFF_ROLES: FrozenSet[str] = frozenset({
    "admin",
    "underwriter",
    "claims",
    "claims_adjuster",
    "adjuster",
    "accountant",
    "actuary",
    "compliance",
    "founder",
})

# May pass the /api/admin/ prefix. Handlers still narrow further.
ADMIN_API_ROLES: FrozenSet[str] = OPERATIONAL_STAFF_ROLES | frozenset({"media"})

# The development desk shares and acknowledges notes on /admin-desk.html.
# It is not operational staff, and routes such as /api/admin/customers use
# this prefix as their only gate, so only the desk API is opened.
_DEVELOPMENT_DESK_API = "/api/admin/ai-agents/desk"

# Full-book AI/BI desk. Operational staff keep their own dashboards.
# A manager may use this path and no other /api/admin/ route.
ADMIN_AI_BI_API = "/api/admin/ai-bi"

# Another principal's own portal. Admin does not inherit these.
PRIVATE_PORTAL_PAGES: Dict[str, FrozenSet[str]] = {
    "/supplier-dashboard.html": frozenset({"supplier"}),
    "/supplier-portal.html": frozenset({"supplier"}),
    "/supplier-login.html": frozenset({"supplier"}),
    "/supplier-register.html": frozenset({"supplier"}),
    "/agent-portal.html": frozenset({"agent"}),
    "/regulator-dashboard.html": frozenset({"regulator"}),
}

# Staff tools. ``admin`` is added for every page except the private portals above.
STAFF_PAGES: Dict[str, FrozenSet[str]] = {
    "/admin.html": frozenset(),
    "/admin-portal.html": frozenset(),
    "/admin-agents.html": frozenset(),
    # SOC is an admin desk. The shell follows the same gate as /admin.html.
    "/cyber-security.html": frozenset(),
    # Same audience as /video-agents.html. The embed stays available to media.
    "/storyboard-editor.html": frozenset({"media"}),
    "/admin-desk.html": frozenset({
        "actuary", "underwriter", "claims", "claims_adjuster", "adjuster",
        "accountant", "compliance", "founder", "development",
    }),
    "/admin-foundations.html": frozenset(),
    "/admin-supplier-dashboard.html": frozenset(),
    "/admin-media.html": frozenset({"media"}),
    "/underwriter-dashboard.html": frozenset({"underwriter"}),
    "/chat-process-review.html": frozenset({
        "underwriter", "claims", "claims_adjuster", "claims_agent",
        "claims_manager", "adjuster",
    }),
    "/claims-adjuster-dashboard.html": frozenset({"claims", "claims_adjuster", "adjuster"}),
    "/accountant-dashboard.html": frozenset({"accountant"}),
    "/actuary-dashboard.html": frozenset({"actuary"}),
    "/customer-management.html": frozenset({"accountant", "underwriter", "claims", "claims_adjuster", "adjuster"}),
    "/unified-workbench.html": frozenset({"underwriter", "actuary", "accountant", "claims", "claims_adjuster", "adjuster"}),
    "/risk-dashboard.html": frozenset({"underwriter", "actuary"}),
    "/risk-reports-dashboard.html": frozenset({"underwriter", "actuary", "accountant"}),
    "/video-agents.html": frozenset({"media"}),
    "/pitch-dashboard.html": frozenset(),
    "/corporate-legal-dashboard.html": frozenset(),
    "/nda-dashboard.html": frozenset(),
    "/settlement-approval.html": frozenset({"accountant"}),
    "/admin-ai-report.html": frozenset({"manager"}),
    **PRIVATE_PORTAL_PAGES,
}

# The customer's own dashboard. Staff use assessments, reports, and billing
# instead of signing in as that customer.
CUSTOMER_PRIVATE_PAGES: FrozenSet[str] = frozenset({
    "/dashboard.html",
    "/savings-portfolio.html",
    "/algo-trading.html",
    # The trading screen is the customer's own money surface.
    "/trading-terminal.html",
    # Member community. Staff community admin stays /admin-foundations.html.
    "/foundation-dashboard.html",
    # Each customer's own Mislaka tool. Staff stay on the admin assessment
    # surfaces and are not given this personal view.
    "/mislaka-report.html",
    # The customer's own withdrawal request. The desk works from the
    # retention bar on /customer-management.html.
    "/wallet-withdraw-chat.html",
})

# The terminal trades the platform's one broker account, and its order routes
# need an admin session, so an admin opens this page too. No other staff role
# does, and the rest of the customer's pages stay closed to admin.
ADMIN_OPEN_CUSTOMER_PAGES: FrozenSet[str] = frozenset({
    "/trading-terminal.html",
})

# Both sides may open these. APIs still scope rows to the caller.
SHARED_OPERATIONAL_PAGES: FrozenSet[str] = frozenset({
    "/assessment-center.html",
    "/billing.html",
    "/documents.html",
    "/customer-ai-report.html",
    # Reports assembled from a customer's own uploads. The API serves the
    # customer their own, and underwriting, claims and admin any customer's.
    "/vault-report.html",
    "/risk-assessment-viewer.html",
    "/file-a-claim.html",
    "/claims-chat.html",
    "/apply.html",
    "/apply-chat.html",
})

ROLE_HOME: Dict[str, str] = {
    "admin": "/admin.html",
    "media": "/admin-media.html",
    "manager": "/admin-ai-report.html",
    "development": "/admin-desk.html",
    "underwriter": "/underwriter-dashboard.html",
    "claims": "/claims-adjuster-dashboard.html",
    "claims_adjuster": "/claims-adjuster-dashboard.html",
    "claims_agent": "/chat-process-review.html",
    "claims_manager": "/chat-process-review.html",
    "adjuster": "/claims-adjuster-dashboard.html",
    "accountant": "/accountant-dashboard.html",
    "actuary": "/actuary-dashboard.html",
    "compliance": "/admin.html",
    "founder": "/admin.html",
    "regulator": "/regulator-dashboard.html",
    "supplier": "/supplier-portal.html",
    "agent": "/agent-portal.html",
    "customer": "/dashboard.html",
}

# Customer-private mutations and the wallet read that creates a wallet row.
# Purchase history stays available to staff (it is the billing trail).
_CUSTOMER_PRIVATE_POST_PREFIXES = (
    "/api/health-wallet/deposit",
    "/api/health-wallet/purchase",
    "/api/pipeline/deposit",
    "/api/pipeline/settings",
    "/api/unified-payment/deposit",
    "/api/marketplace/wallet",
    "/api/savings/deposit",
    "/api/savings/invest",
    "/api/savings/sell",
    "/api/savings/update-risk-profile",
    "/api/balance/transfer-to-algo",
    "/api/customer/wallet-withdrawals",
)

_STAFF_ONLY_EXACT = frozenset({
    "/api/pipeline/summary",
    "/api/pipeline/market-conditions",
})


def normalize_role(role: Optional[str]) -> str:
    return str(role or "").strip().lower()


def normalize_page(path: Optional[str]) -> str:
    raw = str(path or "").split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    if len(raw) > 1 and raw.endswith("/"):
        raw = raw[:-1]
    return raw.lower()


def is_operational_staff(role: Optional[str]) -> bool:
    return normalize_role(role) in OPERATIONAL_STAFF_ROLES


def home_for_role(role: Optional[str]) -> str:
    return ROLE_HOME.get(normalize_role(role), "/login.html")


def page_roles(page: str) -> FrozenSet[str]:
    """Roles allowed to open a staff page. Admin oversees staff tools only."""
    extra = STAFF_PAGES.get(page, frozenset())
    if page in PRIVATE_PORTAL_PAGES:
        return extra
    return extra | frozenset({"admin"})


# The supplier shell is not a role-wide page. A customer or agent session
# reaches it only when that account owns the supplier or an approved agent
# grant, the same rule as the desk read.
SUPPLIER_SHELL_PAGES: FrozenSet[str] = frozenset({
    "/supplier-dashboard.html",
    "/supplier-portal.html",
    "/supplier-login.html",
})


def surface_for_session(session: Optional[Dict], role: Optional[str], path: Optional[str]) -> Dict[str, Optional[str]]:
    """Page gate for a signed-in session.

    Supplier, agent, and customer roles use the role gate first. The supplier
    shell then follows the desk: a supplier session, or a customer or agent
    session that owns that supplier or an approved agent grant.
    """
    decision = surface_decision(role, path)
    page = normalize_page(path)
    normalized_role = normalize_role(role)
    if page not in SUPPLIER_SHELL_PAGES or normalized_role not in ("customer", "agent"):
        return decision
    from services.referral_reward_service import supplier_shell_open
    if supplier_shell_open(session):
        return {
            "allowed": True,
            "redirect": None,
            "surface": "staff",
            "role": normalized_role,
        }
    return {
        "allowed": False,
        "redirect": home_for_role(normalized_role),
        "surface": "staff",
        "role": normalized_role,
    }


def surface_decision(role: Optional[str], path: Optional[str]) -> Dict[str, Optional[str]]:
    """Decide whether this role may render ``path``.

    Unknown pages stay open (marketing, login, settings). Known dashboards
    redirect to the role's own home instead of rendering the other side.
    """
    normalized_role = normalize_role(role)
    page = normalize_page(path)
    if not normalized_role:
        return {"allowed": True, "redirect": None, "surface": "anonymous", "role": ""}

    if page in SHARED_OPERATIONAL_PAGES:
        return {"allowed": True, "redirect": None, "surface": "shared", "role": normalized_role}

    if page in CUSTOMER_PRIVATE_PAGES:
        if normalized_role == "customer":
            return {"allowed": True, "redirect": None, "surface": "customer", "role": normalized_role}
        if normalized_role == "admin" and page in ADMIN_OPEN_CUSTOMER_PAGES:
            return {"allowed": True, "redirect": None, "surface": "customer", "role": normalized_role}
        return {
            "allowed": False,
            "redirect": home_for_role(normalized_role),
            "surface": "customer_private",
            "role": normalized_role,
        }

    if page in STAFF_PAGES:
        allowed = page_roles(page)
        if normalized_role in allowed:
            return {"allowed": True, "redirect": None, "surface": "staff", "role": normalized_role}
        return {
            "allowed": False,
            "redirect": home_for_role(normalized_role),
            "surface": "staff",
            "role": normalized_role,
        }

    return {"allowed": True, "redirect": None, "surface": "public", "role": normalized_role}


_CUSTOMER_PERSONAL_MISLAKA = "/api/assessment-center/mislaka/personal"


def _customer_private_api(method: str, path: str) -> bool:
    if path == _CUSTOMER_PERSONAL_MISLAKA or path.startswith(_CUSTOMER_PERSONAL_MISLAKA + "/"):
        return method in ("GET", "POST")
    if path == "/api/health-wallet" and method in ("GET", "POST"):
        return True
    if method == "GET":
        if path.startswith("/api/health-wallet/") and not path.startswith("/api/health-wallet/purchases"):
            return True
        return False
    if method != "POST":
        return False
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _CUSTOMER_PRIVATE_POST_PREFIXES)


def api_denial(role: Optional[str], method: str, path: Optional[str]) -> Optional[str]:
    """Return an error string when this role must not call the path.

    ``None`` means this gate does not deny. Handlers still enforce ownership.
    Anonymous callers are left to the handler so test-mode probes and the
    existing 401/403 responses stay intact.
    """
    normalized_role = normalize_role(role)
    if not normalized_role:
        return None
    normalized_path = normalize_page(path)
    normalized_method = str(method or "GET").strip().upper()

    if normalized_path.startswith("/api/admin/"):
        if normalized_role in ADMIN_API_ROLES:
            return None
        if normalized_role == "manager" and (
            normalized_path == ADMIN_AI_BI_API
            or normalized_path.startswith(ADMIN_AI_BI_API + "/")
        ):
            return None
        if normalized_role == "development" and (
            normalized_path == _DEVELOPMENT_DESK_API
            or normalized_path.startswith(_DEVELOPMENT_DESK_API + "/")
        ):
            return None
        return ACCESS_DENIED

    if normalized_path in _STAFF_ONLY_EXACT:
        if not is_operational_staff(normalized_role):
            return ACCESS_DENIED
        return None

    if _customer_private_api(normalized_method, normalized_path):
        if normalized_role != "customer":
            return ACCESS_DENIED
        return None

    return None
