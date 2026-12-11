"""One database transaction per money operation.

``money_uow`` puts every row an operation writes on this thread into one
transaction: the MGA book rows, the platform-ledger row, anything else that
goes through ``DatabaseManager``. The rows are stored together or not at all,
and the in-memory ledger chain follows the transaction.

Stored state is read here through a connection of its own, so a row counts
only when it is committed.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime

import pytest
from sqlalchemy import text

import services.hydrated_store as hs
from services.erp import books_tied
from services.erp import period_close as pc
from services.erp import unit_of_work as uow
from services.erp.money_gate import MoneyGateVerdict
from services.erp.unit_of_work import UnitOfWorkError, current_unit, money_uow
from services.mga import bordereaux as brd
from services.mga import cession as ces
from services.mga import premium_tax as tax
from services.mga import remittance as rem
from services.mga import trust as trust_mod
from services.mga.book_store import (
    AGENT_ID, BOOK_LOCK, LOCK_ROW_ID, SealedBook, book_unit,
)
from services.platform_event_ledger_service import (
    CHAIN_LOCK, LedgerPersistError, PlatformEventLedgerService, compute_entry_hash,
)

BINDER = 'BINDER-UOW'
TEST_AGENT = 'uow_test'


# --------------------------------------------------------------------------
# Stored state, read on a separate connection
# --------------------------------------------------------------------------
def _query(sql, **params):
    from database import get_engine
    with get_engine().connect() as connection:
        return [tuple(row) for row in connection.execute(text(sql), params)]


def _artifacts(agent_id=TEST_AGENT):
    return {
        row[0]: row[1] for row in _query(
            'SELECT id, checksum FROM agent_artifacts WHERE agent_id = :agent',
            agent=agent_id)
    }


def _book_rows():
    """Every stored MGA book record; the lease row is not a record."""
    rows = _artifacts(AGENT_ID)
    rows.pop(LOCK_ROW_ID, None)
    return rows


def _lease():
    """The lease row as stored: ``(holder, checksum)``, or ``None`` before the first use."""
    rows = _query('SELECT payload_json, checksum FROM agent_artifacts WHERE id = :id', id=LOCK_ROW_ID)
    if not rows:
        return None
    return json.loads(rows[0][0]).get('holder'), rows[0][1]


def _lease_free():
    lease = _lease()
    return lease is None or lease[0] is None


def _ledger_rows():
    return {
        row[0]: row[1] for row in _query(
            'SELECT id, event_type FROM platform_ledger_entries')
    }


def _delete(sql, **params):
    from database import get_engine
    with get_engine().begin() as connection:
        connection.execute(text(sql), params)


def _purge():
    _delete('DELETE FROM agent_artifacts WHERE agent_id IN (:a, :b)', a=AGENT_ID, b=TEST_AGENT)
    _delete("DELETE FROM agent_artifacts WHERE id LIKE 'mga:%'")


def _reset_books():
    for book in (rem._RUNS, brd._STORE, trust_mod._MOVEMENTS, trust_mod._BANK,
                 ces._TREATIES, ces._ENTRIES, tax._ACCRUALS):
        book._memory.clear()


def _put(artifact_id, payload):
    """One row through the normal path: its own manager, its own commit."""
    from database.manager import DatabaseManager
    with DatabaseManager() as db:
        db.agent_artifacts.upsert(artifact_id, agent_id=TEST_AGENT, kind='row', payload=payload)


@pytest.fixture
def db_mode(monkeypatch):
    from database import init_database
    init_database()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    _purge()
    _reset_books()
    yield
    assert current_unit() is None
    _purge()
    _reset_books()


@pytest.fixture
def memory_mode(monkeypatch):
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: False)
    _reset_books()
    yield
    _reset_books()


@pytest.fixture
def ledger(db_mode, monkeypatch):
    """A platform ledger that stores its rows, used by the MGA and close code."""
    service = PlatformEventLedgerService({}, use_database=True)
    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: service)
    monkeypatch.setattr(pc, '_resolve_platform_ledger', lambda: service)
    before = set(_ledger_rows())
    yield service
    for entry_id in set(_ledger_rows()) - before:
        _delete('DELETE FROM platform_ledger_entries WHERE id = :id', id=entry_id)


def _event(service, entry_id, event_type='uow.test'):
    return service.append_event(
        event_type=event_type, entity_type='uow_test', entity_id=entry_id,
        actor='tester', payload={'note': entry_id}, entry_id=entry_id)


class _FailingCommit:
    """The unit's transaction, with a commit the database refuses."""

    def __init__(self, real):
        self._real = real

    @property
    def is_active(self):
        return self._real.is_active

    def commit(self):
        raise RuntimeError('commit refused')

    def rollback(self):
        return self._real.rollback()


def _refuse_commit(monkeypatch, only_label=None):
    real_commit = uow._commit

    def failing(unit):
        if only_label is None or unit.label == only_label:
            unit.transaction = _FailingCommit(unit.transaction)
        return real_commit(unit)

    monkeypatch.setattr(uow, '_commit', failing)


def _peer(read):
    """What another thread reads at this moment."""
    seen = []
    thread = threading.Thread(target=lambda: seen.append(read()))
    thread.start()
    thread.join(10)
    assert seen, 'the peer did not finish reading'
    return seen[0]


def _refuse_commit_after_a_peer_reads(monkeypatch, label, read):
    """Refuse the commit of ``label``; return what a peer read just before it."""
    seen = []
    real_commit = uow._commit

    def failing(unit):
        if unit.label == label:
            seen.append(_peer(read))
            unit.transaction = _FailingCommit(unit.transaction)
        return real_commit(unit)

    monkeypatch.setattr(uow, '_commit', failing)
    return seen


def _green_books():
    return {
        'unified': {'integrity': {'ok': True, 'failed': []}},
        'reconcile': {'discrepancies': []},
    }


def _red_books():
    return {
        'unified': {'integrity': {'ok': False, 'failed': ['claims_counted_once']}},
        'reconcile': {'discrepancies': []},
    }


def _inputs(period_id, binder_id=BINDER):
    year, month = period_id.split('-')
    policies = {
        'POL-UOW-A': {
            'id': 'POL-UOW-A', 'binder_id': binder_id, 'customer_id': 'CUST-UOW',
            'kernel_pin': {
                'risk_premium_annual': 700.0, 'savings_premium_annual': 200.0,
                'underwriting_fee_annual': 100.0, 'annual_premium': 1000.0,
            },
            'annual_premium': 1000.0, 'risk_premium_annual': 700.0,
            'savings_premium_annual': 200.0, 'underwriting_fee_annual': 100.0,
        },
    }
    cash = [
        {'id': f'TX-UOW-{period_id}', 'type': 'premium_payment', 'amount': 100.0,
         'timestamp': f'{year}-{month}-10T12:00:00Z', 'customer_id': 'CUST-UOW',
         'metadata': {'policy_id': 'POL-UOW-A'}},
    ]
    return policies, cash, {}


