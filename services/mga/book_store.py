"""Durable home for the MGA books (remittance, bordereaux, trust, cession, tax).

Each book is a mapping of record id to record. With the database off it is the
plain dict it has always been. With the database on, every record is one
checksummed ``agent_artifacts`` row (``agent_id`` ``mga_books``), written when
the record is set and read from the table on every access, so a restart or a
second instance sees the same book. Nothing is cached in the process.

Rules:

- a write that cannot be made durable raises, so the operation that needed it
  fails instead of carrying on with a record only this process holds;
- a row whose checksum does not match its payload is named in
  ``BookIntegrityError``. It is not returned, not written over and not deleted,
  and a listing that would have to leave it out raises instead;
- a record is stored only when it reads back equal to what was written, so the
  database-backed book returns the same values as the dict;
- a record set while the database was off is stored the first time the book is
  used with the database on (the server can connect after it has started). It
  is inserted only where no row exists. Where a different row exists, the
  stored row is kept, the unstored one is named and the book stays closed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import MutableMapping
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

AGENT_ID = 'mga_books'
_MAX_ID_LENGTH = 120
_MISSING = object()


class BookIntegrityError(RuntimeError):
    """A stored record cannot be trusted; ``records`` names the row ids."""

    def __init__(self, book: str, records: List[str], reason: str = 'seal_broken'):
        self.book = book
        self.records = list(records)
        self.reason = reason
        super().__init__(f'mga book {book}: {reason}: {", ".join(self.records)}')

    def as_response(self) -> Dict[str, Any]:
        return {
            'error': 'mga_book_seal_broken',
            'book': self.book,
            'reason': self.reason,
            'records': list(self.records),
        }


class BookUnavailableError(RuntimeError):
    """The durable book could not be read or written."""

    def __init__(self, book: str, action: str, cause: Exception):
        self.book = book
        self.action = action
        super().__init__(f'mga book {book}: {action} failed: {cause}')

    def as_response(self) -> Dict[str, Any]:
        return {'error': 'mga_book_unavailable', 'book': self.book, 'action': self.action}


def _db_mode() -> bool:
    from services.hydrated_store import db_mode_enabled
    return db_mode_enabled()


def _db_manager():
    from database.manager import DatabaseManager
    return DatabaseManager()


def _test_mode() -> bool:
    return os.environ.get('PHINS_TEST_MODE', '').strip().lower() in ('1', 'true', 'yes', 'on')


class SealedBook(MutableMapping):
    """One MGA book: a dict in memory mode, sealed rows in database mode."""

    def __init__(self, kind: str, *,
                 enabled: Optional[Callable[[], bool]] = None,
                 db_factory: Callable[[], Any] = _db_manager):
        self.kind = str(kind)
        self._enabled = enabled
        self._db_factory = db_factory
        self._memory: Dict[str, Any] = {}
        self._carry_lock = threading.Lock()

    # -- mode ----------------------------------------------------------------
    @property
    def durable(self) -> bool:
        try:
            return bool((self._enabled or _db_mode)())
        except Exception:
            return False

    def _row_id(self, key: str) -> str:
        row_id = f'mga:{self.kind}:{key}'
        if len(row_id) <= _MAX_ID_LENGTH:
            return row_id
        digest = hashlib.sha256(str(key).encode('utf-8')).hexdigest()
        return f'mga:{self.kind}:#{digest}'

    def _wrap(self, key: str, value: Any) -> Dict[str, Any]:
        try:
            text = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise BookIntegrityError(self.kind, [str(key)], f'record_not_storable: {exc}') from exc
        if json.loads(text) != value:
            raise BookIntegrityError(self.kind, [str(key)], 'record_not_storable: does not read back equal')
        return {'book': self.kind, 'key': str(key), 'record': value}

    def _unwrap(self, row_id: str, payload: Any) -> Tuple[str, Any]:
        if (not isinstance(payload, dict) or payload.get('book') != self.kind
                or 'record' not in payload or not isinstance(payload.get('key'), str)
                or self._row_id(payload['key']) != row_id):
            raise BookIntegrityError(self.kind, [row_id], 'record_misfiled')
        return payload['key'], payload['record']

    # -- durable reads ---------------------------------------------------------
    def _carry_over(self) -> None:
        """Store what was set while the database was off; never over a row."""
        if not self._memory:
            return
        with self._carry_lock:
            for key in list(self._memory):
                value = self._memory[key]
                stored = self._read_one(str(key))
                if stored is _MISSING:
                    self._write(str(key), value)
                elif stored != value:
                    raise BookIntegrityError(
                        self.kind, [self._row_id(str(key))], 'unstored_record_differs')
                self._memory.pop(key, None)

    def _load_all(self) -> List[Tuple[str, Any]]:
        self._carry_over()
        broken: List[str] = []
        rows: List[Tuple[str, Any]] = []
        try:
            with self._db_factory() as db:
                for row_id, intact, payload in db.agent_artifacts.iter_checked(AGENT_ID, self.kind):
                    if not intact:
                        broken.append(row_id)
                        continue
                    rows.append((row_id, payload))
        except Exception as exc:
            raise BookUnavailableError(self.kind, 'read', exc) from exc
        if broken:
            logger.error("mga book %s: checksum mismatch on %s; book withheld", self.kind, broken)
            raise BookIntegrityError(self.kind, broken)
        return [self._unwrap(row_id, payload) for row_id, payload in rows]

    def _load_one(self, key: str) -> Any:
        self._carry_over()
        return self._read_one(key)

    def _read_one(self, key: str) -> Any:
        row_id = self._row_id(key)
        try:
            with self._db_factory() as db:
                state, payload = db.agent_artifacts.load_checked(row_id)
        except Exception as exc:
            raise BookUnavailableError(self.kind, 'read', exc) from exc
        if state == 'missing':
            return _MISSING
        if state != 'ok':
            logger.error("mga book %s: checksum mismatch on %s; record withheld", self.kind, row_id)
            raise BookIntegrityError(self.kind, [row_id])
        return self._unwrap(row_id, payload)[1]

    # -- MutableMapping --------------------------------------------------------
    def __getitem__(self, key: str) -> Any:
        if not self.durable:
            return self._memory[key]
        value = self._load_one(str(key))
        if value is _MISSING:
            raise KeyError(key)
        return value

    def get(self, key: str, default: Any = None) -> Any:
        if not self.durable:
            return self._memory.get(key, default)
        value = self._load_one(str(key))
        return default if value is _MISSING else value

    def __contains__(self, key: object) -> bool:
        if not self.durable:
            return key in self._memory
        return self._load_one(str(key)) is not _MISSING

    def __iter__(self) -> Iterator[str]:
        if not self.durable:
            return iter(list(self._memory.keys()))
        return iter([key for key, _ in self._load_all()])

    def __len__(self) -> int:
        if not self.durable:
            return len(self._memory)
        return len(self._load_all())

    def keys(self):
        return list(iter(self))

    def values(self):
        if not self.durable:
            return list(self._memory.values())
        return [value for _, value in self._load_all()]

    def items(self):
        if not self.durable:
            return list(self._memory.items())
        return self._load_all()

    def __setitem__(self, key: str, value: Any) -> None:
        if not self.durable:
            self._memory[key] = value
            return
        self._carry_over()
        self._write(str(key), value)

    def _write(self, key: str, value: Any) -> None:
        row_id = self._row_id(key)
        payload = self._wrap(key, value)
        try:
            with self._db_factory() as db:
                state = db.agent_artifacts.put_checked(
                    row_id, agent_id=AGENT_ID, kind=self.kind, payload=payload)
        except Exception as exc:
            raise BookUnavailableError(self.kind, 'write', exc) from exc
        if state == 'mismatch':
            raise BookIntegrityError(self.kind, [row_id])
        if state == 'foreign':
            raise BookIntegrityError(self.kind, [row_id], 'record_misfiled')

    def __delitem__(self, key: str) -> None:
        if not self.durable:
            del self._memory[key]
            return
        if self._delete(str(key)) == 'missing':
            raise KeyError(key)

    def pop(self, key: str, default: Any = _MISSING) -> Any:
        if not self.durable:
            if default is _MISSING:
                return self._memory.pop(key)
            return self._memory.pop(key, default)
        value = self._load_one(str(key))
        if value is _MISSING:
            if default is _MISSING:
                raise KeyError(key)
            return default
        self._delete(str(key))
        return value

    def _delete(self, key: str) -> str:
        self._carry_over()
        row_id = self._row_id(key)
        try:
            with self._db_factory() as db:
                state = db.agent_artifacts.delete_checked(
                    row_id, agent_id=AGENT_ID, kind=self.kind)
        except Exception as exc:
            raise BookUnavailableError(self.kind, 'delete', exc) from exc
        if state == 'mismatch':
            raise BookIntegrityError(self.kind, [row_id])
        if state == 'foreign':
            raise BookIntegrityError(self.kind, [row_id], 'record_misfiled')
        return state

    def clear(self) -> None:
        """Forget the in-process records.

        The durable rows are emptied only under ``PHINS_TEST_MODE`` (the
        ``reset_*_state`` helpers the tests call between cases). Outside test
        mode nothing durable is removed, and a row whose checksum fails is
        left in place in every mode.
        """
        self._memory.clear()
        if not (self.durable and _test_mode()):
            return
        try:
            with self._db_factory() as db:
                ids = [row_id for row_id, intact, _ in
                       db.agent_artifacts.iter_checked(AGENT_ID, self.kind) if intact]
                for row_id in ids:
                    db.agent_artifacts.delete_checked(row_id, agent_id=AGENT_ID, kind=self.kind)
        except Exception as exc:
            raise BookUnavailableError(self.kind, 'reset', exc) from exc


__all__ = [
    'AGENT_ID',
    'BookIntegrityError',
    'BookUnavailableError',
    'SealedBook',
]
