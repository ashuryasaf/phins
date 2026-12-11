"""The fiduciary books inside a money unit of work.

Inside ``money_uow`` a thread works on its own copy of a wallet, a
withdrawal, an NFT row, an investment account or the balance sheet. The copy
is written to the sealed row in the unit's transaction, and the process book
takes it only after that transaction is stored.

Stored state is read here on a connection of its own, so a row counts only
when it is committed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading

import pytest
from sqlalchemy import text

import services.hydrated_store as hs
from database.repositories.fiduciary_repository import BALANCE_SHEET_ID, canonical_payload
from services import nft_ledger
from services.erp import unit_of_work as uow
from services.erp.unit_of_work import UnitOfWorkError, current_unit, money_uow
from services.fiduciary import store as fid_store
from services.fiduciary import unit_books
from services.fiduciary.unit_books import MergeConflict, UnitBook, UnitRecord, three_way

ABSENT = unit_books._ABSENT

TABLES = ("health_wallets", "wallet_withdrawals", "nft_ledger", "investment_accounts", "balance_sheet")


def _table(label):
    from database import fiduciary_models as models
    return {
        'health_wallets': models.HealthWallet,
        'wallet_withdrawals': models.WalletWithdrawal,
        'nft_ledger': models.NftLedgerEntry,
        'investment_accounts': models.InvestmentAccount,
        'balance_sheet': models.BalanceSheetCounters,
    }[label].__tablename__


def _query(sql, **params):
    from database import get_engine
    with get_engine().connect() as connection:
        return [tuple(row) for row in connection.execute(text(sql), params)]


def _execute(sql, **params):
    from database import get_engine
    with get_engine().begin() as connection:
        connection.execute(text(sql), params)


def _row(label, record_id):
    """The stored record and its checksum, or ``None``."""
    rows = _query(
        f'SELECT payload_json, checksum FROM {_table(label)} WHERE id = :id', id=str(record_id))
    if not rows:
        return None
    return json.loads(rows[0][0]), rows[0][1]


def _stored(label, record_id):
    row = _row(label, record_id)
    return None if row is None else row[0]


def _purge():
    for label in TABLES:
        _execute(f'DELETE FROM {_table(label)}')
    fid_store.reset_fiduciary_baseline()


def _seal(label, record_id, payload, *, remember=True):
    """Store a record the way a save does; ``remember`` sets this process's baseline."""
    from database.manager import DatabaseManager
    expected = (_row(label, record_id) or (None, None))[1]
    with DatabaseManager() as db:
        assert getattr(db, label).upsert(str(record_id), payload, expected_checksum=expected)
    digest = canonical_payload(payload)[1]
    if remember:
        fid_store._FIDUCIARY_BASELINE[label][str(record_id)] = digest
    return digest


def _peer(run):
    """Run ``run`` on another thread and return what it returned."""
    seen = []
    errors = []

    def body():
        try:
            seen.append(run())
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=body)
    thread.start()
    thread.join(15)
    assert not thread.is_alive(), 'the other thread did not finish'
    if errors:
        raise errors[0]
    return seen[0]


class _FailingCommit:
    def __init__(self, real):
        self._real = real

    @property
    def is_active(self):
        return self._real.is_active

    def commit(self):
        raise RuntimeError('commit refused')

    def rollback(self):
        return self._real.rollback()


def _refuse_commit(monkeypatch):
    real_commit = uow._commit

    def failing(unit):
        unit.transaction = _FailingCommit(unit.transaction)
        return real_commit(unit)

    monkeypatch.setattr(uow, '_commit', failing)


@pytest.fixture
def db_mode(monkeypatch):
    from database import init_database
    init_database()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    monkeypatch.setenv('PHINS_FIDUCIARY_MODE', 'dual')
    _purge()
    yield
    assert current_unit() is None
    assert unit_books._open_units == 0
    _purge()


@pytest.fixture
def wallets(db_mode):
    return UnitBook('health_wallets')


@pytest.fixture
def sheet(db_mode):
    return UnitRecord('balance_sheet', BALANCE_SHEET_ID, {
        'claims_reserve': 1000.0,
        'total_expenses': 0.0,
        'expense_breakdown': {'claims_paid': 0.0},
        'transactions': [],
        'last_updated': None,
    })


def _wallet(balance=100.0):
    return {'balance': balance, 'transactions': [], 'last_updated': 'start'}


