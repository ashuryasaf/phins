"""The fiduciary books inside a money unit of work.

``UnitBook`` holds the four keyed books (health wallets, wallet withdrawals,
NFT rows, investment accounts) and ``UnitRecord`` holds the balance sheet.
Both are ``dict`` subclasses and, with no unit open on the thread, behave as
the plain dicts they replace.

Inside ``money_uow`` a thread works on its own copy:

- a record is copied on first use, so nothing the unit changes is visible to
  another thread, and a rollback has nothing to put back;
- a record this process does not hold is read from its sealed row;
- when the block ends, each record the unit changed is written to its sealed
  row in the unit's transaction (compare-and-swap on the row's checksum);
- the process books take the change only after the transaction is stored.

A record another process stored after this one last did is read from its
sealed row, so the unit decides on the record as it is stored. The process's
own record is left as it is unless the unit writes to it.

A record may be changed by another thread while a unit holds a copy of it.
The unit's change is then merged onto the newer value: a counter takes the
unit's difference (also when both sides arrive at the same number, which is
two movements), a list takes the unit's appended rows, and a field both
sides set differently refuses the unit (``reason='conflict'``). A merge that
would take a balance below zero refuses the unit.

When another process stored the sealed row after the unit read the record,
the balance sheet is merged the same way, because it is shared counters that
every payout moves. A keyed record (a wallet, a withdrawal, a token, an
investment account) refuses the unit instead: what the unit decided on it
(is this claim on the wallet? is this request still held?) was decided on an
older record, and the operation is sent again.

Limits. ``values()`` and ``items()`` hand out the records as the process
holds them, without copying, unless the unit has already loaded that key:
change a record only after fetching it by key inside the unit. A reference
taken before the unit opened is the process's record, not the unit's copy.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
from typing import Any, Dict, Iterator, List, Optional, Tuple

from database.ambient import ambient_unit

logger = logging.getLogger(__name__)

_ABSENT = object()
_SCRATCH_KEY = 'fiduciary_unit_books'

# Fields whose value is "when this record last changed". The unit's value is
# kept when both sides set one.
_VOLATILE_KEYS = frozenset({
    'last_updated', 'updated_at', 'updated_date', 'last_modified', 'last_activity',
})

# Books whose records are debited and credited under ``account_book_lock``.
_ROW_LOCKED_BOOKS = frozenset({'health_wallets', 'investment_accounts'})
_ROW_LOCK_WAIT_SECONDS = 3.0

# Units are serialized by the save gate, so this is 0 or 1. It lets a read
# with no unit open anywhere skip the thread-local lookup.
_open_units = 0
_open_units_guard = threading.Lock()


def note_unit_opened() -> None:
    global _open_units
    with _open_units_guard:
        _open_units += 1


def note_unit_closed() -> None:
    global _open_units
    with _open_units_guard:
        _open_units = max(0, _open_units - 1)


class MergeConflict(Exception):
    """The unit and another writer changed the same field differently."""

    def __init__(self, path: str, why: str = 'conflict'):
        self.path = path
        self.why = why
        super().__init__(f'{why} at {path or "record"}')


def _unit_error(message: str, reason: str) -> Exception:
    from services.erp.unit_of_work import UnitOfWorkError
    return UnitOfWorkError(message, reason=reason)


def _snapshot(value: Any) -> Any:
    """Deep copy of a record another thread may be changing."""
    last: Optional[Exception] = None
    for _ in range(4):
        try:
            return copy.deepcopy(value)
        except RuntimeError as exc:  # dictionary changed size during iteration
            last = exc
    raise _unit_error(f'record kept changing while it was read: {last}', 'busy')


def _digest(payload: Any) -> str:
    from database.repositories.fiduciary_repository import canonical_payload
    last: Optional[Exception] = None
    for _ in range(4):
        try:
            return canonical_payload(payload)[1]
        except RuntimeError as exc:
            last = exc
    raise _unit_error(f'record kept changing while it was sealed: {last}', 'busy')


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _volatile(key: Any, value: Any) -> bool:
    """A "when did this last change" field: the unit's value is kept."""
    if not isinstance(key, str) or not (value is None or isinstance(value, str)):
        return False
    return key in _VOLATILE_KEYS or key.startswith('last_') or key.endswith('_at')