def _build(period_id, binder_id=BINDER):
    policies, cash, claims = _inputs(period_id, binder_id)
    return rem.build_and_create(
        binder_id=binder_id, period_id=period_id, policies=policies,
        ledger_transactions=cash, claims=claims, actor='accountant')


# --------------------------------------------------------------------------
# The unit itself
# --------------------------------------------------------------------------
def test_memory_mode_runs_the_block_with_no_transaction(memory_mode):
    with money_uow(label='test') as session:
        assert session is None
        assert current_unit() is None
    with pytest.raises(RuntimeError, match='boom'):
        with money_uow(label='test'):
            raise RuntimeError('boom')


def test_rows_are_stored_together_at_the_end(db_mode):
    with money_uow(label='test') as session:
        assert session is not None and current_unit() is not None
        _put('uow-1', {'n': 1})
        _put('uow-2', {'n': 2})
        # Each write committed its own manager; nothing is stored yet.
        assert _artifacts() == {}
    assert current_unit() is None
    assert sorted(_artifacts()) == ['uow-1', 'uow-2']


def test_an_exception_stores_nothing(db_mode):
    _put('uow-before', {'n': 0})
    before = _artifacts()
    with pytest.raises(RuntimeError, match='boom'):
        with money_uow(label='test'):
            _put('uow-1', {'n': 1})
            _put('uow-before', {'n': 99})
            raise RuntimeError('boom')
    assert _artifacts() == before
    assert current_unit() is None


def test_the_connection_goes_back_ready_for_ordinary_writes(db_mode):
    with pytest.raises(RuntimeError):
        with money_uow(label='test'):
            _put('uow-1', {'n': 1})
            raise RuntimeError('boom')
    for n in range(8):
        # More writes than the unit used connections: each one commits itself.
        _put(f'uow-after-{n}', {'n': n})
        assert f'uow-after-{n}' in _artifacts()
    assert 'uow-1' not in _artifacts()


def test_a_unit_inside_a_unit_is_the_same_transaction(db_mode):
    with money_uow(label='outer') as outer:
        _put('uow-1', {'n': 1})
        with money_uow(label='inner') as inner:
            assert inner is outer
            _put('uow-2', {'n': 2})
        assert _artifacts() == {}
        assert current_unit() is not None
    assert sorted(_artifacts()) == ['uow-1', 'uow-2']


def test_a_failed_inner_unit_stops_the_outer_one_committing(db_mode):
    with pytest.raises(UnitOfWorkError) as raised:
        with money_uow(label='outer'):
            _put('uow-1', {'n': 1})
            try:
                with money_uow(label='inner'):
                    _put('uow-2', {'n': 2})
                    raise ValueError('inner step failed')
            except ValueError:
                pass
            _put('uow-3', {'n': 3})
    assert raised.value.reason == 'doomed'
    assert raised.value.as_response() == {'error': 'money_unit_failed', 'reason': 'doomed'}
    assert _artifacts() == {}


def test_a_write_the_repository_swallowed_stops_the_commit(db_mode, ledger):
    """A repository logs a failed write and returns None; the unit does not commit past it."""
    from database.manager import DatabaseManager

    fields = PlatformEventLedgerService._row_fields({
        'id': 'UOW-DUP-1', 'sequence_no': 900001,
        'timestamp': datetime.utcnow().isoformat(), 'event_type': 'uow.test',
        'entry_hash': 'x', 'previous_hash': '',
    })
    with pytest.raises(UnitOfWorkError) as raised:
        with money_uow(label='test'):
            _put('uow-1', {'n': 1})
            with DatabaseManager() as db:
                assert db.platform_ledger.record_event(**fields) is not None
            with DatabaseManager() as db:
                # The same primary key again: logged and answered with None.
                assert db.platform_ledger.record_event(**fields) is None
            _put('uow-2', {'n': 2})
    assert raised.value.reason == 'doomed'
    assert _artifacts() == {}
    assert 'UOW-DUP-1' not in _ledger_rows()


def test_a_refused_commit_stores_nothing_and_puts_memory_back(db_mode, monkeypatch):
    state = {'kept': {'v': 1}}
    _refuse_commit(monkeypatch)
    with pytest.raises(UnitOfWorkError) as raised:
        with money_uow(label='test'):
            unit = current_unit()
            unit.restore_on_rollback(state, 'kept')
            unit.restore_on_rollback(state, 'added')
            state['kept']['v'] = 2
            state['added'] = True
            _put('uow-1', {'n': 1})
    assert raised.value.reason == 'commit'
    assert state == {'kept': {'v': 1}}
    assert _artifacts() == {}


def test_a_unit_that_cannot_open_runs_nothing(db_mode, monkeypatch):
    import database

    def no_engine():
        raise RuntimeError('database unreachable')

    ran = []
    with monkeypatch.context() as patch:
        patch.setattr(database, 'get_engine', no_engine)
        with pytest.raises(UnitOfWorkError) as raised:
            with money_uow(label='test'):
                ran.append(True)
    assert raised.value.reason == 'unavailable'
    assert ran == []
    # The ledger chain is free again.
    assert CHAIN_LOCK.acquire(timeout=1)
    CHAIN_LOCK.release()


def test_a_mode_that_cannot_be_read_is_not_taken_for_memory_mode(monkeypatch):
    def unknown():
        raise RuntimeError('portal not ready')

    monkeypatch.setattr(hs, 'db_mode_enabled', unknown)
    ran = []
    with pytest.raises(UnitOfWorkError) as raised:
        with money_uow(label='test'):
            ran.append(True)
    assert raised.value.reason == 'mode'
    assert ran == []


def test_another_thread_is_not_part_of_the_unit(db_mode):
    """The slot is per thread: a peer's write commits by itself."""
    done = []

    def peer():
        done.append(current_unit())

    with money_uow(label='test'):
        thread = threading.Thread(target=peer)
        thread.start()
        thread.join(10)
    assert done == [None]


