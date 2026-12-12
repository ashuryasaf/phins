"""The four payout operations, each as one database transaction.

A claim payment, a bill paid from the health wallet, a wallet-withdrawal
release and an agent commission settle each store everything they write
together or store nothing: the sealed wallet, balance-sheet and NFT rows, the
platform-ledger row, and the record the operation closes. When the
transaction is not stored the books in memory are as they were, the caller is
told so (503), and the operation can be repeated.

Stored state is read on a connection of its own, so a row counts only when
it is committed. The claim and the bill are checked as stored records only
when the portal itself runs on the database; with the in-memory portal they
are plain dicts that no transaction covers.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import services.hydrated_store as hs
import web_portal.server as portal
from database.repositories.fiduciary_repository import BALANCE_SHEET_ID
from services import agent_ecosystem_service as agents
from services import wallet_withdrawal_service as withdrawals
from services.erp import unit_of_work as uow
from services.erp.unit_of_work import UnitOfWorkError, current_unit, money_uow
from services.fiduciary import store as fid_store
from services.fiduciary.store import wait_for_ledger_saves
from services.platform_event_ledger_service import PlatformEventLedgerService
from tests.test_fiduciary_unit_books import _FailingCommit, _execute, _purge, _query, _row, _seal, _stored
from tests.test_wallet_withdrawal import CUSTOMER as WDR_CUSTOMER
from tests.test_wallet_withdrawal import _after_window, _filed
from tests.test_wallet_withdrawal import books as withdrawal_books  # noqa: F401  (fixture)

RESERVE = 100000.0


def _portal_on_database():
    return bool(getattr(portal, 'USE_DATABASE', False) and getattr(portal, 'database_enabled', False))


def _refuse_commit(monkeypatch, label):
    """The transaction of ``label`` is not stored; every other one is."""
    real_commit = uow._commit

    def failing(unit):
        if unit.label == label:
            unit.transaction = _FailingCommit(unit.transaction)
        return real_commit(unit)

    monkeypatch.setattr(uow, '_commit', failing)


def _ledger_rows():
    return {row[0] for row in _query('SELECT id FROM platform_ledger_entries')}


def _http(method, path, token=None, body=None):
    base = os.environ.get('TEST_BASE_URL', 'http://127.0.0.1:8000')
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    data = json.dumps(body or {}).encode('utf-8') if method == 'POST' else None
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read().decode('utf-8') or '{}')
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode('utf-8') or '{}')


@pytest.fixture
def db_mode(monkeypatch):
    from database import init_database
    init_database()
    monkeypatch.setattr(hs, 'db_mode_enabled', lambda: True)
    monkeypatch.setenv('PHINS_FIDUCIARY_MODE', 'dual')
    # A payout asks for its save on another thread. One left running by an
    # earlier test would write its rows after the purge.
    assert wait_for_ledger_saves()
    _purge()
    sheet_before = copy.deepcopy(dict(portal.PHINS_BALANCE_SHEET))
    portal.initialize_balance_sheet()
    portal.PHINS_BALANCE_SHEET['claims_reserve'] = RESERVE
    yield
    assert current_unit() is None
    assert wait_for_ledger_saves()
    dict.clear(portal.PHINS_BALANCE_SHEET)
    dict.update(portal.PHINS_BALANCE_SHEET, sheet_before)
    _purge()


@pytest.fixture
def admin(db_mode):
    token = f'phins_payout-{uuid.uuid4().hex[:8]}'
    portal.SESSIONS[token] = portal._stamp_session_payload(
        {'username': 'admin', 'role': 'admin', 'expires': '2099-01-01T00:00:00'})
    init_set = getattr(portal, '_TEST_PORTS_INITIALIZED', None)
    if isinstance(init_set, set):
        init_set.add(int(os.environ.get('TEST_PORT', '8000')))
    yield token
    portal.SESSIONS.pop(token, None)


def _names():
    tag = uuid.uuid4().hex[:8].upper()
    return f'CUST-PU-{tag}', f'POL-PU-{tag}', f'CLM-PU-{tag}', f'BILL-PU-{tag}'


def _seed(customer_id, policy_id):
    portal.CUSTOMERS[customer_id] = {
        'id': customer_id, 'name': 'Payout Unit', 'email': f'{customer_id.lower()}@example.test',
    }
    portal.POLICIES[policy_id] = {
        'id': policy_id, 'customer_id': customer_id, 'type': 'health', 'status': 'active',
        'coverage_amount': 50000, 'monthly_premium': 50, 'annual_premium': 600,
    }


def _claim(customer_id, policy_id, claim_id, amount=250.0):
    _seed(customer_id, policy_id)
    portal.CLAIMS[claim_id] = {
        'id': claim_id, 'customer_id': customer_id, 'policy_id': policy_id, 'type': 'Medical',
        'claimed_amount': amount, 'approved_amount': amount, 'status': 'approved',
    }


def _books(customer_id):
    """What a payout may change, as the process holds it."""
    wallet = portal.HEALTH_WALLETS.get(customer_id)
    return {
        'sheet': copy.deepcopy(dict(portal.PHINS_BALANCE_SHEET)),
        'wallet': copy.deepcopy(dict(wallet)) if isinstance(wallet, dict) else None,
        'tokens': sorted(portal.NFT_LEDGER),
        'ledger': sorted(portal.TRANSACTION_LEDGER),
    }


def _accounting_entries(claim_id):
    from accounting_engine import get_accounting_engine
    return [
        entry for entry in get_accounting_engine().ledger_entries
        if str(getattr(entry, 'reference_no', '') or '') == claim_id
    ]


def _baselines(*labels):
    return {label: dict(fid_store._FIDUCIARY_BASELINE.get(label) or {}) for label in labels}


def _as_a_process_that_did_not_store_them(baselines):
    """Put this process's baselines back, so its rows are ones another process stored."""
    for label, checksums in baselines.items():
        fid_store._FIDUCIARY_BASELINE[label] = dict(checksums)