# --------------------------------------------------------------------------
# The merge
# --------------------------------------------------------------------------
def test_a_counter_takes_the_units_difference_and_a_list_its_new_rows():
    loaded = {'balance': 100.0, 'transactions': [{'id': 1}], 'last_updated': 'a'}
    target = {'balance': 50.0, 'transactions': [{'id': 1}, {'id': 3}], 'last_updated': 'b'}
    final = {'balance': 130.0, 'transactions': [{'id': 1}, {'id': 2}], 'last_updated': 'c'}

    merged = three_way(target, loaded, final)

    assert merged == {
        'balance': 80.0,
        'transactions': [{'id': 1}, {'id': 3}, {'id': 2}],
        'last_updated': 'c',
    }


def test_what_the_unit_did_not_change_is_the_targets_own_object():
    loaded = {'balance': 100.0, 'transactions': [{'id': 1}], 'profile': {'name': 'A'}}
    target = copy.deepcopy(loaded)
    final = copy.deepcopy(loaded)
    final['balance'] = 90.0

    merged = three_way(target, loaded, final)

    assert merged['transactions'] is target['transactions']
    assert merged['profile'] is target['profile']
    assert merged['balance'] == 90.0


def test_a_field_both_sides_set_differently_is_a_conflict():
    with pytest.raises(MergeConflict):
        three_way({'status': 'declined'}, {'status': 'held'}, {'status': 'paid_out'})


def test_a_field_both_sides_set_the_same_is_accepted():
    assert three_way({'status': 'paid'}, {'status': 'held'}, {'status': 'paid'}) == {'status': 'paid'}


def test_two_movements_of_the_same_size_are_both_counted():
    """Equal on both sides is two movements of a counter, not one."""
    loaded = {'claims_reserve': 1000.0, 'count': 3, 'transactions': []}
    target = {'claims_reserve': 900.0, 'count': 4, 'transactions': [{'id': 'PEER'}]}
    final = {'claims_reserve': 900.0, 'count': 4, 'transactions': [{'id': 'MINE'}]}

    merged = three_way(target, loaded, final)

    assert merged == {
        'claims_reserve': 800.0,
        'count': 5,
        'transactions': [{'id': 'PEER'}, {'id': 'MINE'}],
    }
    assert isinstance(merged['count'], int)


def test_two_debits_of_the_same_size_that_empty_a_balance_twice_are_a_conflict():
    with pytest.raises(MergeConflict) as refused:
        three_way({'balance': 0.0}, {'balance': 100.0}, {'balance': 0.0})
    assert refused.value.why == 'below_zero'


def test_a_merge_that_takes_a_balance_below_zero_is_a_conflict():
    with pytest.raises(MergeConflict) as refused:
        three_way({'balance': 50.0}, {'balance': 100.0}, {'balance': 0.0})
    assert refused.value.why == 'below_zero'


def test_a_record_removed_on_one_side_and_changed_on_the_other_is_a_conflict():
    with pytest.raises(MergeConflict):
        three_way(ABSENT, {'balance': 1.0}, {'balance': 2.0})
    with pytest.raises(MergeConflict):
        three_way({'balance': 3.0}, {'balance': 1.0}, ABSENT)


def test_a_record_both_sides_created_differently_is_a_conflict():
    with pytest.raises(MergeConflict):
        three_way({'balance': 5.0}, ABSENT, {'balance': 7.0})
    assert three_way({'balance': 5.0}, ABSENT, {'balance': 5.0}) == {'balance': 5.0}


def test_integer_counters_stay_integers():
    merged = three_way({'count': 5}, {'count': 3}, {'count': 4})
    assert merged == {'count': 6} and isinstance(merged['count'], int)


def test_a_shortened_list_is_a_conflict_when_the_other_side_also_moved():
    with pytest.raises(MergeConflict):
        three_way([1, 2, 3, 4], [1, 2, 3], [1])
    assert three_way([1, 2, 3], [1, 2, 3], [1]) == [1]


# --------------------------------------------------------------------------
# With no unit open the books are plain dicts
# --------------------------------------------------------------------------
def test_with_no_unit_open_a_book_is_a_plain_dict():
    book = UnitBook('health_wallets')
    record = _wallet()
    book['C1'] = record

    assert book['C1'] is record and book.get('C1') is record
    assert 'C1' in book and len(book) == 1 and list(book) == ['C1']
    assert dict(book) == {'C1': record} and {**book} == {'C1': record}
    assert json.loads(json.dumps(book)) == {'C1': record}
    assert type(copy.deepcopy(book)) is dict and type(book.copy()) is dict
    assert book.setdefault('C2', {'balance': 0.0}) == {'balance': 0.0}
    assert book.pop('C2') == {'balance': 0.0} and book.pop('C2', None) is None
    book.update({'C3': {'balance': 1.0}})
    del book['C3']
    book.clear()
    assert not book and isinstance(book, dict)


