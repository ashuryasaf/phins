"""Batched reads answer exactly what the one-row-at-a-time reads answered.

A staff list endpoint used to look each row's customer or policy up one
statement at a time. These tests hold the batch to the same rows, the same
freshness and the same failure handling, and hold the sealed fiduciary flush
to the same seal and compare-and-swap decisions.
"""

from __future__ import annotations

import hashlib
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

import database
from database import get_db_session, get_engine, init_database
from database.data_access import DatabaseDict, fetch_many
from database.fiduciary_models import HealthWallet
from database.manager import DatabaseManager
from database.repositories.base import BaseRepository
from database.repositories.fiduciary_repository import canonical_payload


@contextmanager
def _statements():
    """Collect the SQL the engine runs inside the block."""
    seen = []
    engine = get_engine()

    def _record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, 'before_cursor_execute', _record)
    try:
        yield seen
    finally:
        event.remove(engine, 'before_cursor_execute', _record)


def _selects(statements, table):
    return [s for s in statements if s.lstrip().upper().startswith('SELECT') and table in s]


@pytest.fixture
def customers():
    init_database()
    store = DatabaseDict('customers')
    tag = uuid.uuid4().hex[:8].upper()
    ids = [f'CUST-BATCH-{tag}-{i}' for i in range(6)]
    now = datetime.now(timezone.utc).isoformat()
    for index, cid in enumerate(ids):
        store[cid] = {
            'id': cid,
            'name': f'Batch Reader {index}',
            'email': f'batch-{tag.lower()}-{index}@example.invalid',
            'created_date': now,
        }
    yield store, ids
    for cid in ids:
        try:
            del store[cid]
        except Exception:
            pass


def test_repository_batch_returns_the_rows_get_by_id_returns(customers):
    _, ids = customers
    with DatabaseManager() as db:
        with _statements() as seen:
            rows = db.customers.get_many_by_id(ids + ['CUST-BATCH-ABSENT', None, ids[0]])
        assert len(_selects(seen, 'customers')) == 1
        assert sorted(r.id for r in rows) == sorted(ids)
        for row in rows:
            assert row.to_dict() == db.customers.get_by_id(row.id).to_dict()


def test_repository_batch_is_chunked_and_empty_input_reads_nothing(customers):
    _, ids = customers
    with DatabaseManager() as db:
        with _statements() as seen:
            rows = db.customers.get_many_by_id(ids, chunk_size=4)
        assert len(_selects(seen, 'customers')) == 2
        assert sorted(r.id for r in rows) == sorted(ids)
        with _statements() as seen:
            assert db.customers.get_many_by_id([None]) == []
        assert seen == []


def test_repository_with_its_own_lookup_is_not_bypassed(customers):
    """A repository that redefines ``get_by_id`` answers the batch itself."""
    _, ids = customers
    from database.repositories.customer_repository import CustomerRepository

    class _OwnLookup(CustomerRepository):
        asked = []

        def get_by_id(self, id_value):
            self.asked.append(id_value)
            return super().get_by_id(id_value)

    with DatabaseManager() as db:
        repo = _OwnLookup(db.customers.session)
        with _statements() as seen:
            rows = repo.get_many_by_id([ids[0], 'CUST-BATCH-ABSENT', ids[1]])
        assert _OwnLookup.asked == [ids[0], 'CUST-BATCH-ABSENT', ids[1]]
        assert [r.id for r in rows] == [ids[0], ids[1]]
        assert not [s for s in seen if ' IN ' in s.upper()]


def test_store_without_a_batch_repository_reads_key_by_key():
    init_database()
    store = DatabaseDict('customers')

    class _NoBatch:
        def get_by_id(self, key):
            return None

    store._get_repository = lambda db: _NoBatch()
    assert store.get_many(['CUST-BATCH-ABSENT']) == {}


def test_store_batch_equals_reading_each_key(customers):
    store, ids = customers
    with _statements() as seen:
        many = store.get_many(ids + ['CUST-BATCH-ABSENT', None, ids[2], ['unhashable']])
    assert len(_selects(seen, 'customers')) == 1
    assert sorted(many) == sorted(ids)
    for cid in ids:
        assert many[cid] == dict(store[cid])
    assert store.get_many([]) == {}
    assert store.get_many([None]) == {}


