"""Uploaded documents kept in the database: the register row and the bytes.

Process memory and local disk do not survive a restart or a redeploy with no
volume, so with the database on an upload is three writes in one transaction:
the bytes (``customer_vault_objects`` and their encrypted chunks), the
``documents`` row, and the seal that names the object the row was written
with. The upload answers only after that transaction commits.

The disk file is a cache. A read serves the disk copy when it matches the
checksum on the row and the sealed copy otherwise, and it serves nothing when
no copy matches or when the row names another customer than its seal. Nothing here replaces stored bytes: an object is written once,
and a row whose bytes fail their checksum is reported, never rewritten.

``PHINS_VAULT_MODE=off`` keeps the earlier behaviour (process memory and disk).
"""

from __future__ import annotations

import hashlib
import logging
import os
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

MODE_ENV = "PHINS_VAULT_MODE"
CHUNK_BYTES = 4 * 1024 * 1024
CIPHER = "fernet"
# How long a write waits for a row another transaction holds before it is refused (PostgreSQL).
LOCK_WAIT_SECONDS = 15

OK, MISSING, MISMATCH = "ok", "missing", "mismatch"

# The keys of an upload record, as the document service keeps it in memory.
RECORD_FIELDS = (
    "id", "file_name", "original_file_name", "mime_type", "file_size", "file_extension", "storage_path",
    "sha256_checksum", "md5_checksum", "category", "document_type", "description", "entity_type", "entity_id",
    "customer_id", "uploaded_by", "uploaded_by_role", "status", "processing_status", "is_archived", "is_deleted",
    "version", "parent_document_id",
)
# Written by enrichment; a record carries them only once they are set.
DERIVED_FIELDS = (
    "processing_result", "extracted_metadata", "extracted_text", "ai_summary", "ai_tags", "confidence_score",
    "processed_date",
)
# Descriptions of the file, which are kept to the width of their column. Who owns an upload, who uploaded it and
# what it is filed under are not shortened: a shortened id names somebody else.
LABEL_FIELDS = ("original_file_name", "mime_type", "document_type")
# What a later update may change. The identity of an upload (owner, checksum, size, name) is not on the list.
UPDATABLE_FIELDS = frozenset(DERIVED_FIELDS) | {"status", "processing_status", "is_archived", "is_deleted"}


class VaultStoreError(Exception):
    """The durable store could not complete the read or the write. Nothing was replaced."""


class VaultIntegrityError(VaultStoreError):
    """What is stored does not agree with what was asked to be stored. Nothing was written."""


class VaultRecordError(VaultStoreError):
    """The upload record names an owner or a filing that is longer than the register keeps. Nothing was written."""


def enabled() -> bool:
    """Whether uploads are kept in the database: the database is on and the mode is not ``off``."""
    if str(os.environ.get(MODE_ENV) or "").strip().lower() == "off":
        return False
    from services.hydrated_store import db_mode_enabled

    return db_mode_enabled()


def object_id(customer_id: str, sha256: str) -> str:
    owner = str(customer_id or "")
    return "VOB-" + hashlib.sha256(f"{owner}\n{sha256}".encode("utf-8")).hexdigest()[:40]


def _own_session() -> Any:
    """A session that belongs to this store alone.

    ``get_db_session()`` hands every caller on a thread the same session, and a
    request may hold unfinished work on it. Committing, undoing or closing
    that session here would commit, undo or detach the caller's work.
    """
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from database import get_engine

    session = Session(bind=get_engine(), autoflush=False, expire_on_commit=False)
    try:
        session.connection()
        if session.get_bind().dialect.name == "postgresql":
            # A row this thread's other session has locked would otherwise be waited on for ever.
            session.execute(text(f"SET LOCAL lock_timeout = '{int(LOCK_WAIT_SECONDS)}s'"))
    except Exception:
        session.close()
        raise
    return session


@contextmanager
def _session() -> Iterator[Any]:
    """One transaction of the store's own. Inside a money unit of work the unit's session is used and the unit
    commits it."""
    from database.ambient import ambient_session

    unit = ambient_session()
    owned = unit is None
    try:
        session = _own_session() if owned else unit
    except Exception as exc:
        raise VaultStoreError("the document store could not be reached") from exc
    try:
        yield session
        if owned:
            session.commit()
        else:
            session.flush()
    except VaultStoreError:
        if owned:
            session.rollback()
        raise
    except Exception as exc:
        if owned:
            session.rollback()
        logger.error("vault document store failed: %s", type(exc).__name__)
        raise VaultStoreError("the document store could not complete the request") from exc
    finally:
        if owned:
            session.close()


# ── The register row ──────────────────────────────────────────────────────────