def test_with_no_unit_open_the_sheet_is_a_plain_dict():
    record = UnitRecord('balance_sheet', BALANCE_SHEET_ID, {'claims_reserve': 5.0, 'transactions': []})
    record['claims_reserve'] -= 2.0
    record['transactions'].append({'id': 'T1'})

    assert dict(record) == {'claims_reserve': 3.0, 'transactions': [{'id': 'T1'}]}
    assert json.loads(json.dumps(record)) == dict(record)
    assert type(copy.deepcopy(record)) is dict
    assert record.get('missing', 7) == 7 and 'claims_reserve' in record


# --------------------------------------------------------------------------
# Inside a unit
# --------------------------------------------------------------------------
def test_a_change_is_stored_with_the_unit_and_reaches_the_book_after_it(wallets):
    record = _wallet()
    wallets['C1'] = record

    with money_uow(label='test'):
        mine = wallets['C1']
        assert mine is not record
        mine['balance'] -= 30.0
        mine['transactions'].append({'id': 'T1', 'amount': -30.0})
        # Not in the book another thread reads, and not stored yet.
        assert _peer(lambda: copy.deepcopy(wallets['C1'])) == _wallet()
        assert _row('health_wallets', 'C1') is None
        # The unit reads its own change back.
        assert wallets['C1']['balance'] == 70.0 and wallets.get('C1') is mine
        assert dict(wallets.items())['C1'] is mine

    expected = {'balance': 70.0, 'transactions': [{'id': 'T1', 'amount': -30.0}], 'last_updated': 'start'}
    assert wallets['C1'] is record, 'the record object other code holds is kept'
    assert record == expected
    assert _stored('health_wallets', 'C1') == expected
    stored_checksum = _row('health_wallets', 'C1')[1]
    assert stored_checksum == canonical_payload(expected)[1]
    assert fid_store.fiduciary_baseline('health_wallets')['C1'] == stored_checksum


def test_an_exception_leaves_the_book_and_the_table_as_they_were(wallets):
    record = _wallet()
    wallets['C1'] = record

    with pytest.raises(RuntimeError, match='boom'):
        with money_uow(label='test'):
            wallets['C1']['balance'] = 5.0
            wallets['C1']['transactions'].append({'id': 'T1'})
            wallets['C2'] = _wallet(9.0)
            raise RuntimeError('boom')

    assert wallets['C1'] is record and record == _wallet()
    assert 'C2' not in wallets
    assert _row('health_wallets', 'C1') is None and _row('health_wallets', 'C2') is None
    assert fid_store.fiduciary_baseline('health_wallets') == {}


def test_a_refused_commit_leaves_the_book_and_the_table_as_they_were(wallets, monkeypatch):
    record = _wallet()
    wallets['C1'] = record
    sealed = _seal('health_wallets', 'C1', record)
    _refuse_commit(monkeypatch)

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            wallets['C1']['balance'] -= 40.0

    assert refused.value.reason == 'commit'
    assert record == _wallet()
    assert _row('health_wallets', 'C1') == (_wallet(), sealed)
    assert fid_store.fiduciary_baseline('health_wallets') == {'C1': sealed}


def test_a_record_made_in_a_unit_joins_the_book_when_it_is_stored(wallets):
    with money_uow(label='test'):
        assert 'C9' not in wallets
        created = _wallet(12.0)
        wallets['C9'] = created
        assert 'C9' in wallets and wallets['C9'] is created
        assert _peer(lambda: 'C9' in wallets) is False

    assert wallets['C9'] is created
    assert _stored('health_wallets', 'C9') == _wallet(12.0)


def test_a_record_read_and_not_changed_is_not_written(wallets):
    wallets['C1'] = _wallet()

    with money_uow(label='test'):
        assert wallets['C1']['balance'] == 100.0
        assert list(wallets.keys()) == ['C1'] and len(wallets) == 1

    assert _row('health_wallets', 'C1') is None