# --------------------------------------------------------------------------
# The platform ledger inside a unit
# --------------------------------------------------------------------------
def test_ledger_row_and_book_row_are_stored_together(ledger):
    with money_uow(label='test'):
        entry = _event(ledger, 'UOW-EVT-1')
        _put('uow-1', {'n': 1})
        assert 'UOW-EVT-1' not in _ledger_rows()
        assert _artifacts() == {}
    assert _ledger_rows()['UOW-EVT-1'] == 'uow.test'
    assert 'uow-1' in _artifacts()
    assert ledger.transaction_ledger['UOW-EVT-1'] is entry


def test_a_rolled_back_unit_leaves_no_event_in_memory_or_in_the_table(ledger):
    first = _event(ledger, 'UOW-EVT-0')
    with pytest.raises(RuntimeError):
        with money_uow(label='test'):
            _event(ledger, 'UOW-EVT-1')
            _event(ledger, 'UOW-EVT-2')
            raise RuntimeError('boom')
    assert sorted(ledger.transaction_ledger) == ['UOW-EVT-0']
    stored = _ledger_rows()
    assert 'UOW-EVT-0' in stored
    assert 'UOW-EVT-1' not in stored and 'UOW-EVT-2' not in stored
    # The chain carries on from the last stored event.
    following = _event(ledger, 'UOW-EVT-3')
    assert following['sequence_no'] == first['sequence_no'] + 1
    assert following['previous_hash'] == first['entry_hash']


def test_an_event_joins_the_shared_chain_only_when_the_unit_commits(ledger):
    """A reader on another thread never sees an event that may be rolled back."""
    base = _event(ledger, 'UOW-EVT-BASE')
    with money_uow(label='test'):
        first = _event(ledger, 'UOW-EVT-A')
        assert _peer(lambda: sorted(ledger.transaction_ledger)) == ['UOW-EVT-BASE']
        # The unit itself chains onto its own events and finds them again.
        second = _event(ledger, 'UOW-EVT-B')
        assert second['sequence_no'] == first['sequence_no'] + 1
        assert second['previous_hash'] == first['entry_hash']
        assert _event(ledger, 'UOW-EVT-A')['entry_hash'] == first['entry_hash']
        assert _peer(lambda: sorted(ledger.transaction_ledger)) == ['UOW-EVT-BASE']
    assert sorted(ledger.transaction_ledger) == ['UOW-EVT-A', 'UOW-EVT-B', 'UOW-EVT-BASE']
    # The three links hold. The table may carry rows of earlier tests, so the
    # links are checked one by one and not from sequence 1.
    assert first['sequence_no'] == base['sequence_no'] + 1
    assert first['previous_hash'] == base['entry_hash']
    assert compute_entry_hash(first, base['entry_hash']) == first['entry_hash']
    assert compute_entry_hash(second, first['entry_hash']) == second['entry_hash']
    stored = _ledger_rows()
    assert 'UOW-EVT-A' in stored and 'UOW-EVT-B' in stored


def test_inside_a_unit_an_event_that_cannot_be_stored_is_refused(db_mode):
    class _Down:
        def __enter__(self):
            raise RuntimeError('ledger table unreachable')

        def __exit__(self, *exc):
            return False

    service = PlatformEventLedgerService({}, use_database=True, db_manager_factory=_Down)
    # Outside a unit the event is kept in memory, as it always was.
    kept = _event(service, 'UOW-EVT-MEM')
    assert service.transaction_ledger['UOW-EVT-MEM'] is kept

    with pytest.raises(LedgerPersistError):
        with money_uow(label='test'):
            _put('uow-1', {'n': 1})
            _event(service, 'UOW-EVT-1')
    assert sorted(service.transaction_ledger) == ['UOW-EVT-MEM']
    assert _artifacts() == {}


def test_an_event_already_in_memory_gets_its_row_in_the_unit(db_mode):
    rows_before = set(_ledger_rows())
    service = PlatformEventLedgerService({}, use_database=False)
    _event(service, 'UOW-EVT-LATE')
    assert 'UOW-EVT-LATE' not in _ledger_rows()
    service._use_database = True
    try:
        with money_uow(label='test'):
            again = _event(service, 'UOW-EVT-LATE')
        assert again['id'] == 'UOW-EVT-LATE'
        assert 'UOW-EVT-LATE' in _ledger_rows()
    finally:
        for entry_id in set(_ledger_rows()) - rows_before:
            _delete('DELETE FROM platform_ledger_entries WHERE id = :id', id=entry_id)


@pytest.mark.parametrize('outcome', ['commit', 'rollback'])
def test_another_thread_appends_only_after_the_unit_ends(ledger, outcome):
    """No event can chain onto one that may still be rolled back."""
    base = _event(ledger, f'UOW-BASE-{outcome}')
    inside = threading.Event()
    result = {}

    def peer():
        inside.wait(10)
        result['entry'] = _event(ledger, f'UOW-PEER-{outcome}')

    thread = threading.Thread(target=peer)
    thread.start()
    mine = None
    try:
        with money_uow(label='test'):
            mine = _event(ledger, f'UOW-MINE-{outcome}')
            inside.set()
            thread.join(0.5)
            assert thread.is_alive(), 'the peer appended while the unit was open'
            assert 'entry' not in result
            if outcome == 'rollback':
                raise RuntimeError('boom')
    except RuntimeError:
        assert outcome == 'rollback'
    thread.join(20)
    assert not thread.is_alive()
    peer_entry = result['entry']
    if outcome == 'commit':
        assert mine['previous_hash'] == base['entry_hash']
        assert peer_entry['sequence_no'] == mine['sequence_no'] + 1
        assert peer_entry['previous_hash'] == mine['entry_hash']
    else:
        assert f'UOW-MINE-{outcome}' not in ledger.transaction_ledger
        assert peer_entry['sequence_no'] == base['sequence_no'] + 1
        assert peer_entry['previous_hash'] == base['entry_hash']
    assert f'UOW-PEER-{outcome}' in _ledger_rows()


# --------------------------------------------------------------------------
# The book lock comes before the unit
# --------------------------------------------------------------------------
def test_the_book_lock_is_refused_inside_a_unit_it_did_not_precede(db_mode):
    book = SealedBook('uow_book')
    with money_uow(label='test'):
        with pytest.raises(RuntimeError, match='take the lock first'):
            with BOOK_LOCK:
                pass
        with pytest.raises(RuntimeError, match='take the lock first'):
            with BOOK_LOCK.reading:
                pass
        with pytest.raises(RuntimeError, match='take the lock first'):
            book['R-1'] = {'id': 'R-1'}
    assert _lease_free()
    assert _book_rows() == {}
    # Held first, the same lock is entered again inside the unit.
    with BOOK_LOCK:
        with money_uow(label='test'):
            with BOOK_LOCK, BOOK_LOCK.reading:
                book['R-1'] = {'id': 'R-1'}
    assert sorted(_book_rows()) == ['mga:uow_book:R-1']


