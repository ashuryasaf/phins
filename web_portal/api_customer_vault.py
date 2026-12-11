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

``GET /api/vault/customer/<id>/model-reader``
    What the private model reader (``services/vault/model_reader.py``)
    proposed from the customer's court papers, credit reports, payslips and
    policy schedules, with the same readers and the same audit rule. Reading
    it starts nothing.

``GET /api/vault/customer/<id>/model-reader/status``
    Which of the customer's documents are queued, being read or failed. It
    carries document ids and states only, so a page can wait for a reading
    without asking for the readings again.

``POST /api/vault/customer/<id>/model-reader/read`` with ``{"document_id"}``
    Staff only. Queues one document for the model and answers at once (202);
    the request is on the audit trail before the document is queued. A
    customer cannot start a read.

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
_MODEL_READER = re.compile(r"^/api/vault/customer/(?P<customer>[^/]+)/model-reader$")
_MODEL_READER_STATUS = re.compile(r"^/api/vault/customer/(?P<customer>[^/]+)/model-reader/status$")
_MODEL_READER_READ = re.compile(r"^/api/vault/customer/(?P<customer>[^/]+)/model-reader/read$")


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


def _audit(session: Dict[str, Any], action: str, customer_id: str, details: Dict[str, Any]) -> bool:
    """Write one audit row. False when there is no audit service or it raised."""
    portal = _portal()
    audit = getattr(portal, "audit", None) if portal is not None else None
    if audit is None or not hasattr(audit, "log"):
        logger.error("vault: no audit service, so %s is refused", action)
        return False
    try:
        audit.log(actor=_actor(session), action=action, entity="customer", entity_id=customer_id,
                  details={"role": _role(session), **details})
        return True
    except Exception:
        logger.exception("vault: the audit row for %s could not be written", action)
        return False


def _reader(session: Optional[Dict[str, Any]], requested: str, what: str):
    """Who is asking and for which customer: ``(error, customer_id, customer, staff)``."""
    if not session:
        return (401, {"error": "Authentication required"}), "", {}, False
    role = _role(session)
    staff = role in MEDICAL_STAFF_ROLES
    if not staff and role != "customer":
        return (403, {"error": f"This role cannot read {what}"}), "", {}, False

    from web_portal.api_assessment_center import _portal_customers, _resolve_customer

    requested = "" if requested.lower() == "me" else requested
    if staff:
        # The roles above are the whole gate for a staff read. The Assessment
        # Center resolver is not consulted: its staff set is a different one.
        if not requested:
            return (400, {"error": "customer_id required"}), "", {}, True
        customer_id = requested
    else:
        customer_id, error = _resolve_customer(session, requested)
        if error:
            return ((401 if error == "Authentication required" else 403), {"error": error}), "", {}, False
        if not customer_id:
            return (400, {"error": "customer_id required"}), "", {}, False

    customers = _portal_customers()
    try:
        customer = customers.get(customer_id)
    except Exception:
        customer = None
    if staff and not isinstance(customer, dict):
        return (404, {"error": "Customer not found"}), "", {}, True
    return None, customer_id, customer if isinstance(customer, dict) else {}, staff


def _medical_report(session: Optional[Dict[str, Any]], requested: str) -> Tuple[int, Dict[str, Any]]:
    error, customer_id, customer, staff = _reader(session, requested, "a customer's medical portfolio")
    if error:
        return error

    from services.vault import medical_report
    from web_portal.api_assessment_center import _service

    result = medical_report.report_for_customer(customer_id, customer, _service().document_service)
    if staff and not _record_staff_read(session, customer_id, result["report"]):
        return 503, {"error": "The access record could not be written, so the report is not served"}
    return 200, result


def _model_reader(session: Optional[Dict[str, Any]], requested: str) -> Tuple[int, Dict[str, Any]]:
    error, customer_id, customer, staff = _reader(session, requested, "what was read from a customer's documents")
    if error:
        return error

    from services.vault import model_reader_store
    from web_portal.api_assessment_center import _service

    overview = model_reader_store.get_service().overview(
        customer_id, customer, _service().document_service, staff=staff)
    if staff and not _audit(session, "vault.model_reader.read", customer_id, {
            "documents_read": overview["summary"]["documents_read"],
            "proposals": overview["summary"]["proposals"]}):
        return 503, {"error": "The access record could not be written, so the readings are not served"}
    return 200, overview


def _model_reader_status(session: Optional[Dict[str, Any]], requested: str) -> Tuple[int, Dict[str, Any]]:
    error, customer_id, _customer, _staff = _reader(session, requested, "what was read from a customer's documents")
    if error:
        return error

    from services.vault import model_reader_store

    return 200, {"customer_id": customer_id, "documents": model_reader_store.get_service().progress(customer_id)}


class _NotRecorded(Exception):
    pass


def _model_reader_read(session: Optional[Dict[str, Any]], requested: str, body: Any) -> Tuple[int, Dict[str, Any]]:
    if not session:
        return 401, {"error": "Authentication required"}
    if _role(session) not in MEDICAL_STAFF_ROLES:
        return 403, {"error": "Only underwriting, claims and admin staff can send a document to the model reader"}
    error, customer_id, customer, _staff = _reader(session, requested, "what was read from a customer's documents")
    if error:
        return error
    document_id = str((body or {}).get("document_id") or "").strip() if isinstance(body, dict) else ""
    if not document_id:
        return 400, {"error": "document_id required"}

    from services.vault import model_reader_store
    from web_portal.api_assessment_center import _service

    def before_queue(candidate, settings) -> None:
        if not _audit(session, "vault.model_reader.requested", customer_id, {
                "document_id": candidate.document_id, "document_sha256": candidate.sha256,
                "document_type": candidate.kind.get("type", ""), "model": settings.model, "where": settings.where}):
            raise _NotRecorded()

    def on_stored(record: Dict[str, Any]) -> None:
        _audit(session, "vault.model_reader.stored", customer_id, {
            "document_id": record["document_id"], "reading_id": record["id"],
            "record_sha256": record["record_sha256"], "proposed": record["proposed"],
            "not_kept": record["not_kept"]})

    try:
        return model_reader_store.get_service().request_read(
            customer_id, customer, _service().document_service, document_id,
            before_queue=before_queue, on_stored=on_stored)
    except _NotRecorded:
        return 503, {"error": "The access record could not be written, so the document was not sent"}


def dispatch_get(path: str, session: Optional[Dict[str, Any]], query_params: Dict[str, List[str]]) -> Result:
    path = path.rstrip("/")
    for pattern, handler, name in ((_MEDICAL_REPORT, _medical_report, "medical report"),
                                   (_MODEL_READER, _model_reader, "model reader"),
                                   (_MODEL_READER_STATUS, _model_reader_status, "model reader status")):
        match = pattern.match(path)
        if not match:
            continue
        try:
            return handler(session, unquote(match.group("customer")).strip())
        except Exception:
            logger.exception("vault: %s failed", name)
            return 500, {"error": "Internal server error"}
    return 404, {"error": "Not found"}


def dispatch_post(path: str, session: Optional[Dict[str, Any]], body: Any) -> Result:
    match = _MODEL_READER_READ.match(path.rstrip("/"))
    if not match:
        return 404, {"error": "Not found"}
    try:
        return _model_reader_read(session, unquote(match.group("customer")).strip(), body)
    except Exception:
        logger.exception("vault: model reader request failed")
        return 500, {"error": "Internal server error"}
