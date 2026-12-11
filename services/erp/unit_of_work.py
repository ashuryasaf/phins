"""Money unit of work (ERP/MGA integrity U12): one database transaction.

``with money_uow(label=...):`` opens one connection and one transaction.
Every ``DatabaseManager()`` and ``get_db_session()`` used on this thread
inside the block writes into it (their commits become savepoints), so the
rows the block writes are all stored or none is. An exception rolls the
transaction back; so does a commit that fails, which raises
``UnitOfWorkError``. With the database off the block runs as it always has
and yields ``None``.

What takes part:

- every row written through ``DatabaseManager`` on this thread: the MGA
  books, the ``DatabaseDict`` stores, the agent artifacts;
- the platform-ledger row. Inside a unit ``append_event`` raises when the row
  cannot be written instead of keeping the event in memory only. The event
  is kept with the unit and joins the in-memory chain when the unit commits,
  so no other thread reads an event that may still be rolled back;
- in-memory state a caller registers with ``restore_on_rollback`` or
  ``on_rollback``.

- the fiduciary books (health wallets, wallet withdrawals, NFT rows,
  investment accounts, the balance sheet). Inside a unit a record is read
  from its sealed row, changed on a copy that belongs to the unit, and
  written back in the unit's transaction; the process books take the change
  when the unit commits (``services.fiduciary.unit_books``).

What does not: a write made by another thread, a file, an external call, and
in-memory state nobody registered.

Lock order. A unit holds the fiduciary save gate and then the platform-ledger
chain lock from its start to its end. The gate keeps ``save_ledger_data``
from freezing or sealing the fiduciary books while a unit is open; the chain
lock keeps every other thread from appending between the unit's events and
its commit. Take every other process lock the operation needs *before* the
unit and open the unit innermost: a unit that waited for a lock whose holder
is appending a ledger event would never get it. ``BookLock`` refuses to be
entered inside a unit by a thread that does not already hold it.
"""

from __future__ import annotations

import copy
import functools
import logging
import os
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, MutableMapping, Optional

logger = logging.getLogger(__name__)

_MISSING = object()


class UnitOfWorkError(RuntimeError):
    """The unit could not be opened or committed; nothing it wrote is stored."""

    def __init__(self, message: str, *, reason: str = 'failed'):
        self.reason = reason
        super().__init__(message)

    def as_response(self) -> dict:
        return {'error': 'money_unit_failed', 'reason': self.reason}


def money_unit_refusal(exc: BaseException) -> Optional[dict]:
    """The response body for an error that means the unit stored nothing.

    ``None`` for any other error. The ledger's own two errors are included:
    inside a unit they stop the transaction the same way.
    """
    if isinstance(exc, UnitOfWorkError):
        return exc.as_response()
    from services.platform_event_ledger_service import LedgerBusyError, LedgerPersistError
    if isinstance(exc, LedgerBusyError):
        return {'error': 'money_unit_failed', 'reason': 'busy'}
    if isinstance(exc, LedgerPersistError):
        return {'error': 'money_unit_failed', 'reason': 'ledger_storage'}
    return None


def unit_wait_seconds() -> float:
    """How long a unit waits for the ledger chain or for a locked row."""
    try:
        value = float(os.environ.get('PHINS_MONEY_UOW_WAIT_SECONDS', '') or 10.0)
    except (TypeError, ValueError):
        value = 10.0
    return min(max(value, 1.0), 120.0)