# --------------------------------------------------------------------------
# Claim payment
# --------------------------------------------------------------------------
def test_a_claim_payment_stores_the_reserve_the_wallet_and_the_tokens_together(db_mode):
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    marked = []
    rows_before = _ledger_rows()

    result = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert result['success'] is True, result
    assert marked == [result]
    assert portal.HEALTH_WALLETS[customer_id]['balance'] == 250.0
    assert portal.PHINS_BALANCE_SHEET['claims_reserve'] == RESERVE - 250.0

    wallet_row = _stored('health_wallets', customer_id)
    assert wallet_row['balance'] == 250.0
    assert [tx['claim_id'] for tx in wallet_row['transactions']] == [claim_id]
    sheet_row = _stored('balance_sheet', BALANCE_SHEET_ID)
    assert sheet_row['claims_reserve'] == RESERVE - 250.0
    # The sheet keeps the payments of earlier tests in this process.
    assert [tx['claim_id'] for tx in sheet_row['transactions']
            if tx.get('category') == 'claims_paid' and tx.get('claim_id') == claim_id] == [claim_id]

    customer_tx = result['customer_tx']
    token_row = _stored('nft_ledger', customer_tx['nft_token_id'])
    assert token_row is not None and token_row['transaction_id'] == customer_tx['id']
    # The row carries what was written on the token after it was minted.
    assert token_row['ledger_entry_hash'] == customer_tx['entry_hash']
    assert _stored('nft_ledger', result['balance_sheet_tx']['nft_token_id']) is not None
    assert portal.TRANSACTION_LEDGER[customer_tx['id']]['entry_hash'] == customer_tx['entry_hash']
    if _portal_on_database():
        assert customer_tx['id'] in _ledger_rows() - rows_before
    assert len(_accounting_entries(claim_id)) == 1


