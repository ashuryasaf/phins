"""The MGA books survive a restart and refuse a row that cannot be trusted.

With the database on, a remittance run, a bordereau, a trust movement, a bank
import, a treaty, a cession entry and a premium-tax accrual are each one
checksummed row. A second book object over the same table stands for a
restarted process or a peer instance: nothing is held in the process, so it
sees exactly what was written.

Every change is made under one lock. With the database on it is a lease row
that every instance shares, so an operation that reads a record and then
writes it cannot run beside another one, and a holder that lost the lease has
its next write refused.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from decimal import Decimal

import pytest

import services.hydrated_store as hs
from services.mga import book_store
from services.mga import bordereaux as brd
from services.mga import cession as ces
from services.mga import premium_tax as tax
from services.mga import remittance as rem
from services.mga import trust as trust_mod
from services.mga.book_store import (
    AGENT_ID, BOOK_LOCK, LOCK_KIND, LOCK_ROW_ID, BookBusyError, BookIntegrityError,
    BookLock, BookUnavailableError, SealedBook,
)

BINDER = 'BINDER-DURABLE'
PERIOD = '2031-03'


def _rows(kind=None):
    """The stored book records. The lease row is not a record; see ``_lease``."""
    from database.manager import DatabaseManager
    from database.models import AgentArtifact
    with DatabaseManager() as db:
        query = db.agent_artifacts.session.query(AgentArtifact).filter(
            AgentArtifact.agent_id == AGENT_ID, AgentArtifact.kind != LOCK_KIND)
        if kind:
            query = query.filter(AgentArtifact.kind == kind)
        return {row.id: (row.payload_json, row.checksum) for row in query.all()}


def _lease():
    """The lease row as stored: ``None`` or its payload."""
    from database.manager import DatabaseManager
    with DatabaseManager() as db:
        found = db.agent_artifacts.read_sealed(LOCK_ROW_ID)
    return json.loads(found[0]) if found else None


def _purge():
    from database.manager import DatabaseManager
    from database.models import AgentArtifact
    with DatabaseManager() as db:
        session = db.agent_artifacts.session
        session.query(AgentArtifact).filter(AgentArtifact.agent_id == AGENT_ID).delete(
            synchronize_session=False)
        session.query(AgentArtifact).filter(AgentArtifact.id.like('mga:%')).delete(
            synchronize_session=False)
        session.commit()


def _tamper(row_id, old, new):
    """Change a stored payload without touching its checksum."""
    from database.manager import DatabaseManager
    from database.models import AgentArtifact
    with DatabaseManager() as db:
        session = db.agent_artifacts.session
        row = session.get(AgentArtifact, row_id)
        assert old in row.payload_json
        row.payload_json = row.payload_json.replace(old, new, 1)
        session.commit()


def _reset_books():
    for book in (rem._RUNS, brd._STORE, trust_mod._MOVEMENTS, trust_mod._BANK,
                 ces._TREATIES, ces._ENTRIES, tax._ACCRUALS):
        book._memory.clear()


@pytest.fixture
def db_mode(monkeypatch):
    from database import init_database
    init_database()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    _purge()
    _reset_books()
    yield
    _purge()
    _reset_books()


@pytest.fixture
def memory_mode(monkeypatch):
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: False)
    _reset_books()
    yield
    _reset_books()


def _green_books():
    return {
        'unified': {'integrity': {'ok': True, 'failed': []}},
        'reconcile': {'discrepancies': []},
    }


def _inputs(period_id=PERIOD, binder_id=BINDER):
    year, month = period_id.split('-')
    policies = {
        'POL-DUR-A': {
            'id': 'POL-DUR-A', 'binder_id': binder_id, 'customer_id': 'CUST-DUR',
            'kernel_pin': {
                'risk_premium_annual': 700.0, 'savings_premium_annual': 200.0,
                'underwriting_fee_annual': 100.0, 'annual_premium': 1000.0,
            },
            'annual_premium': 1000.0, 'risk_premium_annual': 700.0,
            'savings_premium_annual': 200.0, 'underwriting_fee_annual': 100.0,
        },
        'POL-DUR-B': {
            'id': 'POL-DUR-B', 'binder_id': binder_id, 'customer_id': 'CUST-DUR',
            'annual_premium': 500.0,
        },
    }
    ledger = [
        {'id': 'TX-DUR-1', 'type': 'premium_payment', 'amount': 100.0,
         'timestamp': f'{year}-{month}-10T12:00:00Z', 'customer_id': 'CUST-DUR',
         'metadata': {'policy_id': 'POL-DUR-A'}},
        {'id': 'TX-DUR-2', 'type': 'bill_payment', 'amount': 50.0,
         'timestamp': f'{year}-{month}-20T09:00:00Z', 'customer_id': 'CUST-DUR',
         'metadata': {'policy_id': 'POL-DUR-B'}},
    ]
    claims = {
        'CLM-DUR-1': {'id': 'CLM-DUR-1', 'policy_id': 'POL-DUR-A', 'status': 'paid',
                      'amount_paid': 25.0, 'paid_at': f'{year}-{month}-18'},
    }
    return policies, ledger, claims


def _build(period_id=PERIOD, binder_id=BINDER):
    policies, ledger, claims = _inputs(period_id, binder_id)
    return rem.build_and_create(
        binder_id=binder_id, period_id=period_id, policies=policies,
        ledger_transactions=ledger, claims=claims, actor='accountant',
    )


# --------------------------------------------------------------------------
# The book itself
# --------------------------------------------------------------------------
def test_durable_book_reads_like_the_dict_it_replaces(db_mode):
    book = SealedBook('unit_book')
    plain = {}
    records = {
        'R-2': {'id': 'R-2', 'amount': 12.5, 'lines': [{'k': 'a', 'v': 1}], 'note': None},
        'R-1': {'id': 'R-1', 'amount': 0.1 + 0.2, 'flag': True, 'name': 'שלום'},
    }
    for key, value in records.items():
        book[key] = dict(value)
        plain[key] = dict(value)

    assert book.durable is True
    assert dict(book.items()) == plain
    assert list(book) == list(plain)                 # insertion order is kept
    assert list(book.values()) == list(plain.values())
    assert len(book) == 2
    assert 'R-1' in book and 'R-9' not in book
    assert book['R-1'] == plain['R-1']
    assert book['R-1']['amount'] == 0.1 + 0.2        # the float comes back bit for bit
    assert book.get('R-9') is None and book.get('R-9', 7) == 7
    with pytest.raises(KeyError):
        book['R-9']

    assert book.pop('R-2') == plain.pop('R-2')
    assert book.pop('R-2', 'gone') == 'gone'
    with pytest.raises(KeyError):
        book.pop('R-2')
    with pytest.raises(KeyError):
        del book['R-2']
    assert dict(book.items()) == plain


def test_a_second_book_object_sees_what_was_written(db_mode):
    first = SealedBook('unit_book')
    first['R-1'] = {'id': 'R-1', 'status': 'payable', 'amount': 105.0}
    restarted = SealedBook('unit_book')
    assert restarted['R-1'] == {'id': 'R-1', 'status': 'payable', 'amount': 105.0}

    restarted['R-1'] = {'id': 'R-1', 'status': 'settled', 'amount': 105.0}
    assert first['R-1']['status'] == 'settled'       # nothing is cached in the process
    assert SealedBook('other_book').get('R-1') is None


def test_a_rewrite_of_the_same_record_changes_nothing(db_mode):
    book = SealedBook('unit_book')
    book['R-1'] = {'id': 'R-1', 'amount': 5.0}
    before = _rows('unit_book')
    book['R-1'] = {'amount': 5.0, 'id': 'R-1'}
    assert _rows('unit_book') == before


def test_a_record_that_would_not_read_back_equal_is_refused(db_mode):
    book = SealedBook('unit_book')
    for bad in ({'amount': Decimal('1.10')}, {'pair': (1, 2)}, {1: 'int key'},
                {'amount': float('nan')}):
        with pytest.raises(BookIntegrityError) as raised:
            book['R-bad'] = bad
        assert 'record_not_storable' in raised.value.reason
    assert _rows('unit_book') == {}


def test_a_long_key_is_stored_under_a_digest_and_read_back(db_mode):
    book = SealedBook('unit_book')
    key = 'K-' + 'x' * 300
    book[key] = {'id': key, 'amount': 1.0}
    (row_id,) = _rows('unit_book')
    assert len(row_id) <= 120
    assert SealedBook('unit_book')[key] == {'id': key, 'amount': 1.0}
    assert list(SealedBook('unit_book')) == [key]


def test_a_broken_seal_is_named_and_never_written_over_or_deleted(db_mode):
    book = SealedBook('unit_book')
    book['R-1'] = {'id': 'R-1', 'amount': 100.0}
    book['R-2'] = {'id': 'R-2', 'amount': 7.0}
    _tamper('mga:unit_book:R-1', '100.0', '900.0')
    stored = _rows('unit_book')

    for read in (lambda: book['R-1'], lambda: book.get('R-1'), lambda: 'R-1' in book,
                 lambda: book.values(), lambda: book.items(), lambda: list(book),
                 lambda: len(book)):
        with pytest.raises(BookIntegrityError) as raised:
            read()
        assert raised.value.records == ['mga:unit_book:R-1']
        assert raised.value.as_response()['error'] == 'mga_book_seal_broken'

    with pytest.raises(BookIntegrityError):
        book['R-1'] = {'id': 'R-1', 'amount': 100.0}
    with pytest.raises(BookIntegrityError):
        book.pop('R-1')
    with pytest.raises(BookIntegrityError):
        del book['R-1']
    assert _rows('unit_book') == stored

    assert book['R-2'] == {'id': 'R-2', 'amount': 7.0}   # an intact record still reads
    book.clear()                                           # the test-mode reset
    assert list(_rows('unit_book')) == ['mga:unit_book:R-1']
    assert _rows('unit_book')['mga:unit_book:R-1'] == stored['mga:unit_book:R-1']


def test_a_row_filed_under_another_agent_is_not_taken_over(db_mode):
    from database.manager import DatabaseManager
    with DatabaseManager() as db:
        db.agent_artifacts.upsert('mga:unit_book:R-1', agent_id='someone_else',
                                  kind='unit_book', payload={'x': 1})
    try:
        book = SealedBook('unit_book')
        with pytest.raises(BookIntegrityError) as raised:
            book['R-1'] = {'id': 'R-1'}
        assert raised.value.reason == 'record_misfiled'
        with pytest.raises(BookIntegrityError):
            book['R-1']
        with DatabaseManager() as db:
            assert db.agent_artifacts.get_payload('mga:unit_book:R-1') == {'x': 1}
    finally:
        with DatabaseManager() as db:
            db.agent_artifacts.delete_artifact('mga:unit_book:R-1')


def test_a_database_failure_refuses_the_write_and_the_read(db_mode):
    def broken():
        raise RuntimeError('database is away')

    book = SealedBook('unit_book', db_factory=broken)
    with pytest.raises(BookUnavailableError) as raised:
        book['R-1'] = {'id': 'R-1'}
    assert raised.value.as_response() == {
        'error': 'mga_book_unavailable', 'book': 'unit_book', 'action': 'write'}
    with pytest.raises(BookUnavailableError):
        book.get('R-1')
    with pytest.raises(BookUnavailableError):
        book.values()
    assert book._memory == {}                 # no copy is kept in the process instead


def test_reset_leaves_durable_rows_outside_test_mode(db_mode, monkeypatch):
    book = SealedBook('unit_book')
    book['R-1'] = {'id': 'R-1'}
    monkeypatch.setenv('PHINS_TEST_MODE', 'false')
    book.clear()
    assert book['R-1'] == {'id': 'R-1'}
    monkeypatch.setenv('PHINS_TEST_MODE', 'true')
    book.clear()
    assert book.get('R-1') is None


def test_memory_mode_is_a_plain_dict_and_writes_no_row(memory_mode):
    from database import init_database
    init_database()
    _purge()
    book = SealedBook('unit_book')
    assert book.durable is False
    record = {'amount': Decimal('1.10'), 'pair': (1, 2)}
    book['R-1'] = record
    assert book['R-1'] is record              # the same object, as a dict gives
    assert list(book.items()) == [('R-1', record)]
    assert book.pop('R-1') is record and len(book) == 0
    book['R-2'] = {'id': 'R-2'}
    book.clear()
    assert list(book) == []
    assert _rows() == {}


def test_a_record_set_before_the_database_came_up_is_stored_once_it_is(db_mode, monkeypatch):
    """The server can connect after it has started (the DB-RECOVERY path)."""
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: False)
    book = SealedBook('unit_book')
    book['R-1'] = {'id': 'R-1', 'amount': 10.0}
    book['R-2'] = {'id': 'R-2', 'amount': 20.0}
    assert _rows() == {}

    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    assert book.get('R-2') == {'id': 'R-2', 'amount': 20.0}
    assert sorted(_rows()) == ['mga:unit_book:R-1', 'mga:unit_book:R-2']
    assert book._memory == {}
    assert SealedBook('unit_book')['R-1'] == {'id': 'R-1', 'amount': 10.0}


def test_an_unstored_record_never_replaces_a_stored_one(db_mode, monkeypatch):
    stored = SealedBook('unit_book')
    stored['R-1'] = {'id': 'R-1', 'amount': 10.0}
    before = dict(_rows())

    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: False)
    late = SealedBook('unit_book')
    late['R-1'] = {'id': 'R-1', 'amount': 99.0}
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)

    for use in (lambda: late.get('R-1'), lambda: list(late.values()),
                lambda: late.__setitem__('R-3', {'id': 'R-3'}),
                lambda: late.pop('R-1', None)):
        with pytest.raises(BookIntegrityError) as refused:
            use()
        assert refused.value.reason == 'unstored_record_differs'
        assert refused.value.records == ['mga:unit_book:R-1']
    assert _rows() == before
    assert stored['R-1'] == {'id': 'R-1', 'amount': 10.0}


# --------------------------------------------------------------------------
# The books the money moves through
# --------------------------------------------------------------------------
def test_payable_run_and_its_bordereau_survive_a_restart_and_settle_once(db_mode, monkeypatch):
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    built = _build()
    run = built['run']
    assert run['status'] == rem.STATUS_PAYABLE

    # What a restarted process finds: nothing in memory, the rows in the table.
    assert rem._RUNS._memory == {} and brd._STORE._memory == {}
    assert SealedBook('remittance_run')[run['id']] == run
    assert SealedBook('bordereau')[built['bordereau']['id']] == built['bordereau']
    assert rem.get_remittance_run(run['id']) == run
    assert brd.verify_bordereau(brd.get_bordereau(run['bordereau_id']))['ok'] is True

    held = trust_mod.trust_balance(binder_id=BINDER)
    assert held['premium_held'] == pytest.approx(run['amount'])
    assert held['balance'] == pytest.approx(run['amount'])

    # The same build again is the same payable, not a second one.
    again = _build()
    assert again['run']['id'] == run['id'] and again.get('already') is True
    assert len(rem.list_remittance_runs(binder_id=BINDER, period_id=PERIOD)) == 1
    assert len(trust_mod.list_movements(binder_id=BINDER)) == 1

    settled = rem.settle_remittance_run(
        run['id'], actor='accountant', role='accountant', books=_green_books())
    assert settled['ok'] is True and settled['run']['status'] == rem.STATUS_SETTLED

    stored = SealedBook('remittance_run')[run['id']]
    assert stored == settled['run']
    assert stored['status'] == rem.STATUS_SETTLED
    after = trust_mod.trust_balance(binder_id=BINDER)
    assert after['balance'] == pytest.approx(0.0)
    assert after['remittance_released'] == pytest.approx(run['amount'])
    assert len(ces.list_entries(binder_id=BINDER, period_id=PERIOD)) == 1

    twice = rem.settle_remittance_run(
        run['id'], actor='accountant', role='accountant', books=_green_books())
    assert twice.get('already_settled') is True
    assert len(trust_mod.list_movements(binder_id=BINDER)) == 2
    assert len(ces.list_entries(binder_id=BINDER, period_id=PERIOD)) == 1


def test_trust_bank_import_and_recon_read_the_stored_book(db_mode):
    built = _build(period_id='2031-04')
    amount = built['run']['amount']
    trust_mod.record_bank_import(binder_id=BINDER, balance=amount, actor='acct')

    assert trust_mod._MOVEMENTS._memory == {} and trust_mod._BANK._memory == {}
    assert SealedBook('trust_bank_import')[BINDER]['balance'] == pytest.approx(amount)
    report = trust_mod.reconcile_trust(binder_id=BINDER)
    assert report['ok'] is True
    assert report['trust']['balance'] == pytest.approx(amount)
    assert report['bank']['balance'] == pytest.approx(amount)

    trust_mod.record_bank_import(binder_id=BINDER, balance=amount - 10, actor='acct')
    short = trust_mod.reconcile_trust(binder_id=BINDER)
    assert short['ok'] is False
    assert [f['code'] for f in short['findings']] == ['trust_deficit']
    assert len(trust_mod.list_movements(binder_id=BINDER)) == 1   # recon wrote no cash


def test_remitted_premium_tax_stays_remitted_after_a_restart(db_mode):
    policies, ledger, claims = _inputs(period_id='2031-05')
    board = brd.build_bordereau(
        binder_id=BINDER, period_id='2031-05', policies=policies,
        ledger_transactions=ledger, claims=claims)
    accrued = tax.accrue_from_bordereau(board, jurisdiction='IL', actor='acct')
    assert accrued['ok'] is True
    accrual_id = accrued['accrual']['id']
    marked = tax.mark_remitted(accrual_id, actor='acct')
    assert marked['ok'] is True

    assert tax._ACCRUALS._memory == {}
    stored = SealedBook('premium_tax_accrual')[accrual_id]
    assert stored == marked['accrual'] and stored['status'] == 'remitted'
    assert tax.mark_remitted(accrual_id).get('already') is True

    # A changed bordereau for a period whose tax is paid does not reopen it.
    ledger.append({'id': 'TX-DUR-3', 'type': 'premium_payment', 'amount': 30.0,
                   'timestamp': '2031-05-22T09:00:00Z', 'customer_id': 'CUST-DUR',
                   'metadata': {'policy_id': 'POL-DUR-B'}})
    changed = brd.build_bordereau(
        binder_id=BINDER, period_id='2031-05', policies=policies,
        ledger_transactions=ledger, claims=claims)
    refused = tax.accrue_from_bordereau(changed, jurisdiction='IL', actor='acct')
    assert refused['ok'] is False and refused['reason'] == 'tax_already_remitted'
    assert SealedBook('premium_tax_accrual')[accrual_id] == stored
    rows = tax.list_accruals(binder_id=BINDER, period_id='2031-05')
    assert [r['status'] for r in rows] == ['remitted']


def test_treaty_and_cession_entry_survive_a_restart(db_mode):
    policies, ledger, claims = _inputs(period_id='2031-06')
    board = brd.build_bordereau(
        binder_id=BINDER, period_id='2031-06', policies=policies,
        ledger_transactions=ledger, claims=claims)
    posted = ces.post_cession_from_bordereau(board, actor='acct')
    assert posted['ok'] is True
    entry = posted['entry']

    assert ces._ENTRIES._memory == {} and ces._TREATIES._memory == {}
    assert SealedBook('cession_entry')[entry['id']] == entry
    assert SealedBook('cession_treaty')[posted['treaty']['id']] == posted['treaty']
    assert ces.verify_entry(SealedBook('cession_entry')[entry['id']])['ok'] is True
    totals = ces.cession_totals(binder_id=BINDER, period_id='2031-06')
    again = ces.post_cession_from_bordereau(board, actor='acct')
    assert again.get('already') is True
    assert ces.cession_totals(binder_id=BINDER, period_id='2031-06') == totals
    assert len(ces.list_entries(binder_id=BINDER, period_id='2031-06')) == 1


def test_the_stored_books_equal_the_in_memory_books(memory_mode, monkeypatch):
    """The same operations give the same records with the database on and off."""
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')

    def comparable(value, binder):
        """Drop clock values and digests; the binder name differs by design."""
        if isinstance(value, dict):
            return {k: comparable(v, binder) for k, v in value.items()
                    if not k.endswith('_at')}
        if isinstance(value, list):
            return [comparable(v, binder) for v in value]
        if isinstance(value, str):
            if len(value) in (12, 16, 24, 32, 40, 64) and set(value) <= set('0123456789abcdef'):
                return '<digest>'
            return re.sub(r'[0-9a-f]{12,64}', '<digest>', value.replace(binder, '<binder>'))
        return value

    def run_once(binder):
        built = _build(period_id='2031-07', binder_id=binder)
        settled = rem.settle_remittance_run(
            built['run']['id'], actor='accountant', role='accountant', books=_green_books())
        tax_row = tax.accrue_from_bordereau(built['bordereau'], jurisdiction='IL', actor='acct')
        return comparable({
            'run': settled['run'],
            'bordereaux': brd.list_bordereaux(binder_id=binder),
            'trust': trust_mod.trust_balance(binder_id=binder),
            # Listed by the second they were recorded, then by id: a pass that
            # crosses a second lists them the other way round.
            'movements': sorted(
                trust_mod.list_movements(binder_id=binder), key=lambda m: m['kind']),
            'cession': ces.list_entries(binder_id=binder),
            'tax': tax_row['accrual'],
        }, binder)

    # A binder each: the settle seal of the first pass is on the platform ledger,
    # and a second settle of the same binder and period is refused by design.
    in_memory = run_once('BINDER-PARITY-M')

    from database import init_database
    init_database()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    _purge()
    _reset_books()
    try:
        stored = run_once('BINDER-PARITY-D')
        assert rem._RUNS._memory == {}
        assert stored == in_memory
    finally:
        _purge()


def test_a_broken_trust_row_closes_the_trust_report_with_its_name(db_mode):
    from web_portal import api_mga

    built = _build(period_id='2031-08')
    movement_id = built['run']['trust_movement_id']
    row_id = f'mga:trust_movement:{movement_id}'
    _tamper(row_id, '"kind": "premium_held"', '"kind": "adjustment"')
    before = _rows()

    with pytest.raises(BookIntegrityError):
        trust_mod.trust_balance(binder_id=BINDER)

    session = {'username': 'acct', 'role': 'admin'}
    status, body = api_mga.dispatch_get(
        '/api/admin/cashflow/trust', session, {'binder_id': [BINDER]})
    assert status == 409
    assert body == {'error': 'mga_book_seal_broken', 'book': 'trust_movement',
                    'reason': 'seal_broken', 'records': [row_id]}

    # Settling needs the trust book, so the cash does not move either.
    with pytest.raises(BookIntegrityError) as raised:
        rem.settle_remittance_run(
            built['run']['id'], actor='accountant', role='accountant', books=_green_books())
    assert raised.value.records == [row_id]
    assert SealedBook('remittance_run')[built['run']['id']]['status'] == rem.STATUS_PAYABLE
    assert _rows() == before


def test_module_reference_points_at_the_book_store():
    assert isinstance(rem._RUNS, SealedBook) and rem._RUNS.kind == 'remittance_run'
    assert isinstance(brd._STORE, SealedBook) and brd._STORE.kind == 'bordereau'
    assert isinstance(trust_mod._MOVEMENTS, SealedBook)
    assert isinstance(trust_mod._BANK, SealedBook)
    assert isinstance(ces._TREATIES, SealedBook) and isinstance(ces._ENTRIES, SealedBook)
    assert isinstance(tax._ACCRUALS, SealedBook)
    assert book_store.AGENT_ID == 'mga_books'


# --------------------------------------------------------------------------
# A book that cannot be read is never treated as an empty one
# --------------------------------------------------------------------------
def test_a_rebuild_deletes_nothing_when_the_settled_runs_cannot_be_read(db_mode, monkeypatch):
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    built = _build(period_id='2031-09')
    run = built['run']
    settled = rem.settle_remittance_run(
        run['id'], actor='accountant', role='accountant', books=_green_books())
    assert settled['run']['status'] == rem.STATUS_SETTLED
    bordereaux_before = _rows('bordereau')
    assert f"mga:bordereau:{run['bordereau_id']}" in bordereaux_before

    # The run that protects the remitted bordereau can no longer be trusted.
    run_row = f"mga:remittance_run:{run['id']}"
    _tamper(run_row, '"status": "settled"', '"status": "payable"')
    policies, ledger, claims = _inputs('2031-09')
    ledger.append({'id': 'TX-DUR-LATE', 'type': 'premium_payment', 'amount': 40.0,
                   'timestamp': '2031-09-25T12:00:00Z', 'customer_id': 'CUST-DUR',
                   'metadata': {'policy_id': 'POL-DUR-A'}})
    with pytest.raises(BookIntegrityError) as raised:
        brd.build_bordereau(
            binder_id=BINDER, period_id='2031-09', policies=policies,
            ledger_transactions=ledger, claims=claims, actor='accountant')
    assert raised.value.records == [run_row]
    assert _rows('bordereau') == bordereaux_before


def test_a_rebuild_deletes_nothing_when_the_settled_lookup_fails(db_mode, monkeypatch):
    built = _build(period_id='2031-10')
    before = _rows()

    def unreadable(**_kwargs):
        raise RuntimeError('ledger offline')

    monkeypatch.setattr(rem, 'list_remittance_runs', unreadable)
    policies, ledger, claims = _inputs('2031-10')
    ledger.append({'id': 'TX-DUR-LATE', 'type': 'premium_payment', 'amount': 40.0,
                   'timestamp': '2031-10-25T12:00:00Z', 'customer_id': 'CUST-DUR',
                   'metadata': {'policy_id': 'POL-DUR-A'}})
    rebuilt = brd.build_bordereau(
        binder_id=BINDER, period_id='2031-10', policies=policies,
        ledger_transactions=ledger, claims=claims, actor='accountant')
    assert rebuilt['ae5_ok'] is False
    assert rebuilt['ae5'] == {'ok': False, 'reason': 'settled_runs_unreadable'}
    assert rebuilt['id'] != built['bordereau']['id']
    assert _rows() == before


def _settled_lookup_fails_inside_the_build(monkeypatch):
    """The first lookup (is the period settled?) answers; the build's does not."""
    real = rem.list_remittance_runs
    calls = []

    def lookup(**kwargs):
        calls.append(kwargs)
        if len(calls) > 1:
            raise RuntimeError('ledger offline')
        return real(**kwargs)

    monkeypatch.setattr(rem, 'list_remittance_runs', lookup)