class MoneyUnit:
    """The open unit on this thread."""

    def __init__(self, label: str, session: Any, connection: Any, transaction: Any):
        self.label = label
        self.session = session
        self.connection = connection
        self.transaction = transaction
        self.depth = 1
        self.doomed: Optional[str] = None
        self.restore_isolation: Any = _MISSING
        # State that belongs to this unit alone and is dropped with it: what
        # the unit has written and no other thread may see before it commits.
        self.scratch: Dict[Any, Any] = {}
        self._rollback_hooks: List[Callable[[], None]] = []
        self._precommit_hooks: List[Callable[[], None]] = []
        self._commit_hooks: List[Callable[[], None]] = []
        self._end_hooks: List[Callable[[], None]] = []
        self._release_hooks: List[Callable[[], None]] = []
        self.committed = False

    def on_rollback(self, hook: Callable[[], None]) -> None:
        """Undo in-memory state when the unit does not commit."""
        self._rollback_hooks.append(hook)

    def before_commit(self, hook: Callable[[], None]) -> None:
        """Write what the unit still holds into its transaction.

        Runs when the block has ended without an exception, before the
        transaction commits. A hook that raises stops the commit and the
        unit rolls back; a ``UnitOfWorkError`` it raises keeps its reason.
        """
        self._precommit_hooks.append(hook)

    def after_commit(self, hook: Callable[[], None]) -> None:
        """Run once the transaction is stored (outside the unit)."""
        self._commit_hooks.append(hook)

    def on_end(self, hook: Callable[[], None]) -> None:
        """Run when the unit has ended either way, before its locks are released.

        For a lock the unit took and must keep until its commit or rollback
        hooks have run.
        """
        self._end_hooks.append(hook)

    def after_release(self, hook: Callable[[], None]) -> None:
        """Run after a committed unit has released the save gate and the chain.

        For work that follows the unit and must not hold up other writers,
        such as saving the ledger file.
        """
        self._release_hooks.append(hook)

    def restore_on_rollback(self, mapping: MutableMapping, key: Any) -> None:
        """Put ``mapping[key]`` back as it is now if the unit does not commit."""
        before = copy.deepcopy(mapping[key]) if key in mapping else _MISSING

        def undo() -> None:
            if before is _MISSING:
                mapping.pop(key, None)
            else:
                mapping[key] = before

        self._rollback_hooks.append(undo)

    def doom(self, reason: str) -> None:
        """The unit may no longer commit; it rolls back when it ends."""
        if self.doomed is None:
            self.doomed = str(reason)


def current_unit() -> Optional[MoneyUnit]:
    """The durable unit open on this thread, or ``None``."""
    from database.ambient import ambient_unit
    return ambient_unit()


def _durable() -> bool:
    try:
        from services.hydrated_store import db_mode_enabled
        return bool(db_mode_enabled())
    except Exception as exc:
        # Not knowing the mode is not a reason to run without a transaction.
        raise UnitOfWorkError(f'storage mode not readable: {exc}', reason='mode') from exc


def _open(label: str) -> MoneyUnit:
    from database import get_engine
    from database.ambient import set_ambient_session
    from services.fiduciary import unit_books
    from services.fiduciary.store import FLUSH_GATE
    from services.platform_event_ledger_service import CHAIN_LOCK
    from sqlalchemy.orm import Session

    wait = unit_wait_seconds()
    if not FLUSH_GATE.acquire(timeout=wait):
        raise UnitOfWorkError(f'{label}: fiduciary books are being saved', reason='busy')
    if not CHAIN_LOCK.acquire(timeout=wait):
        FLUSH_GATE.release()
        raise UnitOfWorkError(f'{label}: ledger chain busy', reason='busy')
    connection = None
    restore_isolation = _MISSING
    try:
        engine = get_engine()
        connection = engine.connect()
        dialect = engine.dialect.name
        if dialect == 'sqlite':
            # pysqlite commits on its own around SAVEPOINT unless it is told
            # to leave transactions alone; the unit then begins its own.
            raw = connection.connection.dbapi_connection
            restore_isolation = raw.isolation_level
            raw.isolation_level = None
        transaction = connection.begin()
        if dialect == 'sqlite':
            connection.exec_driver_sql('BEGIN IMMEDIATE')
        elif dialect == 'postgresql':
            connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{int(wait * 1000)}ms'")
        session = Session(
            bind=connection,
            join_transaction_mode='create_savepoint',
            autoflush=False,
            expire_on_commit=False,
        )
        unit = MoneyUnit(label, session, connection, transaction)
        unit.restore_isolation = restore_isolation
    except BaseException as exc:
        # An interrupt gives the chain and the connection back as well: a
        # chain left held would stop every later unit and ledger append.
        if connection is not None:
            _release_connection(connection, restore_isolation)
        CHAIN_LOCK.release()
        FLUSH_GATE.release()
        if not isinstance(exc, Exception):
            raise
        raise UnitOfWorkError(f'{label}: transaction not opened: {exc}', reason='unavailable') from exc
    set_ambient_session(session, unit)
    unit_books.note_unit_opened()
    return unit