def test_a_claim_payment_that_is_not_stored_moves_no_book_and_can_be_repeated(db_mode, monkeypatch):
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    before = _books(customer_id)
    rows_before = _ledger_rows()
    marked = []

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'claim_payout')
        result = portal.process_claim_payment_to_wallet(
            claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert result['success'] is False
    assert result['error'] == 'money_unit_failed' and result['unit_failed'] is True
    assert result['claim_id'] == claim_id
    assert _books(customer_id) == before
    assert customer_id not in portal.HEALTH_WALLETS
    assert _stored('health_wallets', customer_id) is None
    assert _stored('balance_sheet', BALANCE_SHEET_ID) is None
    assert _query('SELECT COUNT(*) FROM nft_ledger_entries') == [(0,)]
    assert _ledger_rows() == rows_before
    assert _accounting_entries(claim_id) == []

    again = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert again['success'] is True, again
    assert portal.HEALTH_WALLETS[customer_id]['balance'] == 250.0
    assert _stored('health_wallets', customer_id)['balance'] == 250.0
    assert _stored('balance_sheet', BALANCE_SHEET_ID)['claims_reserve'] == RESERVE - 250.0
    assert len(_accounting_entries(claim_id)) == 1


def test_a_failure_while_marking_the_claim_paid_takes_the_cash_back(db_mode):
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    before = _books(customer_id)

    def cannot_mark(result):
        raise RuntimeError('the claim row cannot be written')

    with pytest.raises(RuntimeError, match='cannot be written'):
        portal.process_claim_payment_to_wallet(
            claim_id, customer_id, 250.0, 'tester', mark_paid=cannot_mark)

    assert _books(customer_id) == before
    assert _stored('health_wallets', customer_id) is None
    assert _accounting_entries(claim_id) == []


def test_a_claim_whose_cash_moved_before_is_marked_paid_and_not_paid_again(db_mode):
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    first = portal.process_claim_payment_to_wallet(claim_id, customer_id, 250.0, 'tester')
    assert first['success'] is True, first
    marked = []

    second = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert second['success'] is True and second['already_posted'] is True
    assert marked == [second]
    assert portal._claim_payment_references(second) == {
        'payment_reference': first['payment_reference'],
        'balance_sheet_tx_id': first['balance_sheet_tx']['tx_id'],
        'customer_tx_id': first['customer_tx']['id'],
        'nft_token_id': first['customer_tx']['nft_token_id'],
    }
    assert portal.HEALTH_WALLETS[customer_id]['balance'] == 250.0
    assert portal.PHINS_BALANCE_SHEET['claims_reserve'] == RESERVE - 250.0
    assert _stored('health_wallets', customer_id)['balance'] == 250.0


def test_a_claim_another_process_has_paid_is_marked_paid_and_not_paid_again(db_mode):
    """This process still holds the wallet and the sheet as they were before the payment."""
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    portal.HEALTH_WALLETS[customer_id] = {
        'customer_id': customer_id, 'balance': 0.0, 'monthly_deposit': 0.0,
        'transactions': [], 'created_at': 'start',
    }
    _seal('health_wallets', customer_id, portal.HEALTH_WALLETS[customer_id])
    _seal('balance_sheet', BALANCE_SHEET_ID, dict(portal.PHINS_BALANCE_SHEET))
    held_wallet = copy.deepcopy(dict(portal.HEALTH_WALLETS[customer_id]))
    held_sheet = copy.deepcopy(dict(portal.PHINS_BALANCE_SHEET))
    baselines = _baselines('health_wallets', 'balance_sheet')

    first = portal.process_claim_payment_to_wallet(claim_id, customer_id, 250.0, 'tester')
    assert first['success'] is True, first
    assert wait_for_ledger_saves()
    paid_wallet = _row('health_wallets', customer_id)
    paid_sheet = _row('balance_sheet', BALANCE_SHEET_ID)
    assert paid_wallet[0]['balance'] == 250.0
    assert paid_sheet[0]['claims_reserve'] == RESERVE - 250.0

    wallet = dict.__getitem__(portal.HEALTH_WALLETS, customer_id)
    wallet.clear()
    wallet.update(held_wallet)
    dict.clear(portal.PHINS_BALANCE_SHEET)
    dict.update(portal.PHINS_BALANCE_SHEET, held_sheet)
    _as_a_process_that_did_not_store_them(baselines)
    marked = []

    second = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert second['success'] is True, second
    assert second['already_posted'] is True
    assert second['balance_sheet_tx'] is None and second['customer_tx'] is None
    assert second['new_wallet_balance'] == 250.0
    assert marked == [second]
    assert portal._claim_payment_references(second) == {
        'payment_reference': first['payment_reference'],
        'balance_sheet_tx_id': first['balance_sheet_tx']['tx_id'],
        'customer_tx_id': first['customer_tx']['id'],
        'nft_token_id': first['customer_tx']['nft_token_id'],
    }
    assert wait_for_ledger_saves()
    assert _row('health_wallets', customer_id) == paid_wallet
    assert _row('balance_sheet', BALANCE_SHEET_ID) == paid_sheet
    assert len(_accounting_entries(claim_id)) == 1


def _gate_refuses(monkeypatch):
    from services.erp import money_gate

    def refuse(operation, **_kwargs):
        raise money_gate.MoneyGateError(money_gate.MoneyGateVerdict(
            ok=False, failed_checks=['claims_counted_once'], digest='red', operation=operation))

    monkeypatch.setattr(money_gate, 'authorize_money_move', refuse)


def _a_claim_another_process_has_paid():
    """A paid claim, with this process holding its books as they were before the payment."""
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    portal.HEALTH_WALLETS[customer_id] = {
        'customer_id': customer_id, 'balance': 0.0, 'monthly_deposit': 0.0,
        'transactions': [], 'created_at': 'start',
    }
    _seal('health_wallets', customer_id, portal.HEALTH_WALLETS[customer_id])
    _seal('balance_sheet', BALANCE_SHEET_ID, dict(portal.PHINS_BALANCE_SHEET))
    held_wallet = copy.deepcopy(dict(portal.HEALTH_WALLETS[customer_id]))
    held_sheet = copy.deepcopy(dict(portal.PHINS_BALANCE_SHEET))
    baselines = _baselines('health_wallets', 'balance_sheet')

    first = portal.process_claim_payment_to_wallet(claim_id, customer_id, 250.0, 'tester')
    assert first['success'] is True, first
    assert wait_for_ledger_saves()
    paid_wallet = _row('health_wallets', customer_id)
    paid_sheet = _row('balance_sheet', BALANCE_SHEET_ID)

    wallet = dict.__getitem__(portal.HEALTH_WALLETS, customer_id)
    wallet.clear()
    wallet.update(held_wallet)
    dict.clear(portal.PHINS_BALANCE_SHEET)
    dict.update(portal.PHINS_BALANCE_SHEET, held_sheet)
    _as_a_process_that_did_not_store_them(baselines)
    return customer_id, claim_id, first, paid_wallet, paid_sheet


def test_a_claim_another_process_pays_while_this_one_is_paying_is_not_paid_twice(db_mode, monkeypatch):
    """The wallet row was stored with the claim on it after this unit read the wallet."""
    customer_id, claim_id, first, paid_wallet, paid_sheet = _a_claim_another_process_has_paid()
    # The stored books as they were before either process paid.
    held_wallet = copy.deepcopy(dict(dict.__getitem__(portal.HEALTH_WALLETS, customer_id)))
    held_sheet = copy.deepcopy(dict(portal.PHINS_BALANCE_SHEET))
    _seal('health_wallets', customer_id, held_wallet)
    _seal('balance_sheet', BALANCE_SHEET_ID, held_sheet)
    post_legs = portal._post_claim_legs

    def the_other_process_stores_first(*args, **kwargs):
        result = post_legs(*args, **kwargs)
        assert result['success'] is True and not result.get('already_posted'), result
        # Stored in this transaction: SQLite lets no other connection write during a unit.
        _seal('health_wallets', customer_id, paid_wallet[0], remember=False)
        _seal('balance_sheet', BALANCE_SHEET_ID, paid_sheet[0], remember=False)
        return result

    monkeypatch.setattr(portal, '_post_claim_legs', the_other_process_stores_first)

    second = portal.process_claim_payment_to_wallet(claim_id, customer_id, 250.0, 'tester')

    assert second['success'] is False, second
    assert second['error'] == 'money_unit_failed' and second['reason'] == 'conflict'
    assert wait_for_ledger_saves()
    assert _stored('health_wallets', customer_id) == held_wallet
    assert _stored('balance_sheet', BALANCE_SHEET_ID) == held_sheet
    assert dict.__getitem__(portal.HEALTH_WALLETS, customer_id) == held_wallet
    assert dict(portal.PHINS_BALANCE_SHEET) == held_sheet

    # Sent again once the other payment is stored: marked paid, posted once.
    monkeypatch.setattr(portal, '_post_claim_legs', post_legs)
    _seal('health_wallets', customer_id, paid_wallet[0], remember=False)
    _seal('balance_sheet', BALANCE_SHEET_ID, paid_sheet[0], remember=False)
    marked = []

    third = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert third['success'] is True and third['already_posted'] is True, third
    assert marked == [third]
    assert wait_for_ledger_saves()
    assert _row('health_wallets', customer_id) == paid_wallet
    assert _row('balance_sheet', BALANCE_SHEET_ID) == paid_sheet


def test_a_claim_another_process_has_paid_is_marked_paid_while_the_gate_is_closed(db_mode, monkeypatch):
    """The gate stops new cash; this claim's cash is already on the stored books."""
    customer_id, claim_id, first, paid_wallet, paid_sheet = _a_claim_another_process_has_paid()
    _gate_refuses(monkeypatch)
    marked = []

    second = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert second['success'] is True, second
    assert second['already_posted'] is True
    assert marked == [second]
    assert portal._claim_payment_references(second)['payment_reference'] == first['payment_reference']
    assert wait_for_ledger_saves()
    assert _row('health_wallets', customer_id) == paid_wallet
    assert _row('balance_sheet', BALANCE_SHEET_ID) == paid_sheet
    assert len(_accounting_entries(claim_id)) == 1


def test_a_paid_claim_that_cannot_be_marked_is_a_storage_failure_and_not_a_gate_refusal(db_mode, monkeypatch):
    customer_id, claim_id, _, paid_wallet, paid_sheet = _a_claim_another_process_has_paid()
    _gate_refuses(monkeypatch)

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'claim_payout.mark_paid')
        result = portal.process_claim_payment_to_wallet(
            claim_id, customer_id, 250.0, 'tester', mark_paid=lambda _result: None)

    assert result['success'] is False
    assert result['error'] == 'money_unit_failed' and result['unit_failed'] is True
    assert 'failed_checks' not in result

    marked = []
    again = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert again['success'] is True and again['already_posted'] is True
    assert marked == [again]
    assert wait_for_ledger_saves()
    assert _row('health_wallets', customer_id) == paid_wallet
    assert _row('balance_sheet', BALANCE_SHEET_ID) == paid_sheet