def test_no_run_is_opened_on_a_bordereau_the_build_did_not_store(db_mode, monkeypatch):
    _settled_lookup_fails_inside_the_build(monkeypatch)
    with pytest.raises(rem.RemittanceError) as raised:
        _build(period_id='2031-11')
    assert raised.value.as_response() == {
        'error': 'bordereau_not_stored',
        'ae5': {'ok': False, 'reason': 'settled_runs_unreadable'},
    }
    assert _rows() == {}


def test_the_job_does_not_report_an_unstored_bordereau_as_built(db_mode, monkeypatch):
    from services.jobs import bordereaux_job

    def unreadable(**_kwargs):
        raise RuntimeError('ledger offline')

    monkeypatch.setattr(rem, 'list_remittance_runs', unreadable)
    policies, ledger, claims = _inputs('2031-12')
    result = bordereaux_job.run_once(
        binder_id=BINDER, period_id='2031-12', create_remittance=False,
        policies=policies, ledger_transactions=ledger, claims=claims, billing={})
    assert result['ok'] is False and result['reason'] == 'bordereau_not_stored'
    assert result['run'] is None
    assert _rows() == {}


def test_a_book_refusal_on_settle_is_answered_as_one(db_mode):
    from web_portal import api_mga

    built = _build(period_id='2031-11')
    movement_id = built['run']['trust_movement_id']
    row_id = f'mga:trust_movement:{movement_id}'
    _tamper(row_id, '"kind": "premium_held"', '"kind": "adjustment"')
    before = _rows()

    status, body = api_mga.dispatch_post(
        '/api/admin/cashflow/remittance', {'username': 'acct', 'role': 'admin'},
        {'action': 'settle', 'run_id': built['run']['id']})
    assert status == 409
    assert body == {'error': 'mga_book_seal_broken', 'book': 'trust_movement',
                    'reason': 'seal_broken', 'records': [row_id]}
    assert _rows() == before