def record_from_row(row: Any) -> Dict[str, Any]:
    """The upload record in the shape the document service keeps in memory."""
    record = {name: getattr(row, name) for name in RECORD_FIELDS}
    for name in DERIVED_FIELDS:
        value = getattr(row, name)
        if value is not None:
            record[name] = value
    return record


def _filtered(session: Any, *, entity_type=None, entity_id=None, customer_id=None, category=None, status=None,
              query=None, exclude_personal_mislaka=False):
    from sqlalchemy import func

    from database.models import Document

    found = session.query(Document).filter(Document.is_deleted.isnot(True))
    if entity_type:
        found = found.filter(Document.entity_type == entity_type)
    if entity_id:
        found = found.filter(Document.entity_id == entity_id)
    if customer_id:
        found = found.filter(Document.customer_id == customer_id)
    if category:
        found = found.filter(Document.category == category)
    if status:
        found = found.filter(Document.status == status)
    if query:
        named = func.lower(Document.file_name + func.coalesce(Document.description, ""))
        found = found.filter(named.contains(str(query).lower(), autoescape=True))
    if exclude_personal_mislaka:
        from database.repositories.document_repository import DocumentRepository

        found = found.filter(~DocumentRepository._personal_mislaka_clause())
    return found


def _shortened(name: str, value: str, width: int) -> str:
    if name == "original_file_name" and "." in value:
        extension = "." + value.rsplit(".", 1)[-1]
        if len(extension) < width:
            return value[:width - len(extension)] + extension
    return value[:width]


def fitted(record: Dict[str, Any]) -> Dict[str, Any]:
    """The record as every database keeps it: a label longer than its column is shortened to it.

    PostgreSQL refuses a value longer than its column and SQLite keeps it whole, so the widths are applied here
    and the record reads the same on both. An owner, an uploader or a filing that does not fit is refused.
    """
    from database.models import Document

    fits = dict(record)
    for column in Document.__table__.columns:
        width = getattr(column.type, "length", None)
        value = fits.get(column.name)
        if not width or not isinstance(value, str) or len(value) <= width:
            continue
        if column.name not in LABEL_FIELDS:
            raise VaultRecordError(f"{column.name} is longer than the {width} characters the register keeps")
        fits[column.name] = _shortened(column.name, value, width)
    return fits


def load(document_id: str) -> Optional[Dict[str, Any]]:
    from database.models import Document

    with _session() as session:
        row = session.get(Document, str(document_id or ""))
        return record_from_row(row) if row is not None else None


def search(*, limit: int = 50, offset: int = 0, **filters: Any) -> List[Dict[str, Any]]:
    """Upload records in the order they were uploaded, as the in-memory register lists them."""
    from database.models import Document

    with _session() as session:
        rows = (_filtered(session, **filters)
                .order_by(Document.created_date.asc(), Document.id.asc())
                .offset(max(int(offset), 0)).limit(max(int(limit), 0)).all())
        return [record_from_row(row) for row in rows]


def count(**filters: Any) -> int:
    with _session() as session:
        return int(_filtered(session, **filters).count())


def duplicate_of(sha256: str) -> Optional[str]:
    """The earliest stored upload with these bytes, or ``None``."""
    from database.models import Document

    with _session() as session:
        row = (session.query(Document.id)
               .filter(Document.sha256_checksum == sha256, Document.is_deleted.isnot(True))
               .order_by(Document.created_date.asc(), Document.id.asc()).first())
        return str(row[0]) if row else None


def statistics(customer_id: Optional[str] = None) -> Dict[str, Any]:
    from database.models import Document

    with _session() as session:
        found = session.query(Document.file_size, Document.category, Document.status).filter(
            Document.is_deleted.isnot(True))
        if customer_id:
            found = found.filter(Document.customer_id == customer_id)
        rows = found.all()
    by_category: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    total = 0
    for size, category, status in rows:
        total += int(size or 0)
        by_category[category or "general"] = by_category.get(category or "general", 0) + 1
        by_status[status or "uploaded"] = by_status.get(status or "uploaded", 0) + 1
    return {"total_documents": len(rows), "total_size_bytes": total, "by_category": by_category,
            "by_status": by_status}


def update(document_id: str, updates: Dict[str, Any]) -> bool:
    """Change the processing fields of a stored record. ``False`` when there is no such record."""
    from database.models import Document

    unknown = sorted(set(updates) - UPDATABLE_FIELDS)
    if unknown:
        raise VaultStoreError("an upload record does not change its " + ", ".join(unknown))
    with _session() as session:
        row = session.get(Document, str(document_id or ""))
        if row is None:
            return False
        for name, value in updates.items():
            setattr(row, name, value)
        return True


