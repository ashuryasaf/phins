"""
Global pytest configuration (applies to repo root tests too).

Why this exists:
- Several test suites assume an HTTP server is already running at http://localhost:8000
  (e.g. test_pr_complete.py defaults to that base URL and some tests hardcode it).
- We start an embedded server once per test session so E2E/API tests are deterministic.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import tempfile
from pathlib import Path
from typing import Optional


# Ensure repo root is importable for all tests (including tests outside /tests)
ROOT_DIR = Path(__file__).resolve().parent
root_str = str(ROOT_DIR)
if root_str not in sys.path:
    sys.path.insert(0, root_str)


def _pick_test_port(preferred: int = 8000) -> int:
    """
    Return a usable TCP port for the embedded test server.

    Strategy:
      1. If TEST_PORT env var is set, honor it.
      2. Else try to bind the preferred port (8000) so legacy tests that
         hard-code http://localhost:8000 still work in single-runner mode.
      3. If that port is taken (e.g. running pytest in parallel or another
         dev server is already on 8000), let the kernel pick a free port.
    """
    forced = os.environ.get("TEST_PORT")
    if forced:
        try:
            return int(forced)
        except ValueError:
            pass
    for candidate in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", candidate))
                return probe.getsockname()[1]
        except OSError:
            continue
    return preferred  # last-resort fallback; later bind will raise


_TEST_PORT = _pick_test_port()
os.environ.setdefault("TEST_BASE_URL", f"http://localhost:{_TEST_PORT}")
os.environ.setdefault("TEST_PORT", str(_TEST_PORT))

# For the web portal (HTTP tests), use in-memory storage so each test server can be isolated.
# Database-layer tests still use SQLite via USE_SQLITE/SQLITE_PATH.
os.environ.setdefault("USE_DATABASE", "false")
os.environ.setdefault("USE_SQLITE", "true")
os.environ.setdefault("SQLITE_PATH", str(Path(tempfile.gettempdir()) / "phins_test.db"))
os.environ.setdefault("PHINS_TEST_MODE", "true")
# Fast/deterministic sealed-contract PDF rendering in tests (Chrome is optional in prod).
os.environ.setdefault("PHINS_CONTRACT_PDF_BACKEND", "reportlab")
# Keep BI KPI snapshots out of the repo's data/ directory during test runs.
os.environ.setdefault(
    "PHINS_BI_SNAPSHOT_DIR", str(Path(tempfile.gettempdir()) / "phins_test_bi_snapshots")
)
# Keep the central pricing store snapshot out of the repo's data/ directory
# too. Tests that promote rate tables / configs persist through
# ``actuarial_persistence``; writing into ``data/actuarial_store_state.json``
# would leak one session's edits into the next (and into a dev server started
# from the same checkout). A per-session path keeps every run hermetic.
os.environ.setdefault(
    "PHINS_ACTUARIAL_STATE_PATH",
    str(Path(tempfile.gettempdir()) / f"phins_test_actuarial_state_{os.getpid()}.json"),
)
# The platform keyring (security/keyring.py) mints durable vault/hash keys when
# PHINS_ENCRYPTION_KEY is not set. Give each session its own key file so runs
# never share (or leak) key material through the default temp-dir location.
os.environ.setdefault(
    "PHINS_KEYRING_PATH",
    str(Path(tempfile.gettempdir()) / f"phins_test_keyring_{os.getpid()}.json"),
)
# The portal persists invitation codes to a git-tracked seed file on every
# code issue/redeem. Seed a per-session temp copy so startup still loads the
# committed codes but test traffic never dirties the checkout (and
# ``test_data_logic_regressions`` keeps reading the pristine seed).
if "PHINS_INVITATION_CODES_PATH" not in os.environ:
    _seed_codes = ROOT_DIR / "database" / "invitation_codes.json"
    _tmp_codes = Path(tempfile.gettempdir()) / f"phins_test_invitation_codes_{os.getpid()}.json"
    try:
        if _seed_codes.exists():
            _tmp_codes.write_bytes(_seed_codes.read_bytes())
    except OSError:
        pass
    os.environ["PHINS_INVITATION_CODES_PATH"] = str(_tmp_codes)

# Referral acquisition rewards persist to a checksummed JSON book. Keep that
# book out of the checkout for the same reason as invitation codes.
os.environ.setdefault(
    "PHINS_REFERRAL_REWARDS_PATH",
    str(Path(tempfile.gettempdir()) / f"phins_test_referral_rewards_{os.getpid()}.json"),
)
# Admin-desk mailbox passwords are Fernet blobs in this file. Keep the test
# copy out of the checkout and out of the default temp name a dev server uses.
os.environ.setdefault(
    "PHINS_ADMIN_DESK_MAIL_VAULT_PATH",
    str(Path(tempfile.gettempdir()) / f"phins_test_mail_vault_{os.getpid()}.json"),
)
# Crisis session-generation and autopilot chains are checksummed files.
# Keep them out of the checkout and out of a dev server's default temp name.
os.environ.setdefault(
    "PHINS_CYBER_CRISIS_DIR",
    str(Path(tempfile.gettempdir()) / f"phins_test_cyber_crisis_{os.getpid()}"),
)


_httpd = None
_thread: Optional[threading.Thread] = None


def pytest_sessionstart(session):  # type: ignore[no-redef]
    """
    Start embedded web portal server for tests.

    Port selection follows _pick_test_port():
      - Honors TEST_PORT env override (CI / parallel pytest workers).
      - Defaults to 8000 when available so legacy tests that hard-code
        http://localhost:8000 keep working.
      - Falls back to a free kernel-assigned port if 8000 is busy.
    """
    global _httpd, _thread

    # Import lazily after env vars are set.
    from http.server import ThreadingHTTPServer
    import web_portal.server as portal

    host = "127.0.0.1"
    port = int(os.environ.get("TEST_PORT", _TEST_PORT))
    _httpd = ThreadingHTTPServer((host, port), portal.PortalHandler)
    # If the kernel picked a port (port 0 case), publish the real bound
    # port so tests reading TEST_PORT/TEST_BASE_URL see the right value.
    bound_port = _httpd.server_address[1]
    os.environ["TEST_PORT"] = str(bound_port)
    os.environ["TEST_BASE_URL"] = f"http://localhost:{bound_port}"
    _thread = threading.Thread(target=_httpd.serve_forever, daemon=True)
    _thread.start()


def pytest_sessionfinish(session, exitstatus):  # type: ignore[no-redef]
    """Shutdown embedded server."""
    global _httpd
    if _httpd is not None:
        try:
            _httpd.shutdown()
        except Exception:
            pass
        _httpd = None
    # Drop the per-session scratch copies of persisted state (see the env
    # defaults at the top of this file) so /tmp does not accumulate them.
    for var in (
        "PHINS_ACTUARIAL_STATE_PATH",
        "PHINS_INVITATION_CODES_PATH",
        "PHINS_KEYRING_PATH",
        "PHINS_REFERRAL_REWARDS_PATH",
        "PHINS_ADMIN_DESK_MAIL_VAULT_PATH",
    ):
        path = os.environ.get(var, "")
        if f"_{os.getpid()}.json" in path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass


def pytest_runtest_setup(item):  # type: ignore[no-redef]
    """
    Ensure each test starts from a clean in-memory portal state.

    Many tests create customers/policies using fixed IDs/emails; without clearing, they can collide across tests.
    """
    if "web_portal.server" not in sys.modules:
        return
    try:
        import web_portal.server as portal
    except Exception:
        return

    if not getattr(portal, "PHINS_TEST_MODE", False):
        return

    # Clear dict-like portal stores (do not clear USERS). Order matters under
    # USE_DATABASE=true so FK children go before parents. DatabaseDict is not a
    # dict subclass, so clear it by type name the same way as in-memory dicts.
    for attr in [
        "CLAIMS",
        "BILLING",
        "POLICIES",
        "UNDERWRITING_APPLICATIONS",
        "CUSTOMERS",
        "SESSIONS",
        "HEALTH_WALLETS",
        "WALLET_WITHDRAWALS",
        "MEDICAL_PURCHASES",
        "INVESTMENT_ACCOUNTS",
        "CUSTOMER_ALLOCATIONS",
        "TRANSACTION_LEDGER",
        "RATE_LIMIT",
        "FAILED_LOGINS",
        "BLOCKED_IPS",
        "SUSPICIOUS_PATTERNS",
        "BUSINESS_INQUIRIES",
        "REGULATOR_INQUIRIES",
    ]:
        try:
            obj = getattr(portal, attr, None)
            if isinstance(obj, dict) or type(obj).__name__ == "DatabaseDict":
                obj.clear()
        except Exception:
            pass

    # With the database on, the sealed fiduciary rows go with the books just
    # cleared: a money unit reads a record from its row when memory has none.
    try:
        from services.fiduciary.store import clear_fiduciary_tables_for_tests
        clear_fiduciary_tables_for_tests()
    except Exception:
        pass

    # Reset business-inquiry hydrate TTL so each test starts with a cold cache.
    try:
        portal._BUSINESS_INQUIRY_LAST_HYDRATE = 0.0
        portal._REGULATOR_INQUIRY_LAST_HYDRATE = 0.0
    except Exception:
        pass

    # Reset per-port initialization tracker (so handlers don't unexpectedly wipe state mid-test).
    try:
        init_set = getattr(portal, "_TEST_PORTS_INITIALIZED", None)
        if isinstance(init_set, set):
            init_set.clear()
    except Exception:
        pass

    # Reset options wheel singleton so each test starts clean.
    try:
        from services.options_wheel_service import reset_options_wheel_service
        reset_options_wheel_service()
        wheel_svc = getattr(portal, "options_wheel_service", None)
        if wheel_svc is not None:
            wheel_svc.positions.clear()
            wheel_svc.order_history.clear()
            wheel_svc.audit_log.clear()
    except Exception:
        pass

    # Reset document processing service in-memory state.
    try:
        from services.document_processing_service import reset_document_service
        reset_document_service()
    except Exception:
        pass

    # With the database on, uploads are rows: the register and the stored bytes go with the service.
    try:
        from services.vault.objects import clear_for_tests as clear_vault_documents
        clear_vault_documents()
    except Exception:
        pass

    # Reset the external-call gateway (response cache, budgets, breakers) so
    # provider-call counts and budget tests stay isolated.
    try:
        from services.external_call_gateway import reset_gateway
        reset_gateway()
    except Exception:
        pass

    # Reset assessment center in-memory state so customer 360 facts don't bleed between tests.
    try:
        from services.assessment_center_service import reset_assessment_center
        reset_assessment_center()
    except Exception:
        pass

    # Reset assessment records so decision-loop snapshots don't bleed between tests.
    try:
        from services.assessment_record_service import reset_assessment_record_service
        reset_assessment_record_service()
    except Exception:
        pass

    # Reset BI snapshot singleton so KPI trend tests stay isolated.
    try:
        from services.bi_snapshot_service import reset_bi_snapshot_service
        reset_bi_snapshot_service()
    except Exception:
        pass

    # Reset shared accounting engine so accounting ledger tests stay isolated.
    # Also clear the durable journal under PHINS_TEST_MODE so USE_DATABASE
    # Postgres CI does not leak content-addressed seals across cases.
    try:
        from accounting_engine import reset_accounting_engine
        reset_accounting_engine(clear_journal=True)
    except Exception:
        pass

    # Reset the customer-agent shared log / consent registry / escalation desk
    # so daily-cap and consent tests don't see each other's traffic.
    try:
        from services.customer_agent import reset_customer_agent_state
        reset_customer_agent_state()
    except Exception:
        pass

    # Reset security hardening modules between tests.
    try:
        from security.firewall import reset_firewall
        reset_firewall()
    except Exception:
        pass
    try:
        from security.intrusion_detector import reset_ids
        reset_ids()
    except Exception:
        pass