def test_a_credit_made_by_another_thread_during_the_unit_is_kept(wallets):
    record = _wallet()
    wallets['C1'] = record

    def credit():
        wallets['C1']['balance'] += 25.0
        wallets['C1']['transactions'].append({'id': 'OTHER', 'amount': 25.0})
        return True

    with money_uow(label='test'):
        mine = wallets['C1']
        mine['balance'] -= 30.0
        mine['transactions'].append({'id': 'MINE', 'amount': -30.0})
        mine['last_updated'] = 'unit'
        assert _peer(credit)
        assert mine['balance'] == 70.0, 'the unit keeps working on what it read'

    expected = {
        'balance': 95.0,
        'transactions': [{'id': 'OTHER', 'amount': 25.0}, {'id': 'MINE', 'amount': -30.0}],
        'last_updated': 'unit',
    }
    assert record == expected and wallets['C1'] is record
    assert _stored('health_wallets', 'C1') == expected


def test_a_debit_that_another_thread_has_already_spent_refuses_the_unit(wallets):
    record = _wallet(100.0)
    wallets['C1'] = record

    def spend():
        wallets['C1']['balance'] -= 80.0
        return True

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            wallets['C1']['balance'] -= 60.0
            assert _peer(spend)

    assert refused.value.reason == 'conflict'
    assert record['balance'] == 20.0, 'the other debit stands and the unit is not applied'
    assert _row('health_wallets', 'C1') is None


def test_a_row_another_process_moved_is_merged_and_the_book_follows(wallets):
    record = _wallet(100.0)
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    # Another process credits the wallet: the row moves, this book does not.
    peer = {'balance': 140.0, 'transactions': [{'id': 'PEER', 'amount': 40.0}], 'last_updated': 'peer'}
    _seal('health_wallets', 'C1', peer, remember=False)

    with money_uow(label='test'):
        wallets['C1']['balance'] -= 30.0
        wallets['C1']['transactions'].append({'id': 'MINE', 'amount': -30.0})

    expected = {
        'balance': 110.0,
        'transactions': [{'id': 'PEER', 'amount': 40.0}, {'id': 'MINE', 'amount': -30.0}],
        'last_updated': 'peer',
    }
    assert _stored('health_wallets', 'C1') == expected
    assert record == expected and wallets['C1'] is record
    assert fid_store.fiduciary_baseline('health_wallets')['C1'] == canonical_payload(expected)[1]


def test_a_row_another_process_moved_is_what_the_unit_reads(wallets):
    record = _wallet(100.0)
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    peer = {'balance': 140.0, 'transactions': [{'id': 'PEER', 'amount': 40.0}], 'last_updated': 'peer'}
    peer_checksum = _seal('health_wallets', 'C1', peer, remember=False)
    baseline = fid_store.fiduciary_baseline('health_wallets')['C1']

    with money_uow(label='test'):
        assert wallets['C1'] == peer
        assert wallets.get('C1')['balance'] == 140.0

    # Nothing was written, so the row and this process's record are as they were.
    assert _row('health_wallets', 'C1') == (peer, peer_checksum)
    assert record == _wallet(100.0) and wallets['C1'] is record
    assert fid_store.fiduciary_baseline('health_wallets')['C1'] == baseline


def test_a_posting_another_process_already_stored_is_not_made_again(wallets):
    """The unit asks the record whether the posting is there, and the row answers."""
    record = _wallet(100.0)
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    peer = {'balance': 140.0, 'transactions': [{'id': 'PAY-1', 'amount': 40.0}], 'last_updated': 'peer'}
    peer_checksum = _seal('health_wallets', 'C1', peer, remember=False)

    def pay_once():
        wallet = wallets['C1']
        if any(tx.get('id') == 'PAY-1' for tx in wallet['transactions']):
            return False
        wallet['balance'] += 40.0
        wallet['transactions'].append({'id': 'PAY-1', 'amount': 40.0})
        return True

    with money_uow(label='test'):
        assert pay_once() is False

    assert _row('health_wallets', 'C1') == (peer, peer_checksum)


def test_the_sheet_another_process_moved_is_what_the_unit_reads(sheet):
    _seal('balance_sheet', BALANCE_SHEET_ID, dict(sheet))
    peer = copy.deepcopy(dict(sheet))
    peer['claims_reserve'] = 750.0
    peer['transactions'].append({'tx_id': 'PEER', 'category': 'claims_paid', 'amount': 250.0})
    _seal('balance_sheet', BALANCE_SHEET_ID, peer, remember=False)

    with money_uow(label='test'):
        assert sheet['claims_reserve'] == 750.0
        assert [tx['tx_id'] for tx in sheet.get('transactions')] == ['PEER']
        sheet['claims_reserve'] -= 50.0

    assert _stored('balance_sheet', BALANCE_SHEET_ID)['claims_reserve'] == 700.0
    assert dict.__getitem__(sheet, 'claims_reserve') == 700.0
    assert [tx['tx_id'] for tx in dict.__getitem__(sheet, 'transactions')] == ['PEER']