def test_book_unit_takes_the_lock_then_the_transaction(db_mode):
    book = SealedBook('uow_book')
    with book_unit('test'):
        assert BOOK_LOCK.leased and current_unit() is not None
        book['R-1'] = {'id': 'R-1', 'amount': 1.0}
        book['R-2'] = {'id': 'R-2', 'amount': 2.0}
        assert book['R-1']['amount'] == 1.0
        assert _book_rows() == {}
    assert sorted(_book_rows()) == ['mga:uow_book:R-1', 'mga:uow_book:R-2']
    assert _lease_free()


def test_a_rolled_back_unit_leaves_the_lease_usable(db_mode):
    book = SealedBook('uow_book')
    with book_unit('seed'):
        book['R-1'] = {'id': 'R-1', 'amount': 1.0}
    before = _book_rows()

    with BOOK_LOCK:
        lease_before = _lease()
        assert lease_before[0] is not None
        with pytest.raises(RuntimeError, match='boom'):
            with money_uow(label='test'):
                # Each write renews the lease row inside the transaction.
                book['R-1'] = {'id': 'R-1', 'amount': 5.0}
                book['R-2'] = {'id': 'R-2', 'amount': 2.0}
                del book['R-1']
                raise RuntimeError('boom')
        assert _lease() == lease_before
        assert _book_rows() == before
        # The same holder can still write: its lease is the stored one.
        book['R-3'] = {'id': 'R-3', 'amount': 3.0}
    assert _lease_free()
    assert sorted(_book_rows()) == ['mga:uow_book:R-1', 'mga:uow_book:R-3']
    assert SealedBook('uow_book')['R-1']['amount'] == 1.0


def test_book_unit_in_memory_mode_is_the_lock_alone(memory_mode):
    book = SealedBook('uow_book')
    with book_unit('test') as session:
        assert session is None
        book['R-1'] = {'id': 'R-1'}
    assert book['R-1'] == {'id': 'R-1'}
    book._memory.clear()


# --------------------------------------------------------------------------
# Remittance: every book row and the ledger seal, or nothing
# --------------------------------------------------------------------------
def _fail_settled_run_write(monkeypatch):
    real = SealedBook.__setitem__

    def failing(self, key, value):
        if self.kind == 'remittance_run' and value.get('status') == rem.STATUS_SETTLED:
            raise RuntimeError('settled run not written')
        return real(self, key, value)

    monkeypatch.setattr(SealedBook, '__setitem__', failing)


def test_build_and_create_stores_bordereau_run_trust_hold_and_ledger_row(ledger):
    built = _build('2033-01')
    run_id = built['run']['id']
    rows = _book_rows()
    assert f"mga:bordereau:{built['bordereau']['id']}" in rows
    assert f'mga:remittance_run:{run_id}' in rows
    assert f"mga:trust_movement:{built['run']['trust_movement_id']}" in rows
    assert _ledger_rows()[f'{run_id}:remittance_created'] == rem.EVENT_CREATED
    assert _lease_free()


def test_a_create_that_fails_at_the_trust_hold_stores_nothing(ledger, monkeypatch):
    books_before, ledger_before = _book_rows(), _ledger_rows()

    def no_hold(bordereau, actor='accountant'):
        return {'ok': False, 'reason': 'trust_book_refused'}

    monkeypatch.setattr(trust_mod, 'hold_premium_from_bordereau', no_hold)
    with pytest.raises(rem.RemittanceError) as raised:
        _build('2033-02')
    assert raised.value.message == 'trust_hold_failed'
    # No bordereau without its run, and no "created" seal for a run that is not there.
    assert _book_rows() == books_before
    assert _ledger_rows() == ledger_before
    assert not [k for k in ledger.transaction_ledger if k.endswith(':remittance_created')]
    assert _lease_free()

    monkeypatch.undo()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: ledger)
    built = _build('2033-02')
    assert built['run']['status'] == rem.STATUS_PAYABLE
    assert f"{built['run']['id']}:remittance_created" in _ledger_rows()


def test_a_settle_that_fails_at_the_last_write_stores_nothing(ledger, monkeypatch):
    built = _build('2033-03')
    run_id = built['run']['id']
    books_before, ledger_before = _book_rows(), _ledger_rows()
    memory_before = sorted(ledger.transaction_ledger)

    _fail_settled_run_write(monkeypatch)
    with pytest.raises(RuntimeError, match='settled run not written'):
        rem.settle_remittance_run(
            run_id, actor='accountant', role='accountant', books=_green_books())
    # The trust release, the cession and the settle seal went with the run.
    assert _book_rows() == books_before
    assert _ledger_rows() == ledger_before
    assert sorted(ledger.transaction_ledger) == memory_before
    assert rem.get_remittance_run(run_id)['status'] == rem.STATUS_PAYABLE
    assert trust_mod.trust_balance(binder_id=BINDER)['balance'] == pytest.approx(70.0)
    assert ces.list_entries(binder_id=BINDER, period_id='2033-03') == []
    assert _lease_free()

    monkeypatch.undo()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: ledger)
    settled = rem.settle_remittance_run(
        run_id, actor='accountant', role='accountant', books=_green_books())
    assert settled['ok'] is True and settled['run']['status'] == rem.STATUS_SETTLED
    assert _ledger_rows()[f'{run_id}:remittance_settled'] == rem.EVENT_SETTLED
    assert trust_mod.trust_balance(binder_id=BINDER)['balance'] == pytest.approx(0.0)
    assert len(ces.list_entries(binder_id=BINDER, period_id='2033-03')) == 1
    stored = SealedBook('remittance_run')[run_id]
    assert stored == settled['run']


def test_a_settle_whose_ledger_seal_cannot_be_stored_changes_no_book(ledger, monkeypatch):
    built = _build('2033-04')
    run_id = built['run']['id']
    books_before, ledger_before = _book_rows(), _ledger_rows()

    real = ledger._persist_entry_strict

    def refuse_settled(entry):
        if entry.get('event_type') == rem.EVENT_SETTLED:
            raise LedgerPersistError('platform ledger row not written')
        return real(entry)

    monkeypatch.setattr(ledger, '_persist_entry_strict', refuse_settled)
    with pytest.raises(rem.RemittanceError) as raised:
        rem.settle_remittance_run(
            run_id, actor='accountant', role='accountant', books=_green_books())
    assert raised.value.message == 'ledger_append_failed'
    assert _book_rows() == books_before
    assert _ledger_rows() == ledger_before
    assert f'{run_id}:remittance_settled' not in ledger.transaction_ledger
    assert rem.get_remittance_run(run_id)['status'] == rem.STATUS_PAYABLE


