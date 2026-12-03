"""U9 / AE5 — sealed bordereaux + remittance settle via Money Gate."""

from __future__ import annotations

import pytest

from services.erp.integrity_scorecard import compute_integrity_scorecard
from services.jobs import bordereaux_job
from services.mga import bordereaux as brd
from services.mga import cession as ces
from services.mga import remittance as rem
from services.mga import trust as trust_mod


@pytest.fixture(autouse=True)
def _reset():
    brd.reset_bordereaux_state()
    rem.reset_remittance_state()
    trust_mod.reset_trust_state()
    ces.reset_cession_state()
    yield
    brd.reset_bordereaux_state()
    rem.reset_remittance_state()
    trust_mod.reset_trust_state()
    ces.reset_cession_state()


def _green_books():
    return {
        'unified': {'integrity': {'ok': True, 'failed': []}},
        'reconcile': {'discrepancies': []},
    }


def _red_books():
    return {
        'unified': {
            'integrity': {
                'ok': False,
                'failed': ['claims_counted_once'],
            }
        },
        'reconcile': {'discrepancies': []},
    }


def _fixture_binder(*, binder_id: str = brd.DEFAULT_BINDER_ID, period_id: str = '2026-11'):
    """Two policies on binder B with $100 + $50 premium cash in period M."""
    policies = {
        'POL-U9-A': {
            'id': 'POL-U9-A',
            'binder_id': binder_id,
            'customer_id': 'CUST-U9',
            'kernel_pin': {
                'risk_premium_annual': 700.0,
                'savings_premium_annual': 200.0,
                'underwriting_fee_annual': 100.0,
                'annual_premium': 1000.0,
            },
            'annual_premium': 1000.0,
            'risk_premium_annual': 700.0,
            'savings_premium_annual': 200.0,
            'underwriting_fee_annual': 100.0,
        },
        'POL-U9-B': {
            'id': 'POL-U9-B',
            'binder_id': binder_id,
            'customer_id': 'CUST-U9',
            'annual_premium': 500.0,
            # No pin → whole premium is risk (writer rule).
        },
        'POL-OTHER': {
            'id': 'POL-OTHER',
            'binder_id': 'OTHER-BINDER',
            'customer_id': 'CUST-X',
            'annual_premium': 999.0,
        },
    }
    ledger = [
        {
            'id': 'TX-U9-1',
            'type': 'premium_payment',
            'amount': 100.0,
            'timestamp': '2026-11-10T12:00:00Z',
            'customer_id': 'CUST-U9',
            'metadata': {'policy_id': 'POL-U9-A'},
        },
        {
            'id': 'TX-U9-2',
            'type': 'bill_payment',
            'amount': 50.0,
            'timestamp': '2026-11-20T09:00:00Z',
            'customer_id': 'CUST-U9',
            'metadata': {'policy_id': 'POL-U9-B'},
        },
        {
            'id': 'TX-OTHER',
            'type': 'premium_payment',
            'amount': 999.0,
            'timestamp': '2026-11-15T00:00:00Z',
            'customer_id': 'CUST-X',
            'metadata': {'policy_id': 'POL-OTHER'},
        },
        {
            'id': 'TX-OUT',
            'type': 'premium_payment',
            'amount': 40.0,
            'timestamp': '2026-10-31T23:00:00Z',
            'customer_id': 'CUST-U9',
            'metadata': {'policy_id': 'POL-U9-A'},
        },
    ]
    claims = {
        'CLM-U9-1': {
            'id': 'CLM-U9-1',
            'policy_id': 'POL-U9-A',
            'status': 'paid',
            'amount_paid': 25.0,
            'paid_at': '2026-11-18',
        },
    }
    return policies, ledger, claims, period_id, binder_id


def test_ae5_bordereau_ties_premium_cash_to_the_cent():
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    pack = brd.build_bordereau(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
        actor='test',
    )
    assert pack['ae5_ok'] is True
    assert pack['premium_cash'] == 150.0
    assert pack['claims_paid'] == 25.0
    premium_lines = [r for r in pack['lines'] if r.get('kind') == 'premium']
    assert abs(sum(r['amount'] for r in premium_lines) - pack['premium_cash']) < 0.005
    check = brd.verify_bordereau(pack)
    assert check['ok'] is True
    # Carrier payable is risk cash only (KTD5 — never expense weights).
    assert pack['carrier_payable'] == pytest.approx(pack['streams']['risk'])
    assert 'POL-OTHER' not in pack['policy_ids']
    assert set(pack['policy_ids']) == {'POL-U9-A', 'POL-U9-B'}