def test_a_book_refusal_on_refresh_is_answered_as_one(db_mode):
    built = _build(period_id='2031-12')
    movement_id = built['run']['trust_movement_id']
    row_id = f'mga:trust_movement:{movement_id}'
    _tamper(row_id, '"kind": "premium_held"', '"kind": "adjustment"')
    before = _rows('remittance_run')

    policies, ledger, claims = _inputs('2031-12')
    ledger.append({'id': 'TX-DUR-LATE', 'type': 'premium_payment', 'amount': 40.0,
                   'timestamp': '2031-12-25T12:00:00Z', 'customer_id': 'CUST-DUR',
                   'metadata': {'policy_id': 'POL-DUR-A'}})
    with pytest.raises(BookIntegrityError) as raised:
        rem.build_and_create(
            binder_id=BINDER, period_id='2031-12', policies=policies,
            ledger_transactions=ledger, claims=claims, actor='accountant')
    assert raised.value.records == [row_id]
    # The payable is as it was: no refreshed amount without its trust movement.
    assert _rows('remittance_run') == before


def test_a_mode_that_cannot_be_read_is_not_taken_for_memory_mode():
    def unknown():
        raise RuntimeError('portal not ready')

    book = SealedBook('unit_book', enabled=unknown)
    with pytest.raises(BookUnavailableError):
        book['R-1'] = {'id': 'R-1'}
    with pytest.raises(BookUnavailableError):
        book.get('R-1')
    assert book._memory == {}