def test_a_peers_payout_of_the_same_amount_is_not_taken_for_the_units_own(sheet):
    """The row moved by the same amount after the unit read it: both payouts leave the reserve."""
    _seal('balance_sheet', BALANCE_SHEET_ID, dict(sheet))
    peer = copy.deepcopy(dict(sheet))
    peer['claims_reserve'] = 900.0
    peer['total_expenses'] = 100.0
    peer['expense_breakdown']['claims_paid'] = 100.0
    peer['transactions'].append({'tx_id': 'PEER', 'category': 'claims_paid', 'amount': 100.0})

    with money_uow(label='test'):
        sheet['claims_reserve'] -= 100.0
        sheet['total_expenses'] += 100.0
        sheet['expense_breakdown']['claims_paid'] += 100.0
        sheet['transactions'].append({'tx_id': 'MINE', 'category': 'claims_paid', 'amount': 100.0})
        # Stored in this transaction: SQLite lets no other connection write during a unit.
        _seal('balance_sheet', BALANCE_SHEET_ID, peer, remember=False)

    stored = _stored('balance_sheet', BALANCE_SHEET_ID)
    assert stored['claims_reserve'] == 800.0
    assert stored['total_expenses'] == 200.0
    assert stored['expense_breakdown']['claims_paid'] == 200.0
    assert [tx['tx_id'] for tx in stored['transactions']] == ['PEER', 'MINE']
    assert dict(sheet) == stored


def test_a_debit_of_the_same_amount_by_another_thread_during_the_unit_is_kept(sheet):
    def pay_another_claim():
        sheet['claims_reserve'] -= 250.0
        sheet['transactions'].append({'tx_id': 'BS-OTHER'})
        return True

    with money_uow(label='test'):
        sheet['claims_reserve'] -= 250.0
        sheet['transactions'].append({'tx_id': 'BS-CLAIM'})
        assert _peer(pay_another_claim)

    assert sheet['claims_reserve'] == 500.0
    assert sheet['transactions'] == [{'tx_id': 'BS-OTHER'}, {'tx_id': 'BS-CLAIM'}]
    assert _stored('balance_sheet', BALANCE_SHEET_ID) == dict(sheet)


def test_a_wallet_row_stored_after_the_unit_read_it_refuses_the_unit(wallets):
    """What the unit decided on the wallet (is this claim on it?) was decided on an older record."""
    record = _wallet(100.0)
    wallets['C1'] = record
    sealed = _seal('health_wallets', 'C1', record)
    peer = {'balance': 140.0, 'transactions': [{'id': 'PEER', 'amount': 40.0}], 'last_updated': 'peer'}

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            wallets['C1']['balance'] -= 30.0
            wallets['C1']['transactions'].append({'id': 'MINE', 'amount': -30.0})
            # Stored in this transaction: SQLite lets no other connection write during a unit.
            _seal('health_wallets', 'C1', peer, remember=False)

    assert refused.value.reason == 'conflict'
    assert 'moved after the unit read it' in str(refused.value)
    assert record == _wallet(100.0)
    assert _row('health_wallets', 'C1') == (_wallet(100.0), sealed)


def test_a_wallet_another_process_made_while_the_unit_was_making_it_refuses_the_unit(wallets):
    peer = {'balance': 250.0, 'transactions': [{'id': 'PEER', 'amount': 250.0}], 'last_updated': 'peer'}

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            assert 'C1' not in wallets
            wallets['C1'] = {'balance': 250.0, 'transactions': [{'id': 'MINE', 'amount': 250.0}], 'last_updated': 'unit'}
            _seal('health_wallets', 'C1', peer, remember=False)

    assert refused.value.reason == 'conflict'
    assert 'C1' not in wallets
    assert _row('health_wallets', 'C1') is None


def _another_connection_stores(label, record_id, payload):
    """Commit ``payload`` to the row from a connection of its own, as another process does."""
    from database import get_engine
    if get_engine().dialect.name != 'postgresql':
        pytest.skip('SQLite lets no other connection write while a unit is open')
    payload_json, checksum = canonical_payload(payload)
    _execute(
        f'UPDATE {_table(label)} SET payload_json = :payload, checksum = :checksum WHERE id = :id',
        payload=payload_json, checksum=checksum, id=str(record_id),
    )


