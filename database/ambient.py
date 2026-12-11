"""The session a money unit of work has open on this thread.

``services.erp.unit_of_work.money_uow`` puts its session here and
``get_db_session()`` hands it out instead of the thread's own session, so
every ``DatabaseManager()`` used inside the unit writes into the unit's one
transaction. The slot is per thread: a write made by another thread is not
part of the unit.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

_state = threading.local()


def ambient_session() -> Optional[Any]:
    """The open unit's session on this thread, or ``None``."""
    return getattr(_state, 'session', None)


def ambient_unit() -> Optional[Any]:
    """The open unit on this thread (``on_rollback`` / ``after_commit``), or ``None``."""
    return getattr(_state, 'unit', None)


def set_ambient_session(session: Optional[Any], unit: Optional[Any] = None) -> None:
    _state.session = session
    _state.unit = unit if session is not None else None
    _state.failed = None


def note_write_failure(reason: str, session: Optional[Any] = None) -> None:
    """A write on the unit's session failed and its caller may carry on.

    Repository writes log a database error and return ``None``. Inside a unit
    that would let the rest of the operation commit without the row, so the
    unit refuses to commit instead.
    """
    ambient = getattr(_state, 'session', None)
    if ambient is None or (session is not None and session is not ambient):
        return
    if not getattr(_state, 'failed', None):
        _state.failed = str(reason)


def note_read_failure(reason: str, session: Optional[Any] = None) -> None:
    """A read on the unit's session failed and its caller may carry on.

    Repository reads log a database error and answer "not there" (``None``,
    an empty list, zero). Inside a unit the rest of the operation would then
    decide on a row it never read, so the unit refuses to commit.
    """
    note_write_failure(reason, session)


def note_connection_reset() -> None:
    """The engine was reset on this thread while a unit was open.

    The unit's own connection stays open, but something on it went wrong
    badly enough to rebuild the pool, so the unit refuses to commit.
    """
    note_write_failure('connection_reset')


def write_failure() -> Optional[str]:
    return getattr(_state, 'failed', None)


__all__ = [
    'ambient_session',
    'ambient_unit',
    'set_ambient_session',
    'note_connection_reset',
    'note_read_failure',
    'note_write_failure',
    'write_failure',
]