# --------------------------------------------------------------------------
# One lock for every change, shared by every instance
# --------------------------------------------------------------------------
def _instance(clock=None):
    """A lock and a book as another instance of the server would hold them."""
    lock = BookLock(enabled=lambda: True, **({'clock': clock} if clock else {}))
    return lock, SealedBook('unit_book', enabled=lambda: True, lock=lock)


def test_memory_mode_takes_no_lease(memory_mode):
    with BOOK_LOCK:
        rem._RUNS['R-1'] = {'id': 'R-1'}
        assert BOOK_LOCK.leased is False
    rem._RUNS.clear()


def test_a_change_holds_the_lease_and_gives_it_back(db_mode):
    lock, book = _instance()
    with lock:
        assert lock.leased is True
        held = _lease()
        assert held['holder'] and held['expires_at'] > 0
        book['R-1'] = {'id': 'R-1', 'n': 1}
        renewed = _lease()
        assert renewed['holder'] == held['holder'] and renewed['seq'] > held['seq']
    assert lock.leased is False
    assert _lease()['holder'] is None
    assert book['R-1'] == {'id': 'R-1', 'n': 1}


def test_a_second_instance_waits_and_is_refused_with_nothing_written(db_mode, monkeypatch):
    monkeypatch.setenv('PHINS_MGA_BOOK_LOCK_WAIT_SECONDS', '0.2')
    first, first_book = _instance()
    second, second_book = _instance()
    with first:
        first_book['R-1'] = {'id': 'R-1', 'n': 1}
        with pytest.raises(BookBusyError) as raised:
            second_book['R-1'] = {'id': 'R-1', 'n': 2}
        assert raised.value.as_response() == {
            'error': 'mga_book_busy', 'reason': 'lease_not_acquired'}
        with pytest.raises(BookBusyError):
            with second:
                pass
    assert first_book['R-1'] == {'id': 'R-1', 'n': 1}
    with second:
        second_book['R-1'] = {'id': 'R-1', 'n': 2}
    assert first_book['R-1'] == {'id': 'R-1', 'n': 2}