def test_a_claim_nobody_has_paid_is_still_refused_while_the_gate_is_closed(db_mode, monkeypatch):
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    before = _books(customer_id)
    _gate_refuses(monkeypatch)
    marked = []

    result = portal.process_claim_payment_to_wallet(
        claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

    assert result['success'] is False
    assert result['failed_checks'] == ['claims_counted_once'] and result['digest'] == 'red'
    assert marked == []
    assert _books(customer_id) == before
    assert _stored('health_wallets', customer_id) is None


def test_the_claims_route_answers_503_and_the_claim_stays_approved(admin, monkeypatch):
    customer_id, policy_id, claim_id, _ = _names()
    _claim(customer_id, policy_id, claim_id)
    before = _books(customer_id)

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'claim_payout')
        status, body = _http('POST', '/api/claims/pay', admin, {'id': claim_id})

    assert status == 503, body
    assert body['error'] == 'money_unit_failed' and body['operation'] == 'claim_payout'
    assert _books(customer_id) == before
    assert _stored('health_wallets', customer_id) is None
    if _portal_on_database():
        assert portal.CLAIMS[claim_id]['status'] == 'approved'
    else:
        # The in-memory claim is a plain dict the transaction does not cover.
        portal.CLAIMS[claim_id]['status'] = 'approved'

    status, body = _http('POST', '/api/claims/pay', admin, {'id': claim_id})

    assert status == 200, body
    claim = portal.CLAIMS[claim_id]
    assert claim['status'] == 'paid'
    assert claim['payment_reference'] and claim['customer_tx_id'] and claim['nft_token_id']
    assert _stored('health_wallets', customer_id)['balance'] == 250.0


