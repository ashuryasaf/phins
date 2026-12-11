"""Carrier remittance runs (ERP/MGA integrity U9).

A remittance run is created from a sealed bordereau (payable = carrier
risk cash). Settle authorizes through Money Gate ``remittance.settle``
(U4 refuse-if-books-red) then marks the run settled and mirrors a
platform-ledger event. Never reads analytical expense weights as cash.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Mapping, MutableMapping, Optional

from services.mga import bordereaux as brd
from services.mga.book_store import BOOK_ERRORS, BOOK_LOCK, SealedBook, book_unit

logger = logging.getLogger(__name__)

STATUS_PAYABLE = 'payable'
STATUS_SETTLED = 'settled'
STATUS_CANCELLED = 'cancelled'
EVENT_CREATED = 'mga.remittance_created'
EVENT_REFRESHED = 'mga.remittance_refreshed'
EVENT_SETTLED = 'mga.remittance_settled'
OP_SETTLE = 'remittance.settle'

_LOCK = BOOK_LOCK
_RUNS: MutableMapping[str, Dict[str, Any]] = SealedBook('remittance_run')

_CENT = Decimal('0.01')


class RemittanceError(Exception):
    """Raised when a remittance create/settle is refused."""

    def __init__(self, message: str, *, detail: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {}

    def as_response(self) -> Dict[str, Any]:
        body = {'error': self.message}
        body.update(self.detail)
        return body


def reset_remittance_state() -> None:
    with _LOCK:
        _RUNS.clear()


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _money(value: Any) -> Decimal:
    try:
        return Decimal(str(value or 0)).quantize(_CENT, rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal('0.00')


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str)


def _run_id(binder_id: str, period_id: str) -> str:
    """One remittance run identity per binder/period (never per rebuild)."""
    digest = hashlib.sha256(f'{binder_id}|{period_id}'.encode('utf-8')).hexdigest()[:12]
    return f'REM-{binder_id}-{period_id}-{digest}'


def _resolve_platform_ledger() -> Any:
    try:
        import sys
        portal = sys.modules.get('web_portal.server') or sys.modules.get('server')
        if portal is None:
            return None
        ledger = getattr(portal, 'platform_event_ledger', None)
        if ledger is None or not hasattr(ledger, 'append_event'):
            return None
        return ledger
    except Exception:
        return None


def _mirror(
    event_type: str,
    run: Mapping[str, Any],
    *,
    entry_suffix: Optional[str] = None,
) -> Dict[str, Any]:
    ledger = _resolve_platform_ledger()
    if ledger is None:
        return {'ok': True, 'skipped': True}
    suffix = entry_suffix or event_type.split('.')[-1]
    entry_id = str(run.get('id') or '') + ':' + suffix
    # Flattened onto the ledger row (like period-close packs) so a restart
    # can rebuild the settled run without inventing cash.
    payload: Dict[str, Any] = {
        'run_id': run.get('id'),
        'binder_id': run.get('binder_id'),
        'period_id': run.get('period_id'),
        'bordereau_id': run.get('bordereau_id'),
        'bordereau_sha256': run.get('bordereau_sha256'),
        'status': run.get('status'),
        'amount': run.get('amount'),
        'currency': run.get('currency'),
        'premium_cash': run.get('premium_cash'),
        'claims_paid': run.get('claims_paid'),
        'streams': run.get('streams') or {},
        'settled_at': run.get('settled_at'),
        'settled_by': run.get('settled_by'),
        'created_at': run.get('created_at'),
        'created_by': run.get('created_by'),
        'money_gate_digest': run.get('money_gate_digest'),
        'trust_movement_id': run.get('trust_movement_id'),
        'trust_release_id': run.get('trust_release_id'),
        'cession_entry_id': run.get('cession_entry_id'),
    }
    snap = run.get('bordereau_snapshot')
    if isinstance(snap, Mapping) and snap.get('bordereau_sha256'):
        payload['bordereau_snapshot'] = dict(snap)
    try:
        ledger.append_event(
            event_type=event_type,
            entity_type='remittance_run',
            entity_id=run.get('id'),
            actor=(
                run.get('settled_by')
                or run.get('updated_by')
                or run.get('created_by')
                or 'remittance'
            ),
            amount=float(_money(run.get('amount'))),
            payload=payload,
            entry_id=entry_id,
        )
        return {'ok': True, 'entry_id': entry_id}
    except Exception as exc:
        logger.exception('remittance ledger mirror failed event=%s run=%s', event_type, run.get('id'))
        return {'ok': False, 'reason': 'ledger_append_failed', 'error': str(exc)}


def _iter_platform_ledger_entries(ledger: Any) -> List[Dict[str, Any]]:
    store = getattr(ledger, 'transaction_ledger', None)
    if isinstance(store, dict):
        return [dict(v) for v in store.values() if isinstance(v, dict)]
    if hasattr(ledger, 'values') and callable(ledger.values):
        return [dict(v) for v in ledger.values() if isinstance(v, dict)]
    if isinstance(ledger, dict):
        return [dict(v) for v in ledger.values() if isinstance(v, dict)]
    return []


def _merge_ledger_record(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Flatten nested payload JSON the way PlatformEventLedgerService stores it."""
    payload = record.get('payload')
    if isinstance(payload, str) and payload.strip():
        try:
            parsed = json.loads(payload)
            payload = parsed if isinstance(parsed, dict) else {}
        except Exception:
            payload = {}
    merged = dict(payload) if isinstance(payload, dict) else {}
    for key, value in record.items():
        if key == 'payload':
            continue
        if key not in merged or merged.get(key) in (None, ''):
            merged[key] = value
    if isinstance(payload, dict):
        merged['payload'] = payload
    return merged