def test_a_payout_of_the_same_amount_committed_by_another_connection_is_counted(sheet):
    _seal('balance_sheet', BALANCE_SHEET_ID, dict(sheet))
    peer = copy.deepcopy(dict(sheet))
    peer['claims_reserve'] = 900.0
    peer['transactions'].append({'tx_id': 'PEER', 'category': 'claims_paid', 'amount': 100.0})

    with money_uow(label='test'):
        sheet['claims_reserve'] -= 100.0
        sheet['transactions'].append({'tx_id': 'MINE', 'category': 'claims_paid', 'amount': 100.0})
        _another_connection_stores('balance_sheet', BALANCE_SHEET_ID, peer)

    stored = _stored('balance_sheet', BALANCE_SHEET_ID)
    assert stored['claims_reserve'] == 800.0
    assert [tx['tx_id'] for tx in stored['transactions']] == ['PEER', 'MINE']
    assert dict(sheet) == stored


def test_a_wallet_committed_by_another_connection_during_the_unit_refuses_it(wallets):
    record = _wallet(100.0)
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    peer = {'balance': 140.0, 'transactions': [{'id': 'PEER', 'amount': 40.0}], 'last_updated': 'peer'}

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            wallets['C1']['balance'] -= 30.0
            _another_connection_stores('health_wallets', 'C1', peer)

    assert refused.value.reason == 'conflict'
    assert record == _wallet(100.0)
    assert _stored('health_wallets', 'C1') == peer


class _MovesTheBookBeforeCommit:
    """Runs ``move`` once the unit's rows are written and before they are stored."""

    def __init__(self, real, move):
        self._real = real
        self._move = move

    @property
    def is_active(self):
        return self._real.is_active

    def commit(self):
        self._move()
        return self._real.commit()

    def rollback(self):
        return self._real.rollback()


def test_a_change_made_here_while_a_peers_row_is_stored_is_carried_from_this_record(sheet, monkeypatch):
    """What moved here is measured from this process's record, not from the row the unit read."""
    _seal('balance_sheet', BALANCE_SHEET_ID, dict(sheet))
    peer = copy.deepcopy(dict(sheet))
    peer['claims_reserve'] = 900.0
    peer['total_expenses'] = 100.0
    peer['transactions'].append({'tx_id': 'PEER', 'category': 'claims_paid', 'amount': 100.0})
    _seal('balance_sheet', BALANCE_SHEET_ID, peer, remember=False)

    def top_up():
        # Another thread of this process, on the record the process holds.
        sheet['claims_reserve'] += 10.0
        return True

    real_commit = uow._commit

    def commit(unit):
        unit.transaction = _MovesTheBookBeforeCommit(unit.transaction, lambda: _peer(top_up))
        return real_commit(unit)

    monkeypatch.setattr(uow, '_commit', commit)

    with money_uow(label='test'):
        assert sheet['claims_reserve'] == 900.0
        sheet['claims_reserve'] -= 50.0

    stored = _stored('balance_sheet', BALANCE_SHEET_ID)
    assert stored['claims_reserve'] == 850.0 and stored['total_expenses'] == 100.0
    # The stored record plus the 10 this process added after it was written.
    assert dict.__getitem__(sheet, 'claims_reserve') == 860.0
    assert dict.__getitem__(sheet, 'total_expenses') == 100.0
    assert [tx['tx_id'] for tx in dict.__getitem__(sheet, 'transactions')] == ['PEER']


def test_a_record_read_from_a_row_that_is_gone_by_the_commit_refuses_the_unit(wallets):
    record = _wallet(100.0)
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    peer = {'balance': 140.0, 'transactions': [{'id': 'PEER', 'amount': 40.0}], 'last_updated': 'peer'}
    _seal('health_wallets', 'C1', peer, remember=False)

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test') as session:
            wallets['C1']['balance'] -= 30.0
            # Removed in this transaction: SQLite lets no other connection write during a unit.
            session.execute(text(f"DELETE FROM {_table('health_wallets')} WHERE id = 'C1'"))

    assert refused.value.reason == 'conflict'
    assert record == _wallet(100.0)
    # The unit was not stored, so its removal was not either.
    assert _stored('health_wallets', 'C1') == peer


def test_a_record_read_from_a_row_that_fails_its_checksum_refuses_the_unit(wallets):
    record = _wallet()
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    _execute(
        f"UPDATE {_table('health_wallets')} SET payload_json = :p WHERE id = 'C1'",
        p=json.dumps({'balance': 999999.0}))

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            wallets['C1']['balance']

    assert refused.value.reason == 'sealed_row_withheld'
    assert record == _wallet()


