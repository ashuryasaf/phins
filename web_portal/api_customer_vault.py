"""Customer data vault: reports assembled from a customer's uploaded documents.

``GET /api/vault/customer/<id>/reports/medical``
    The medical portfolio (``services/vault/medical_report.py``) as JSON plus
    its letterhead document. ``<id>`` may be ``me`` for a customer session.

Who may read it:

- the customer, for their own id only;
- staff whose work needs medical evidence: admin, underwriting and claims.
  Every staff read goes to the platform audit trail (``AuditService``) before
  the report is returned, and the report is not served when there is no audit
  service or that call raises.
  ``AuditService`` keeps a row in memory when its database write fails and
  does not report it, so this is an audit row, not yet a durable access log.

Actuary and analyst roles read aggregates elsewhere and are refused here.
Nothing is written to the customer's documents, facts or identity.

The report covers the documents ``DocumentProcessingService`` lists for the
customer. The web server gives that service no database, so its record of an
upload is in process memory and the report is empty after a restart; the
files stay on disk. Design defect D1, closed by the vault object store (U2).
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

logger = logging.getLogger(__name__)

API_PREFIXES = ("/api/vault/",)

MEDICAL_STAFF_ROLES = frozenset({
    "admin", "underwriter", "underwriting_admin",
    "claims", "claims_adjuster", "claims_agent", "claims_manager",
})

Result = Optional[Tuple[int, Dict[str, Any]]]

_MEDICAL_REPORT = re.compile(r"^/api/vault/customer/(?P<customer>[^/]+)/reports/medical$")


def _portal():
    return sys.modules.get("web_portal.server") or sys.modules.get("server")


def _role(session: Optional[Dict[str, Any]]) -> str:
    return str((session or {}).get("role") or "").lower()


def _actor(session: Dict[str, Any]) -> str:
    return str(session.get("username") or session.get("user_id") or _role(session) or "staff")


def _record_staff_read(session: Dict[str, Any], customer_id: str, report: Dict[str, Any]) -> bool:
    """Audit a staff read. False when there is no audit service or it raised."""
    portal = _portal()
    audit = getattr(portal, "audit", None) if portal is not None else None
    if audit is None or not hasattr(audit, "log"):
        logger.error("vault: no audit service, so a staff read of a medical report is refused")
        return False
    try:
        audit.log(
            actor=_actor(session), action="vault.medical_report.read", entity="customer", entity_id=customer_id,
            details={
                "role": _role(session),
                "report_sha256": report["seal"]["report_sha256"],
                "documents_used": report["summary"]["documents_used"],
            },
        )
        return True
    except Exception:
        logger.exception("vault: the audit row for a medical report read could not be written")
        return False


def _medical_report(session: Optional[Dict[str, Any]], requested: str) -> Tuple[int, Dict[str, Any]]:
    if not session:
        return 401, {"error": "Authentication required"}
    role = _role(session)
    staff = role in MEDICAL_STAFF_ROLES
    if not staff and role != "customer":
        return 403, {"error": "This role cannot read a customer's medical portfolio"}

    from web_portal.api_assessment_center import _portal_customers, _resolve_customer, _service

    requested = "" if requested.lower() == "me" else requested
    if staff:
        # The roles above are the whole gate for a staff read. The Assessment
        # Center resolver is not consulted: its staff set is a different one.
        if not requested:
            return 400, {"error": "customer_id required"}
        customer_id = requested
    else:
        customer_id, error = _resolve_customer(session, requested)
        if error:
            return (401 if error == "Authentication required" else 403), {"error": error}
        if not customer_id:
            return 400, {"error": "customer_id required"}

    customers = _portal_customers()
    try:
        customer = customers.get(customer_id)
    except Exception:
        customer = None
    if staff and not isinstance(customer, dict):
        return 404, {"error": "Customer not found"}

    from services.vault import medical_report

    result = medical_report.report_for_customer(
        customer_id, customer if isinstance(customer, dict) else {}, _service().document_service)
    if staff and not _record_staff_read(session, customer_id, result["report"]):
        return 503, {"error": "The access record could not be written, so the report is not served"}
    return 200, result


def dispatch_get(path: str, session: Optional[Dict[str, Any]], query_params: Dict[str, List[str]]) -> Result:
    path = path.rstrip("/")
    match = _MEDICAL_REPORT.match(path)
    if not match:
        return 404, {"error": "Not found"}
    try:
        return _medical_report(session, unquote(match.group("customer")).strip())
    except Exception:
        logger.exception("vault: medical report failed")
        return 500, {"error": "Internal server error"}