def test_tampered_bordereau_fails_verify():
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    pack = brd.build_bordereau(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
    )
    bad = dict(pack)
    bad['premium_cash'] = float(pack['premium_cash']) + 1.0
    assert brd.verify_bordereau(bad)['ok'] is False
    bad2 = dict(pack)
    bad2['bordereau_sha256'] = '0' * 64
    assert brd.verify_bordereau(bad2)['ok'] is False


def test_create_and_settle_remittance_green(monkeypatch):
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    built = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
        actor='accountant',
    )
    assert built['ok'] is True
    run = built['run']
    assert run['status'] == rem.STATUS_PAYABLE
    assert run['amount'] == pytest.approx(built['bordereau']['carrier_payable'])

    settled = rem.settle_remittance_run(
        run['id'],
        actor='accountant',
        role='accountant',
        books=_green_books(),
    )
    assert settled['ok'] is True
    assert settled['run']['status'] == rem.STATUS_SETTLED
    again = rem.settle_remittance_run(
        run['id'],
        actor='accountant',
        role='accountant',
        books=_green_books(),
    )
    assert again.get('already_settled') is True


def test_settle_refuses_when_books_red(monkeypatch):
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    built = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
    )
    with pytest.raises(rem.RemittanceError) as raised:
        rem.settle_remittance_run(
            built['run']['id'],
            actor='accountant',
            role='accountant',
            books=_red_books(),
        )
    assert raised.value.message == 'money_gate_refused'
    body = raised.value.as_response()
    assert 'claims_counted_once' in body.get('failed_checks', [])
    # Run stays payable.
    assert rem.get_remittance_run(built['run']['id'])['status'] == rem.STATUS_PAYABLE


def test_create_refuses_tampered_bordereau():
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    pack = brd.build_bordereau(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
    )
    pack['bordereau_sha256'] = 'deadbeef'
    with pytest.raises(rem.RemittanceError) as raised:
        rem.create_remittance_run(bordereau=pack)
    assert raised.value.message == 'bordereau_not_intact'


def test_bordereaux_job_run_once():
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    result = bordereaux_job.run_once(
        binder_id=binder_id,
        period_id=period_id,
        create_remittance=True,
        actor='job',
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
    )
    assert result['ok'] is True
    assert result['bordereau']['ae5_ok'] is True
    assert result['run']['status'] == rem.STATUS_PAYABLE


def test_expense_weights_never_drive_payable():
    """KTD5: carrier payable is kernel risk cash, not analytical weights."""
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    pack = brd.build_bordereau(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
    )
    assert pack['carrier_payable'] == pytest.approx(pack['streams']['risk'])
    # A 30% "carrier share" analytical carve of premium must not equal payable.
    assert pack['carrier_payable'] != pytest.approx(pack['premium_cash'] * 0.30)
    assert pack['carrier_payable'] <= pack['premium_cash'] + 1e-9


def test_rebuild_does_not_duplicate_payable():
    """Same binder/period rebuild keeps one remittance run (Bugbot high)."""
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    first = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
        actor='a',
    )
    second = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
        actor='b',
    )
    assert first['run']['id'] == second['run']['id']
    assert second.get('already') is True or second['run']['id'] == first['run']['id']
    assert len(rem.list_remittance_runs(binder_id=binder_id, period_id=period_id)) == 1
    assert first['bordereau']['bordereau_sha256'] == second['bordereau']['bordereau_sha256']


def test_undated_claims_are_withheld_from_every_period():
    policies, ledger, _claims, _period, binder_id = _fixture_binder()
    undated = {
        'CLM-UNDATED': {
            'id': 'CLM-UNDATED',
            'policy_id': 'POL-U9-A',
            'status': 'paid',
            'amount_paid': 99.0,
            # no paid_at / closed_at / updated_at / created_at
        },
    }
    nov = brd.build_bordereau(
        binder_id=binder_id,
        period_id='2026-11',
        policies=policies,
        ledger_transactions=ledger,
        claims=undated,
    )
    dec = brd.build_bordereau(
        binder_id=binder_id,
        period_id='2026-12',
        policies=policies,
        ledger_transactions=[],
        claims=undated,
    )
    assert nov['claims_paid'] == 0.0
    assert dec['claims_paid'] == 0.0
    assert not any(r.get('claim_id') == 'CLM-UNDATED' for r in nov['lines'])
    assert not any(r.get('claim_id') == 'CLM-UNDATED' for r in dec['lines'])