def test_a_row_moved_elsewhere_while_this_book_also_moved_refuses_the_unit(wallets):
    record = _wallet(100.0)
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    peer = {'balance': 140.0, 'transactions': [], 'last_updated': 'peer'}
    peer_checksum = _seal('health_wallets', 'C1', peer, remember=False)
    record['balance'] = 90.0  # changed here and not saved yet

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            wallets['C1']['balance'] -= 30.0

    assert refused.value.reason == 'conflict'
    assert record['balance'] == 90.0
    assert _row('health_wallets', 'C1') == (peer, peer_checksum)


def test_a_record_this_process_does_not_hold_is_read_from_its_row(wallets):
    stored = {'balance': 55.0, 'transactions': [], 'last_updated': 'peer'}
    _seal('health_wallets', 'C7', stored, remember=False)
    assert 'C7' not in wallets

    with money_uow(label='test'):
        assert 'C7' in wallets
        wallets['C7']['balance'] += 5.0

    assert _stored('health_wallets', 'C7')['balance'] == 60.0
    assert wallets['C7']['balance'] == 60.0


def test_a_record_this_process_dropped_is_not_read_back_from_its_row(wallets):
    stored = _wallet(55.0)
    _seal('health_wallets', 'C7', stored)  # this process stored it, then dropped it

    with money_uow(label='test'):
        assert 'C7' not in wallets and wallets.get('C7') is None

    assert 'C7' not in wallets


def test_a_row_that_fails_its_checksum_refuses_the_unit_and_is_not_written_over(wallets):
    record = _wallet()
    wallets['C1'] = record
    _seal('health_wallets', 'C1', record)
    _execute(
        f"UPDATE {_table('health_wallets')} SET payload_json = :p WHERE id = 'C1'",
        p=json.dumps({'balance': 999999.0}))
    tampered = _row('health_wallets', 'C1')

    with pytest.raises(UnitOfWorkError) as refused:
        with money_uow(label='test'):
            wallets['C1']['balance'] -= 10.0

    assert refused.value.reason == 'sealed_row_withheld'
    assert record == _wallet()
    assert _row('health_wallets', 'C1') == tampered


def test_a_record_removed_in_a_unit_leaves_the_book_and_keeps_its_row(wallets):
    wallets['C1'] = _wallet()
    sealed = _seal('health_wallets', 'C1', wallets['C1'])

    with money_uow(label='test'):
        del wallets['C1']
        assert 'C1' not in wallets and _peer(lambda: 'C1' in wallets) is True

    assert 'C1' not in wallets
    assert _row('health_wallets', 'C1') == (_wallet(), sealed)


def test_with_the_tables_off_the_unit_still_keeps_its_changes_to_itself(wallets, monkeypatch):
    monkeypatch.setenv('PHINS_FIDUCIARY_MODE', 'off')
    record = _wallet()
    wallets['C1'] = record

    with pytest.raises(RuntimeError):
        with money_uow(label='test'):
            wallets['C1']['balance'] = 1.0
            raise RuntimeError('boom')
    assert record == _wallet()

    with money_uow(label='test'):
        wallets['C1']['balance'] -= 10.0
        assert _peer(lambda: wallets['C1']['balance']) == 100.0

    assert record['balance'] == 90.0
    assert _row('health_wallets', 'C1') is None


# --------------------------------------------------------------------------
# The balance sheet
# --------------------------------------------------------------------------
def test_the_sheet_is_stored_with_the_unit(sheet):
    with money_uow(label='test'):
        sheet['claims_reserve'] -= 250.0
        sheet['total_expenses'] += 250.0
        sheet['expense_breakdown']['claims_paid'] += 250.0
        sheet['transactions'].append({'tx_id': 'BS-1', 'amount': 250.0})
        sheet['last_updated'] = 'now'
        assert _peer(lambda: sheet['claims_reserve']) == 1000.0
        assert sheet['claims_reserve'] == 750.0

    expected = {
        'claims_reserve': 750.0,
        'total_expenses': 250.0,
        'expense_breakdown': {'claims_paid': 250.0},
        'transactions': [{'tx_id': 'BS-1', 'amount': 250.0}],
        'last_updated': 'now',
    }
    assert dict(sheet) == expected
    assert _stored('balance_sheet', BALANCE_SHEET_ID) == expected