def test_with_the_database_off_a_claim_payment_is_what_it_was(monkeypatch):
    if _portal_on_database():
        pytest.skip('the portal runs on the database')
    customer_id, policy_id, claim_id, _ = _names()
    sheet_before = copy.deepcopy(dict(portal.PHINS_BALANCE_SHEET))
    try:
        _claim(customer_id, policy_id, claim_id)
        portal.PHINS_BALANCE_SHEET['claims_reserve'] = RESERVE
        marked = []

        result = portal.process_claim_payment_to_wallet(
            claim_id, customer_id, 250.0, 'tester', mark_paid=marked.append)

        assert result['success'] is True and marked == [result]
        assert type(portal.HEALTH_WALLETS[customer_id]) is dict
        assert portal.HEALTH_WALLETS[customer_id]['balance'] == 250.0
        assert portal.PHINS_BALANCE_SHEET['claims_reserve'] == RESERVE - 250.0
        assert result['customer_tx']['id'] in portal.TRANSACTION_LEDGER
    finally:
        dict.clear(portal.PHINS_BALANCE_SHEET)
        dict.update(portal.PHINS_BALANCE_SHEET, sheet_before)


# --------------------------------------------------------------------------
# Bill paid from the health wallet
# --------------------------------------------------------------------------
def _bill(customer_id, policy_id, bill_id, amount=120.0, wallet=500.0):
    _seed(customer_id, policy_id)
    portal.BILLING[bill_id] = {
        'id': bill_id, 'policy_id': policy_id, 'customer_id': customer_id,
        'amount': amount, 'amount_due': amount, 'amount_paid': 0.0, 'status': 'outstanding',
    }
    portal.HEALTH_WALLETS[customer_id] = {
        'customer_id': customer_id, 'balance': wallet, 'monthly_deposit': 0, 'transactions': [],
    }


def test_a_bill_paid_from_the_wallet_stores_the_debit_with_the_premium(admin):
    customer_id, policy_id, _, bill_id = _names()
    _bill(customer_id, policy_id, bill_id)
    revenue_before = float(portal.PHINS_BALANCE_SHEET.get('total_revenue') or 0.0)

    status, body = _http('POST', '/api/billing/pay', admin, {
        'bill_id': bill_id, 'amount': 120.0, 'payment_method': 'health_wallet'})

    assert status == 200, body
    assert body['wallet_deduction']['new_balance'] == 380.0
    assert portal.HEALTH_WALLETS[customer_id]['balance'] == 380.0
    wallet_row = _stored('health_wallets', customer_id)
    assert wallet_row['balance'] == 380.0
    assert [tx['bill_id'] for tx in wallet_row['transactions']] == [bill_id]
    sheet_row = _stored('balance_sheet', BALANCE_SHEET_ID)
    assert round(float(sheet_row['total_revenue']) - revenue_before, 2) == 120.0
    assert _stored('nft_ledger', body['nft_token_id']) is not None
    assert portal.BILLING[bill_id]['status'] == 'paid'