def _same(left: Any, right: Any) -> bool:
    if left is _ABSENT or right is _ABSENT:
        return left is right
    try:
        return bool(left == right)
    except RuntimeError:
        # A record changing under the comparison is treated as changed.
        return False


def three_way(target: Any, loaded: Any, final: Any, path: str = '') -> Any:
    """``target`` with the change from ``loaded`` to ``final`` applied.

    ``loaded`` is what the unit read, ``final`` what it left, ``target`` the
    value now held by the process (or by the sealed row). Any of the three
    may be ``_ABSENT``; the result may be too. What the unit did not change
    comes back as ``target``'s own object, so a caller that assigns the
    result onto ``target`` leaves those dicts and lists alone.
    """
    if final is loaded or _same(final, loaded):
        return target
    if target is _ABSENT or final is _ABSENT:
        if target is _ABSENT and loaded is _ABSENT:
            return final
        if final is _ABSENT and _same(target, loaded):
            return _ABSENT
        # One side removed what the other changed.
        raise MergeConflict(path, 'removed_and_changed')
    if isinstance(target, dict) and isinstance(final, dict) and (loaded is _ABSENT or isinstance(loaded, dict)):
        base: Dict[Any, Any] = {} if loaded is _ABSENT else loaded
        merged: Dict[Any, Any] = {}
        keys = list(target.keys()) + [k for k in final.keys() if k not in target]
        for key in keys:
            child = f'{path}.{key}' if path else str(key)
            try:
                value = three_way(
                    target.get(key, _ABSENT), base.get(key, _ABSENT), final.get(key, _ABSENT), child,
                )
            except MergeConflict:
                if key in final and _volatile(key, final[key]):
                    value = final[key]
                else:
                    raise
            if value is not _ABSENT:
                merged[key] = value
        return merged
    if isinstance(target, list) and isinstance(final, list) and (loaded is _ABSENT or isinstance(loaded, list)):
        base_list: List[Any] = [] if loaded is _ABSENT else loaded
        held = len(base_list)
        if len(target) >= held and len(final) >= held:
            head = [
                three_way(target[i], base_list[i], final[i], f'{path}[{i}]')
                for i in range(held)
            ]
            return head + list(target[held:]) + list(final[held:])
        if _same(target, loaded):
            return final
        raise MergeConflict(path, 'list_shortened')
    if _same(target, loaded):
        return final
    # A number is a counter: two writers that each moved it by the same
    # amount leave it equal on both sides, and that is two movements.
    if _is_number(target) and _is_number(loaded) and _is_number(final):
        if isinstance(target, int) and isinstance(loaded, int) and isinstance(final, int):
            merged_number: Any = target + (final - loaded)
        else:
            merged_number = round(float(target) + (float(final) - float(loaded)), 6)
        if merged_number < 0 <= target and final >= 0:
            raise MergeConflict(path, 'below_zero')
        return merged_number
    if _same(target, final):
        return final
    if loaded is _ABSENT:
        raise MergeConflict(path, 'set_on_both_sides')
    raise MergeConflict(path)


def _assign_list_in_place(dst: List[Any], src: List[Any]) -> None:
    if dst is src:
        return
    shared = min(len(dst), len(src))
    for index in range(shared):
        current, value = dst[index], src[index]
        if current is value:
            continue
        if isinstance(current, dict) and isinstance(value, dict):
            _assign_in_place(current, value)
        elif isinstance(current, list) and isinstance(value, list):
            _assign_list_in_place(current, value)
        else:
            dst[index] = value
    if len(dst) > len(src):
        del dst[len(src):]
    else:
        dst.extend(src[shared:])