def test_a_settle_that_is_not_stored_was_never_readable_as_settled(ledger, monkeypatch):
    """A list or a get must not copy a settle seal the unit then rolls back."""
    built = _build('2033-08')
    run_id = built['run']['id']

    def settle_seals():
        return [
            entry['id'] for entry in rem._iter_platform_ledger_entries(ledger)
            if entry.get('event_type') == rem.EVENT_SETTLED
        ]

    seen = _refuse_commit_after_a_peer_reads(monkeypatch, 'remittance.settle', settle_seals)
    with pytest.raises(UnitOfWorkError):
        rem.settle_remittance_run(
            run_id, actor='accountant', role='accountant', books=_green_books())
    assert seen == [[]]
    assert settle_seals() == []
    assert rem.get_remittance_run(run_id)['status'] == rem.STATUS_PAYABLE
    assert SealedBook('remittance_run')[run_id]['status'] == rem.STATUS_PAYABLE


def test_a_store_that_cannot_read_the_settled_runs_stores_nothing(ledger, monkeypatch):
    """The scan may restore a run before it fails; that write goes with the unit."""
    policies, cash, claims = _inputs('2033-09')
    sealed = brd.build_bordereau(
        binder_id=BINDER, period_id='2033-09', policies=policies,
        ledger_transactions=cash, claims=claims, actor='accountant', store=False)
    books_before = _book_rows()

    def restores_then_fails(**_kwargs):
        rem._RUNS['RUN-RESTORED-BY-THE-SCAN'] = {
            'id': 'RUN-RESTORED-BY-THE-SCAN', 'status': rem.STATUS_SETTLED,
            'binder_id': BINDER, 'period_id': '2033-09',
        }
        raise RuntimeError('settled runs not listed')

    monkeypatch.setattr(rem, 'list_remittance_runs', restores_then_fails)
    result = brd.store_bordereau(dict(sealed))
    assert result['ae5_ok'] is False
    assert result['ae5'] == {'ok': False, 'reason': 'settled_runs_unreadable'}
    assert _book_rows() == books_before
    assert _lease_free()


def test_a_break_glass_record_is_kept_when_the_settle_is_not(ledger, monkeypatch):
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    built = _build('2033-05')
    run_id = built['run']['id']
    books_before, ledger_before = _book_rows(), _ledger_rows()

    _fail_settled_run_write(monkeypatch)
    with pytest.raises(RuntimeError, match='settled run not written'):
        rem.settle_remittance_run(
            run_id, actor='admin', role='admin', books=_red_books(),
            break_glass=True, break_glass_reason='carrier deadline, books under repair',
            platform_ledger=ledger)
    assert _book_rows() == books_before
    added = {k: v for k, v in _ledger_rows().items() if k not in ledger_before}
    # The forensic event is stored; the settle seal is not.
    assert list(added.values()) == ['finance.money_gate_break_glass']
    assert f'{run_id}:remittance_settled' not in ledger.transaction_ledger


def test_the_route_answers_503_when_the_transaction_is_not_stored(ledger, monkeypatch):
    from web_portal import api_mga

    built = _build('2033-06')
    run_id = built['run']['id']
    books_before, ledger_before = _book_rows(), _ledger_rows()

    _refuse_commit(monkeypatch, only_label='remittance.settle')
    status, body = api_mga.dispatch_post(
        '/api/admin/cashflow/remittance', {'username': 'acct', 'role': 'admin'},
        {'action': 'settle', 'run_id': run_id})
    assert status == 503
    assert body == {'error': 'money_unit_failed', 'reason': 'commit'}
    assert _book_rows() == books_before
    assert _ledger_rows() == ledger_before
    assert f'{run_id}:remittance_settled' not in ledger.transaction_ledger
    assert rem.get_remittance_run(run_id)['status'] == rem.STATUS_PAYABLE
    assert _lease_free()


def test_memory_mode_remittance_is_unchanged(memory_mode):
    built = _build('2033-07')
    settled = rem.settle_remittance_run(
        built['run']['id'], actor='accountant', role='accountant', books=_green_books())
    assert settled['ok'] is True and settled['run']['status'] == rem.STATUS_SETTLED
    assert trust_mod.trust_balance(binder_id=BINDER)['balance'] == pytest.approx(0.0)


# --------------------------------------------------------------------------
# Period close and the books-tied certificate
# --------------------------------------------------------------------------
@pytest.fixture
def periods():
    pc.reset_period_close_state()
    yield
    pc.reset_period_close_state()


def test_a_period_close_is_stored_with_its_ledger_seal(ledger, periods):
    closed = pc.soft_close('2034-01', actor='accountant')
    assert closed['ok'] is True and closed['period']['status'] == pc.STATUS_SOFT
    assert pc.EVENT_SOFT in _ledger_rows().values()
    assert pc.get_period('2034-01')['status'] == pc.STATUS_SOFT


def test_a_period_stays_where_it_was_when_the_seal_is_not_stored(ledger, periods, monkeypatch):
    assert pc.soft_close('2034-02', actor='accountant')['ok'] is True
    ledger_before = _ledger_rows()
    memory_before = sorted(ledger.transaction_ledger)

    _refuse_commit(monkeypatch, only_label=pc.EVENT_HARD)
    refused = pc.hard_close('2034-02', actor='accountant')
    assert refused['ok'] is False
    assert refused['reason'] == 'ledger_append_failed'
    assert refused['period']['status'] == pc.STATUS_SOFT
    # Not hard-closed here, in the table, or for a process that reads the ledger.
    assert pc.get_period('2034-02')['status'] == pc.STATUS_SOFT
    assert pc.get_close_pack('2034-02')['action'] == pc.STATUS_SOFT
    assert _ledger_rows() == ledger_before
    assert sorted(ledger.transaction_ledger) == memory_before

    monkeypatch.undo()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    monkeypatch.setattr(pc, '_resolve_platform_ledger', lambda: ledger)
    closed = pc.hard_close('2034-02', actor='accountant')
    assert closed['ok'] is True and closed['period']['status'] == pc.STATUS_HARD
    assert pc.EVENT_HARD in _ledger_rows().values()