def _db_settled_entry(
    *,
    run_id: Optional[str] = None,
    binder_id: Optional[str] = None,
    period_id: Optional[str] = None,
    ledger: Any = None,
    fail_closed: bool = False,
) -> Optional[Dict[str, Any]]:
    """Newest durable ``mga.remittance_settled`` row (peer / restart).

    Always looks up by deterministic remittance ``entity_id`` (run id). When
    only binder/period are known, derive the run id via ``_run_id`` — never
    a capped event-type scan that can miss an older settle. When the durable
    ledger is enabled and the query fails, raise (fail closed) so create /
    settle cannot treat a transient outage as “never settled.”
    """
    ledger = ledger if ledger is not None else _resolve_platform_ledger()
    if ledger is None:
        return None
    lookup_id = str(run_id or '').strip()
    binder = str(binder_id or '').strip()
    period = str(period_id or '').strip()
    if not lookup_id and binder and period:
        lookup_id = _run_id(binder, period)
    if not lookup_id:
        return None
    enabled = getattr(ledger, '_database_enabled', None)
    factory = getattr(ledger, '_get_db_manager_factory', None)
    db_on = False
    try:
        if not callable(enabled) or not enabled() or not callable(factory):
            return None
        db_on = True
        maker = factory()
        if not callable(maker):
            return None
        with maker() as db:
            # Query the session directly. ``get_by_entity_event`` swallows
            # SQLAlchemy errors as ``[]``, which would look like “never
            # settled” and defeat fail-closed create/settle.
            rows = _query_settled_ledger_rows(db.platform_ledger, lookup_id)
            if not rows:
                return None
            record = rows[0].to_dict() if hasattr(rows[0], 'to_dict') else None
            if not isinstance(record, dict):
                return None
            merged = _merge_ledger_record(record)
            entity = str(merged.get('entity_id') or merged.get('run_id') or '')
            if entity and entity != lookup_id and str(merged.get('run_id') or '') != lookup_id:
                return None
            if binder and str(merged.get('binder_id') or '') not in ('', binder):
                return None
            if period and str(merged.get('period_id') or '') not in ('', period):
                return None
            return merged
    except RemittanceError:
        raise
    except Exception as exc:
        logger.exception(
            'remittance settle restore DB lookup failed run=%s binder=%s period=%s',
            lookup_id, binder or None, period or None,
        )
        if fail_closed and db_on:
            raise RemittanceError(
                'ledger_restore_failed',
                detail={
                    'run_id': lookup_id,
                    'binder_id': binder or None,
                    'period_id': period or None,
                    'error': str(exc),
                },
            ) from exc
        return None