def test_a_bill_payment_that_is_not_stored_answers_503_and_debits_nothing(admin, monkeypatch):
    customer_id, policy_id, _, bill_id = _names()
    _bill(customer_id, policy_id, bill_id)
    before = _books(customer_id)

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'billing.pay')
        status, body = _http('POST', '/api/billing/pay', admin, {
            'bill_id': bill_id, 'amount': 120.0, 'payment_method': 'health_wallet'})

    assert status == 503, body
    assert body['error'] == 'money_unit_failed' and body['operation'] == 'billing.pay'
    assert _books(customer_id) == before
    assert _stored('health_wallets', customer_id) is None
    assert _stored('balance_sheet', BALANCE_SHEET_ID) is None
    if _portal_on_database():
        bill = portal.BILLING[bill_id]
        assert bill['status'] == 'outstanding' and float(bill.get('amount_paid') or 0.0) == 0.0

    if not _portal_on_database():
        # The in-memory bill is a plain dict the transaction does not cover.
        portal.BILLING[bill_id].update({'amount_paid': 0.0, 'status': 'outstanding'})
    status, body = _http('POST', '/api/billing/pay', admin, {
        'bill_id': bill_id, 'amount': 120.0, 'payment_method': 'health_wallet'})

    assert status == 200, body
    assert portal.HEALTH_WALLETS[customer_id]['balance'] == 380.0
    assert _stored('health_wallets', customer_id)['balance'] == 380.0


def test_a_wallet_that_cannot_cover_the_bill_is_refused_and_nothing_is_stored(admin):
    customer_id, policy_id, _, bill_id = _names()
    _bill(customer_id, policy_id, bill_id, wallet=50.0)
    before = _books(customer_id)

    status, body = _http('POST', '/api/billing/pay', admin, {
        'bill_id': bill_id, 'amount': 120.0, 'payment_method': 'health_wallet'})

    assert status == 400, body
    assert body['error'] == 'Insufficient health wallet balance'
    assert _books(customer_id) == before
    assert _stored('health_wallets', customer_id) is None


def test_a_refused_bill_is_answered_once_when_its_transaction_cannot_be_stored(admin, monkeypatch):
    """The refusal is written after the unit is closed, so nothing can follow it."""
    customer_id, policy_id, _, bill_id = _names()
    _bill(customer_id, policy_id, bill_id, wallet=50.0)
    before = _books(customer_id)

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'billing.pay')
        status, body = _http('POST', '/api/billing/pay', admin, {
            'bill_id': bill_id, 'amount': 120.0, 'payment_method': 'health_wallet'})

    assert status == 400, body
    assert body == {
        'error': 'Insufficient health wallet balance',
        'wallet_balance': 50.0, 'amount_required': 120.0, 'shortfall': 70.0,
    }
    assert _books(customer_id) == before
    assert _stored('health_wallets', customer_id) is None


# --------------------------------------------------------------------------
# Wallet-withdrawal release
# --------------------------------------------------------------------------
def _payout_tokens(withdrawal_id):
    return [
        token for token in portal.NFT_LEDGER.values()
        if token.get('transaction_type') == 'wallet_withdrawal_paid'
        and (token.get('metadata') or {}).get('withdrawal_id') == withdrawal_id
    ]


def test_a_release_stores_the_closed_request_with_its_payout_token(db_mode, withdrawal_books, monkeypatch):
    withdrawal_id = _filed(400.0)
    _after_window(monkeypatch)

    paid = withdrawals.release(withdrawal_id, actor='acct', role='accountant', reference='WIRE-1')

    assert paid['status'] == 'paid_out' and paid['amount'] == 400.0
    stored = _stored('wallet_withdrawals', withdrawal_id)
    assert stored['status'] == 'paid_out'
    assert stored['payout']['reference'] == 'WIRE-1'
    tokens = _payout_tokens(withdrawal_id)
    assert [token['token_id'] for token in tokens] == [stored['payout']['nft_token_id']]
    assert _stored('nft_ledger', tokens[0]['token_id']) is not None
    assert portal.HEALTH_WALLETS[WDR_CUSTOMER]['balance'] == 600.0


def test_a_release_that_is_not_stored_leaves_the_request_held(db_mode, withdrawal_books, monkeypatch):
    withdrawal_id = _filed(400.0)
    _after_window(monkeypatch)
    portal.save_ledger_data()
    held = copy.deepcopy(dict(portal.WALLET_WITHDRAWALS[withdrawal_id]))
    stored_before = _stored('wallet_withdrawals', withdrawal_id)
    tokens_before = sorted(portal.NFT_LEDGER)
    ledger_before = sorted(portal.TRANSACTION_LEDGER)

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'wallet_withdrawal.release')
        with pytest.raises(UnitOfWorkError):
            withdrawals.release(withdrawal_id, actor='acct', role='accountant', reference='WIRE-2')

    assert portal.WALLET_WITHDRAWALS[withdrawal_id] == held
    assert held['status'] == 'held'
    assert _stored('wallet_withdrawals', withdrawal_id) == stored_before
    assert sorted(portal.NFT_LEDGER) == tokens_before
    assert sorted(portal.TRANSACTION_LEDGER) == ledger_before
    assert _payout_tokens(withdrawal_id) == []

    paid = withdrawals.release(withdrawal_id, actor='acct', role='accountant', reference='WIRE-2')

    assert paid['status'] == 'paid_out'
    assert _stored('wallet_withdrawals', withdrawal_id)['status'] == 'paid_out'
    assert len(_payout_tokens(withdrawal_id)) == 1