def test_settled_run_blocks_second_payable():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    try:
        policies, ledger, claims, period_id, binder_id = _fixture_binder()
        built = rem.build_and_create(
            binder_id=binder_id,
            period_id=period_id,
            policies=policies,
            ledger_transactions=ledger,
            claims=claims,
        )
        rem.settle_remittance_run(
            built['run']['id'],
            actor='accountant',
            role='accountant',
            books=_green_books(),
        )
        again = rem.build_and_create(
            binder_id=binder_id,
            period_id=period_id,
            policies=policies,
            ledger_transactions=ledger,
            claims=claims,
        )
        assert again.get('already_settled') is True or again['run']['status'] == rem.STATUS_SETTLED
        assert len(rem.list_remittance_runs(binder_id=binder_id, period_id=period_id)) == 1
    finally:
        monkeypatch.undo()


def test_rebuild_after_settle_keeps_remitted_cash(monkeypatch):
    """Post-settle rebuild must not replace the remitted AE5 seal (Bugbot high)."""
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    built = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
    )
    remitted = float(built['bordereau']['carrier_payable'])
    remitted_sha = built['bordereau']['bordereau_sha256']
    rem.settle_remittance_run(
        built['run']['id'],
        actor='accountant',
        role='accountant',
        books=_green_books(),
    )
    # Extra premium after settle.
    more_ledger = list(ledger) + [{
        'id': 'TX-U9-LATE',
        'type': 'premium_payment',
        'amount': 200.0,
        'timestamp': '2026-11-28T12:00:00Z',
        'customer_id': 'CUST-U9',
        'metadata': {'policy_id': 'POL-U9-B'},
    }]
    again = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=more_ledger,
        claims=claims,
    )
    assert again.get('already_settled') is True
    assert again['run']['status'] == rem.STATUS_SETTLED
    assert float(again['run']['amount']) == remitted
    assert again['bordereau']['bordereau_sha256'] == remitted_sha
    assert float(again['bordereau']['carrier_payable']) == remitted
    board = brd.build_bordereau(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=more_ledger,
        claims=claims,
    )
    assert board['bordereau_sha256'] == remitted_sha
    assert float(board['carrier_payable']) == remitted


def test_payable_refresh_mirrors_ledger_event(monkeypatch):
    events = []

    class _Ledger:
        def append_event(self, **kwargs):
            events.append(kwargs)
            return {'ok': True}

    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: _Ledger())
    policies, ledger, claims, period_id, binder_id = _fixture_binder()
    first = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger,
        claims=claims,
        actor='a',
    )
    richer = list(ledger) + [{
        'id': 'TX-U9-MORE',
        'type': 'premium_payment',
        'amount': 25.0,
        'timestamp': '2026-11-25T12:00:00Z',
        'customer_id': 'CUST-U9',
        'metadata': {'policy_id': 'POL-U9-A'},
    }]
    second = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=richer,
        claims=claims,
        actor='b',
    )
    assert second.get('refreshed') is True
    assert second['run']['id'] == first['run']['id']
    assert float(second['run']['amount']) > float(first['run']['amount'])
    types = [e.get('event_type') for e in events]
    assert rem.EVENT_CREATED in types
    assert rem.EVENT_REFRESHED in types
    refreshed = [e for e in events if e.get('event_type') == rem.EVENT_REFRESHED]
    assert refreshed[0]['entry_id'].startswith(second['run']['id'] + ':refreshed:')


def test_scorecard_u9_landed_on_this_checkout():
    report = compute_integrity_scorecard()
    by_id = {u['unit_id']: u for u in report['units']}
    assert by_id['U9']['status'] == 'landed', by_id['U9']
    # U9 durability gate green; U10/U11 still partial → claimed 82.
    assert report['claimed_score'] == 82
    assert float(report['progress_score']) >= 82.0