def test_a_reader_is_not_held_up_while_a_writer_waits_for_the_lease(db_mode, monkeypatch):
    """Waiting for another instance's lease does not hold the process lock."""
    monkeypatch.setenv('PHINS_MGA_BOOK_LOCK_WAIT_SECONDS', '4')
    other, other_book = _instance()
    mine, mine_book = _instance()
    started = threading.Event()
    outcome = {}

    def writer():
        started.set()
        try:
            with mine:
                mine_book['R-2'] = {'id': 'R-2'}
            outcome['wrote'] = True
        except Exception as exc:  # reported by the assertion below
            outcome['error'] = repr(exc)

    thread = threading.Thread(target=writer)
    with other:
        other_book['R-1'] = {'id': 'R-1'}
        thread.start()
        assert started.wait(2)
        time.sleep(0.3)
        assert thread.is_alive() and outcome == {}
        began = time.monotonic()
        with mine.reading:
            seen = mine_book.get('R-1')
        waited = time.monotonic() - began
    thread.join(6)
    assert seen == {'id': 'R-1'}
    assert waited < 1.5
    assert outcome == {'wrote': True}
    assert mine_book['R-2'] == {'id': 'R-2'}


def test_a_create_that_lost_its_lease_writes_no_ledger_event(db_mode, monkeypatch):
    policies, ledger, claims = _inputs('2032-02')
    bordereau = brd.build_bordereau(
        binder_id=BINDER, period_id='2032-02', policies=policies,
        ledger_transactions=ledger, claims=claims, actor='accountant')
    stored = _rows()
    mirrored = []
    real_mirror = rem._mirror

    def mirror(event_type, run, **kwargs):
        mirrored.append(event_type)
        return real_mirror(event_type, run, **kwargs)

    from contextlib import contextmanager
    from services.erp import unit_of_work as uow

    late = BookLock(enabled=lambda: True,
                    clock=lambda: time.time() + book_store.lock_ttl_seconds() + 5)
    real_unit = uow.money_uow

    @contextmanager
    def unit_after_the_lease_went(**kwargs):
        # Another instance takes the lease once this create holds the lock
        # and before its transaction opens.
        with late:
            pass
        with real_unit(**kwargs) as session:
            yield session

    monkeypatch.setattr(rem, '_mirror', mirror)
    monkeypatch.setattr(uow, 'money_uow', unit_after_the_lease_went)
    with pytest.raises(BookBusyError) as raised:
        rem.create_remittance_run(bordereau=bordereau, actor='accountant')
    assert raised.value.reason == 'lease_lost'
    assert mirrored == []
    assert _rows() == stored