def test_a_release_another_process_has_paid_is_refused_as_not_held(db_mode, withdrawal_books, monkeypatch):
    """This process still holds the request as held; the stored one is paid out."""
    withdrawal_id = _filed(400.0)
    _after_window(monkeypatch)
    portal.save_ledger_data()
    held = copy.deepcopy(dict(portal.WALLET_WITHDRAWALS[withdrawal_id]))
    baselines = _baselines('wallet_withdrawals')

    paid = withdrawals.release(withdrawal_id, actor='acct', role='accountant', reference='WIRE-1')
    assert paid['status'] == 'paid_out'
    assert wait_for_ledger_saves()
    stored = _row('wallet_withdrawals', withdrawal_id)
    assert stored[0]['status'] == 'paid_out'

    record = dict.__getitem__(portal.WALLET_WITHDRAWALS, withdrawal_id)
    record.clear()
    record.update(held)
    _as_a_process_that_did_not_store_them(baselines)

    for _ in range(2):
        with pytest.raises(withdrawals.WithdrawalError) as refused:
            withdrawals.release(withdrawal_id, actor='acct2', role='accountant', reference='WIRE-2')
        assert refused.value.code == 'not_held' and refused.value.status == 409

    assert wait_for_ledger_saves()
    assert _row('wallet_withdrawals', withdrawal_id) == stored
    assert len(_payout_tokens(withdrawal_id)) == 1


def test_the_release_route_answers_503_when_the_release_is_not_stored(db_mode, withdrawal_books, monkeypatch):
    from web_portal import api_wallet_withdrawal as route

    withdrawal_id = _filed(400.0)
    _after_window(monkeypatch)
    session = {'username': 'accountant', 'role': 'accountant'}
    path = f'/api/admin/wallet-withdrawals/{withdrawal_id}/release'

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'wallet_withdrawal.release')
        status, body = route.dispatch_post(path, session, {'reference': 'WIRE-3'})

    assert status == 503
    assert body == {
        'error': 'money_unit_failed', 'reason': body['reason'],
        'operation': 'wallet_withdrawal.release',
    }
    assert portal.WALLET_WITHDRAWALS[withdrawal_id]['status'] == 'held'

    status, body = route.dispatch_post(path, session, {'reference': 'WIRE-3'})

    assert status == 200, body
    assert body['withdrawal']['status'] == 'paid_out'


# --------------------------------------------------------------------------
# Agent commission settle
# --------------------------------------------------------------------------
@pytest.fixture
def payout_run(db_mode, monkeypatch):
    """A calculated payout run for one agent, and a platform ledger that stores its rows."""
    monkeypatch.setattr(agents, '_db_enabled', lambda: True)
    agents.reset_agent_ecosystem()
    tag = uuid.uuid4().hex[:8]
    customer_id, policy_id = f'CUST-SET-{tag}', f'POL-SET-{tag}'
    agent = agents.create_agent(f'settle-{tag}', 'Settle Agent', default_rate=10, created_by='admin')
    _, invitation = agents.create_invitation(agent['id'], 'customer', proposed_rate=10)
    agents.approve_invitation(invitation['code'], 10, 'admin')
    assert agents.redeem_invitation(invitation['code'], 'customer', customer_id)[0]
    assert agents.recompute_commissions({policy_id: {
        'id': policy_id, 'customer_id': customer_id, 'annual_premium': 1000, 'status': 'active'}}) == 1
    run = agents.run_payouts(agent_id=agent['id'], created_by='admin')
    assert run['created'] == 1, run
    ledger = PlatformEventLedgerService({}, use_database=True)
    rows_before = _ledger_rows()
    yield run['payouts'][0], ledger
    for entry_id in _ledger_rows() - rows_before:
        _execute('DELETE FROM platform_ledger_entries WHERE id = :id', id=entry_id)
    agents.reset_agent_ecosystem()


def _stored_run(payout_id):
    from database.manager import DatabaseManager
    with DatabaseManager() as db:
        row = db.agent_payouts.get_by_id(payout_id)
        commissions = sorted(
            r.status for r in db.agent_commissions.list_by_agent(row.agent_id)
            if r.payout_id == payout_id)
        return row.status, row.platform_ledger_entry_id, commissions


def _run_in_memory(payout_id, *, refresh=False):
    """The run, its commissions and the ledger length as this process holds them.

    ``refresh`` first reloads the rows the way a settle does on entry, so the
    picture taken before a settle is the one the settle starts from. The
    picture taken after it is read without a reload: a reload would hide a
    record the settle failed to put back.
    """
    if refresh:
        with agents._LOCK:
            agents._hydrate_from_db(force=True)
    run = agents.PAYOUTS[payout_id]
    return (
        copy.deepcopy(run),
        [copy.deepcopy(agents.COMMISSIONS[cid]) for cid in run['commission_ids']],
        len(agents.COMMISSION_LEDGER),
    )


