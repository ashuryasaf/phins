"""Model readings kept durable and sealed, and the one-at-a-time queue that produces them.

A reading is written once. Its content (file name, items, the lines they were
read from) is encrypted through ``security.vault`` and sealed by SHA-256; the
record around it is sealed too. A reading whose row checksum, seal or
decryption fails is withheld: it is reported, not served and not written over.
A reading is stored under the customer, the document's bytes, and the model
and prompt that produced it, so a new model adds a reading and replaces none.

With the database on, readings are ``agent_artifacts`` rows
(``vault_model_reader`` / ``model_reading``). Without it they live in this
process, as every other agent record does in memory mode.

Reading takes minutes on a machine without a graphics card, so a request is
queued and answered at once; one document is read at a time.
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from services.vault import medical_report, model_reader
from services.vault.model_reader import ReaderConfig

logger = logging.getLogger(__name__)

ARTIFACT_KIND = "model_reading"
RECORD_KIND = "vault_model_reading"
SUBJECT_TYPE = "customer"
MAX_STATUS_ROWS = 500

NOT_READ, QUEUED, READING, FAILED, READ, WITHHELD = "not_read", "queued", "reading", "failed", "read", "withheld"


class StoreError(Exception):
    """A reading could not be stored. Nothing was written over."""


# ── Sealing ───────────────────────────────────────────────────────────────────

def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def reading_key(customer_id: str, document_id: str, document_sha256: str, method: Dict[str, str]) -> str:
    return "VMR-" + _sha256([customer_id, document_id, document_sha256, method])[:40]


def seal(customer_id: str, document_id: str, document_sha256: str, method: Dict[str, str],
         content: Dict[str, Any], read_at: str) -> Dict[str, Any]:
    """The record to store. Raises ``StoreError`` when the content cannot be encrypted."""
    from security.vault import encrypt_json

    blob = encrypt_json(content)
    if blob.scheme != "fernet":
        raise StoreError("no vault key is available, so the reading was not stored")
    record: Dict[str, Any] = {
        "kind": RECORD_KIND,
        "id": reading_key(customer_id, document_id, document_sha256, method),
        "customer_id": customer_id,
        "document_id": document_id,
        "document_sha256": document_sha256,
        "method": dict(method),
        "read_at": read_at,
        "proposed": len(content.get("facts") or []),
        "not_kept": len(content.get("dropped") or []),
        "content_sha256": _sha256(content),
        "content": blob.to_json(),
    }
    record["record_sha256"] = _sha256(record)
    return record


def open_record(record: Any) -> Tuple[bool, Any]:
    """``(True, content)`` for an intact reading, ``(False, why it is withheld)`` otherwise."""
    from security.vault import decrypt_json

    if not isinstance(record, dict) or record.get("kind") != RECORD_KIND:
        return False, "the stored reading is not in a known form"
    body = {key: value for key, value in record.items() if key != "record_sha256"}
    if _sha256(body) != str(record.get("record_sha256") or ""):
        return False, "the stored reading no longer matches its seal"
    content = decrypt_json(str(record.get("content") or ""), default=None)
    if not isinstance(content, dict):
        return False, "the stored reading could not be decrypted"
    if _sha256(content) != str(record.get("content_sha256") or ""):
        return False, "the stored reading no longer matches its seal"
    return True, content


# ── The store ─────────────────────────────────────────────────────────────────

_MEMORY: Dict[str, Tuple[str, str, str]] = {}
_MEMORY_LOCK = threading.Lock()


def reset_memory_store() -> None:
    with _MEMORY_LOCK:
        _MEMORY.clear()


def _db_mode() -> bool:
    from services.hydrated_store import db_mode_enabled

    return db_mode_enabled()


def _db():
    from database.manager import DatabaseManager

    return DatabaseManager()


class ReadingStore:
    """Write-once storage. ``get`` and ``for_customer`` report a failed checksum; they never repair it."""

    def get(self, key: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """``('ok', record)``, ``('missing', None)`` or ``('mismatch', None)``."""
        if _db_mode():
            with _db() as db:
                return db.agent_artifacts.load_checked(key)
        with _MEMORY_LOCK:
            row = _MEMORY.get(key)
        if row is None:
            return "missing", None
        _customer, text, checksum = row
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != checksum:
            return "mismatch", None
        return "ok", json.loads(text)

    def get_intact(self, key: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """As ``get``, and the record's own seal and content are checked too."""
        state, record = self.get(key)
        if state == "ok" and (not open_record(record)[0] or str(record.get("id")) != key):
            return "mismatch", None
        return state, record

    def add(self, record: Dict[str, Any]) -> bool:
        """Store a new reading. ``False`` when one is already stored under its id; that one is left as it is."""
        key, customer_id = str(record["id"]), str(record["customer_id"])
        try:
            if _db_mode():
                with _db() as db:
                    return db.agent_artifacts.insert_new(
                        key, agent_id=model_reader.AGENT_ID, kind=ARTIFACT_KIND, payload=record,
                        subject_type=SUBJECT_TYPE, subject_id=customer_id)
            text = json.dumps(record, sort_keys=True, ensure_ascii=False, default=str)
            with _MEMORY_LOCK:
                if key in _MEMORY:
                    return False
                _MEMORY[key] = (customer_id, text, hashlib.sha256(text.encode("utf-8")).hexdigest())
            return True
        except Exception as exc:
            raise StoreError(f"the reading could not be stored ({type(exc).__name__})") from exc

    def for_customer(self, customer_id: str) -> List[Tuple[str, str, Optional[Dict[str, Any]]]]:
        """``(id, 'ok' | 'mismatch', record)`` for every reading stored for the customer, oldest first."""
        if _db_mode():
            with _db() as db:
                return db.agent_artifacts.checked_for_subject(
                    model_reader.AGENT_ID, ARTIFACT_KIND, SUBJECT_TYPE, customer_id)
        with _MEMORY_LOCK:
            rows = [(key, row) for key, row in _MEMORY.items() if row[0] == customer_id]
        found: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
        for key, (_customer, text, checksum) in rows:
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != checksum:
                found.append((key, "mismatch", None))
            else:
                found.append((key, "ok", json.loads(text)))
        return found