def _release_connection(connection: Any, restore_isolation: Any) -> None:
    try:
        if restore_isolation is not _MISSING:
            connection.connection.dbapi_connection.isolation_level = restore_isolation
    except Exception:
        # A connection left in the wrong mode must not go back to the pool.
        try:
            connection.invalidate()
        except Exception:
            pass
    try:
        connection.close()
    except Exception as exc:
        logger.debug('money unit connection close: %s', exc)


def _detach(unit: MoneyUnit) -> None:
    from database.ambient import ambient_unit, set_ambient_session
    if ambient_unit() is unit:
        set_ambient_session(None)


def _rollback(unit: MoneyUnit) -> None:
    try:
        unit.session.close()
    except Exception as exc:
        logger.debug('money unit %s session close: %s', unit.label, exc)
    try:
        if unit.transaction.is_active:
            unit.transaction.rollback()
    except Exception:
        logger.exception('money unit %s: rollback failed; the connection is discarded', unit.label)
        try:
            unit.connection.invalidate()
        except Exception:
            pass
    _detach(unit)
    for hook in reversed(unit._rollback_hooks):
        try:
            hook()
        except Exception:
            logger.exception('money unit %s: in-memory state not put back by %r', unit.label, hook)


def _run_hooks(unit: MoneyUnit, hooks: List[Callable[[], None]], what: str) -> None:
    for hook in list(hooks):
        try:
            hook()
        except Exception:
            logger.exception('money unit %s: %s %r failed', unit.label, what, hook)


def _commit(unit: MoneyUnit) -> None:
    from database.ambient import write_failure

    def refuse_if_doomed() -> None:
        failed = write_failure()
        if failed:
            unit.doom(failed)
        if unit.doomed is not None:
            reason = unit.doomed
            _rollback(unit)
            raise UnitOfWorkError(f'{unit.label}: not committed: {reason}', reason='doomed')

    refuse_if_doomed()
    for hook in list(unit._precommit_hooks):
        try:
            hook()
        except UnitOfWorkError:
            _rollback(unit)
            raise
        except Exception as exc:
            _rollback(unit)
            raise UnitOfWorkError(
                f'{unit.label}: not committed: {type(exc).__name__}', reason='precommit') from exc
    refuse_if_doomed()
    try:
        # Work a caller left uncommitted on the session is not stored.
        unit.session.close()
        unit.transaction.commit()
    except Exception as exc:
        _rollback(unit)
        raise UnitOfWorkError(f'{unit.label}: commit failed: {exc}', reason='commit') from exc
    unit.committed = True
    _detach(unit)
    for hook in unit._commit_hooks:
        try:
            hook()
        except Exception:
            logger.exception('money unit %s: after-commit step %r failed', unit.label, hook)


@contextmanager
def money_uow(*, label: str = 'money') -> Iterator[Optional[Any]]:
    """One database transaction for the block; yields its session.

    Yields ``None`` with the database off. A unit opened inside another joins
    it: there is one transaction, and an exception that leaves the inner
    block stops the outer one from committing even if it is caught there.
    """
    unit = current_unit()
    if unit is not None:
        unit.depth += 1
        try:
            yield unit.session
        except BaseException as exc:
            unit.doom(f'{label}: {type(exc).__name__}')
            raise
        finally:
            unit.depth -= 1
        return

    if not _durable():
        yield None
        return

    from services.fiduciary import unit_books
    from services.fiduciary.store import FLUSH_GATE
    from services.platform_event_ledger_service import CHAIN_LOCK
    unit = _open(label)
    try:
        try:
            yield unit.session
        except BaseException:
            _rollback(unit)
            raise
        else:
            _commit(unit)
    finally:
        _detach(unit)
        _run_hooks(unit, unit._end_hooks, 'end step')
        _release_connection(unit.connection, unit.restore_isolation)
        unit_books.note_unit_closed()
        CHAIN_LOCK.release()
        FLUSH_GATE.release()
    if unit.committed:
        _run_hooks(unit, unit._release_hooks, 'step after the unit')


def require_uow(fn):
    """Decorator: run a money-mutating function inside ``money_uow``."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with money_uow(label=getattr(fn, '__name__', 'money')):
            return fn(*args, **kwargs)

    return wrapper


__all__ = [
    'MoneyUnit',
    'UnitOfWorkError',
    'current_unit',
    'money_uow',
    'require_uow',
    'unit_wait_seconds',
]