def test_settled_run_restored_from_ledger_after_memory_clear(monkeypatch):
    """Restart must refuse a second settle for the same binder/period (#807)."""
    monkeypatch.setenv('PHINS_MONEY_GATE', '1')
    monkeypatch.setenv('PHINS_BOOKS_TIED_REQUIRE', '0')

    class _FakeLedger:
        def __init__(self):
            self.transaction_ledger = {}

        def append_event(self, **kwargs):
            entry_id = str(kwargs.get('entry_id') or f'evt-{len(self.transaction_ledger)}')
            payload = kwargs.pop('payload', None) or {}
            row = dict(payload) if isinstance(payload, dict) else {}
            row.update(kwargs)
            row['entry_id'] = entry_id
            row['type'] = kwargs.get('event_type') or row.get('type')
            row['event_type'] = kwargs.get('event_type') or row.get('event_type')
            self.transaction_ledger[entry_id] = row
            return row

    ledger = _FakeLedger()
    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: ledger)
    policies, cash_ledger, claims, period_id, binder_id = _fixture_binder()
    built = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=cash_ledger,
        claims=claims,
        actor='accountant',
    )
    settled = rem.settle_remittance_run(
        built['run']['id'],
        actor='accountant',
        role='accountant',
        books=_green_books(),
    )
    assert settled['ok'] is True
    run_id = settled['run']['id']
    remitted = float(settled['run']['amount'])
    remitted_sha = settled['run']['bordereau_sha256']

    # Simulate process restart: remittance + bordereaux memory gone; ledger stays.
    rem.reset_remittance_state()
    brd.reset_bordereaux_state()
    trust_mod.reset_trust_state()
    ces.reset_cession_state()
    assert rem.get_remittance_run(run_id) is not None
    assert rem.get_remittance_run(run_id)['status'] == rem.STATUS_SETTLED
    assert rem.get_remittance_run(run_id).get('restored_from_ledger') is True

    again = rem.build_and_create(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=cash_ledger,
        claims=claims,
        actor='accountant',
    )
    assert again.get('already_settled') is True
    assert again['run']['id'] == run_id
    assert float(again['run']['amount']) == remitted
    assert again['bordereau']['bordereau_sha256'] == remitted_sha

    settle_again = rem.settle_remittance_run(
        run_id,
        actor='accountant',
        role='accountant',
        books=_green_books(),
    )
    assert settle_again.get('already_settled') is True
    settle_events = [
        e for e in ledger.transaction_ledger.values()
        if e.get('event_type') == rem.EVENT_SETTLED
    ]
    assert len(settle_events) == 1