def test_reading_takes_no_lease(db_mode):
    built = _build(period_id='2032-01')
    before = _lease()
    assert before['holder'] is None
    assert rem.get_remittance_run(built['run']['id'])['status'] == rem.STATUS_PAYABLE
    assert len(rem.list_remittance_runs(binder_id=BINDER, period_id='2032-01')) == 1
    assert brd.get_bordereau(built['bordereau']['id']) is not None
    assert len(brd.list_bordereaux(binder_id=BINDER, period_id='2032-01')) == 1
    assert len(trust_mod.list_movements(binder_id=BINDER)) == 1
    trust_mod.trust_balance(binder_id=BINDER)
    ces.list_entries(binder_id=BINDER, period_id='2032-01')
    ces.list_treaties()
    tax.list_accruals(binder_id=BINDER)
    assert _lease() == before


def test_a_holder_that_lost_its_lease_cannot_write(db_mode):
    now = [1_000_000.0]
    stalled, stalled_book = _instance(clock=lambda: now[0])
    other, other_book = _instance(clock=lambda: now[0])
    with stalled:
        stalled_book['R-1'] = {'id': 'R-1', 'status': 'payable'}
        read_while_payable = dict(stalled_book['R-1'])

        # The holder stalls past its lease; another instance settles the run.
        now[0] += book_store.lock_ttl_seconds() + 1
        with other:
            other_book['R-1'] = {'id': 'R-1', 'status': 'settled'}

        read_while_payable['amount'] = 99.0
        with pytest.raises(BookBusyError) as raised:
            stalled_book['R-1'] = read_while_payable
        assert raised.value.reason == 'lease_lost'
        with pytest.raises(BookBusyError):
            stalled_book['R-2'] = {'id': 'R-2'}
        with pytest.raises(BookBusyError):
            del stalled_book['R-1']
    assert other_book['R-1'] == {'id': 'R-1', 'status': 'settled'}
    assert 'R-2' not in other_book


