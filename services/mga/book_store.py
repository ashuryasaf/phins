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
  stored row is kept, the unstored one is named and the book stays closed;
- every change is made under ``BOOK_LOCK``. With the database on that is one
  lease row shared by every instance, taken by compare-and-swap, and each
  book write tests and renews the lease in its own transaction. An operation
  that reads a record and then writes it therefore cannot run beside another
  one, on this instance or any other, and a holder that lost its lease (it
  stalled past the lease time) has its next write refused. A caller that
  cannot get the lease in time gets ``BookBusyError`` and nothing is written.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import threading
import time
import uuid
from collections.abc import MutableMapping
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

AGENT_ID = 'mga_books'
LOCK_KIND = 'book_lock'
LOCK_ROW_ID = 'mga:#lock'
_MAX_ID_LENGTH = 120
_MISSING = object()


def _seconds(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        value = default
    return min(max(value, low), high)


def lock_wait_seconds() -> float:
    """How long a caller waits for the lease before it is refused."""
    return _seconds('PHINS_MGA_BOOK_LOCK_WAIT_SECONDS', 10.0, 0.0, 120.0)


def lock_ttl_seconds() -> float:
    """How long a lease lasts without a book write or a renewal."""
    return _seconds('PHINS_MGA_BOOK_LOCK_TTL_SECONDS', 30.0, 1.0, 600.0)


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


class BookBusyError(RuntimeError):
    """The books are being changed by another caller; nothing was written."""

    def __init__(self, reason: str = 'lease_not_acquired'):
        self.reason = reason
        super().__init__(f'mga books busy: {reason}')

    def as_response(self) -> Dict[str, Any]:
        return {'error': 'mga_book_busy', 'reason': self.reason}


# What a caller must let through instead of reporting as its own failure.
BOOK_ERRORS = (BookIntegrityError, BookUnavailableError, BookBusyError)


def _db_mode() -> bool:
    from services.hydrated_store import db_mode_enabled
    return db_mode_enabled()


def _db_manager():
    from database.manager import DatabaseManager
    return DatabaseManager()


def _current_unit() -> Any:
    from database.ambient import ambient_unit
    return ambient_unit()


def _test_mode() -> bool:
    return os.environ.get('PHINS_TEST_MODE', '').strip().lower() in ('1', 'true', 'yes', 'on')


class BookLock:
    """One lock for every change to the MGA books.

    ``with lock:`` is re-entrant in a thread and exclusive in the process. With
    the database on it also takes the lease row before the section starts,
    so it is exclusive across instances; ``with lock.reading:`` is the
    in-process lock alone, for a section that only reads, so a GET writes
    nothing. A book write made inside a reading section takes the lease for
    that write.

    The lease is a checksummed row holding ``holder``, ``expires_at`` and
    ``seq``. It is taken, renewed and released only by compare-and-swap on
    that row's checksum. A lease whose time has passed can be taken by another
    caller; the earlier holder then fails the test every book write makes.
    """

    def __init__(self, *, enabled: Optional[Callable[[], bool]] = None,
                 db_factory: Optional[Callable[[], Any]] = None,
                 row_id: str = LOCK_ROW_ID,
                 clock: Callable[[], float] = time.time):
        self._enabled = enabled
        self._db_factory = db_factory
        self.row_id = row_id
        self._clock = clock
        self._process = threading.RLock()
        self._mine = threading.local()
        self._unit: Any = None
        self._depth = 0
        self._token: Optional[str] = None
        self._held: Optional[str] = None
        self._pending: Optional[str] = None
        self._broken = False
        self._seq = 0
        self._renewed_at = 0.0

    # -- in-process ------------------------------------------------------------
    def __enter__(self) -> 'BookLock':
        self._refuse_inside_unit()
        deadline: Optional[float] = None
        while True:
            self._process.acquire()
            try:
                # The lease is taken before the section reads anything, so
                # what it reads is still true when it writes.
                taken = (self._depth > 0 or self._token is not None
                         or not self._durable() or self._try_acquire())
            except BaseException:
                self._process.release()
                raise
            if taken:
                self._depth += 1
                self._mine.entries = self._entries() + 1
                return self
            # Another instance holds the lease. The wait is spent without the
            # process lock, so a section here that only reads is not held up.
            self._process.release()
            if deadline is None:
                deadline = time.monotonic() + lock_wait_seconds()
            if time.monotonic() >= deadline:
                raise BookBusyError()
            time.sleep(0.02 + random.random() * 0.05)

    def _entries(self) -> int:
        """How many times this thread is inside the lock or a reading section."""
        return getattr(self._mine, 'entries', 0)

    def _refuse_inside_unit(self) -> None:
        """The lock comes before the unit of work, never inside it.

        A unit holds the platform-ledger chain. A thread that holds this lock
        and is appending a ledger event waits for the chain, so a unit that
        waited for this lock would wait for ever.
        """
        if self._entries() == 0 and _current_unit() is not None:
            raise RuntimeError(
                'BookLock entered inside a money unit of work; take the lock first '
                '(services.mga.book_store.book_unit)')

    def _durable(self) -> bool:
        try:
            return bool((self._enabled or _db_mode)())
        except Exception as exc:
            raise BookUnavailableError(LOCK_KIND, 'mode', exc) from exc

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self._depth == 1 and self._token is not None:
                self._release()
        finally:
            self._depth -= 1
            self._mine.entries = self._entries() - 1
            if self._depth == 0:
                self._broken = False
            self._process.release()

    @property
    @contextmanager
    def reading(self):
        self._refuse_inside_unit()
        with self._process:
            self._mine.entries = self._entries() + 1
            try:
                yield self
            finally:
                self._mine.entries = self._entries() - 1

    def _enlist(self) -> None:
        """Remember the lease as it is stored before a unit of work changes it.

        Inside a unit the lease row is renewed in the unit's transaction. If
        the unit rolls back, the row is what it was before, so this lock goes
        back to that too and can still release or renew the lease.
        """
        unit = _current_unit()
        if unit is None or unit is self._unit:
            return
        before = (self._token, self._held, self._renewed_at)
        self._unit = unit

        def restore() -> None:
            self._token, self._held, self._renewed_at = before
            self._unit = None

        def settled() -> None:
            self._unit = None

        unit.on_rollback(restore)
        unit.after_commit(settled)

    @property
    def leased(self) -> bool:
        return self._token is not None

    # -- lease -----------------------------------------------------------------
    def _db(self):
        return (self._db_factory or _db_manager)()

    def _payload(self, holder: Optional[str], expires_at: float) -> Dict[str, Any]:
        self._seq += 1
        return {'holder': holder, 'expires_at': expires_at, 'seq': self._seq,
                'nonce': uuid.uuid4().hex}

    @staticmethod
    def _digest(payload: Any) -> str:
        from database.repositories.agent_artifact_repository import canonical_payload
        return canonical_payload(payload)[1]

    def _read(self) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """``(checksum, payload)`` of the lease row; ``(None, None)`` when absent."""
        with self._db() as db:
            found = db.agent_artifacts.read_sealed(self.row_id)
        if found is None:
            return None, None
        text, checksum = found
        if hashlib.sha256(text.encode('utf-8')).hexdigest() != checksum:
            raise BookIntegrityError(LOCK_KIND, [self.row_id])
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise BookIntegrityError(LOCK_KIND, [self.row_id]) from exc
        if not isinstance(payload, dict):
            raise BookIntegrityError(LOCK_KIND, [self.row_id], 'record_misfiled')
        return checksum, payload

    def _swap(self, expected: Optional[str], payload: Dict[str, Any]) -> bool:
        with self._db() as db:
            return bool(db.agent_artifacts.swap_payload(
                self.row_id, agent_id=AGENT_ID, kind=LOCK_KIND,
                expected_checksum=expected, payload=payload))

    def _acquire(self) -> None:
        self._acquire_within(lock_wait_seconds())

    def _try_acquire(self) -> bool:
        """Take the lease if it is free now; one attempt, no wait."""
        self._enlist()
        token = uuid.uuid4().hex
        try:
            checksum, current = self._read()
            free = (current is None or not current.get('holder')
                    or float(current.get('expires_at') or 0.0) <= self._clock())
            if not free:
                return False
            self._seq = max(self._seq, int((current or {}).get('seq') or 0))
            payload = self._payload(token, self._clock() + lock_ttl_seconds())
            if not self._swap(checksum, payload):
                return False
        except BookIntegrityError:
            raise
        except Exception as exc:
            raise BookUnavailableError(LOCK_KIND, 'lease', exc) from exc
        self._token = token
        self._held = self._digest(payload)
        self._renewed_at = self._clock()
        return True

    def _acquire_within(self, wait: float) -> None:
        """Wait for the lease with the process lock held.

        For a write made inside a section that is already running; entering a
        section waits in ``__enter__``, which lets readers through meanwhile.
        """
        deadline = time.monotonic() + wait
        while not self._try_acquire():
            if time.monotonic() >= deadline:
                raise BookBusyError()
            time.sleep(0.02 + random.random() * 0.05)

    def _release(self) -> None:
        token, held = self._token, self._held
        self._token = self._held = None
        try:
            self._swap(held, self._payload(None, 0.0))
        except Exception as exc:
            # The lease runs out on its own; the work under it is already stored.
            logger.warning("mga book lease %s not released (%s); it expires on its own",
                           token, exc)

    def lost(self) -> BookBusyError:
        """The lease went to another caller while this section was running.

        What the section read may no longer be true, so every further write
        in it is refused too; it does not carry on under a fresh lease.
        """
        if not self._broken:
            logger.error("mga book lease %s lost; writes refused until this section ends",
                         self._token)
        self._token = self._held = None
        self._broken = True
        return BookBusyError('lease_lost')

    def guard(self) -> Tuple[str, str, str, Optional[str], Dict[str, Any]]:
        """The lease as the repository tests it. Call with the lock held."""
        if self._depth < 1:
            raise RuntimeError('BookLock.guard() needs the lock held')
        if self._broken:
            raise self.lost()
        self._enlist()
        if self._token is None:
            self._acquire()
        renewed = self._payload(self._token, self._clock() + lock_ttl_seconds())
        self._pending = self._digest(renewed)
        return (self.row_id, AGENT_ID, LOCK_KIND, self._held, renewed)

    def wrote(self) -> None:
        """The guarded write was committed, so the lease now reads as renewed."""
        self._held = self._pending
        self._renewed_at = self._clock()

    def keep_alive(self) -> None:
        """Renew a held lease that is a third of the way to running out.

        Called on reads made under the lock, so a long section that reads
        many records before it writes one keeps its lease.
        """
        if self._token is None or self._depth < 1 or self._broken:
            return
        if self._clock() - self._renewed_at < lock_ttl_seconds() / 3.0:
            return
        self.confirm()

    def confirm(self) -> None:
        """Renew the lease now; raises ``BookBusyError`` when it is no longer held.

        Use before a step that is not a book write (a ledger row) and must
        not be taken by a caller that has lost the lease.
        """
        if self._depth < 1:
            raise RuntimeError('BookLock.confirm() needs the lock held')
        if self._broken:
            raise self.lost()
        self._enlist()
        if self._token is None:
            if self._durable():
                self._acquire()
            return
        renewed = self._payload(self._token, self._clock() + lock_ttl_seconds())
        try:
            won = self._swap(self._held, renewed)
        except Exception as exc:
            raise BookUnavailableError(LOCK_KIND, 'lease', exc) from exc
        if not won:
            raise self.lost()
        self._held = self._digest(renewed)
        self._renewed_at = self._clock()

    def held_by_this_thread(self) -> bool:
        if not self._process.acquire(blocking=False):
            return False
        try:
            return self._depth > 0
        finally:
            self._process.release()


BOOK_LOCK = BookLock()


@contextmanager
def book_unit(label: str, lock: Optional[BookLock] = None):
    """Change the books in one transaction: the lock first, then the unit.

    Every book row and platform-ledger row written inside is stored together
    or not at all. With the database off it is the lock alone.
    """
    from services.erp.unit_of_work import money_uow
    with (lock or BOOK_LOCK):
        with money_uow(label=label) as session:
            yield session


class SealedBook(MutableMapping):
    """One MGA book: a dict in memory mode, sealed rows in database mode."""

    def __init__(self, kind: str, *,
                 enabled: Optional[Callable[[], bool]] = None,
                 db_factory: Callable[[], Any] = _db_manager,
                 lock: Optional[BookLock] = None):
        self.kind = str(kind)
        self._enabled = enabled
        self._db_factory = db_factory
        self._lock = lock
        self._memory: Dict[str, Any] = {}
        self._carry_lock = threading.Lock()

    @property
    def lock(self) -> BookLock:
        return self._lock or BOOK_LOCK

    # -- mode ----------------------------------------------------------------
    @property
    def durable(self) -> bool:
        try:
            return bool((self._enabled or _db_mode)())
        except Exception as exc:
            # Not knowing the mode is not a reason to keep a record in memory.
            raise BookUnavailableError(self.kind, 'mode', exc) from exc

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
        self._keep_alive()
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
        self._keep_alive()
        return self._read_one(key)

    def _keep_alive(self) -> None:
        lock = self.lock
        if lock.leased and lock.held_by_this_thread():
            lock.keep_alive()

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
        lock = self.lock
        with lock:
            guard = lock.guard()
            try:
                with self._db_factory() as db:
                    state = db.agent_artifacts.put_checked(
                        row_id, agent_id=AGENT_ID, kind=self.kind, payload=payload,
                        guard=guard)
            except Exception as exc:
                raise BookUnavailableError(self.kind, 'write', exc) from exc
            if state == 'guard_lost':
                raise lock.lost()
            if state == 'written':
                lock.wrote()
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
        lock = self.lock
        with lock:
            guard = lock.guard()
            try:
                with self._db_factory() as db:
                    state = db.agent_artifacts.delete_checked(
                        row_id, agent_id=AGENT_ID, kind=self.kind, guard=guard)
            except Exception as exc:
                raise BookUnavailableError(self.kind, 'delete', exc) from exc
            if state == 'guard_lost':
                raise lock.lost()
            if state == 'deleted':
                lock.wrote()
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
        except Exception as exc:
            raise BookUnavailableError(self.kind, 'reset', exc) from exc
        lock = self.lock
        with lock:
            for row_id in ids:
                guard = lock.guard()
                try:
                    with self._db_factory() as db:
                        state = db.agent_artifacts.delete_checked(
                            row_id, agent_id=AGENT_ID, kind=self.kind, guard=guard)
                except Exception as exc:
                    raise BookUnavailableError(self.kind, 'reset', exc) from exc
                if state == 'guard_lost':
                    raise lock.lost()
                if state == 'deleted':
                    lock.wrote()


__all__ = [
    'AGENT_ID',
    'BOOK_ERRORS',
    'BOOK_LOCK',
    'BookBusyError',
    'BookIntegrityError',
    'BookLock',
    'BookUnavailableError',
    'LOCK_ROW_ID',
    'SealedBook',
    'lock_ttl_seconds',
    'lock_wait_seconds',
]