def test_db_settled_entry_uses_run_id_not_capped_scan(monkeypatch):
    """Binder/period restore must look up by deterministic run id (Bugbot)."""
    binder_id = brd.DEFAULT_BINDER_ID
    period_id = '2026-11'
    run_id = rem._run_id(binder_id, period_id)
    seen = {}

    class _Query:
        def filter(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def limit(self, n):
            seen['limit'] = n
            return self

        def all(self):
            return []

    class _Session:
        def query(self, model):
            seen['model'] = model
            return _Query()

    class _Repo:
        session = _Session()

        def get_by_entity_event(self, *args, **kwargs):
            seen['soft_helper'] = True
            raise AssertionError('soft get_by_entity_event must not be used')

        def get_by_event_types(self, event_types, limit=200):
            seen['scanned'] = True
            raise AssertionError('capped event-type scan must not be used')

    class _DB:
        platform_ledger = _Repo()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Ledger:
        def _database_enabled(self):
            return True

        def _get_db_manager_factory(self):
            return lambda: _DB()

    real_query = rem._query_settled_ledger_rows

    def _capture_query(repo, lookup_id):
        seen['entity_id'] = lookup_id
        return real_query(repo, lookup_id)

    monkeypatch.setattr(rem, '_query_settled_ledger_rows', _capture_query)
    out = rem._db_settled_entry(
        binder_id=binder_id,
        period_id=period_id,
        ledger=_Ledger(),
    )
    assert out is None
    assert seen.get('entity_id') == run_id
    assert seen.get('limit') == 1
    assert 'scanned' not in seen
    assert 'soft_helper' not in seen


def test_db_settled_entry_fail_closed_on_db_error(monkeypatch):
    """Durable outage must refuse create/settle restore, not look unsettled.

    Includes the Bugbot case where the soft repository helper would swallow
    the error as ``[]`` — remittance restore must query in a way that raises.
    """

    class _SoftSwallowRepo:
        """Mirrors ``get_by_entity_event``: errors become an empty list."""

        def get_by_entity_event(self, entity_id, event_type, limit=1):
            return []  # would defeat fail-closed if used

        @property
        def session(self):
            raise RuntimeError('db down')

    class _DB:
        platform_ledger = _SoftSwallowRepo()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Ledger:
        def _database_enabled(self):
            return True

        def _get_db_manager_factory(self):
            return lambda: _DB()

    with pytest.raises(rem.RemittanceError) as exc:
        rem._db_settled_entry(
            run_id='REM-TEST',
            ledger=_Ledger(),
            fail_closed=True,
        )
    assert exc.value.message == 'ledger_restore_failed'

    # Soft path (list/get) still returns None and does not raise.
    assert rem._db_settled_entry(
        run_id='REM-TEST',
        ledger=_Ledger(),
        fail_closed=False,
    ) is None


def test_restore_flattens_nested_payload_then_falls_back_to_db(monkeypatch):
    """Nested in-memory settle payload must rebuild; else durable DB is used."""
    binder_id = brd.DEFAULT_BINDER_ID
    period_id = '2026-11'
    run_id = rem._run_id(binder_id, period_id)

    class _MemLedger:
        def __init__(self):
            # Nested payload only — top-level lacks binder_id/period_id.
            self.transaction_ledger = {
                f'{run_id}:settled': {
                    'event_type': rem.EVENT_SETTLED,
                    'entity_id': run_id,
                    'payload': {
                        'run_id': run_id,
                        'binder_id': binder_id,
                        'period_id': period_id,
                        'status': rem.STATUS_SETTLED,
                        'amount': 42.0,
                        'currency': 'USD',
                        'bordereau_id': 'BRD-NEST',
                        'bordereau_sha256': 'abc',
                    },
                }
            }

    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: _MemLedger())
    monkeypatch.setattr(
        rem, '_db_settled_entry',
        lambda **kwargs: (_ for _ in ()).throw(AssertionError('DB unused when flatten works')),
    )
    restored = rem._restore_settled_run_from_ledger(run_id=run_id)
    assert restored is not None
    assert restored['status'] == rem.STATUS_SETTLED
    assert restored['binder_id'] == binder_id
    assert float(restored['amount']) == 42.0

    rem.reset_remittance_state()

    class _BrokenMem:
        transaction_ledger = {
            f'{run_id}:settled': {
                'event_type': rem.EVENT_SETTLED,
                'entity_id': run_id,
                # No flattenable binder/period → rebuild fails.
                'payload': {'status': rem.STATUS_SETTLED},
            }
        }

    db_hit = {'called': False}

    def _db_ok(**kwargs):
        db_hit['called'] = True
        return {
            'event_type': rem.EVENT_SETTLED,
            'entity_id': run_id,
            'run_id': run_id,
            'binder_id': binder_id,
            'period_id': period_id,
            'status': rem.STATUS_SETTLED,
            'amount': 99.0,
            'currency': 'USD',
            'bordereau_id': 'BRD-DB',
            'bordereau_sha256': 'dbsha',
        }

    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: _BrokenMem())
    monkeypatch.setattr(rem, '_db_settled_entry', _db_ok)
    from_db = rem._restore_settled_run_from_ledger(run_id=run_id)
    assert db_hit['called'] is True
    assert from_db is not None
    assert float(from_db['amount']) == 99.0
    assert from_db.get('restored_from_ledger') is True


def test_get_remittance_run_upgrades_stale_payable_from_ledger(monkeypatch):
    """Peer lag: local payable must not mask a settled seal on the ledger."""
    binder_id = brd.DEFAULT_BINDER_ID
    period_id = '2026-11'
    run_id = rem._run_id(binder_id, period_id)
    with rem._LOCK:
        rem._RUNS[run_id] = {
            'id': run_id,
            'status': rem.STATUS_PAYABLE,
            'binder_id': binder_id,
            'period_id': period_id,
            'amount': 10.0,
            'currency': 'USD',
        }

    class _Ledger:
        transaction_ledger = {
            f'{run_id}:settled': {
                'event_type': rem.EVENT_SETTLED,
                'entity_id': run_id,
                'run_id': run_id,
                'binder_id': binder_id,
                'period_id': period_id,
                'status': rem.STATUS_SETTLED,
                'amount': 10.0,
                'currency': 'USD',
                'bordereau_id': 'BRD-PEER',
                'bordereau_sha256': 'peer',
            }
        }

    monkeypatch.setattr(rem, '_resolve_platform_ledger', lambda: _Ledger())
    got = rem.get_remittance_run(run_id)
    assert got is not None
    assert got['status'] == rem.STATUS_SETTLED
    assert got.get('restored_from_ledger') is True