def test_a_reopen_is_refused_when_its_seal_is_not_stored(ledger, periods, monkeypatch):
    assert pc.soft_close('2034-03', actor='accountant')['ok'] is True
    _refuse_commit(monkeypatch, only_label=pc.EVENT_REOPEN)
    refused = pc.reopen_soft('2034-03', actor='accountant')
    assert refused['ok'] is False
    assert pc.get_period('2034-03')['status'] == pc.STATUS_SOFT


def _green_verdict():
    return MoneyGateVerdict(
        ok=True, failed_checks=[], digest='d' * 64, enforced=True,
        operation='books_tied.issue', evaluated_at='2034-04-05T00:00:00+00:00')


def test_a_certificate_is_issued_only_when_its_row_is_stored(ledger, monkeypatch):
    day = '2034-04-05'
    entry_id = books_tied.certificate_entry_id(day)
    _refuse_commit(monkeypatch, only_label='books_tied.issue')
    refused = books_tied.issue_certificate(ledger, verdict=_green_verdict(), day=day)
    assert refused['issued'] is False
    assert refused['reason'] == books_tied.CERT_NOT_DURABLE
    assert books_tied.find_certificate(ledger, day=day) is None
    assert entry_id not in _ledger_rows()

    monkeypatch.undo()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    issued = books_tied.issue_certificate(ledger, verdict=_green_verdict(), day=day)
    assert issued['issued'] is True
    assert issued['verification']['ok'] is True
    assert _ledger_rows()[entry_id] == books_tied.EVENT_TYPE
    again = books_tied.issue_certificate(ledger, verdict=_green_verdict(), day=day)
    assert again['issued'] is False and again['reason'] == 'already_issued'


def test_a_certificate_whose_row_cannot_be_written_is_not_issued(db_mode):
    class _Down:
        def __enter__(self):
            raise RuntimeError('ledger table unreachable')

        def __exit__(self, *exc):
            return False

    service = PlatformEventLedgerService({}, use_database=True, db_manager_factory=_Down)
    refused = books_tied.issue_certificate(service, verdict=_green_verdict(), day='2034-04-06')
    assert refused['issued'] is False
    assert refused['reason'] == books_tied.CERT_NOT_DURABLE
    assert service.transaction_ledger == {}


def test_a_certificate_cannot_be_read_before_it_is_stored(ledger, monkeypatch):
    """A payout on another thread must not count a certificate still in its unit."""
    day = '2034-04-07'
    seen = _refuse_commit_after_a_peer_reads(
        monkeypatch, 'books_tied.issue',
        lambda: books_tied.find_certificate(ledger, day=day))
    refused = books_tied.issue_certificate(ledger, verdict=_green_verdict(), day=day)
    assert refused['issued'] is False
    assert seen == [None]
    assert books_tied.find_certificate(ledger, day=day) is None


def test_a_hard_close_cannot_be_read_before_it_is_stored(ledger, periods, monkeypatch):
    assert pc.soft_close('2034-05', actor='accountant')['ok'] is True

    def hard_seals():
        return [
            entry['id'] for entry in pc._iter_platform_ledger_entries(ledger)
            if entry.get('event_type') == pc.EVENT_HARD
        ]

    seen = _refuse_commit_after_a_peer_reads(monkeypatch, pc.EVENT_HARD, hard_seals)
    refused = pc.hard_close('2034-05', actor='accountant')
    assert refused['ok'] is False
    assert seen == [[]]
    assert pc.get_period('2034-05')['status'] == pc.STATUS_SOFT


# --------------------------------------------------------------------------
# DatabaseDict stores inside a unit
# --------------------------------------------------------------------------
CUSTOMER_ID = 'CUST-UOW-DICT-1'


@pytest.fixture
def customers(db_mode):
    from database.data_access import DatabaseDict
    store = DatabaseDict('customers')
    store[CUSTOMER_ID] = {
        'id': CUSTOMER_ID, 'name': 'Before', 'email': 'uow-dict-1@example.com'}
    yield store
    store.pop(CUSTOMER_ID, None)


def _name(store):
    """The name as a bulk read gives it (``values()`` reads the cached rows)."""
    return {row['id']: row['name'] for row in store.values()}.get(CUSTOMER_ID)


def test_a_committed_write_is_read_even_when_a_peer_cached_the_rows_meanwhile(customers):
    assert _name(customers) == 'Before'
    with money_uow(label='test'):
        customers[CUSTOMER_ID] = {'name': 'After'}
        # The peer reads the stored rows, and that read fills the shared cache.
        assert _peer(lambda: _name(customers)) == 'Before'
    assert _name(customers) == 'After'
    assert _peer(lambda: _name(customers)) == 'After'


def test_a_unit_reads_its_own_rows_and_no_other_thread_does(customers):
    assert _name(customers) == 'Before'
    with pytest.raises(RuntimeError, match='boom'):
        with money_uow(label='test'):
            customers[CUSTOMER_ID] = {'name': 'Never stored'}
            assert _name(customers) == 'Never stored'
            assert _peer(lambda: _name(customers)) == 'Before'
            raise RuntimeError('boom')
    assert _name(customers) == 'Before'
    assert _peer(lambda: _name(customers)) == 'Before'


def test_write_listeners_hear_of_a_unit_write_when_it_is_stored(customers):
    from database import data_access

    heard = []

    def listener(repository_name, operation):
        heard.append((repository_name, operation))

    data_access.add_write_listener(listener)
    try:
        with money_uow(label='test'):
            customers[CUSTOMER_ID] = {'name': 'After'}
            customers[CUSTOMER_ID] = {'name': 'After again'}
            assert heard == []
        assert heard == [('customers', 'set')]
        with pytest.raises(RuntimeError, match='boom'):
            with money_uow(label='test'):
                customers[CUSTOMER_ID] = {'name': 'Never stored'}
                raise RuntimeError('boom')
        assert heard == [('customers', 'set')]
        customers[CUSTOMER_ID] = {'name': 'Outside a unit'}
        assert heard == [('customers', 'set'), ('customers', 'set')]
    finally:
        data_access.remove_write_listener(listener)


# --------------------------------------------------------------------------
# A read that fails inside a unit
# --------------------------------------------------------------------------
def _database_down():
    from sqlalchemy.exc import OperationalError
    return OperationalError('SELECT 1', {}, Exception('database unreachable'))


def _fail_session_reads(monkeypatch):
    """Every primary-key read fails the way a lost connection fails it."""
    from sqlalchemy.orm import Session

    def failing(self, *args, **kwargs):
        raise _database_down()

    monkeypatch.setattr(Session, 'get', failing)


