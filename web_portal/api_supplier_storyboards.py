"""Private text storyboards in the supplier desk. No media or financial writes."""

import json
import logging
import re
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone


PAGE_SIZE = 10
BOARD_ID = re.compile(r"SSB-[0-9a-f]{32}\Z")
logger = logging.getLogger(__name__)


def _owner(session, suppliers, write):
    role = session.get("role")
    if role == "supplier":
        sid = session.get("supplier_id") or session.get("username")
    elif not write and role in ("agent", "customer") and session.get("customer_id"):
        # Same account-to-supplier mapping as role switch. An agent grant
        # alone (without an owned supplier) cannot select a supplier's drafts.
        from services.referral_reward_service import supplier_access
        grant = supplier_access(session["customer_id"]) or {}
        sid = grant.get("supplier_id")
    else:
        return None
    supplier = suppliers.get(sid) or {}
    if str(supplier.get("status") or "").strip().lower() != "approved" or supplier.get("portal_active") is not True:
        return None
    if role != "supplier" and supplier.get("customer_id") not in (None, "", session["customer_id"]):
        return None
    return sid


def _text(value, limit, required=True):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("Invalid text length")
    if any((ord(c) < 32 and c not in "\n\r\t") or 0xd800 <= ord(c) <= 0xdfff for c in value):
        raise ValueError("Invalid text character")
    value = value.strip()
    if required and not value:
        raise ValueError("A title and visual direction for each scene are required")
    return value


def _edit(owner, data, delete):
    fields = {"id", "revision"} if delete else {"id", "revision", "title", "scenes", "create_key"}
    if not isinstance(data, dict) or set(data) - fields:
        raise ValueError("Unknown storyboard field")
    if delete or "id" in data or "revision" in data:
        bid, revision = data.get("id"), data.get("revision")
        if ("create_key" in data or not isinstance(bid, str) or not BOARD_ID.fullmatch(bid) or
                type(revision) is not int or not 1 <= revision < 2**31):
            raise ValueError("A valid draft id and revision are required")
    else:
        # A browser retries an unacknowledged save with the same key. Scope
        # the resulting ID to the owner; never overwrite on a create retry.
        key = data.get("create_key", uuid.uuid4().hex)
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
            raise ValueError("Invalid draft creation key")
        bid, revision = "SSB-" + uuid.uuid5(uuid.NAMESPACE_URL, f"supplier-board/{owner}/{key}").hex, None
    if delete:
        return bid, revision, None
    title = _text(data.get("title"), 120)
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or not 1 <= len(scenes) <= 16:
        raise ValueError("A storyboard needs 1 to 16 scenes")
    clean = []
    for scene in scenes:
        if not isinstance(scene, dict) or set(scene) - {"visual", "narration", "seconds"}:
            raise ValueError("Invalid scene")
        seconds = scene.get("seconds")
        if type(seconds) is not int or not 1 <= seconds <= 120:
            raise ValueError("Scene length must be 1 to 120 whole seconds")
        clean.append({"visual": _text(scene.get("visual"), 600),
                      "narration": _text(scene.get("narration", ""), 1200, False),
                      "seconds": seconds})
    return bid, revision, {"id": bid, "supplier_id": owner, "title": title, "scenes": clean,
                           "revision": (revision or 0) + 1,
                           "updated_at": datetime.now(timezone.utc).isoformat()}


def _request(handler, session, service, database, query, action):
    if not session:
        return 401, {"error": "Authentication required"}
    if service is None:
        return 503, {"error": "Supplier desk unavailable"}
    owner = _owner(session, service.suppliers, action != "list")
    if not owner:
        return 403, {"error": "An active supplier desk is required"}

    try:
        if action == "list":
            pages = query.get("page", ["1"])
            if (set(query) - {"page"} or len(pages) != 1 or
                    not re.fullmatch(r"[1-9][0-9]{0,5}", pages[0])):
                raise ValueError("Invalid storyboard list parameters")
            page = int(pages[0])
        else:
            if query:
                raise ValueError("Unexpected storyboard query")
            max_bytes = 512 * 1024
            length = int(handler.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("Invalid content length")
            if length > max_bytes:
                handler.close_connection = True
                return 413, {"error": "Storyboard too large"}
            bid, revision, board = _edit(owner, handler._read_small_json_object(max_bytes),
                                         action == "delete")
    except ValueError as exc:
        return 400, {"error": str(exc)}

    context = nullcontext(None)
    if database:
        from database.manager import DatabaseManager
        context = DatabaseManager().session_scope()
    with context as db:
        store = db.suppliers if db is not None else service
        if db is not None and not store.storyboard_desk_open(owner):
            return 403, {"error": "An active supplier desk is required"}
        if action == "list":
            items, total = store.storyboard_page(owner, page, PAGE_SIZE)
            return 200, {"items": items, "total": total, "page": page, "page_size": PAGE_SIZE,
                         "can_edit": session.get("role") == "supplier"}
        status = store.write_storyboard(owner, bid, revision, board)
        if status == 404:
            return status, {"error": "Storyboard not found"}
        if status == 409:
            return status, {"error": "Draft changed; reload before saving"}
        return status, {"board": board} if board else {"deleted": True}


def serve(handler, session, service, database, query, action):
    try:
        status, response = _request(handler, session, service, database, query, action)
    except Exception as exc:
        # Database exceptions can include the SQL parameters (private copy).
        logger.warning("Supplier storyboard unavailable (%s)", type(exc).__name__)
        status, response = 503, {"error": "Supplier storyboard unavailable"}
    handler._set_json_headers(status)
    handler.wfile.write(json.dumps(response).encode("utf-8"))