def _assign_in_place(dst: Dict[Any, Any], src: Dict[Any, Any]) -> None:
    """Make ``dst`` equal ``src`` and keep the dicts and lists it already holds.

    Row locks are keyed by the record object and other threads hold
    references to it, so the record is changed, never replaced.
    """
    if dst is src:
        return
    for key in [k for k in dict.keys(dst) if k not in src]:
        dict.__delitem__(dst, key)
    for key, value in src.items():
        current = dict.get(dst, key, _ABSENT)
        if current is value:
            continue
        if isinstance(current, dict) and isinstance(value, dict):
            _assign_in_place(current, value)
        elif isinstance(current, list) and isinstance(value, list):
            _assign_list_in_place(current, value)
        else:
            dict.__setitem__(dst, key, value)


class _Overlay:
    """One book as one unit sees it."""

    def __init__(self, state: '_UnitState', book: Any, single: bool):
        self.state = state
        self.book = book
        self.single = single
        self.label: str = book._label
        self.records: Dict[Any, Any] = {}
        self.loaded: Dict[Any, Any] = {}
        self.deleted: set = set()
        self.known_absent: set = set()
        self.row_seen: Dict[Any, str] = {}

    # -- the process's own record -----------------------------------------
    def base(self, key: Any) -> Any:
        if self.single:
            return self.book
        return dict.get(self.book, key, _ABSENT)

    def base_plain(self, key: Any) -> Any:
        """The process's record as a plain value (the sheet is its own dict)."""
        base = self.base(key)
        if base is _ABSENT:
            return _ABSENT
        if self.single:
            return {k: dict.__getitem__(base, k) for k in list(dict.keys(base))}
        return base

    # -- reads -------------------------------------------------------------
    def fetch(self, key: Any) -> Any:
        """The unit's copy of ``key``, or ``_ABSENT``."""
        if key in self.records:
            return self.records[key]
        if key in self.deleted:
            return _ABSENT
        base = self.base_plain(key)
        if base is not _ABSENT:
            before = _snapshot(base)
            moved = self._row_stored_elsewhere(key, before)
            if moved is not _ABSENT:
                before = moved
            self.loaded[key] = before
            self.records[key] = copy.deepcopy(before)
            return self.records[key]
        row = self._unobserved_row(key)
        if row is _ABSENT:
            return _ABSENT
        self.loaded[key] = row
        self.records[key] = copy.deepcopy(row)
        return self.records[key]

    def _row_stored_elsewhere(self, key: Any, held: Any) -> Any:
        """The sealed row, when another process stored it after this one last did.

        The unit then reads the stored record. What this process still holds
        is the record as it was before that write, and a question asked of it
        (is this claim paid? is this request still held?) would be answered
        "no" for something that is already stored.

        ``_ABSENT`` when the row is this process's own, or when this process
        has also changed the record since: the unit keeps the held record
        then, and a write to it is refused at commit.
        """
        if not self.state.store:
            return _ABSENT
        row = self.state.read_row(self.label, key)
        if row is None:
            return _ABSENT
        payload, checksum = self.state.verified(self.label, key, row)
        known = self.state.baseline(self.label).get(str(key))
        if checksum == known:
            return _ABSENT
        held_digest = _digest(held)
        if checksum == held_digest or held_digest != known:
            return _ABSENT
        self.row_seen[key] = checksum
        return payload

    def _unobserved_row(self, key: Any) -> Any:
        """A sealed row for a record this process does not hold.

        A row whose checksum is this process's baseline is one it held and
        dropped; that record is absent. Any other intact row was written by
        another process (or before this one started) and is the record.
        """
        if not self.state.store or key in self.known_absent:
            return _ABSENT
        row = self.state.read_row(self.label, key)
        if row is None:
            self.known_absent.add(key)
            return _ABSENT
        payload, checksum = self.state.verified(self.label, key, row)
        if checksum == self.state.baseline(self.label).get(str(key)):
            self.known_absent.add(key)
            return _ABSENT
        self.row_seen[key] = checksum
        return payload

    def has(self, key: Any) -> bool:
        if key in self.records:
            return True
        if key in self.deleted:
            return False
        if self.base(key) is not _ABSENT:
            return True
        return self.fetch(key) is not _ABSENT

    def view(self) -> Dict[Any, Any]:
        """Every visible record: the unit's copy when it has one."""
        out: Dict[Any, Any] = {}
        for key, value in list(dict.items(self.book)):
            if key in self.deleted:
                continue
            out[key] = self.records.get(key, value)
        for key, value in self.records.items():
            if key not in out:
                out[key] = value
        return out

    # -- writes ------------------------------------------------------------
    def _remember(self, key: Any) -> None:
        if key in self.loaded:
            return
        base = self.base_plain(key)
        self.loaded[key] = _ABSENT if base is _ABSENT else _snapshot(base)

    def put(self, key: Any, value: Any) -> None:
        self._remember(key)
        self.records[key] = value
        self.deleted.discard(key)

    def drop(self, key: Any) -> Any:
        value = self.fetch(key)
        if value is _ABSENT:
            raise KeyError(key)
        self.records.pop(key, None)
        self.deleted.add(key)
        return value