def _fail_dict_reads(monkeypatch, store):
    """The store cannot reach its repository at all."""
    from database import data_access

    def failing(db):
        raise _database_down()

    monkeypatch.setattr(store, '_get_repository', failing)
    monkeypatch.setattr(data_access, 'RETRY_DELAY', 0)


def test_outside_a_unit_a_failed_read_is_still_answered_from_the_cache(customers, monkeypatch):
    assert _name(customers) == 'Before'
    with monkeypatch.context() as patch:
        _fail_dict_reads(patch, customers)
        assert customers.get(CUSTOMER_ID)['name'] == 'Before'
        assert CUSTOMER_ID in customers
        assert len(customers) >= 1


@pytest.mark.parametrize('read', [
    lambda store: store.get(CUSTOMER_ID),
    lambda store: CUSTOMER_ID in store,
    lambda store: len(store),
], ids=['get', 'contains', 'len'])
def test_inside_a_unit_a_failed_read_is_not_answered_from_the_cache(customers, monkeypatch, read):
    from sqlalchemy.exc import OperationalError

    assert _name(customers) == 'Before'
    with pytest.raises(OperationalError):
        with money_uow(label='test'):
            _put('uow-1', {'n': 1})
            with monkeypatch.context() as patch:
                _fail_dict_reads(patch, customers)
                read(customers)
    assert _artifacts() == {}


def test_a_unit_that_caught_a_failed_read_does_not_commit(customers, monkeypatch):
    """The caller swallowed the error; the unit still refuses to store its rows."""
    assert _name(customers) == 'Before'
    with pytest.raises(UnitOfWorkError) as raised:
        with money_uow(label='test'):
            _put('uow-1', {'n': 1})
            with monkeypatch.context() as patch:
                _fail_dict_reads(patch, customers)
                try:
                    customers.get(CUSTOMER_ID)
                except Exception:
                    pass
            _put('uow-2', {'n': 2})
    assert raised.value.reason == 'doomed'
    assert _artifacts() == {}


def test_a_read_the_repository_swallowed_stops_the_commit(customers, monkeypatch):
    """A repository logs a failed read and answers None; the unit does not decide on that."""
    with pytest.raises(UnitOfWorkError) as raised:
        with money_uow(label='test'):
            _put('uow-1', {'n': 1})
            with monkeypatch.context() as patch:
                _fail_session_reads(patch)
                # "Not there" is what the repository answered for a row that is there.
                assert customers.get(CUSTOMER_ID) is None
                assert CUSTOMER_ID not in customers
    assert raised.value.reason == 'doomed'
    assert _artifacts() == {}
    assert _name(customers) == 'Before'


def test_a_read_the_repository_swallowed_outside_a_unit_changes_nothing(customers, monkeypatch):
    from database.ambient import write_failure

    with monkeypatch.context() as patch:
        _fail_session_reads(patch)
        assert customers.get(CUSTOMER_ID) is None
    assert write_failure() is None
    with money_uow(label='test'):
        _put('uow-1', {'n': 1})
    assert set(_artifacts()) == {'uow-1'}


def test_a_batch_read_that_failed_and_was_read_again_does_not_stop_the_commit(customers, monkeypatch):
    """The batch raised and the retry read the real rows, so nothing was decided blind."""
    from database import data_access
    from sqlalchemy.orm import Session

    real_query = Session.query
    failures = []

    def failing_once(self, *args, **kwargs):
        if not failures:
            failures.append(True)
            raise _database_down()
        return real_query(self, *args, **kwargs)

    monkeypatch.setattr(data_access, 'RETRY_DELAY', 0)
    with money_uow(label='test'):
        _put('uow-1', {'n': 1})
        with monkeypatch.context() as patch:
            patch.setattr(Session, 'query', failing_once)
            rows = customers.get_many([CUSTOMER_ID])
        assert failures == [True]
        assert rows[CUSTOMER_ID]['name'] == 'Before'
    assert set(_artifacts()) == {'uow-1'}


def test_a_batch_read_that_keeps_failing_is_read_key_by_key(customers, monkeypatch):
    from database import data_access
    from sqlalchemy.orm import Session

    def failing(self, *args, **kwargs):
        raise _database_down()

    monkeypatch.setattr(data_access, 'RETRY_DELAY', 0)
    with money_uow(label='test'):
        _put('uow-1', {'n': 1})
        with monkeypatch.context() as patch:
            patch.setattr(Session, 'query', failing)
            rows = customers.get_many([CUSTOMER_ID])
        assert rows[CUSTOMER_ID]['name'] == 'Before'
    assert set(_artifacts()) == {'uow-1'}


# --------------------------------------------------------------------------
# A refresh that was reading the rows while a write was stored
# --------------------------------------------------------------------------
def test_a_refresh_that_was_reading_when_a_unit_committed_is_not_kept_as_fresh(customers, monkeypatch):
    """A peer read the rows before the commit and finishes after it."""
    assert _name(customers) == 'Before'
    customers.invalidate_cache()
    reading = threading.Event()
    committed = threading.Event()
    real_load = customers._load_rows

    def slow_load():
        rows = real_load()
        if threading.current_thread() is not threading.main_thread():
            # These rows are from before the commit; hold them until it is done.
            reading.set()
            assert committed.wait(10)
        return rows

    monkeypatch.setattr(customers, '_load_rows', slow_load)
    seen = []
    peer = threading.Thread(target=lambda: seen.append(_name(customers)))
    with money_uow(label='test'):
        customers[CUSTOMER_ID] = {'name': 'After'}
        peer.start()
        assert reading.wait(10)
    committed.set()
    peer.join(10)
    assert seen == ['Before']
    monkeypatch.setattr(customers, '_load_rows', real_load)
    assert _name(customers) == 'After'
    assert _peer(lambda: _name(customers)) == 'After'


def test_a_refresh_that_was_reading_during_a_plain_write_is_not_kept_as_fresh(customers, monkeypatch):
    assert _name(customers) == 'Before'
    customers.invalidate_cache()
    reading = threading.Event()
    written = threading.Event()
    real_load = customers._load_rows

    def slow_load():
        rows = real_load()
        if threading.current_thread() is not threading.main_thread():
            reading.set()
            assert written.wait(10)
        return rows

    monkeypatch.setattr(customers, '_load_rows', slow_load)
    seen = []
    peer = threading.Thread(target=lambda: seen.append(_name(customers)))
    peer.start()
    assert reading.wait(10)
    customers[CUSTOMER_ID] = {'name': 'After'}
    written.set()
    peer.join(10)
    assert seen == ['Before']
    monkeypatch.setattr(customers, '_load_rows', real_load)
    assert _name(customers) == 'After'