# ── What the reader may be given ──────────────────────────────────────────────

@dataclass
class Candidate:
    """One stored document of the customer, and whether the model reader may read it."""

    assessed: medical_report.AssessedDocument
    kind: Dict[str, Any] = field(default_factory=dict)
    owner: Dict[str, Any] = field(default_factory=dict)
    eligible: bool = False
    reason: str = ""

    @property
    def document_id(self) -> str:
        return self.assessed.document_id

    @property
    def sha256(self) -> str:
        return str(self.assessed.record.get("sha256_checksum") or "")


def describe(assessed: medical_report.AssessedDocument, customer: Dict[str, Any]) -> Candidate:
    candidate = Candidate(assessed=assessed)
    if assessed.integrity != "verified" or assessed.reading is None or assessed.reading.unreadable:
        candidate.reason = assessed.reason or "the stored file could not be read"
        return candidate
    extraction = assessed.extraction
    if extraction is not None and extraction.document_type != "not_medical":
        candidate.kind = {"type": model_reader.MEDICAL, "label": extraction.type_label,
                          "evidence": extraction.type_evidence}
        candidate.reason = "a medical document: it is read by the medical rules and is not sent to a model"
        return candidate
    candidate.kind = model_reader.document_type(assessed.reading.lines)
    if candidate.kind["type"] not in model_reader.READ_TYPES:
        candidate.reason = "not a court paper, a credit report, a payslip or a policy schedule: it is not sent to a model"
        return candidate
    candidate.owner = model_reader.check_owner(assessed.reading.lines, customer)
    if candidate.owner["status"] == "held":
        candidate.reason = "held: " + "; ".join(candidate.owner["disagrees"]) + ". It is not sent to a model"
        return candidate
    candidate.eligible = True
    return candidate


def candidates(customer_id: str, customer: Dict[str, Any], document_service: Any) -> Tuple[List[Candidate], int]:
    """The customer's stored documents as the medical report reads them, and how many more were not looked at."""
    assessed, not_read = medical_report.assess_customer_documents(customer_id, customer, document_service)
    return [describe(document, customer) for document in assessed], not_read


# ── The service ───────────────────────────────────────────────────────────────

ProviderFactory = Callable[[ReaderConfig, Dict[str, Any]], Any]