def test_a_lost_lease_is_found_before_a_step_that_is_not_a_book_write(db_mode):
    now = [1_000_000.0]
    stalled, _ = _instance(clock=lambda: now[0])
    other, _ = _instance(clock=lambda: now[0])
    with stalled:
        stalled.confirm()
        now[0] += book_store.lock_ttl_seconds() + 1
        with other:
            pass
        with pytest.raises(BookBusyError):
            stalled.confirm()


def test_reads_under_the_lock_keep_a_long_section_alive(db_mode):
    now = [1_000_000.0]
    holder, holder_book = _instance(clock=lambda: now[0])
    other, _ = _instance(clock=lambda: now[0])
    ttl = book_store.lock_ttl_seconds()
    with holder:
        holder_book['R-1'] = {'id': 'R-1'}
        for _ in range(6):
            now[0] += ttl / 2
            assert holder_book['R-1'] == {'id': 'R-1'}
        # Three lease times later it is still this holder's.
        with pytest.raises(BookBusyError):
            other._acquire_within(0.05)
        holder_book['R-1'] = {'id': 'R-1', 'n': 2}
    assert holder_book['R-1'] == {'id': 'R-1', 'n': 2}


def test_a_guarded_write_tests_the_lease_in_its_own_transaction(db_mode):
    from database.manager import DatabaseManager

    wrong = (LOCK_ROW_ID, AGENT_ID, LOCK_KIND, 'f' * 64, {'holder': 'nobody'})
    with DatabaseManager() as db:
        state = db.agent_artifacts.put_checked(
            'mga:unit_book:R-1', agent_id=AGENT_ID, kind='unit_book',
            payload={'book': 'unit_book', 'key': 'R-1', 'record': {'id': 'R-1'}},
            guard=wrong)
    assert state == 'guard_lost'
    assert _rows('unit_book') == {}

    lock, book = _instance()
    with lock:
        book['R-1'] = {'id': 'R-1'}
    with DatabaseManager() as db:
        state = db.agent_artifacts.delete_checked(
            'mga:unit_book:R-1', agent_id=AGENT_ID, kind='unit_book', guard=wrong)
    assert state == 'guard_lost'
    assert list(_rows('unit_book')) == ['mga:unit_book:R-1']


