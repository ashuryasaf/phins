"""Sealed fiduciary repositories (ERP/MGA integrity U2).

Upserts store canonical JSON + sha256. Loads verify the checksum and skip
(withhold) a mismatched row rather than serving or overwriting it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple, Type

from sqlalchemy.exc import IntegrityError, InvalidRequestError, SQLAlchemyError

from database.fiduciary_models import (
    BalanceSheetCounters,
    HealthWallet,
    InvestmentAccount,
    NftLedgerEntry,
    WalletWithdrawal,
)
from database.repositories.base import BaseRepository

logger = logging.getLogger(__name__)

BALANCE_SHEET_ID = 'phins'


def canonical_payload(payload: Any) -> Tuple[str, str]:
    """Deterministic JSON + sha256 for a fiduciary payload."""
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return text, hashlib.sha256(text.encode('utf-8')).hexdigest()


class SealedFiduciaryRepository(BaseRepository):
    """Generic sealed document repository over a fiduciary model class."""

    def __init__(self, model_class: Type, session, *, customer_field: Optional[str] = None):
        super().__init__(model_class, session)
        self._customer_field = customer_field
        # Ids whose row this session read in a batch (see ``_preload``).
        self._batch_read_ids: set = set()

    def upsert(
        self,
        record_id: str,
        payload: Any,
        *,
        customer_id: Optional[str] = None,
        expected_checksum: Optional[str] = None,
    ) -> bool:
        """Insert or replace when the payload changes.

        Never clobber a bad-checksum row. An existing sealed row requires a
        matching ``expected_checksum`` (CAS); a missing token or a peer
        update withholds the write instead of a blind overwrite. Idempotent
        no-ops (same canonical payload) still succeed without a token.

        Updates use a conditional ``UPDATE ... WHERE checksum = :expected``
        so two READ COMMITTED writers that both observed the same digest
        cannot both commit — the loser gets ``rowcount == 0`` and withholds.
        """
        text, digest = canonical_payload(payload)
        try:
            row = self.session.get(self.model_class, record_id)
            batch_read = row is not None and record_id in self._batch_read_ids
            if batch_read:
                # A batch read is trusted only to say "nothing to write". Any
                # other outcome is decided on the row as it is now, read again
                # here, so the seal check and the compare-and-swap below see
                # what they saw before batching.
                sealed = hashlib.sha256(
                    (row.payload_json or '').encode('utf-8')
                ).hexdigest() == row.checksum
                if sealed and row.payload_json == text:
                    return True
                self._batch_read_ids.discard(record_id)
                try:
                    self.session.refresh(row)
                except InvalidRequestError:
                    # The row was removed after the batch read. It is written
                    # as a new row, as it was when every id was read alone.
                    self.session.expunge(row)
                    row = None
                    batch_read = False
            if row is not None:
                existing_digest = hashlib.sha256(
                    (row.payload_json or '').encode('utf-8')
                ).hexdigest()
                if existing_digest != row.checksum:
                    logger.error(
                        "%s checksum mismatch for %s; withhold (not overwritten)",
                        self.model_class.__tablename__,
                        record_id,
                    )
                    return False
                if row.payload_json == text:
                    return True
                if expected_checksum is None:
                    logger.error(
                        "%s missing expected_checksum for %s; withhold",
                        self.model_class.__tablename__,
                        record_id,
                    )
                    return False
                values: Dict[str, Any] = {
                    'payload_json': text,
                    'checksum': digest,
                    'updated_date': datetime.utcnow(),
                }
                if self._customer_field and customer_id is not None:
                    values[self._customer_field] = customer_id
                changed = (
                    self.session.query(self.model_class)
                    .filter(
                        self.model_class.id == record_id,
                        self.model_class.checksum == expected_checksum,
                    )
                    .update(values, synchronize_session=False)
                )
                self.session.commit()
                if batch_read:
                    # The list that holds the batch keeps this object alive;
                    # it must not answer a later read with the old payload.
                    self.session.expire(row)
                if changed == 1:
                    return True
                logger.error(
                    "%s concurrent change for %s; withhold",
                    self.model_class.__tablename__,
                    record_id,
                )
                return False
            kwargs = {
                'id': record_id,
                'payload_json': text,
                'checksum': digest,
            }
            if self._customer_field is not None:
                kwargs[self._customer_field] = customer_id
            self.session.add(self.model_class(**kwargs))
            try:
                self.session.commit()
            except IntegrityError:
                # Peer inserted the same id first — do not overwrite it.
                self.session.rollback()
                logger.error(
                    "%s concurrent insert for %s; withhold",
                    self.model_class.__tablename__,
                    record_id,
                )
                return False
            return True
        except SQLAlchemyError as exc:
            # Log type only — SQLAlchemy may stringify bound payload_json.
            logger.error(
                "%s upsert failed for %s: %s",
                self.model_class.__tablename__,
                record_id,
                type(exc).__name__,
            )
            self.session.rollback()
            raise


    def _preload(self, record_ids: Iterable[Any], chunk_size: int = 500) -> List[Any]:
        """Read the rows for ``record_ids`` into the session, a chunk at a time.

        ``session.get`` then answers from the session for a row that exists,
        so a flush of N unchanged records is a few reads instead of N. The
        session holds rows weakly: the caller keeps the returned list for as
        long as it wants that. ``upsert`` trusts a batch-read row only when
        its seal holds and there is nothing to write; before any write, and on
        a broken seal, it reads the row again. A row that did not exist is
        still looked up one at a time, and a preload that fails leaves the
        per-id reads to report the error.
        """
        wanted = list(dict.fromkeys(str(r) for r in record_ids if r))
        rows: List[Any] = []
        self._batch_read_ids.difference_update(wanted)
        try:
            for start in range(0, len(wanted), chunk_size):
                rows.extend(
                    self.session.query(self.model_class)
                    .filter(self.model_class.id.in_(wanted[start:start + chunk_size]))
                    .populate_existing()
                    .all()
                )
        except SQLAlchemyError as exc:
            logger.warning(
                "%s preload failed (%s); reading row by row",
                self.model_class.__tablename__,
                type(exc).__name__,
            )
            try:
                self.session.rollback()
            except Exception:
                pass
            return []
        self._batch_read_ids.update(str(row.id) for row in rows)
        return rows

    def _verified_payload(self, row: Any) -> Optional[Any]:
        digest = hashlib.sha256((row.payload_json or '').encode('utf-8')).hexdigest()
        if digest != row.checksum:
            logger.error(
                "%s checksum mismatch for %s; row withheld",
                self.model_class.__tablename__,
                row.id,
            )
            return None
        try:
            return json.loads(row.payload_json)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            logger.error(
                "%s JSON decode failed for %s: %s",
                self.model_class.__tablename__,
                row.id,
                exc,
            )
            return None

    def get_payload(self, record_id: str) -> Optional[Any]:
        try:
            row = self.session.get(self.model_class, record_id)
        except SQLAlchemyError as exc:
            logger.error(
                "%s get failed for %s: %s",
                self.model_class.__tablename__,
                record_id,
                type(exc).__name__,
            )
            raise
        if row is None:
            return None
        return self._verified_payload(row)

    def iter_payloads(self) -> Iterable[Tuple[str, Any, Optional[datetime]]]:
        try:
            rows = (
                self.session.query(self.model_class)
                .order_by(self.model_class.updated_date.asc())
                .all()
            )
        except SQLAlchemyError as exc:
            logger.error(
                "%s load failed: %s",
                self.model_class.__tablename__,
                type(exc).__name__,
            )
            raise
        for row in rows:
            payload = self._verified_payload(row)
            if payload is None:
                continue
            yield row.id, payload, row.updated_date

    def load_mapping(self) -> Dict[str, Any]:
        """Return ``{id: payload}`` for every intact row."""
        return {key: payload for key, payload, _ in self.iter_payloads()}

    def load_checksums(self) -> Dict[str, str]:
        """Return ``{id: checksum}`` for every intact sealed row.

        Used as the process CAS baseline so a dual/db flush does not revert
        another writer's updates for ids this process last observed.
        """
        out: Dict[str, str] = {}
        try:
            rows = self.session.query(self.model_class).all()
        except SQLAlchemyError as exc:
            logger.error(
                "%s checksum load failed: %s",
                self.model_class.__tablename__,
                type(exc).__name__,
            )
            raise
        for row in rows:
            digest = hashlib.sha256((row.payload_json or '').encode('utf-8')).hexdigest()
            if digest != row.checksum:
                continue
            out[str(row.id)] = row.checksum
        return out

    def count_rows(self) -> int:
        try:
            return int(self.session.query(self.model_class).count())
        except SQLAlchemyError as exc:
            logger.error(
                "%s count failed: %s",
                self.model_class.__tablename__,
                type(exc).__name__,
            )
            raise

    def _customer_id_for(
        self, payload: Any, *, customer_from: Optional[str] = None
    ) -> Optional[str]:
        if not isinstance(payload, dict):
            return None
        if customer_from and payload.get(customer_from):
            return str(payload.get(customer_from))
        if payload.get('customer_id'):
            return str(payload.get('customer_id'))
        return None

    def replace_mapping(
        self,
        mapping: Dict[str, Any],
        *,
        customer_from: Optional[str] = None,
        expected_checksums: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Upsert every entry. Returns counts plus per-id written/withheld lists.

        Never deletes sealed rows: a checksum-mismatched (withheld) seal must
        stay for forensics, and a dual/replica flush of a subset book must not
        drop other customers' intact ids. Purge durability across db-mode /
        AE2 hydrate needs an explicit tombstone API (out of U2 upsert scope).

        ``expected_checksums`` (id → digest) enables CAS so a multi-writer
        flush does not revert peer updates for ids this process did not win.
        """
        written = withheld = errors = 0
        written_ids: List[str] = []
        withheld_ids: List[str] = []
        expected = expected_checksums or {}
        preloaded = self._preload((mapping or {}).keys())  # noqa: F841 - held for the loop
        for key, payload in (mapping or {}).items():
            if not key:
                continue
            record_id = str(key)
            customer_id = self._customer_id_for(payload, customer_from=customer_from)
            try:
                ok = self.upsert(
                    record_id,
                    payload,
                    customer_id=customer_id,
                    expected_checksum=expected.get(record_id),
                )
            except Exception:
                try:
                    self.session.rollback()
                except Exception:
                    pass
                errors += 1
                continue
            if ok:
                written += 1
                written_ids.append(record_id)
            else:
                withheld += 1
                withheld_ids.append(record_id)
        return {
            'written': written,
            'withheld': withheld,
            'errors': errors,
            'written_ids': written_ids,
            'withheld_ids': withheld_ids,
        }

    def missing_ids(self, mapping: Dict[str, Any]) -> List[str]:
        """Return mapping keys that have no row yet (half-written books)."""
        missing: List[str] = []
        preloaded = self._preload((mapping or {}).keys())  # noqa: F841 - held for the loop
        for key in (mapping or {}):
            if not key:
                continue
            record_id = str(key)
            try:
                row = self.session.get(self.model_class, record_id)
            except SQLAlchemyError as exc:
                logger.error(
                    "%s missing_ids lookup failed for %s: %s",
                    self.model_class.__tablename__,
                    record_id,
                    type(exc).__name__,
                )
                raise
            if row is None:
                missing.append(record_id)
        return missing

    def fill_missing_mapping(
        self, mapping: Dict[str, Any], *, customer_from: Optional[str] = None
    ) -> Dict[str, int]:
        """Insert only ids with no row. Never overwrite intact or broken seals."""
        written = withheld = errors = skipped = 0
        preloaded = self._preload((mapping or {}).keys())  # noqa: F841 - held for the loop
        for key, payload in (mapping or {}).items():
            if not key:
                continue
            record_id = str(key)
            try:
                row = self.session.get(self.model_class, record_id)
            except SQLAlchemyError:
                try:
                    self.session.rollback()
                except Exception:
                    pass
                errors += 1
                continue
            if row is not None:
                skipped += 1
                continue
            customer_id = self._customer_id_for(payload, customer_from=customer_from)
            try:
                ok = self.upsert(record_id, payload, customer_id=customer_id)
            except Exception:
                try:
                    self.session.rollback()
                except Exception:
                    pass
                errors += 1
                continue
            if ok:
                written += 1
            else:
                withheld += 1
        return {
            'written': written,
            'withheld': withheld,
            'errors': errors,
            'skipped': skipped,
        }