def test_a_failed_unit_leaves_the_sheet_alone(sheet):
    before = copy.deepcopy(dict(sheet))

    with pytest.raises(RuntimeError):
        with money_uow(label='test'):
            sheet['claims_reserve'] -= 250.0
            sheet['transactions'].append({'tx_id': 'BS-1'})
            raise RuntimeError('boom')

    assert dict(sheet) == before
    assert _row('balance_sheet', BALANCE_SHEET_ID) is None


def test_revenue_booked_by_another_thread_during_the_unit_is_kept_on_the_sheet(sheet):
    transactions = sheet['transactions']

    def book_revenue():
        sheet['claims_reserve'] += 40.0
        sheet['transactions'].append({'tx_id': 'BS-REV'})
        sheet['last_updated'] = 'revenue'
        return True

    with money_uow(label='test'):
        sheet['claims_reserve'] -= 250.0
        sheet['transactions'].append({'tx_id': 'BS-CLAIM'})
        sheet['last_updated'] = 'claim'
        assert _peer(book_revenue)

    assert sheet['claims_reserve'] == 790.0
    assert sheet['transactions'] == [{'tx_id': 'BS-REV'}, {'tx_id': 'BS-CLAIM'}]
    assert sheet['transactions'] is transactions
    assert sheet['last_updated'] == 'claim'
    assert _stored('balance_sheet', BALANCE_SHEET_ID) == dict(sheet)


# --------------------------------------------------------------------------
# NFT rows
# --------------------------------------------------------------------------
def _mint(ledger, owner='CUST-1', tx='TX-1', amount=10.0):
    return nft_ledger.mint_token(
        ledger, owner_id=owner, transaction_type='claim_payment_received',
        transaction_id=tx, amount=amount, description='test')


def test_a_token_minted_in_a_unit_is_stored_with_it(db_mode):
    ledger = UnitBook('nft_ledger')
    first = _mint(ledger, tx='TX-0')

    with money_uow(label='test'):
        token = _mint(ledger)
        token['ledger_sequence'] = 7  # the annotation record_transaction adds
        assert token['previous_hash'] == first['verification_hash']
        assert _peer(lambda: token['token_id'] in ledger) is False

    assert ledger[token['token_id']] is token
    stored = _stored('nft_ledger', token['token_id'])
    assert stored == token and stored['ledger_sequence'] == 7
    assert nft_ledger.verify_token(stored)['valid']


def test_a_failed_unit_leaves_no_token(db_mode):
    ledger = UnitBook('nft_ledger')

    with pytest.raises(RuntimeError):
        with money_uow(label='test'):
            token = _mint(ledger)
            raise RuntimeError('boom')

    assert token['token_id'] not in ledger and len(ledger) == 0
    assert _row('nft_ledger', token['token_id']) is None


def test_another_mint_waits_for_the_unit_and_takes_the_next_block(db_mode):
    ledger = UnitBook('nft_ledger')
    started = threading.Event()
    minted = []

    def other():
        started.set()
        minted.append(_mint(ledger, tx='TX-OTHER'))

    with money_uow(label='test'):
        token = _mint(ledger)
        thread = threading.Thread(target=other)
        thread.start()
        assert started.wait(5)
        thread.join(0.3)
        assert thread.is_alive() and not minted, 'the other mint waits for the unit'

    thread.join(10)
    assert minted and minted[0]['block_number'] == token['block_number'] + 1
    assert minted[0]['previous_hash'] == token['verification_hash']


# --------------------------------------------------------------------------
# The unit's own hooks
# --------------------------------------------------------------------------
def test_end_hooks_run_either_way_and_release_hooks_only_after_a_commit(db_mode):
    seen = []

    with money_uow(label='test'):
        unit = current_unit()
        unit.on_end(lambda: seen.append(('end', current_unit() is None)))
        unit.after_release(lambda: seen.append(('released', fid_store.FLUSH_GATE.acquire(timeout=1))))
    assert seen == [('end', True), ('released', True)]
    fid_store.FLUSH_GATE.release()

    seen.clear()
    with pytest.raises(RuntimeError):
        with money_uow(label='test'):
            unit = current_unit()
            unit.on_end(lambda: seen.append('end'))
            unit.after_release(lambda: seen.append('released'))
            raise RuntimeError('boom')
    assert seen == ['end']


def test_a_stored_checksum_is_the_canonical_json_of_the_record(wallets):
    wallets['C1'] = _wallet()
    with money_uow(label='test'):
        wallets['C1']['balance'] -= 1.0

    rows = _query(f"SELECT payload_json, checksum FROM {_table('health_wallets')} WHERE id = 'C1'")
    assert hashlib.sha256(rows[0][0].encode('utf-8')).hexdigest() == rows[0][1]