def test_an_undisturbed_refresh_is_kept(customers, monkeypatch):
    """With no write in between, the next bulk read does not go to the database."""
    customers.invalidate_cache()
    assert _name(customers) == 'Before'
    loads = []
    real_load = customers._load_rows

    def counting():
        loads.append(True)
        return real_load()

    monkeypatch.setattr(customers, '_load_rows', counting)
    assert _name(customers) == 'Before'
    assert loads == []


def test_a_refresh_that_was_overtaken_does_not_replace_the_newer_rows(customers, monkeypatch):
    """A slow refresh ends after a later one stored the rows as they are now."""
    assert _name(customers) == 'Before'
    customers.invalidate_cache()
    reading = threading.Event()
    overtaken = threading.Event()
    real_load = customers._load_rows
    loads = []

    def slow_load():
        rows = real_load()
        loads.append(threading.current_thread() is threading.main_thread())
        if threading.current_thread() is not threading.main_thread():
            reading.set()
            assert overtaken.wait(10)
        return rows

    monkeypatch.setattr(customers, '_load_rows', slow_load)
    seen = []
    peer = threading.Thread(target=lambda: seen.append(_name(customers)))
    peer.start()
    assert reading.wait(10)
    customers[CUSTOMER_ID] = {'name': 'After'}
    # This read stores the rows as they are after the write.
    assert _name(customers) == 'After'
    overtaken.set()
    peer.join(10)
    assert seen == ['Before']
    # The cache still holds the newer rows, and is still fresh.
    before = len(loads)
    assert _name(customers) == 'After'
    assert len(loads) == before


def test_a_refresh_that_was_overtaken_still_moves_the_content_version(customers, monkeypatch):
    """Its rows are not stored, so an unchanged version must not say "nothing changed".

    The invalidation here is the one a staff claims list makes: it does not
    write, so nothing else moves the version before the reader gets its answer.
    """
    assert _name(customers) == 'Before'
    version = customers.content_version()
    customers.invalidate_cache()
    assert customers.content_version() > version
    version = customers.content_version()
    monkeypatch.setattr('database.data_access.DATABASE_DICT_CACHE_TTL_SECONDS', 0.0)
    reading = threading.Event()
    invalidated = threading.Event()
    real_load = customers._load_rows

    def slow_load():
        rows = real_load()
        if threading.current_thread() is not threading.main_thread():
            reading.set()
            assert invalidated.wait(10)
        return rows

    monkeypatch.setattr(customers, '_load_rows', slow_load)
    seen = []
    peer = threading.Thread(target=lambda: seen.append(customers.content_version()))
    peer.start()
    assert reading.wait(10)
    customers.invalidate_cache()
    invalidated.set()
    peer.join(10)
    assert len(seen) == 1 and seen[0] > version


def test_an_undisturbed_refresh_of_the_same_rows_keeps_the_content_version(customers, monkeypatch):
    """A derived view is not recomputed just because the cache lifetime ended."""
    assert _name(customers) == 'Before'
    version = customers.content_version()
    loads = []
    real_load = customers._load_rows

    def counting():
        loads.append(True)
        return real_load()

    monkeypatch.setattr(customers, '_load_rows', counting)
    monkeypatch.setattr('database.data_access.DATABASE_DICT_CACHE_TTL_SECONDS', 0.0)
    assert customers.content_version() == version
    assert loads == [True]


def test_an_invalidation_does_not_wait_for_a_refresh_to_compare_its_rows(customers, monkeypatch):
    """The row comparison is done before the guard is taken."""
    assert _name(customers) == 'Before'
    monkeypatch.setattr('database.data_access.DATABASE_DICT_CACHE_TTL_SECONDS', 0.0)
    comparing = threading.Event()
    release = threading.Event()

    class SlowRows(dict):
        def __ne__(self, other):
            comparing.set()
            assert release.wait(10)
            return dict.__ne__(self, other)

    real_load = customers._load_rows
    monkeypatch.setattr(customers, '_load_rows', lambda: SlowRows(real_load()))
    peer = threading.Thread(target=lambda: _name(customers))
    peer.start()
    assert comparing.wait(10)
    invalidate = threading.Thread(target=customers.invalidate_cache)
    invalidate.start()
    invalidate.join(5)
    landed = not invalidate.is_alive()
    release.set()
    peer.join(10)
    invalidate.join(10)
    assert landed


def test_an_invalidation_cannot_land_while_a_refresh_stores_its_rows(customers):
    """Both wait for the same guard, so neither order leaves older rows marked fresh."""
    assert _name(customers) == 'Before'
    customers.invalidate_cache()
    refresh = threading.Thread(target=lambda: _name(customers))
    invalidate = threading.Thread(target=customers.invalidate_cache)
    with customers._cache_guard:
        refresh.start()
        refresh.join(0.3)
        invalidate.start()
        invalidate.join(0.3)
        assert refresh.is_alive() and invalidate.is_alive()
        assert not customers._is_cache_fresh()
    refresh.join(10)
    invalidate.join(10)
    assert not refresh.is_alive() and not invalidate.is_alive()
    assert not customers._is_cache_fresh()


# --------------------------------------------------------------------------
# An open that is interrupted
# --------------------------------------------------------------------------
class _Interrupt(BaseException):
    """Stands in for KeyboardInterrupt / SystemExit arriving mid-open."""


def test_an_open_that_is_interrupted_gives_the_chain_and_the_connection_back(db_mode, monkeypatch):
    from sqlalchemy.engine import Connection

    released = []
    real_release = uow._release_connection

    def release(connection, restore_isolation):
        released.append(connection)
        return real_release(connection, restore_isolation)

    def interrupted(self, *args, **kwargs):
        raise _Interrupt()

    ran = []
    with monkeypatch.context() as patch:
        patch.setattr(uow, '_release_connection', release)
        patch.setattr(Connection, 'begin', interrupted)
        with pytest.raises(_Interrupt):
            with money_uow(label='test'):
                ran.append(True)
    assert ran == []
    assert len(released) == 1 and released[0].closed
    assert current_unit() is None
    assert CHAIN_LOCK.acquire(timeout=1)
    CHAIN_LOCK.release()
    # The next unit opens and stores as usual.
    with money_uow(label='test'):
        _put('uow-1', {'n': 1})
    assert set(_artifacts()) == {'uow-1'}