class _Prepared:
    __slots__ = ('overlay', 'key', 'merged', 'digest', 'on_base', 'base_digest', 'base_before', 'stored')

    def __init__(self, overlay: _Overlay, key: Any, merged: Any, digest: Optional[str],
                 on_base: bool, base_digest: Optional[str], base_before: Any, stored: bool):
        self.overlay = overlay
        self.key = key
        self.merged = merged
        self.digest = digest
        self.on_base = on_base
        self.base_digest = base_digest
        # The process's record as it was when the row was written, kept only
        # when the change was stored on another process's row.
        self.base_before = base_before
        self.stored = stored


class _UnitState:
    """The books one unit has touched, and how they are stored and applied."""

    def __init__(self, unit: Any):
        from services.fiduciary.store import fiduciary_mode
        self.unit = unit
        self.overlays: Dict[int, _Overlay] = {}
        self.store = fiduciary_mode() != 'off'
        self._db: Any = None
        self._row_locks: List[Any] = []
        self._prepared: List[_Prepared] = []
        unit.before_commit(self.prepare)
        unit.after_commit(self.apply)
        unit.on_end(self.release)

    def overlay_for(self, book: Any, single: bool) -> _Overlay:
        overlay = self.overlays.get(id(book))
        if overlay is None:
            overlay = self.overlays[id(book)] = _Overlay(self, book, single)
        return overlay

    # -- sealed rows -------------------------------------------------------
    def repo(self, label: str) -> Any:
        if self._db is None:
            from database.manager import DatabaseManager
            self._db = DatabaseManager()
        return getattr(self._db, label)

    def read_row(self, label: str, key: Any, *, lock: bool = False) -> Any:
        repo = self.repo(label)
        query = (
            repo.session.query(repo.model_class)
            .filter(repo.model_class.id == str(key))
            .populate_existing()
        )
        if lock:
            query = query.with_for_update()
        return query.one_or_none()

    def verified(self, label: str, key: Any, row: Any) -> Tuple[Any, str]:
        text = row.payload_json or ''
        if hashlib.sha256(text.encode('utf-8')).hexdigest() != row.checksum:
            raise _unit_error(
                f'{label} {key}: the sealed row fails its checksum and is not written over',
                'sealed_row_withheld',
            )
        try:
            return json.loads(text), str(row.checksum)
        except (TypeError, ValueError) as exc:
            raise _unit_error(f'{label} {key}: the sealed row cannot be read: {exc}', 'sealed_row_withheld')

    @staticmethod
    def baseline(label: str) -> Dict[str, str]:
        from services.fiduciary.store import _FIDUCIARY_BASELINE
        return _FIDUCIARY_BASELINE.setdefault(label, {})

    # -- before the commit -------------------------------------------------
    def prepare(self) -> None:
        """Write every record the unit changed into its sealed row."""
        for overlay in sorted(self.overlays.values(), key=lambda o: o.label):
            keys = set(overlay.records) | overlay.deleted
            for key in sorted(keys, key=str):
                final = _ABSENT if key in overlay.deleted else overlay.records[key]
                loaded = overlay.loaded.get(key, _ABSENT)
                if _same(final, loaded):
                    continue
                self._prepare_one(overlay, key, loaded, final)

    def _prepare_one(self, overlay: _Overlay, key: Any, loaded: Any, final: Any) -> None:
        label = overlay.label
        base = overlay.base(key)
        if label in _ROW_LOCKED_BOOKS and isinstance(base, dict):
            self._lock_row(label, key, base)
        base_value = overlay.base_plain(key)
        base_digest = None if base_value is _ABSENT else _digest(base_value)

        row = self.read_row(label, key, lock=True) if self.store else None
        row_checksum: Optional[str] = None
        target = base_value
        on_base = True
        if row is not None:
            row_payload, row_checksum = self.verified(label, key, row)
            known = self.baseline(label).get(str(key))
            if row_checksum == known or row_checksum == base_digest:
                # The row is what this process last stored (or already holds).
                pass
            elif base_value is _ABSENT or base_digest == known:
                # Another process moved the row and this one holds nothing newer.
                if not overlay.single and row_checksum != overlay.row_seen.get(key):
                    # The unit decided on a record that has since been stored
                    # differently (the same claim, bill or request may be on
                    # it now). The sheet is shared counters and is merged.
                    raise _unit_error(
                        f'{label} {key}: the sealed row moved after the unit read it', 'conflict',
                    )
                target = row_payload
                on_base = False
            else:
                raise _unit_error(
                    f'{label} {key}: changed here and in the sealed row since it was last read',
                    'conflict',
                )
        elif key in overlay.row_seen and base_value is not _ABSENT:
            # The unit read this record from a row that is no longer there.
            raise _unit_error(f'{label} {key}: the sealed row the unit read is gone', 'conflict')
        try:
            merged = three_way(target, loaded, final, f'{label}[{key}]')
        except MergeConflict as conflict:
            raise _unit_error(f'{label} {key}: {conflict}', 'conflict') from conflict

        digest: Optional[str] = None
        stored = False
        if self.store and merged is not _ABSENT:
            repo = self.repo(label)
            customer_id = repo._customer_id_for(merged, customer_from='customer_id') \
                if getattr(repo, '_customer_field', None) else None
            digest = _digest(merged)
            if not repo.upsert(str(key), merged, customer_id=customer_id, expected_checksum=row_checksum):
                raise _unit_error(
                    f'{label} {key}: the sealed row moved while it was being written', 'conflict',
                )
            stored = True
        base_before = _ABSENT if on_base or base_value is _ABSENT else _snapshot(base_value)
        self._prepared.append(
            _Prepared(overlay, key, merged, digest, on_base, base_digest, base_before, stored))

    def _lock_row(self, label: str, key: Any, base: Dict[str, Any]) -> None:
        from services.erp.unit_of_work import unit_wait_seconds
        from services.savings_pipeline_service import account_book_lock
        lock = account_book_lock(base)
        if not lock.acquire(timeout=min(unit_wait_seconds(), _ROW_LOCK_WAIT_SECONDS)):
            raise _unit_error(f'{label} {key}: the balance row is in use', 'busy')
        self._row_locks.append(lock)

    # -- after the commit --------------------------------------------------
    def apply(self) -> None:
        """Give the process books what the transaction stored."""
        for item in self._prepared:
            try:
                self._apply_one(item)
            except Exception:
                logger.exception(
                    'fiduciary %s %s: stored, but the process book was not updated',
                    item.overlay.label, item.key,
                )

    def _apply_one(self, item: _Prepared) -> None:
        overlay, key = item.overlay, item.key
        loaded = overlay.loaded.get(key, _ABSENT)
        final = _ABSENT if key in overlay.deleted else overlay.records.get(key, _ABSENT)
        now = overlay.base_plain(key)
        value = item.merged
        try:
            if item.on_base:
                # The process's record may have moved again since it was read.
                value = three_way(now, loaded, final)
            elif now is not _ABSENT and _digest(now) != item.base_digest:
                # Stored on the peer's row; carry over what changed here since
                # the row was written. The change is measured from this
                # process's own record, not from the row the unit read.
                value = three_way(item.merged, item.base_before, now)
        except MergeConflict as conflict:
            logger.error(
                'fiduciary %s %s: %s after the commit; the process book takes the stored value',
                overlay.label, key, conflict,
            )
            value = item.merged

        book = overlay.book
        if value is _ABSENT:
            if not overlay.single:
                dict.pop(book, key, None)
        elif overlay.single:
            _assign_in_place(book, value)
        else:
            current = dict.get(book, key, _ABSENT)
            if isinstance(current, dict) and isinstance(value, dict):
                _assign_in_place(current, value)
            else:
                dict.__setitem__(book, key, value)
        if item.stored and item.digest:
            self.baseline(overlay.label)[str(key)] = item.digest

    def release(self) -> None:
        while self._row_locks:
            lock = self._row_locks.pop()
            try:
                lock.release()
            except RuntimeError:
                pass
        if self._db is not None:
            try:
                self._db.close()
            except Exception:
                pass
            self._db = None