def test_store_batch_reads_the_database_not_the_bulk_cache(customers):
    store, ids = customers
    list(store.items())  # warm the bulk cache
    with DatabaseManager() as db:
        row = db.customers.get_by_id(ids[0])
        row.name = 'Renamed Behind The Cache'
        db.customers.session.commit()
    assert store.get_many([ids[0]])[ids[0]]['name'] == 'Renamed Behind The Cache'


def test_store_batch_rows_do_not_write_back(customers):
    store, ids = customers
    row = store.get_many([ids[1]])[ids[1]]
    row['name'] = 'Edited Copy'
    assert store[ids[1]]['name'] == 'Batch Reader 1'


def test_store_batch_failure_reads_key_by_key(customers, monkeypatch):
    store, ids = customers
    expected = {cid: dict(store[cid]) for cid in ids}

    def _boom(self, id_values, chunk_size=500):
        raise RuntimeError('batch read is down')

    monkeypatch.setattr(BaseRepository, 'get_many_by_id', _boom)
    assert store.get_many(ids + ['CUST-BATCH-ABSENT']) == expected


def test_store_batch_uses_the_store_key_for_users_and_sessions():
    init_database()
    users = DatabaseDict('users')
    name = f'batch-user-{uuid.uuid4().hex[:8]}'
    users[name] = {
        'username': name,
        'password_hash': 'x' * 16,
        'password_salt': 'y' * 16,
        'role': 'customer',
        'name': 'Batch User',
    }
    try:
        many = users.get_many([name, 'batch-user-absent'])
        assert list(many) == [name]
        assert many[name] == dict(users[name])
    finally:
        del users[name]


def test_fetch_many_on_a_plain_dict_matches_the_loop_it_replaced():
    store = {'A': {'n': 1}, 'B': {'n': 2}, 'EMPTY': {}, 'NONE': None}
    found = fetch_many(store, ['A', 'B', 'A', None, 'MISSING', 'EMPTY', 'NONE', ['unhashable']])
    assert found == {'A': {'n': 1}, 'B': {'n': 2}, 'EMPTY': {}}
    assert found['A'] is store['A']
    assert fetch_many({}, ['A']) == {}
    assert fetch_many(None, ['A']) == {}


def test_fetch_many_prefers_the_store_batch():
    class Batching(dict):
        def __init__(self):
            super().__init__(A={'n': 1})
            self.single_reads = 0

        def get(self, key, default=None):
            self.single_reads += 1
            return super().get(key, default)

        def get_many(self, keys):
            return {k: dict.get(self, k) for k in keys if dict.get(self, k) is not None}

    store = Batching()
    assert fetch_many(store, ['A', 'B']) == {'A': {'n': 1}}
    assert store.single_reads == 0


def test_new_session_does_not_run_a_probe_statement():
    init_database()
    with _statements() as seen:
        session = get_db_session()
        try:
            assert session.connection() is not None
        finally:
            session.close()
    assert [s for s in seen if s.strip().upper() == 'SELECT 1'] == []


def test_new_session_still_retries_a_dead_connection(monkeypatch):
    """The liveness test moved to the connection checkout; the retry did not."""
    init_database()
    resets = []
    real_factory = database.get_session_factory
    attempts = {'n': 0}

    class _DeadOnce:
        def __init__(self, session):
            self._session = session

        def connection(self, *args, **kwargs):
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise OperationalError('checkout', {}, Exception('server closed the connection'))
            return self._session.connection(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._session, name)

    monkeypatch.setattr(database, 'get_session_factory', lambda *a, **k: (lambda: _DeadOnce(real_factory()())))
    monkeypatch.setattr(database, 'reset_connection', lambda: resets.append(1))
    session = get_db_session(max_retries=3, retry_delay=0)
    try:
        assert attempts['n'] == 2
        assert resets == [1]
    finally:
        session.close()


def test_new_session_gives_up_after_the_retries(monkeypatch):
    init_database()

    class _Dead:
        def connection(self, *args, **kwargs):
            raise OperationalError('checkout', {}, Exception('database is unreachable'))

    monkeypatch.setattr(database, 'get_session_factory', lambda *a, **k: (lambda: _Dead()))
    monkeypatch.setattr(database, 'reset_connection', lambda: None)
    with pytest.raises(OperationalError):
        get_db_session(max_retries=2, retry_delay=0)


# ── sealed fiduciary flush ────────────────────────────────────────────────