class HealthWalletRepository(SealedFiduciaryRepository):
    def __init__(self, session):
        super().__init__(HealthWallet, session)


class WalletWithdrawalRepository(SealedFiduciaryRepository):
    def __init__(self, session):
        super().__init__(WalletWithdrawal, session, customer_field='customer_id')


class NftLedgerRepository(SealedFiduciaryRepository):
    def __init__(self, session):
        super().__init__(NftLedgerEntry, session, customer_field='customer_id')


class InvestmentAccountRepository(SealedFiduciaryRepository):
    def __init__(self, session):
        super().__init__(InvestmentAccount, session)


class BalanceSheetRepository(SealedFiduciaryRepository):
    def __init__(self, session):
        super().__init__(BalanceSheetCounters, session)

    def get_phins(self) -> Optional[Any]:
        return self.get_payload(BALANCE_SHEET_ID)

    def upsert_phins(
        self, payload: Any, *, expected_checksum: Optional[str] = None
    ) -> bool:
        return self.upsert(
            BALANCE_SHEET_ID, payload, expected_checksum=expected_checksum
        )


__all__ = [
    'BALANCE_SHEET_ID',
    'canonical_payload',
    'SealedFiduciaryRepository',
    'HealthWalletRepository',
    'WalletWithdrawalRepository',
    'NftLedgerRepository',
    'InvestmentAccountRepository',
    'BalanceSheetRepository',
]