def _state(unit: Any) -> _UnitState:
    state = unit.scratch.get(_SCRATCH_KEY)
    if state is None:
        state = unit.scratch[_SCRATCH_KEY] = _UnitState(unit)
    return state


def _overlay_of(book: Any, single: bool) -> Optional[_Overlay]:
    if not _open_units:
        return None
    unit = ambient_unit()
    if unit is None:
        return None
    return _state(unit).overlay_for(book, single)


class UnitBook(dict):
    """A keyed fiduciary book: ``{record_id: record}``."""

    def __init__(self, label: str, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._label = label

    def _mine(self) -> Optional[_Overlay]:
        return _overlay_of(self, False)

    # reads
    def __getitem__(self, key: Any) -> Any:
        mine = self._mine()
        if mine is None:
            return dict.__getitem__(self, key)
        value = mine.fetch(key)
        if value is _ABSENT:
            raise KeyError(key)
        return value

    def get(self, key: Any, default: Any = None) -> Any:
        mine = self._mine()
        if mine is None:
            return dict.get(self, key, default)
        value = mine.fetch(key)
        return default if value is _ABSENT else value

    def __contains__(self, key: Any) -> bool:
        mine = self._mine()
        if mine is None:
            return dict.__contains__(self, key)
        return mine.has(key)

    def __iter__(self) -> Iterator[Any]:
        mine = self._mine()
        if mine is None:
            return dict.__iter__(self)
        return iter(mine.view())

    def __len__(self) -> int:
        mine = self._mine()
        if mine is None:
            return dict.__len__(self)
        return len(mine.view())

    def keys(self):  # type: ignore[override]
        mine = self._mine()
        return dict.keys(self) if mine is None else mine.view().keys()

    def values(self):  # type: ignore[override]
        mine = self._mine()
        return dict.values(self) if mine is None else mine.view().values()

    def items(self):  # type: ignore[override]
        mine = self._mine()
        return dict.items(self) if mine is None else mine.view().items()

    def copy(self) -> Dict[Any, Any]:  # type: ignore[override]
        mine = self._mine()
        return dict(dict.items(self)) if mine is None else mine.view()

    __copy__ = copy

    def __deepcopy__(self, memo: Dict[int, Any]) -> Dict[Any, Any]:
        return copy.deepcopy(self.copy(), memo)

    def __reduce__(self):
        return (dict, (self.copy(),))

    # writes
    def __setitem__(self, key: Any, value: Any) -> None:
        mine = self._mine()
        if mine is None:
            dict.__setitem__(self, key, value)
        else:
            mine.put(key, value)

    def __delitem__(self, key: Any) -> None:
        mine = self._mine()
        if mine is None:
            dict.__delitem__(self, key)
        else:
            mine.drop(key)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        mine = self._mine()
        if mine is None:
            return dict.setdefault(self, key, default)
        value = mine.fetch(key)
        if value is _ABSENT:
            mine.put(key, default)
            return default
        return value

    def pop(self, key: Any, *default: Any) -> Any:
        mine = self._mine()
        if mine is None:
            return dict.pop(self, key, *default)
        try:
            return mine.drop(key)
        except KeyError:
            if default:
                return default[0]
            raise

    def popitem(self) -> Tuple[Any, Any]:
        mine = self._mine()
        if mine is None:
            return dict.popitem(self)
        view = mine.view()
        if not view:
            raise KeyError('popitem(): book is empty')
        key = next(reversed(view))
        return key, mine.drop(key)

    def update(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        mine = self._mine()
        if mine is None:
            dict.update(self, *args, **kwargs)
            return
        for key, value in dict(*args, **kwargs).items():
            mine.put(key, value)

    def clear(self) -> None:
        mine = self._mine()
        if mine is None:
            dict.clear(self)
            return
        for key in list(mine.view()):
            mine.drop(key)


class UnitRecord(dict):
    """A fiduciary book that is one record (the balance sheet)."""

    def __init__(self, label: str, record_id: str, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._label = label
        self._record_id = record_id

    def _mine(self) -> Optional[Dict[Any, Any]]:
        overlay = _overlay_of(self, True)
        if overlay is None:
            return None
        value = overlay.fetch(self._record_id)
        if value is _ABSENT:
            # The unit removed the record; it works on an empty one.
            value = {}
            overlay.put(self._record_id, value)
        return value

    def __getitem__(self, key: Any) -> Any:
        mine = self._mine()
        return dict.__getitem__(self, key) if mine is None else mine[key]

    def get(self, key: Any, default: Any = None) -> Any:
        mine = self._mine()
        return dict.get(self, key, default) if mine is None else mine.get(key, default)

    def __contains__(self, key: Any) -> bool:
        mine = self._mine()
        return dict.__contains__(self, key) if mine is None else key in mine

    def __iter__(self) -> Iterator[Any]:
        mine = self._mine()
        return dict.__iter__(self) if mine is None else iter(list(mine))

    def __len__(self) -> int:
        mine = self._mine()
        return dict.__len__(self) if mine is None else len(mine)

    def keys(self):  # type: ignore[override]
        mine = self._mine()
        return dict.keys(self) if mine is None else mine.keys()

    def values(self):  # type: ignore[override]
        mine = self._mine()
        return dict.values(self) if mine is None else mine.values()

    def items(self):  # type: ignore[override]
        mine = self._mine()
        return dict.items(self) if mine is None else mine.items()

    def copy(self) -> Dict[Any, Any]:  # type: ignore[override]
        mine = self._mine()
        return dict(dict.items(self)) if mine is None else dict(mine)

    __copy__ = copy

    def __deepcopy__(self, memo: Dict[int, Any]) -> Dict[Any, Any]:
        return copy.deepcopy(self.copy(), memo)

    def __reduce__(self):
        return (dict, (self.copy(),))

    def __setitem__(self, key: Any, value: Any) -> None:
        mine = self._mine()
        if mine is None:
            dict.__setitem__(self, key, value)
        else:
            mine[key] = value

    def __delitem__(self, key: Any) -> None:
        mine = self._mine()
        if mine is None:
            dict.__delitem__(self, key)
        else:
            del mine[key]

    def setdefault(self, key: Any, default: Any = None) -> Any:
        mine = self._mine()
        return dict.setdefault(self, key, default) if mine is None else mine.setdefault(key, default)

    def pop(self, key: Any, *default: Any) -> Any:
        mine = self._mine()
        return dict.pop(self, key, *default) if mine is None else mine.pop(key, *default)

    def popitem(self) -> Tuple[Any, Any]:
        mine = self._mine()
        return dict.popitem(self) if mine is None else mine.popitem()

    def update(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        mine = self._mine()
        if mine is None:
            dict.update(self, *args, **kwargs)
        else:
            mine.update(*args, **kwargs)

    def clear(self) -> None:
        mine = self._mine()
        if mine is None:
            dict.clear(self)
        else:
            mine.clear()


__all__ = [
    'MergeConflict',
    'UnitBook',
    'UnitRecord',
    'note_unit_closed',
    'note_unit_opened',
    'three_way',
]
