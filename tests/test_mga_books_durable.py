"""The MGA books survive a restart and refuse a row that cannot be trusted.

With the database on, a remittance run, a bordereau, a trust movement, a bank
import, a treaty, a cession entry and a premium-tax accrual are each one
checksummed row. A second book object over the same table stands for a
restarted process or a peer instance: nothing is held in the process, so it
sees exactly what was written.
"""

from __future__ import annotations

import re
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
    AGENT_ID, BookIntegrityError, BookUnavailableError, SealedBook,
)

BINDER = 'BINDER-DURABLE'
PERIOD = '2031-03'


def _rows(kind=None):
    from database.manager import DatabaseManager
    from database.models import AgentArtifact
    with DatabaseManager() as db:
        query = db.agent_artifacts.session.query(AgentArtifact).filter(
            AgentArtifact.agent_id == AGENT_ID)
        if kind:
            query = query.filter(AgentArtifact.kind == kind)
        return {row.id: (row.payload_json, row.checksum) for row in query.all()}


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
            'movements': trust_mod.list_movements(binder_id=binder),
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
    with pytest.raises(Exception) as raised:
        rem.settle_remittance_run(
            built['run']['id'], actor='accountant', role='accountant', books=_green_books())
    assert 'trust' in str(raised.value) or isinstance(raised.value, BookIntegrityError)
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