@pytest.fixture
def wallets():
    init_database()
    tag = uuid.uuid4().hex[:8].upper()
    ids = [f'CUST-SEAL-{tag}-{i}' for i in range(8)]
    book = {cid: {'customer_id': cid, 'balance': 100.0 + i, 'transactions': []} for i, cid in enumerate(ids)}
    db = DatabaseManager()
    result = db.health_wallets.replace_mapping(book)
    assert result['written'] == len(ids) and result['withheld'] == 0
    db.close()
    yield ids, book
    db = DatabaseManager()
    try:
        db.health_wallets.session.query(HealthWallet).filter(HealthWallet.id.in_(ids)).delete(
            synchronize_session=False
        )
        db.health_wallets.session.commit()
    finally:
        db.close()


def _digest(payload):
    return canonical_payload(payload)[1]


def test_unchanged_flush_reads_the_book_in_one_statement(wallets):
    ids, book = wallets
    db = DatabaseManager()
    try:
        with _statements() as seen:
            result = db.health_wallets.replace_mapping(book)
        assert result['written'] == len(ids)
        assert result['withheld'] == 0 and result['errors'] == 0
        assert len(_selects(seen, 'health_wallets')) == 1
        assert [s for s in seen if s.lstrip().upper().startswith(('UPDATE', 'INSERT'))] == []
    finally:
        db.close()


def test_changed_row_is_read_again_before_the_compare_and_swap(wallets):
    ids, book = wallets
    expected = {cid: _digest(book[cid]) for cid in ids}
    changed = dict(book)
    changed[ids[3]] = {**book[ids[3]], 'balance': 999.0}
    db = DatabaseManager()
    try:
        with _statements() as seen:
            result = db.health_wallets.replace_mapping(changed, expected_checksums=expected)
        assert result['written'] == len(ids) and result['withheld'] == 0
        # One batch read, one fresh read of the row that is written.
        assert len(_selects(seen, 'health_wallets')) == 2
        assert len([s for s in seen if s.lstrip().upper().startswith('UPDATE')]) == 1
        assert db.health_wallets.get_payload(ids[3])['balance'] == 999.0
        assert db.health_wallets.get_payload(ids[2]) == book[ids[2]]
    finally:
        db.close()


def test_broken_seal_in_a_batch_is_withheld_and_not_overwritten(wallets):
    ids, book = wallets
    db = DatabaseManager()
    try:
        row = db.health_wallets.session.get(HealthWallet, ids[1])
        row.checksum = '0' * 64
        db.health_wallets.session.commit()
    finally:
        db.close()

    changed = {cid: {**payload, 'balance': payload['balance'] + 1} for cid, payload in book.items()}
    expected = {cid: _digest(book[cid]) for cid in ids}
    db = DatabaseManager()
    try:
        result = db.health_wallets.replace_mapping(changed, expected_checksums=expected)
        assert result['withheld_ids'] == [ids[1]]
        assert sorted(result['written_ids']) == sorted(c for c in ids if c != ids[1])
        row = db.health_wallets.session.get(HealthWallet, ids[1])
        db.health_wallets.session.refresh(row)
        assert row.checksum == '0' * 64
        assert hashlib.sha256(row.payload_json.encode('utf-8')).hexdigest() == _digest(book[ids[1]])
    finally:
        db.close()


def test_peer_update_after_the_batch_read_is_not_reverted(wallets):
    """The row a peer changed between the batch read and the write is withheld."""
    ids, book = wallets
    expected = {cid: _digest(book[cid]) for cid in ids}
    mine = dict(book)
    mine[ids[4]] = {**book[ids[4]], 'balance': 1.0}
    peer_payload = {**book[ids[4]], 'balance': 777.0}

    db = DatabaseManager()
    repo = db.health_wallets
    real_preload = repo._preload

    def _preload_then_peer_writes(record_ids, chunk_size=500):
        rows = real_preload(record_ids, chunk_size)
        text, digest = canonical_payload(peer_payload)
        engine = get_engine()
        with engine.begin() as conn:
            conn.execute(
                HealthWallet.__table__.update()
                .where(HealthWallet.id == ids[4])
                .values(payload_json=text, checksum=digest)
            )
        return rows

    repo._preload = _preload_then_peer_writes
    try:
        result = repo.replace_mapping(mine, expected_checksums=expected)
        assert result['withheld_ids'] == [ids[4]]
        assert db.health_wallets.get_payload(ids[4])['balance'] == 777.0
    finally:
        db.close()