def test_a_lease_row_that_fails_its_checksum_closes_the_books(db_mode):
    lock, book = _instance()
    with lock:
        book['R-1'] = {'id': 'R-1'}
    _tamper(LOCK_ROW_ID, '"holder": null', '"holder": "x"')
    with pytest.raises(BookIntegrityError) as raised:
        book['R-1'] = {'id': 'R-1', 'n': 2}
    assert raised.value.records == [LOCK_ROW_ID]
    assert book['R-1'] == {'id': 'R-1'}


def test_two_instances_in_one_process_lose_no_update(db_mode):
    rounds, workers = 12, 4
    failures = []

    def work():
        lock, book = _instance()
        try:
            for _ in range(rounds):
                with lock:
                    row = book.get('C') or {'n': 0}
                    book['C'] = {'n': row['n'] + 1}
        except Exception as exc:  # pragma: no cover - reported below
            failures.append(repr(exc))
        finally:
            from database import get_session_factory
            get_session_factory().remove()

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert failures == []
    assert SealedBook('unit_book', enabled=lambda: True)['C'] == {'n': rounds * workers}


_WORKER = """
import json, os, sys
sys.path.insert(0, os.getcwd())
from services.mga.book_store import BookBusyError, BookLock, BookUnavailableError, SealedBook
lock = BookLock(enabled=lambda: True)
book = SealedBook('unit_book', enabled=lambda: True, lock=lock)
done = 0
for _ in range(int(sys.argv[1])):
    try:
        with lock:
            row = book.get('C') or {'n': 0}
            book['C'] = {'n': row['n'] + 1}
        done += 1
    except (BookBusyError, BookUnavailableError):
        pass
print(json.dumps({'done': done}))
"""


def test_separate_processes_lose_no_update(db_mode):
    """Three server processes over one database: every counted change is stored."""
    rounds, workers = 10, 3
    env = dict(os.environ, PHINS_MGA_BOOK_LOCK_WAIT_SECONDS='60')
    procs = [subprocess.Popen([sys.executable, '-c', _WORKER, str(rounds)], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(workers)]
    done = 0
    for proc in procs:
        out, err = proc.communicate(timeout=180)
        assert proc.returncode == 0, err[-2000:]
        done += json.loads(out.strip().splitlines()[-1])['done']
    assert done > 0
    assert SealedBook('unit_book', enabled=lambda: True)['C'] == {'n': done}
    assert _lease()['holder'] is None


def test_settle_is_refused_while_another_instance_changes_the_books(db_mode, monkeypatch):
    from web_portal import api_mga

    built = _build(period_id='2032-02')
    before = _rows()
    monkeypatch.setenv('PHINS_MGA_BOOK_LOCK_WAIT_SECONDS', '0.2')
    other, _ = _instance()
    with other:
        status, body = api_mga.dispatch_post(
            '/api/admin/cashflow/remittance', {'username': 'acct', 'role': 'admin'},
            {'action': 'settle', 'run_id': built['run']['id']})
        assert status == 503
        assert body == {'error': 'mga_book_busy', 'reason': 'lease_not_acquired'}
        assert _rows() == before
    status, body = api_mga.dispatch_post(
        '/api/admin/cashflow/remittance', {'username': 'acct', 'role': 'admin'},
        {'action': 'settle', 'run_id': built['run']['id']})
    assert status == 200, body
    assert SealedBook('remittance_run')[built['run']['id']]['status'] == rem.STATUS_SETTLED


def test_a_stale_refresh_cannot_follow_a_settle(db_mode, monkeypatch):
    """Create reads the run, then refreshes it. Settle must not fit in between."""
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    built = _build(period_id='2032-03')
    run_id = built['run']['id']
    entered, settled_first = threading.Event(), []
    real_record = trust_mod.record_movement

    def slow_adjust(**kwargs):
        if kwargs.get('ref_type') == 'remittance_refresh':
            entered.set()
            # Give the settle every chance to run while the refresh is half done.
            settler.join(1.0)
            settled_first.append(not settler.is_alive())
        return real_record(**kwargs)

    def settle():
        try:
            entered.wait(30)
            results.append(rem.settle_remittance_run(
                run_id, actor='accountant', role='accountant', books=_green_books()))
        finally:
            from database import get_session_factory
            get_session_factory().remove()

    results = []
    settler = threading.Thread(target=settle)
    monkeypatch.setattr(trust_mod, 'record_movement', slow_adjust)
    settler.start()
    policies, ledger, claims = _inputs('2032-03')
    ledger.append({'id': 'TX-DUR-LATE', 'type': 'premium_payment', 'amount': 40.0,
                   'timestamp': '2032-03-25T12:00:00Z', 'customer_id': 'CUST-DUR',
                   'metadata': {'policy_id': 'POL-DUR-A'}})
    refreshed = rem.build_and_create(
        binder_id=BINDER, period_id='2032-03', policies=policies,
        ledger_transactions=ledger, claims=claims, actor='accountant')
    settler.join(60)
    monkeypatch.setattr(trust_mod, 'record_movement', real_record)

    assert refreshed.get('refreshed') is True
    assert settled_first == [False], 'the settle ran inside the refresh'
    assert results and results[0]['ok'] is True
    stored = SealedBook('remittance_run')[run_id]
    # The settle came after the whole refresh, so it paid the refreshed amount.
    assert stored['status'] == rem.STATUS_SETTLED
    assert stored['amount'] == pytest.approx(refreshed['run']['amount'])
    balance = trust_mod.trust_balance(binder_id=BINDER)
    assert balance['balance'] == pytest.approx(0.0)