def _held_object(session: Any, key: str) -> Any:
    """The object row, held until the transaction ends, so an upload and a delete of the same bytes take turns."""
    from database.vault_models import CustomerVaultObject

    return session.query(CustomerVaultObject).filter(CustomerVaultObject.id == key).with_for_update().first()


def _drop_object(session: Any, key: str) -> None:
    from database.vault_models import CustomerVaultObject, CustomerVaultObjectChunk

    session.query(CustomerVaultObjectChunk).filter(CustomerVaultObjectChunk.object_id == key).delete()
    session.query(CustomerVaultObject).filter(CustomerVaultObject.id == key).delete()


def delete(document_id: str) -> bool:
    """Remove the record, and the bytes when no other record of the same customer holds them."""
    from database.models import Document
    from database.vault_models import CustomerVaultRecordSeal

    with _session() as session:
        row = session.get(Document, str(document_id or ""))
        if row is None:
            return False
        owner, sha256 = str(row.customer_id or ""), str(row.sha256_checksum or "")
        key = object_id(owner, sha256)
        # Held before the record goes. An upload of the same file writes its record first and then waits here,
        # so either this delete sees that record and keeps the bytes, or the upload finds them gone and writes them.
        held = _held_object(session, key)
        session.query(CustomerVaultRecordSeal).filter(
            CustomerVaultRecordSeal.document_id == str(row.id)).delete(synchronize_session=False)
        session.delete(row)
        session.flush()
        others = session.query(Document.id).filter(Document.sha256_checksum == sha256)
        others = others.filter(Document.customer_id == owner) if owner else others.filter(
            (Document.customer_id == "") | (Document.customer_id.is_(None)))
        if held is not None and others.first() is None:
            _drop_object(session, key)
        return True


# ── The bytes ─────────────────────────────────────────────────────────────────

def _encrypt(chunk: bytes) -> bytes:
    from security.vault import encrypt_bytes

    try:
        token = encrypt_bytes(chunk)
    except Exception as exc:
        raise VaultStoreError("the document could not be encrypted") from exc
    if token is None:
        raise VaultStoreError("no vault key is available, so the document was not stored")
    return token


def _sealed_chunks(raw: bytes) -> List[bytes]:
    return [_encrypt(raw[start:start + CHUNK_BYTES]) for start in range(0, len(raw), CHUNK_BYTES)]


def _put_object(session: Any, customer_id: str, sha256: str, raw: bytes, mime_type: str,
                sealed: Optional[List[bytes]] = None) -> None:
    from database.vault_models import CustomerVaultObject, CustomerVaultObjectChunk

    key = object_id(customer_id, sha256)
    existing = _held_object(session, key)
    if existing is not None:
        # The same file from the same customer is one object. It is not written a second time.
        if str(existing.sha256) != sha256 or int(existing.size_bytes) != len(raw):
            raise VaultIntegrityError("a stored document with this key holds different bytes; it was not replaced")
        return
    digest = hashlib.sha256()
    tokens = sealed if sealed is not None else _sealed_chunks(raw)
    for seq, token in enumerate(tokens):
        digest.update(token)
        session.add(CustomerVaultObjectChunk(object_id=key, seq=seq, payload=token,
                                             chunk_sha256=hashlib.sha256(token).hexdigest()))
    session.add(CustomerVaultObject(
        id=key, customer_id=str(customer_id or ""), sha256=sha256, size_bytes=len(raw),
        mime_type=str(mime_type or "application/octet-stream")[:200], cipher=CIPHER,
        cipher_sha256=digest.hexdigest(), chunk_count=len(tokens)))


def store_upload(record: Dict[str, Any], raw: bytes) -> None:
    """Write the bytes and the register row together. Raises when either cannot be written."""
    from sqlalchemy.exc import IntegrityError

    from database.models import Document
    from database.vault_models import CustomerVaultRecordSeal

    sha256 = str(record.get("sha256_checksum") or "")
    if not raw or hashlib.sha256(raw).hexdigest() != sha256 or int(record.get("file_size") or 0) != len(raw):
        raise VaultIntegrityError("the bytes do not match the upload record; nothing was stored")
    columns = {column.name for column in Document.__table__.columns}
    unknown = sorted(set(record) - columns)
    if unknown:
        raise VaultStoreError("the upload record carries " + ", ".join(unknown) + ", which the register cannot keep")
    owner = str(record.get("customer_id") or "")
    # Sealed before the transaction opens: the first use of the vault key writes that key on a connection of
    # its own, which must not wait behind this one. A file the customer already holds is not sealed again.
    sealed = None if has_object(owner, sha256) else _sealed_chunks(raw)

    def write() -> None:
        with _session() as session:
            # The record first: a delete of the last other record of this file then sees this one and keeps the
            # bytes, or has already removed them and they are written again here.
            session.add(Document(**record))
            session.flush()
            _put_object(session, owner, sha256, raw, str(record.get("mime_type") or ""), sealed)
            session.add(CustomerVaultRecordSeal(document_id=str(record.get("id") or ""),
                                                object_id=object_id(owner, sha256)))

    try:
        write()
    except VaultStoreError as exc:
        # Two uploads of one new file can both find no object. The second finds it on the next try.
        if not isinstance(exc.__cause__, IntegrityError):
            raise
        write()