def _query_settled_ledger_rows(repo: Any, lookup_id: str) -> List[Any]:
    """Newest ``mga.remittance_settled`` rows for ``lookup_id`` (raises on DB error)."""
    from database.models import PlatformLedgerEntry

    session = getattr(repo, 'session', None)
    if session is None:
        raise RuntimeError('platform_ledger_session_unavailable')
    return (
        session.query(PlatformLedgerEntry)
        .filter(
            PlatformLedgerEntry.entity_id == str(lookup_id),
            PlatformLedgerEntry.event_type == EVENT_SETTLED,
        )
        .order_by(PlatformLedgerEntry.sequence_no.desc())
        .limit(1)
        .all()
    )


def _run_from_settled_entry(entry: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    run_id = str(entry.get('run_id') or entry.get('entity_id') or '').strip()
    binder_id = str(entry.get('binder_id') or '').strip()
    period_id = str(entry.get('period_id') or '').strip()
    if not run_id or not binder_id or not period_id:
        return None
    if str(entry.get('status') or STATUS_SETTLED) not in (STATUS_SETTLED, ''):
        # Only restore settle events; created/refreshed alone do not block rebuild.
        if str(entry.get('event_type') or entry.get('type') or '') != EVENT_SETTLED:
            return None
    snap = entry.get('bordereau_snapshot')
    run = {
        'id': run_id,
        'status': STATUS_SETTLED,
        'binder_id': binder_id,
        'period_id': period_id,
        'bordereau_id': entry.get('bordereau_id'),
        'bordereau_sha256': entry.get('bordereau_sha256'),
        'amount': float(_money(entry.get('amount'))),
        'currency': str(entry.get('currency') or 'USD'),
        'created_at': entry.get('created_at') or entry.get('timestamp') or entry.get('recorded_at'),
        'created_by': entry.get('created_by') or entry.get('actor') or 'remittance',
        'settled_at': entry.get('settled_at') or entry.get('timestamp') or entry.get('recorded_at'),
        'settled_by': entry.get('settled_by') or entry.get('actor') or 'remittance',
        'premium_cash': entry.get('premium_cash'),
        'claims_paid': entry.get('claims_paid'),
        'streams': entry.get('streams') or {},
        'money_gate_digest': entry.get('money_gate_digest') or '',
        'trust_movement_id': entry.get('trust_movement_id'),
        'trust_release_id': entry.get('trust_release_id'),
        'cession_entry_id': entry.get('cession_entry_id'),
        'restored_from_ledger': True,
    }
    if isinstance(snap, Mapping) and snap.get('bordereau_sha256'):
        run['bordereau_snapshot'] = dict(snap)
        # Rehydrate the sealed board so AE5 verify / settle display survive restart.
        try:
            with brd._LOCK:
                bid = str(snap.get('id') or run.get('bordereau_id') or '')
                if bid and bid not in brd._STORE:
                    brd._STORE[bid] = dict(snap)
        except BOOK_ERRORS:
            raise
        except Exception:
            logger.exception('remittance restore: bordereau rehydrate failed run=%s', run_id)
    return run


def _restore_settled_run_from_ledger(
    *,
    run_id: Optional[str] = None,
    binder_id: Optional[str] = None,
    period_id: Optional[str] = None,
    fail_closed: bool = False,
) -> Optional[Dict[str, Any]]:
    """Rehydrate a settled remittance from the platform ledger after restart.

    Mirrors ``period_close._restore_hard_close_from_ledger``: prefer the
    in-process ledger (payload flattened), then the durable
    ``platform_ledger`` table when memory cannot rebuild a run. Only
    ``mga.remittance_settled`` events restore — a created/payable mirror
    alone must not invent a settled cash move. Create/settle pass
    ``fail_closed=True`` so a durable-ledger outage refuses rather than
    treating the settle as missing.
    """
    rid = str(run_id or '').strip() or None
    binder = str(binder_id or '').strip() or None
    period = str(period_id or '').strip() or None
    if not rid and not (binder and period):
        return None
    if not rid and binder and period:
        rid = _run_id(binder, period)
    # Fast path: already in process memory as settled.
    with _LOCK.reading:
        if rid and rid in _RUNS and _RUNS[rid].get('status') == STATUS_SETTLED:
            return dict(_RUNS[rid])
        if binder and period:
            for row in _RUNS.values():
                if (
                    row.get('binder_id') == binder
                    and row.get('period_id') == period
                    and row.get('status') == STATUS_SETTLED
                ):
                    return dict(row)

    ledger = _resolve_platform_ledger()
    latest: Optional[Dict[str, Any]] = None
    if ledger is not None:
        for entry in _iter_platform_ledger_entries(ledger):
            # Flatten nested payload the way PlatformEventLedgerService stores
            # it — a raw row may only carry binder/period inside payload.
            merged = _merge_ledger_record(entry)
            event_type = str(merged.get('event_type') or merged.get('type') or '')
            if event_type != EVENT_SETTLED:
                continue
            entity_id = str(merged.get('entity_id') or merged.get('run_id') or '')
            if rid and entity_id != rid and str(merged.get('run_id') or '') != rid:
                continue
            if binder and str(merged.get('binder_id') or '') not in ('', binder):
                continue
            if period and str(merged.get('period_id') or '') not in ('', period):
                continue
            latest = merged
    run = _run_from_settled_entry(latest) if latest is not None else None
    # Always fall through to the durable table when memory cannot rebuild —
    # nested-only rows or peer settles that never hit this process.
    if run is None:
        db_entry = _db_settled_entry(
            run_id=rid,
            binder_id=binder,
            period_id=period,
            ledger=ledger,
            fail_closed=fail_closed,
        )
        if db_entry is not None:
            latest = db_entry
            run = _run_from_settled_entry(latest)
    if run is None:
        return None
    with _LOCK:
        existing = _RUNS.get(run['id'])
        if existing is not None and existing.get('status') == STATUS_SETTLED:
            return dict(existing)
        _RUNS[run['id']] = run
        return dict(run)


def settled_run_for(binder_id: str, period_id: str) -> Optional[Dict[str, Any]]:
    """Return the settled remittance for binder/period, if any.

    Fail closed on durable-ledger outage: build/create must not treat a
    transient restore miss as a green light to seal a new bordereau.
    """
    restored = _restore_settled_run_from_ledger(
        binder_id=str(binder_id or ''),
        period_id=str(period_id or ''),
        fail_closed=True,
    )
    if restored is not None:
        return restored
    rows = list_remittance_runs(
        binder_id=str(binder_id or ''),
        period_id=str(period_id or ''),
        status=STATUS_SETTLED,
    )
    return dict(rows[0]) if rows else None


def bordereau_snapshot_from_run(run: Mapping[str, Any]) -> Dict[str, Any]:
    """Read-only board view for a settled run (keeps remitted cash visible)."""
    snap = run.get('bordereau_snapshot')
    if isinstance(snap, Mapping) and snap.get('bordereau_sha256'):
        return dict(snap)
    return {
        'id': run.get('bordereau_id'),
        'schema': brd.SCHEMA,
        'binder_id': run.get('binder_id'),
        'period_id': run.get('period_id'),
        'bordereau_sha256': run.get('bordereau_sha256'),
        'carrier_payable': run.get('amount'),
        'premium_cash': run.get('premium_cash'),
        'claims_paid': run.get('claims_paid'),
        'commission': 0.0,
        'streams': run.get('streams') or {},
        'currency': run.get('currency') or 'USD',
        'lines': [],
        'policy_ids': [],
        'settled_snapshot': True,
        'ae5_ok': True,
    }


def create_remittance_run(
    *,
    bordereau: Mapping[str, Any],
    actor: str = 'accountant',
) -> Dict[str, Any]:
    """Create a payable remittance run from a sealed bordereau (idempotent)."""
    check = brd.verify_bordereau(bordereau)
    if not check.get('ok'):
        raise RemittanceError(
            'bordereau_not_intact',
            detail={'ae5': check},
        )
    binder_id = str(bordereau.get('binder_id') or brd.DEFAULT_BINDER_ID)
    period_id = str(bordereau.get('period_id') or '')
    bordereau_id = str(bordereau.get('id') or '')
    if not period_id or not bordereau_id:
        raise RemittanceError('bordereau_incomplete')
    amount = _money(bordereau.get('carrier_payable'))
    run_id = _run_id(binder_id, period_id)
    # Refuse a second payable after restart when the settle seal is still on
    # the platform ledger (assessment finding #1 — double-settle). Fail closed
    # when the durable ledger is enabled but unreachable.
    prior_settled = _restore_settled_run_from_ledger(
        run_id=run_id,
        binder_id=binder_id,
        period_id=period_id,
        fail_closed=True,
    )
    if prior_settled is not None:
        return {'ok': True, 'already_settled': True, 'run': prior_settled}
    # The ledger row, the trust movement and the run are stored together.
    with book_unit('remittance.create'):
        existing = _RUNS.get(run_id)
        if existing is not None:
            if existing.get('status') == STATUS_SETTLED:
                return {'ok': True, 'already_settled': True, 'run': dict(existing)}
            if existing.get('status') == STATUS_CANCELLED:
                pass  # reopen a fresh payable below
            elif existing.get('status') == STATUS_PAYABLE:
                # Same sealed cash → idempotent. Changed cash → refresh the
                # single payable in place (never a second run for the period).
                if (
                    existing.get('bordereau_sha256') == bordereau.get('bordereau_sha256')
                    and float(_money(existing.get('amount'))) == float(amount)
                ):
                    return {'ok': True, 'already': True, 'run': dict(existing)}
                refreshed = dict(existing)
                prior_amount = refreshed.get('amount')
                prior_sha = refreshed.get('bordereau_sha256')
                refreshed['bordereau_id'] = bordereau_id
                refreshed['bordereau_sha256'] = bordereau.get('bordereau_sha256')
                refreshed['amount'] = float(amount)
                refreshed['premium_cash'] = bordereau.get('premium_cash')
                refreshed['claims_paid'] = bordereau.get('claims_paid')
                refreshed['streams'] = bordereau.get('streams') or {}
                refreshed['currency'] = str(bordereau.get('currency') or 'USD')
                refreshed['updated_at'] = _now_iso()
                refreshed['updated_by'] = actor
                sha = str(bordereau.get('bordereau_sha256') or '')[:12] or 'refresh'
                _LOCK.confirm()
                mirrored = _mirror(
                    EVENT_REFRESHED,
                    refreshed,
                    entry_suffix=f'refreshed:{sha}',
                )
                if not mirrored.get('ok'):
                    raise RemittanceError(
                        'ledger_append_failed',
                        detail={
                            'ledger': mirrored,
                            'prior_amount': prior_amount,
                            'prior_sha': prior_sha,
                        },
                    )
                # U10: adjust trust hold by the payable delta (never invent cash).
                delta = float(amount) - float(_money(prior_amount))
                if abs(delta) > 0.005:
                    try:
                        from services.mga import trust as trust_mod
                        adj = trust_mod.record_movement(
                            binder_id=binder_id,
                            period_id=period_id,
                            kind=trust_mod.KIND_ADJUSTMENT,
                            amount=abs(delta),
                            signed=+1 if delta > 0 else -1,
                            currency=str(bordereau.get('currency') or 'USD'),
                            ref_type='remittance_refresh',
                            ref_id=run_id,
                            actor=actor,
                            note='payable refresh trust delta',
                        )
                        refreshed['trust_adjust_id'] = (adj.get('movement') or {}).get('id')
                    except BOOK_ERRORS:
                        raise
                    except Exception as trust_exc:
                        raise RemittanceError(
                            'trust_adjust_failed',
                            detail={'error': str(trust_exc)},
                        ) from trust_exc
                _RUNS[run_id] = refreshed
                return {'ok': True, 'refreshed': True, 'run': dict(refreshed)}
            else:
                raise RemittanceError(
                    'remittance_not_payable',
                    detail={'status': existing.get('status')},
                )
        run = {
            'id': run_id,
            'status': STATUS_PAYABLE,
            'binder_id': binder_id,
            'period_id': period_id,
            'bordereau_id': bordereau_id,
            'bordereau_sha256': bordereau.get('bordereau_sha256'),
            'amount': float(amount),
            'currency': str(bordereau.get('currency') or 'USD'),
            'created_at': _now_iso(),
            'created_by': actor,
            'settled_at': None,
            'settled_by': None,
            'premium_cash': bordereau.get('premium_cash'),
            'claims_paid': bordereau.get('claims_paid'),
            'streams': bordereau.get('streams') or {},
        }
        _LOCK.confirm()
        mirrored = _mirror(EVENT_CREATED, run)
        if not mirrored.get('ok'):
            raise RemittanceError(
                'ledger_append_failed',
                detail={'ledger': mirrored},
            )
        # U10: hold carrier risk cash on the trust book pending settle.
        try:
            from services.mga import trust as trust_mod
            held = trust_mod.hold_premium_from_bordereau(bordereau, actor=actor)
            if not held.get('ok') and not held.get('already'):
                raise RemittanceError('trust_hold_failed', detail={'trust': held})
            run['trust_movement_id'] = (held.get('movement') or {}).get('id')
        except (RemittanceError,) + BOOK_ERRORS:
            raise
        except Exception as trust_exc:
            raise RemittanceError(
                'trust_hold_failed',
                detail={'error': str(trust_exc)},
            ) from trust_exc
        _RUNS[run_id] = run
        return {'ok': True, 'run': dict(run)}


def get_remittance_run(run_id: str) -> Optional[Dict[str, Any]]:
    """Return a remittance run, preferring a ledger-settled copy over stale payable.

    A peer may still hold ``payable`` in memory after another worker mirrored
    ``mga.remittance_settled``. Always consult the settle seal before returning
    a non-settled local row so API status and the cash seal agree.
    """
    rid = str(run_id or '').strip()
    with _LOCK.reading:
        row = _RUNS.get(rid)
        if row is not None and row.get('status') == STATUS_SETTLED:
            return dict(row)
    restored = _restore_settled_run_from_ledger(run_id=rid)
    if restored is not None:
        return restored
    with _LOCK.reading:
        row = _RUNS.get(rid)
        if row is not None:
            return dict(row)
    return None


def list_remittance_runs(
    *,
    binder_id: Optional[str] = None,
    period_id: Optional[str] = None,
    status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    # Best-effort restore for the requested binder/period so restart views
    # still show the settled run without a second settlement.
    if binder_id and period_id and (status is None or status == STATUS_SETTLED):
        try:
            _restore_settled_run_from_ledger(
                binder_id=str(binder_id), period_id=str(period_id),
            )
        except RemittanceError:
            logger.exception(
                'remittance list restore failed binder=%s period=%s',
                binder_id, period_id,
            )
    with _LOCK.reading:
        rows = [dict(v) for v in _RUNS.values()]
    if binder_id:
        rows = [r for r in rows if r.get('binder_id') == binder_id]
    if period_id:
        rows = [r for r in rows if r.get('period_id') == period_id]
    if status:
        rows = [r for r in rows if r.get('status') == status]
    return sorted(rows, key=lambda r: str(r.get('id') or ''))


def settle_remittance_run(
    run_id: str,
    *,
    actor: str = 'accountant',
    role: str = 'accountant',
    books: Optional[Mapping[str, Any]] = None,
    break_glass: bool = False,
    break_glass_reason: str = '',
    platform_ledger: Any = None,
) -> Dict[str, Any]:
    """Settle a payable remittance after Money Gate authorization (U4 / AE5)."""
    from services.erp.money_gate import MoneyGateError, authorize_money_move

    rid = str(run_id or '').strip()
    restored = _restore_settled_run_from_ledger(run_id=rid, fail_closed=True)
    if restored is not None:
        return {'ok': True, 'already_settled': True, 'run': restored}

    with _LOCK:
        run = _RUNS.get(rid)
        if run is None:
            raise RemittanceError('remittance_not_found')
        if run.get('status') == STATUS_SETTLED:
            return {'ok': True, 'already_settled': True, 'run': dict(run)}
        if run.get('status') != STATUS_PAYABLE:
            raise RemittanceError(
                'remittance_not_payable',
                detail={'status': run.get('status')},
            )
        # Re-verify the bordereau seal before cash moves.
        bordereau = brd.get_bordereau(str(run.get('bordereau_id') or ''))
        if bordereau is None:
            raise RemittanceError('bordereau_missing')
        check = brd.verify_bordereau(bordereau)
        if not check.get('ok'):
            raise RemittanceError('bordereau_not_intact', detail={'ae5': check})

    try:
        authorize_kwargs: Dict[str, Any] = {
            'books': books,
            'break_glass': break_glass,
            'break_glass_reason': break_glass_reason,
            'actor': actor,
            'role': role,
        }
        if platform_ledger is not None:
            authorize_kwargs['platform_ledger'] = platform_ledger
        verdict = authorize_money_move(OP_SETTLE, **authorize_kwargs)
    except MoneyGateError as gate_exc:
        raise RemittanceError(
            'money_gate_refused',
            detail=gate_exc.as_response() if hasattr(gate_exc, 'as_response') else {
                'error': 'money_gate_refused',
                'failed_checks': list(getattr(gate_exc, 'failed_checks', []) or []),
            },
        ) from gate_exc

    # The unit opens after the Money Gate: a break-glass event it appended is
    # kept even when the settle is not. The trust release, the cession, the
    # ledger seal and the settled run are stored together or not at all.
    with book_unit('remittance.settle'):
        run = _RUNS.get(str(run_id or '').strip())
        if run is None:
            raise RemittanceError('remittance_not_found')
        if run.get('status') == STATUS_SETTLED:
            return {'ok': True, 'already_settled': True, 'run': dict(run)}
        # Re-load the intact seal and freeze it on the run so a later rebuild
        # cannot erase the remitted AE5 cash picture.
        bordereau = brd.get_bordereau(str(run.get('bordereau_id') or ''))
        if bordereau is None:
            raise RemittanceError('bordereau_missing')
        check = brd.verify_bordereau(bordereau)
        if not check.get('ok'):
            raise RemittanceError('bordereau_not_intact', detail={'ae5': check})
        run = dict(run)
        run['status'] = STATUS_SETTLED
        run['settled_at'] = _now_iso()
        run['settled_by'] = actor
        run['money_gate_digest'] = getattr(verdict, 'digest', '') or ''
        run['bordereau_snapshot'] = dict(bordereau)
        run['bordereau_sha256'] = bordereau.get('bordereau_sha256')
        run['amount'] = float(_money(bordereau.get('carrier_payable')))
        run['premium_cash'] = bordereau.get('premium_cash')
        run['claims_paid'] = bordereau.get('claims_paid')
        run['streams'] = bordereau.get('streams') or {}
        # U10: release trust + post treaty cession before the settle lands.
        try:
            from services.mga import trust as trust_mod
            from services.mga import cession as cession_mod
            released = trust_mod.release_on_remittance(run, actor=actor)
            if not released.get('ok') and not released.get('already'):
                raise RemittanceError('trust_release_failed', detail={'trust': released})
            ceded = cession_mod.post_cession_from_bordereau(
                bordereau, actor=actor,
            )
            if not ceded.get('ok') and not ceded.get('already'):
                raise RemittanceError('cession_post_failed', detail={'cession': ceded})
            run['trust_release_id'] = (released.get('movement') or {}).get('id')
            run['cession_entry_id'] = (ceded.get('entry') or {}).get('id')
        except (RemittanceError,) + BOOK_ERRORS:
            raise
        except Exception as u10_exc:
            raise RemittanceError(
                'trust_or_cession_failed',
                detail={'error': str(u10_exc)},
            ) from u10_exc
        _LOCK.confirm()
        mirrored = _mirror(EVENT_SETTLED, run)
        if not mirrored.get('ok'):
            raise RemittanceError('ledger_append_failed', detail={'ledger': mirrored})
        _RUNS[run['id']] = run
        return {
            'ok': True,
            'run': dict(run),
            'money_gate': verdict.as_dict() if hasattr(verdict, 'as_dict') else {},
        }


def build_and_create(
    *,
    binder_id: str = brd.DEFAULT_BINDER_ID,
    period_id: str,
    policies: Optional[Mapping[str, Any]] = None,
    ledger_transactions: Optional[Any] = None,
    claims: Optional[Mapping[str, Any]] = None,
    billing: Optional[Mapping[str, Any]] = None,
    actor: str = 'accountant',
) -> Dict[str, Any]:
    """Build a sealed bordereau and open a payable remittance run."""
    settled = settled_run_for(binder_id, period_id)
    if settled is not None:
        board = brd.get_bordereau(str(settled.get('bordereau_id') or ''))
        if board is None:
            board = bordereau_snapshot_from_run(settled)
        return {
            'ok': True,
            'already_settled': True,
            'bordereau': board,
            'run': settled,
        }
    # The figures are worked out first; the transaction covers only the
    # writes, so the new seal and the run that points at it land together.
    sealed = brd.build_bordereau(
        binder_id=binder_id,
        period_id=period_id,
        policies=policies,
        ledger_transactions=ledger_transactions,
        claims=claims,
        billing=billing,
        actor=actor,
        store=False,
    )
    with book_unit('remittance.build'):
        bordereau = brd.store_bordereau(sealed)
        if bordereau.get('ae5_ok') is False:
            # The seal was not stored; a run must not point at it.
            raise RemittanceError('bordereau_not_stored', detail={'ae5': bordereau.get('ae5')})
        created = create_remittance_run(bordereau=bordereau, actor=actor)
    return {
        'ok': True,
        'bordereau': bordereau,
        'run': created.get('run'),
        'already': created.get('already'),
        'already_settled': created.get('already_settled'),
        'refreshed': created.get('refreshed'),
    }


__all__ = [
    'EVENT_CREATED',
    'EVENT_REFRESHED',
    'EVENT_SETTLED',
    'OP_SETTLE',
    'RemittanceError',
    'STATUS_CANCELLED',
    'STATUS_PAYABLE',
    'STATUS_SETTLED',
    'bordereau_snapshot_from_run',
    'build_and_create',
    'create_remittance_run',
    'get_remittance_run',
    'list_remittance_runs',
    'reset_remittance_state',
    'settle_remittance_run',
    'settled_run_for',
]