def test_a_settle_stores_the_anchor_with_the_run_and_its_commissions(payout_run):
    run, ledger = payout_run
    anchor = f"AGPAY-{run['id']}"

    ok, settled = agents.settle_payout(
        run['id'], settled_by='admin', external_payout_reference='WIRE-A', platform_ledger=ledger)

    assert ok and settled['status'] == 'settled'
    assert anchor in _ledger_rows() and anchor in ledger.transaction_ledger
    assert _stored_run(run['id']) == ('settled', anchor, ['paid'])
    assert agents.verify_ledger_integrity() is True


def test_a_settle_that_is_not_stored_leaves_no_anchor_and_a_calculated_run(payout_run, monkeypatch):
    run, ledger = payout_run
    anchor = f"AGPAY-{run['id']}"
    before = _run_in_memory(run['id'], refresh=True)

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'agent_commission.settle')
        with pytest.raises(UnitOfWorkError):
            agents.settle_payout(run['id'], settled_by='admin', platform_ledger=ledger)

    assert _run_in_memory(run['id']) == before
    assert before[0]['status'] == 'calculated'
    assert anchor not in _ledger_rows() and anchor not in ledger.transaction_ledger
    assert _stored_run(run['id']) == ('calculated', None, ['payable'])
    assert agents.verify_ledger_integrity() is True

    ok, settled = agents.settle_payout(run['id'], settled_by='admin', platform_ledger=ledger)

    assert ok and settled['status'] == 'settled'
    assert _stored_run(run['id']) == ('settled', anchor, ['paid'])


def test_a_settle_whose_rows_cannot_be_written_takes_its_anchor_back(payout_run, monkeypatch):
    run, ledger = payout_run
    anchor = f"AGPAY-{run['id']}"
    before = _run_in_memory(run['id'], refresh=True)

    with monkeypatch.context() as patch:
        patch.setattr(agents, '_persist_records', lambda items: False)
        ok, message = agents.settle_payout(run['id'], settled_by='admin', platform_ledger=ledger)

    assert ok is False and 'nothing was changed' in message
    assert _run_in_memory(run['id']) == before
    assert anchor not in _ledger_rows() and anchor not in ledger.transaction_ledger
    assert _stored_run(run['id']) == ('calculated', None, ['payable'])


def test_the_settle_route_answers_503_when_the_settle_is_not_stored(payout_run, monkeypatch):
    from web_portal import api_agent_ecosystem as route

    run, ledger = payout_run
    context = {'role': 'admin', 'username': 'admin', 'is_admin': True}
    sources = {'platform_ledger': ledger}

    with monkeypatch.context() as patch:
        _refuse_commit(patch, 'agent_commission.settle')
        status, body = route.handle_post(
            '/api/admin/agents/payouts/settle', {}, context, {'payout_id': run['id']}, sources)

    assert status == 503, body
    assert body['error'] == 'money_unit_failed' and body['operation'] == 'agent_commission.settle'
    assert agents.PAYOUTS[run['id']]['status'] == 'calculated'


# --------------------------------------------------------------------------
# Saving the ledger around a unit
# --------------------------------------------------------------------------
@pytest.fixture
def saves(monkeypatch):
    seen = []

    def gated(_periodic=False, *, force_db=False, gate=None):
        seen.append(threading.current_thread() is threading.main_thread())
        return True

    monkeypatch.setattr(portal, '_save_ledger_data_gated', gated)
    return seen


def test_a_save_asked_for_inside_a_unit_runs_once_after_it_is_stored(db_mode, saves):
    with money_uow(label='test'):
        assert portal.save_ledger_data() is True
        portal._save_ledger_data_async()
        assert portal.save_ledger_data() is True
        assert saves == []

    # One save, on this thread because a caller asked to wait for it.
    assert saves == [True]


def test_a_unit_that_is_not_stored_saves_nothing(db_mode, saves):
    with pytest.raises(RuntimeError, match='stop'):
        with money_uow(label='test'):
            portal.save_ledger_data()
            raise RuntimeError('stop')

    assert saves == []


def test_a_save_does_not_freeze_the_books_while_a_unit_is_open(db_mode, saves, monkeypatch):
    monkeypatch.setenv('PHINS_MONEY_UOW_WAIT_SECONDS', '0.2')
    opened, finish = threading.Event(), threading.Event()

    def hold_a_unit():
        with money_uow(label='test'):
            opened.set()
            finish.wait(10)

    holder = threading.Thread(target=hold_a_unit)
    holder.start()
    try:
        assert opened.wait(10)
        assert portal.save_ledger_data() is False
        assert saves == []
    finally:
        finish.set()
        holder.join(10)

    assert portal.save_ledger_data() is True
    assert saves == [True]