def has_object(customer_id: str, sha256: str) -> bool:
    from database.vault_models import CustomerVaultObject

    with _session() as session:
        row = session.query(CustomerVaultObject.sha256, CustomerVaultObject.customer_id).filter(
            CustomerVaultObject.id == object_id(customer_id, sha256)).first()
        return bool(row) and str(row[0]) == sha256 and str(row[1] or "") == str(customer_id or "")


def sealed_under(document_id: str) -> Optional[str]:
    """The object this record was uploaded with, or ``None`` for a record from before the store.

    It is the record's own seal, so what another customer uploads does not change the answer.
    """
    from database.vault_models import CustomerVaultRecordSeal

    with _session() as session:
        row = session.query(CustomerVaultRecordSeal.object_id).filter(
            CustomerVaultRecordSeal.document_id == str(document_id or "")).first()
        return str(row[0]) if row else None


def read_object(customer_id: str, sha256: str) -> Tuple[str, Optional[bytes]]:
    """``('ok', bytes)``, ``('missing', None)`` or ``('mismatch', None)``. A mismatch is never repaired."""
    from database.vault_models import CustomerVaultObject, CustomerVaultObjectChunk
    from security.vault import VaultKeyUnavailable, decrypt_bytes

    key = object_id(customer_id, sha256)
    with _session() as session:
        head = session.query(
            CustomerVaultObject.sha256, CustomerVaultObject.customer_id, CustomerVaultObject.size_bytes,
            CustomerVaultObject.cipher_sha256, CustomerVaultObject.chunk_count,
        ).filter(CustomerVaultObject.id == key).first()
        if head is None:
            return MISSING, None
        chunks = (session.query(CustomerVaultObjectChunk.seq, CustomerVaultObjectChunk.payload,
                                CustomerVaultObjectChunk.chunk_sha256)
                  .filter(CustomerVaultObjectChunk.object_id == key)
                  .order_by(CustomerVaultObjectChunk.seq.asc()).all())
    stored_sha, owner, size, cipher_sha256, chunk_count = head
    if str(stored_sha) != sha256 or str(owner or "") != str(customer_id or ""):
        return MISMATCH, None
    if [int(seq) for seq, _payload, _digest in chunks] != list(range(int(chunk_count or 0))):
        return MISMATCH, None
    digest = hashlib.sha256()
    tokens: List[bytes] = []
    for _seq, payload, chunk_sha256 in chunks:
        token = bytes(payload)
        if hashlib.sha256(token).hexdigest() != str(chunk_sha256):
            return MISMATCH, None
        digest.update(token)
        tokens.append(token)
    if digest.hexdigest() != str(cipher_sha256):
        return MISMATCH, None
    plain: List[bytes] = []
    for token in tokens:
        try:
            piece = decrypt_bytes(token)
        except VaultKeyUnavailable as exc:
            # The stored bytes are as they were written; it is the key that is missing.
            raise VaultStoreError("no vault key is available, so the stored document cannot be read") from exc
        if piece is None:
            return MISMATCH, None
        plain.append(piece)
    raw = b"".join(plain)
    if len(raw) != int(size or 0) or hashlib.sha256(raw).hexdigest() != sha256:
        return MISMATCH, None
    return OK, raw


def clear_for_tests() -> int:
    """Empty the register and the vault tables under ``PHINS_TEST_MODE``. Production never calls this."""
    if str(os.environ.get("PHINS_TEST_MODE") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return 0
    if not enabled():
        return 0
    from database.models import Document, DocumentProcessingJob
    from database.vault_models import CustomerVaultObject, CustomerVaultObjectChunk, CustomerVaultRecordSeal

    removed = 0
    with _session() as session:
        # The job table is also the agent queue: only the jobs of a document go with the documents.
        removed += int(session.query(DocumentProcessingJob).filter(
            DocumentProcessingJob.document_id.isnot(None)).delete(synchronize_session=False) or 0)
        for model in (Document, CustomerVaultRecordSeal, CustomerVaultObjectChunk, CustomerVaultObject):
            removed += int(session.query(model).delete(synchronize_session=False) or 0)
    return removed