class ModelReaderService:
    def __init__(self, store: Optional[ReadingStore] = None, provider_factory: Optional[ProviderFactory] = None,
                 settings: Optional[Callable[[], ReaderConfig]] = None):
        self.store = store or ReadingStore()
        self._provider_factory = provider_factory or model_reader.build_provider
        self._settings = settings or model_reader.config
        self._queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._status: Dict[str, Dict[str, str]] = {}
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._open = 0
        self._worker: Optional[threading.Thread] = None
        self._worker_lock = threading.Lock()

    # -- queue -------------------------------------------------------------
    def _ensure_worker(self) -> None:
        # One document is read at a time: two requests that arrive together must not each start a reader.
        with self._worker_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._work, name="vault-model-reader", daemon=True)
                self._worker.start()

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            try:
                self._run(job)
            except Exception as exc:  # a job never takes the worker down
                logger.exception("vault model reader job failed")
                self._set_status(job["key"], FAILED, f"the reading failed ({type(exc).__name__})")
            finally:
                with self._idle:
                    self._open -= 1
                    self._idle.notify_all()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Block until every queued reading has finished. For tests and scripts."""
        with self._idle:
            return self._idle.wait_for(lambda: self._open == 0, timeout=timeout)

    def _set_status(self, key: str, state: str, reason: str = "") -> None:
        with self._lock:
            row = self._status.get(key)
            if row is not None:
                row["state"], row["reason"] = state, reason
            if len(self._status) > MAX_STATUS_ROWS:
                for old in [k for k, r in self._status.items() if r["state"] == FAILED and k != key][:50]:
                    self._status.pop(old, None)

    def _clear_status(self, key: str) -> None:
        with self._lock:
            self._status.pop(key, None)

    def status(self, key: str) -> Dict[str, str]:
        with self._lock:
            return dict(self._status.get(key) or {})

    def progress(self, customer_id: str) -> List[Dict[str, str]]:
        """Readings of this customer's documents that are queued, running or failed. No document content."""
        with self._lock:
            return [{"document_id": row["document_id"], "state": row["state"], "reason": row["reason"]}
                    for row in self._status.values() if row["customer_id"] == customer_id]

    # -- reading -----------------------------------------------------------
    def _run(self, job: Dict[str, Any]) -> None:
        key = job["key"]
        self._set_status(key, READING)
        record = self.read_now(job["customer_id"], job["customer"], job["candidate"], job["settings"])
        if isinstance(record, str):
            self._set_status(key, FAILED, record)
            return
        self._clear_status(key)
        done = job.get("on_stored")
        if done is not None:
            try:
                done(record)
            except Exception:
                logger.debug("vault model reader completion hook failed", exc_info=True)

    def read_now(self, customer_id: str, customer: Dict[str, Any], candidate: Candidate,
                 settings: ReaderConfig) -> Any:
        """Read one eligible document and store the reading. The stored record, or the reason it failed."""
        assessed = candidate.assessed
        context = {"customer_id": customer_id, "document_id": candidate.document_id}
        try:
            provider = self._provider_factory(settings, context)
            content = model_reader.read(
                assessed.reading, customer, kind=candidate.kind, owner=candidate.owner,
                settings=settings, provider=provider)
            record = seal(customer_id, candidate.document_id, candidate.sha256, model_reader.method(settings),
                          content, model_reader.read_at())
            if not self.store.add(record):
                state, existing = self.store.get_intact(record["id"])
                if state != "ok" or existing is None:
                    return "a reading stored earlier under this id failed its checksum; it is withheld and was not replaced"
                return existing
            return record
        except model_reader.ReadFailed as exc:
            return f"{exc}. Nothing was stored"
        except StoreError as exc:
            return str(exc)

    def request_read(self, customer_id: str, customer: Dict[str, Any], document_service: Any, document_id: str, *,
                     before_queue: Optional[Callable[[Candidate, ReaderConfig], None]] = None,
                     on_stored: Optional[Callable[[Dict[str, Any]], None]] = None) -> Tuple[int, Dict[str, Any]]:
        """Queue one document for the model. ``(http status, body)``; ``before_queue`` may refuse by raising."""
        settings = self._settings()
        if not settings.enabled:
            return 409, {"error": "The private model reader is off: " + settings.reason}
        found, _not_read = candidates(customer_id, customer, document_service)
        candidate = next((item for item in found if item.document_id == document_id), None)
        if candidate is None:
            return 404, {"error": "Document not found for this customer"}
        if not candidate.eligible:
            return 409, {"error": "This document is not read by the model: " + candidate.reason}
        key = reading_key(customer_id, candidate.document_id, candidate.sha256, model_reader.method(settings))
        state, _record = self.store.get_intact(key)
        if state == "mismatch":
            return 409, {"error": "The reading stored for this document failed its checksum. It is withheld and "
                                  "was not replaced"}
        if state == "ok":
            return 200, {"state": READ, "reading_id": key}
        current = self.status(key).get("state")
        if current in (QUEUED, READING):
            return 202, {"state": current, "reading_id": key}
        if before_queue is not None:
            before_queue(candidate, settings)
        with self._idle:
            current = (self._status.get(key) or {}).get("state")
            if current in (QUEUED, READING):
                return 202, {"state": current, "reading_id": key}
            self._status[key] = {"state": QUEUED, "reason": "", "customer_id": customer_id,
                                 "document_id": candidate.document_id}
            self._open += 1
        self._queue.put({"key": key, "customer_id": customer_id, "customer": customer, "candidate": candidate,
                         "settings": settings, "on_stored": on_stored})
        self._ensure_worker()
        return 202, {"state": QUEUED, "reading_id": key}

    # -- what a page shows ---------------------------------------------------
    def overview(self, customer_id: str, customer: Dict[str, Any], document_service: Any, *,
                 staff: bool = False) -> Dict[str, Any]:
        """The customer's documents, which of them the model may read, and what it proposed. Writes nothing."""
        settings = self._settings()
        current_method = model_reader.method(settings) if settings.enabled else None
        found, not_looked_at = candidates(customer_id, customer, document_service)

        by_document: Dict[Tuple[str, str], List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}
        withheld_ids: List[str] = []
        for key, state, record in self.store.for_customer(customer_id):
            intact, content = open_record(record) if state == "ok" else (False, None)
            # A reading that fails any check is not tied to a document: its own fields are not trusted either.
            if not intact or str(record.get("id")) != key or str(record.get("customer_id")) != customer_id:
                withheld_ids.append(key)
                continue
            by_document.setdefault((str(record.get("document_id")), str(record.get("document_sha256"))), []).append(
                (record, content))

        rows = []
        for candidate in found:
            assessed = candidate.assessed
            row: Dict[str, Any] = {
                "document_id": candidate.document_id,
                "file_name": assessed.file_name,
                "uploaded_at": str(assessed.record.get("created_date") or assessed.record.get("uploaded_at") or ""),
                "sha256": candidate.sha256,
                "integrity": assessed.integrity,
                "type": candidate.kind.get("type", ""),
                "type_label": candidate.kind.get("label", ""),
                "type_evidence": candidate.kind.get("evidence", ""),
                "owner": candidate.owner,
                "eligible": candidate.eligible,
                "reason": candidate.reason,
                "state": NOT_READ, "state_reason": "", "reading": None, "by_current_model": False,
                "current_withheld": False,
                "other_readings": 0, "progress": "", "progress_reason": "", "can_request": False,
            }
            if candidate.eligible:
                self._fill(row, customer_id, candidate, current_method,
                           by_document.get((candidate.document_id, candidate.sha256), []), withheld_ids, staff)
            rows.append(row)

        proposals = sum(len(row["reading"]["facts"]) for row in rows if row["reading"])
        return {
            "customer_id": customer_id,
            "reader": settings.public(staff=staff),
            "documents": rows,
            "summary": {
                "documents": len(rows) + not_looked_at,
                "documents_not_looked_at": not_looked_at,
                "documents_the_model_may_read": sum(1 for row in rows if row["eligible"]),
                "documents_read": sum(1 for row in rows if row["reading"]),
                "proposals": proposals,
                "readings_withheld": len(withheld_ids),
            },
        }


    def _fill(self, row: Dict[str, Any], customer_id: str, candidate: Candidate,
              current_method: Optional[Dict[str, str]], stored: List[Tuple[Dict[str, Any], Dict[str, Any]]],
              withheld_ids: List[str], staff: bool) -> None:
        """The reading shown for one eligible document, and what the current model is doing with it."""
        current_key = (reading_key(customer_id, candidate.document_id, candidate.sha256, current_method)
                       if current_method else "")
        chosen = next((item for item in stored if item[0].get("id") == current_key), None)
        current_withheld = chosen is None and bool(current_key) and current_key in withheld_ids
        if current_withheld and not stored:
            row["state"] = WITHHELD
            row["state_reason"] = "the stored reading failed its checksum; it is withheld and was not replaced"
            return
        if current_withheld:
            # The broken reading stays withheld. An earlier reading that is intact is still the customer's.
            row["current_withheld"] = True
            row["state_reason"] = ("the reading by the current model failed its checksum; it is withheld and was "
                                   "not replaced. The reading shown is an earlier one")
        if chosen is None and stored:
            chosen = max(stored, key=lambda item: str(item[0].get("read_at") or ""))
        if chosen is not None:
            record, content = chosen
            dropped = content.get("dropped") or []
            row["state"] = READ
            row["other_readings"] = len(stored) - 1
            row["by_current_model"] = bool(current_key) and record.get("id") == current_key
            row["reading"] = {
                "id": record["id"], "read_at": record["read_at"], "method": record["method"],
                "content_sha256": record["content_sha256"], "record_sha256": record["record_sha256"],
                "document": content.get("document") or {}, "owner": content.get("owner") or {},
                "read_by": content.get("read_by", ""), "facts": content.get("facts") or [],
                # What the model returned and was not kept is for staff; the customer sees how many.
                "dropped": dropped if staff else [], "dropped_count": len(dropped),
                "coverage": content.get("coverage") or {}, "seconds": content.get("seconds"),
            }
        if not current_key or row["by_current_model"] or current_withheld:
            return
        running = self.status(current_key)
        if running:
            row["progress"], row["progress_reason"] = running["state"], running.get("reason", "")
            if row["reading"] is None:
                row["state"], row["state_reason"] = running["state"], running.get("reason", "")
        row["can_request"] = staff and running.get("state") not in (QUEUED, READING)


_SERVICE: Optional[ModelReaderService] = None
_SERVICE_LOCK = threading.Lock()


def get_service() -> ModelReaderService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = ModelReaderService()
        return _SERVICE