def test_row_tampered_after_the_batch_read_is_not_overwritten(wallets):
    ids, book = wallets
    expected = {cid: _digest(book[cid]) for cid in ids}
    mine = dict(book)
    mine[ids[5]] = {**book[ids[5]], 'balance': 2.0}

    db = DatabaseManager()
    repo = db.health_wallets
    real_preload = repo._preload

    def _preload_then_tamper(record_ids, chunk_size=500):
        rows = real_preload(record_ids, chunk_size)
        with get_engine().begin() as conn:
            conn.execute(
                HealthWallet.__table__.update()
                .where(HealthWallet.id == ids[5])
                .values(payload_json='{"balance": 1000000}')
            )
        return rows

    repo._preload = _preload_then_tamper
    try:
        result = repo.replace_mapping(mine, expected_checksums=expected)
        assert result['withheld_ids'] == [ids[5]]
        row = db.health_wallets.session.get(HealthWallet, ids[5])
        db.health_wallets.session.refresh(row)
        assert row.payload_json == '{"balance": 1000000}'
        assert db.health_wallets.get_payload(ids[5]) is None
    finally:
        db.close()


def test_row_removed_after_the_batch_read_is_written_again(wallets):
    """A row that is gone by the time it is written is inserted, not an error."""
    ids, book = wallets
    expected = {cid: _digest(book[cid]) for cid in ids}
    mine = dict(book)
    mine[ids[6]] = {**book[ids[6]], 'balance': 3.0}

    db = DatabaseManager()
    repo = db.health_wallets
    real_preload = repo._preload

    def _preload_then_peer_removes(record_ids, chunk_size=500):
        rows = real_preload(record_ids, chunk_size)
        with get_engine().begin() as conn:
            conn.execute(HealthWallet.__table__.delete().where(HealthWallet.id == ids[6]))
        return rows

    repo._preload = _preload_then_peer_removes
    try:
        result = repo.replace_mapping(mine, expected_checksums=expected)
        assert result['errors'] == 0 and result['withheld_ids'] == []
        assert ids[6] in result['written_ids']
    finally:
        db.close()

    db = DatabaseManager()
    try:
        assert db.health_wallets.get_payload(ids[6]) == mine[ids[6]]
        row = db.health_wallets.session.get(HealthWallet, ids[6])
        assert row.checksum == _digest(mine[ids[6]])
    finally:
        db.close()


def test_failed_batch_read_falls_back_to_row_by_row(wallets, monkeypatch):
    ids, book = wallets
    db = DatabaseManager()
    repo = db.health_wallets
    real_query = repo.session.query
    state = {'failed': False}

    def _query_fails_once(*args, **kwargs):
        if not state['failed']:
            state['failed'] = True
            raise OperationalError('preload', {}, Exception('connection reset'))
        return real_query(*args, **kwargs)

    monkeypatch.setattr(repo.session, 'query', _query_fails_once)
    try:
        result = repo.replace_mapping(book)
        assert result['written'] == len(ids) and result['errors'] == 0
        assert repo._batch_read_ids == set()
    finally:
        db.close()


def test_missing_ids_and_fill_missing_keep_their_answers(wallets):
    ids, book = wallets
    extra = f'{ids[0]}-NEW'
    asked = dict(book)
    asked[extra] = {'customer_id': extra, 'balance': 5.0, 'transactions': []}
    db = DatabaseManager()
    try:
        with _statements() as seen:
            assert db.health_wallets.missing_ids(asked) == [extra]
        # One batch read, then the one id that has no row.
        assert len(_selects(seen, 'health_wallets')) == 2
        counts = db.health_wallets.fill_missing_mapping(
            {**asked, ids[0]: {'customer_id': ids[0], 'balance': -1.0}}
        )
        assert counts == {'written': 1, 'withheld': 0, 'errors': 0, 'skipped': len(ids)}
        assert db.health_wallets.get_payload(ids[0]) == book[ids[0]]
        assert db.health_wallets.get_payload(extra)['balance'] == 5.0
    finally:
        db.health_wallets.session.query(HealthWallet).filter(HealthWallet.id == extra).delete(
            synchronize_session=False
        )
        db.health_wallets.session.commit()
        db.close()
