"""Customer vault bytes (vault plan U2).

The durable home of an uploaded document's bytes. The ``documents`` table is
the register of uploads; these tables hold what was uploaded:

* ``customer_vault_objects`` — one row per customer and SHA-256. The same file
  uploaded twice by one customer is one object under two ``documents`` rows.
  The same file from two customers is two objects.
* ``customer_vault_object_chunks`` — the bytes, encrypted through
  ``security.vault`` and split so a long recording does not sit in one row.

* ``customer_vault_record_seals`` — which object a ``documents`` row was
  uploaded with. A row whose customer was changed afterwards no longer names
  the object it was sealed under and does not open. A ``documents`` row with
  no seal was uploaded before the store and has only its disk file.

``sha256`` is the digest of the plaintext. ``cipher_sha256`` and
``chunk_sha256`` are digests of what is stored. An object is written once: a
row is never replaced with different bytes, and a mismatch on read is withheld.

These are NEW tables - they do not modify any existing data.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, LargeBinary, String, UniqueConstraint

from database.models import Base


class CustomerVaultObject(Base):
    """One stored file of one customer."""

    __tablename__ = 'customer_vault_objects'
    __table_args__ = (
        UniqueConstraint('customer_id', 'sha256', name='uq_customer_vault_object_owner_sha'),
    )

    id = Column(String(80), primary_key=True)
    # '' when the upload named no customer (a platform or entity document).
    customer_id = Column(String(120), nullable=False, default='', index=True)
    sha256 = Column(String(64), nullable=False, index=True)
    size_bytes = Column(Integer, nullable=False)
    mime_type = Column(String(200), nullable=False, default='application/octet-stream')
    cipher = Column(String(20), nullable=False)
    cipher_sha256 = Column(String(64), nullable=False)
    chunk_count = Column(Integer, nullable=False)
    created_date = Column(DateTime, default=datetime.utcnow, nullable=False)


class CustomerVaultObjectChunk(Base):
    """One encrypted piece of a stored file."""

    __tablename__ = 'customer_vault_object_chunks'

    object_id = Column(String(80), primary_key=True)
    seq = Column(Integer, primary_key=True)
    payload = Column(LargeBinary, nullable=False)
    chunk_sha256 = Column(String(64), nullable=False)


class CustomerVaultRecordSeal(Base):
    """The object an upload record was written with. Written once, with the record."""

    __tablename__ = 'customer_vault_record_seals'

    document_id = Column(String(120), primary_key=True)
    object_id = Column(String(80), nullable=False, index=True)
    created_date = Column(DateTime, default=datetime.utcnow, nullable=False)
